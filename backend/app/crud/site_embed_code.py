import re
from typing import List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.site_embed_code import SiteEmbedCode
from app.schemas.site_embed_code import (
    GoogleAdsWebConversions,
    SiteEmbedCodeAdminItem,
    SiteEmbedCodeCreate,
    SiteEmbedCodeUpdate,
)
from app.services.site_embed_templates import collect_expanded_fragments

_PUBLIC_EMBEDS_CACHE_KEY = "embed_codes_v7:public"
_FACEBOOK_CAPI_CREDS_CACHE_KEY = "embed_codes_v1:fb_capi_creds"
_FACEBOOK_CAPI_CREDS_TTL = 60.0


def invalidate_public_embeds_cache() -> None:
    """Xóa cache API /embed-codes/public và thông tin CAPI sau khi admin sửa mã nhúng."""
    from app.utils.ttl_cache import cache as ttl_cache

    ttl_cache.invalidate(_PUBLIC_EMBEDS_CACHE_KEY)
    ttl_cache.invalidate(_FACEBOOK_CAPI_CREDS_CACHE_KEY)


def row_to_admin_item(row: SiteEmbedCode) -> SiteEmbedCodeAdminItem:
    c = (row.content or "").strip()
    secret = False
    out = c
    cat = (row.category or "").lower()
    plat = (row.platform or "").lower()
    if cat == "capi_token" and plat in ("facebook", "tiktok"):
        secret = bool(c)
        out = ""
    return SiteEmbedCodeAdminItem(
        id=row.id,
        platform=row.platform,
        category=row.category,
        title=row.title,
        placement=row.placement,
        content=out,
        hint=row.hint,
        is_active=bool(row.is_active),
        sort_order=int(row.sort_order or 0),
        secret_configured=secret,
    )


def get_facebook_pixel_id_and_capi_access_token(db: Session) -> Tuple[Optional[str], Optional[str]]:
    """Pixel ID (số) + token CAPI từ bảng site_embed_codes (đang bật)."""
    pix = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.platform == "facebook",
            SiteEmbedCode.category == "pixel",
            SiteEmbedCode.is_active.is_(True),
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    tok = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.platform == "facebook",
            SiteEmbedCode.category == "capi_token",
            SiteEmbedCode.is_active.is_(True),
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    pid = re.sub(r"\D", "", (pix.content or "")) if pix else ""
    access = (tok.content or "").strip() if tok else ""
    return (pid or None, access or None)


def get_cached_facebook_pixel_id_and_capi_access_token(
    db: Optional[Session] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Đọc Pixel ID + CAPI token qua RAM cache 60s — không mở kết nối DB trên mỗi sự kiện CAPI."""
    from app.utils.ttl_cache import cache as ttl_cache

    def _load() -> Tuple[Optional[str], Optional[str]]:
        if db is not None:
            return get_facebook_pixel_id_and_capi_access_token(db)
        from app.db.session import SessionLocal, _dispose_session

        own_db = SessionLocal()
        try:
            return get_facebook_pixel_id_and_capi_access_token(own_db)
        finally:
            _dispose_session(own_db)

    return ttl_cache.get_or_fetch(
        _FACEBOOK_CAPI_CREDS_CACHE_KEY,
        _FACEBOOK_CAPI_CREDS_TTL,
        _load,
    )


# (platform, category, title, placement, hint, sort_order)
_DEFAULT_ROWS: tuple = (
    ("google", "ga4", "Google Analytics 4 — GA4 / gtag.js", "head", "Chỉ nhập Measurement ID: G-XXXX (không cần dán script).", 10),
    ("google", "gtm", "Google Tag Manager — container", "head", "Chỉ nhập Container ID: GTM-XXXX — hệ thống chèn đủ head + body.", 20),
    ("google", "ads", "Google Ads — thẻ toàn cục (Remarketing động / catalogue + chuyển đổi)", "head", "Chỉ nhập một mã AW-XXXXXXXX — dùng cho chuyển đổi và tiếp thị lại động Retail (kết nối feed Merchant Center trong Google Ads).", 30),
    (
        "google",
        "ads_pdp_conversion",
        "Google Ads — Chuyển đổi PDP (Lượt xem trang / view content)",
        "head",
        "Chỉ dán AW-XXXXXXXX/label (send_to trong Ads). Có thể dán thừa «send_to» hoặc snippet — hệ thống tự tách. Không script. Giá trị/SP chi tiết do site gửi.",
        31,
    ),
    (
        "google",
        "ads_conversion_add_to_cart",
        "Google Ads — Chuyển đổi: Thêm vào giỏ",
        "head",
        "AW-XXXXXXXX/label (send_to). Dán mã thuần hoặc cả dòng từ snippet; không <script>. Giá trị/SP do code gắn.",
        32,
    ),
    (
        "google",
        "ads_conversion_begin_checkout",
        "Google Ads — Chuyển đổi: Bắt đầu thanh toán (trang giỏ)",
        "head",
        "AW-XXXXXXXX/label. Trang giỏ / begin_checkout — không script; tổng giỏ do code gắn.",
        33,
    ),
    (
        "google",
        "ads_conversion_deposit_page",
        "Google Ads — Chuyển đổi: Trang đặt cọc",
        "head",
        "AW-XXXXXXXX/label. Trang cọc — không script; đơn/giá do code gắn.",
        34,
    ),
    (
        "google",
        "ads_conversion_purchase",
        "Google Ads — Chuyển đổi: Mua hàng thành công",
        "head",
        "AW-XXXXXXXX/label. Purchase/đã cọc — không script; transaction_id & items do code gắn.",
        35,
    ),
    ("google", "search_console", "Google Search Console — xác minh chủ sở hữu", "head", "Chỉ nhập chuỗi xác minh (content) trong Search Console — hoặc dán meta tag đầy đủ.", 40),
    (
        "google",
        "merchant_center",
        "Google Merchant Center — xác minh chủ sở hữu website",
        "head",
        "Merchant Center → Xác minh URL website: chọn Thẻ HTML — chỉ dán chuỗi trong thuộc tính content (hoặc dán full meta).",
        42,
    ),
    (
        "google",
        "customer_reviews",
        "Google — Đánh giá khách hàng (huy hiệu + opt-in sau đơn)",
        "body_close",
        "Chỉ nhập Merchant ID (số, vd 5672138097). Huy hiệu góc phải toàn site; khảo sát (thanh dưới) sau cọc hoặc đơn không cọc — tắt bằng is_active.",
        43,
    ),
    ("google", "other", "Google — mã khác (AdSense,...)", "head", "Chỉ dán full HTML/script nếu không thuộc các mục trên.", 50),
    ("facebook", "pixel", "Meta Pixel — Remarketing động / Advantage+ catalogue", "head", "Chỉ nhập Pixel ID (số): dùng chung cho chuyển đổi, tiếp thị động, đối tượng tùy chỉnh.", 60),
    ("facebook", "capi_token", "Meta — Conversion API — Access Token (server)", "head", "Chỉ dán token từ Events Manager → Cài đặt → Conversion API. Không hiện trên web; dùng cho API máy chủ.", 59),
    ("facebook", "domain", "Meta — xác minh Domain / Meta Business Suite", "head", "Chỉ nhập mã trong thẻ meta facebook-domain-verification.", 70),
    ("facebook", "chat", "Meta — Chat Plugin (Facebook)", "body_close", "Chỉ nhập Page ID (số).", 80),
    (
        "nanoai",
        "embed",
        "NanoAI — Chat / widget nhúng",
        "body_close",
        "Dán mã nhúng (script/widget) từ bảng điều khiển NanoAI — thường là một hoặc nhiều thẻ script.",
        84,
    ),
    ("tiktok", "pixel", "TikTok — Pixel Web (Remarketing động / catalogue)", "head", "Chỉ nhập TikTok Pixel ID (Events Manager) — không cần dán base code đầy đủ.", 88),
    ("tiktok", "capi_token", "TikTok — Events API — Access Token (server)", "head", "Token gửi sự kiện server-side TikTok Events API (không hiện HTML). Ghép Pixel + Events API mạnh hơn cho remarketing.", 87),
    ("zalo", "chat", "Zalo — Chat / Widget Official Account", "body_close", "Chỉ nhập OA ID (chuỗi số của Official Account).", 90),
    (
        "zalo",
        "personal",
        "Zalo cá nhân — nút nhắn shop",
        "body_close",
        "Số điện thoại Zalo cá nhân hoặc link zalo.me. Nút «Nhắn Zalo cho shop» trên trang giải thích cọc mở link này. Không nhúng widget.",
        91,
    ),
    ("zalo", "other", "Zalo — mã khác (ZNS,...)", "body_close", "Dán full HTML nếu cần khung tùy biến.", 100),
    ("other", "custom", "Mã tùy chỉnh — trong head (thẻ HTML head)", "head", "Bất kỳ script/link/meta không thuộc mục trên.", 200),
    ("other", "custom", "Mã tùy chỉnh — đầu thân trang (body)", "body_open", "Ngay sau khi mở thẻ body.", 210),
    ("other", "custom", "Mã tùy chỉnh — cuối body (trước khi đóng body)", "body_close", "Trước script cuối trang.", 220),
)


def ensure_default_embed_codes(db: Session) -> int:
    """Chèn các dòng mẫu một lần nếu bảng đang trống; luôn bổ sung preset mới khi codebase thêm (vd: capi_token)."""
    added = 0
    count = db.query(SiteEmbedCode).count()
    if count == 0:
        for platform, category, title, placement, hint, sort_order in _DEFAULT_ROWS:
            row = SiteEmbedCode(
                platform=platform,
                category=category,
                title=title,
                placement=placement,
                content="",
                hint=hint,
                is_active=True,
                sort_order=sort_order,
            )
            db.add(row)
            added += 1
        db.commit()
    merged = _merge_missing_embed_presets(db)
    return added + merged


def _merge_missing_embed_presets(db: Session) -> int:
    """Thêm các dòng preset mới theo phiên bản code (định danh platform + category + title)."""
    n = 0
    for platform, category, title, placement, hint, sort_order in _DEFAULT_ROWS:
        exists = (
            db.query(SiteEmbedCode)
            .filter(
                SiteEmbedCode.platform == platform,
                SiteEmbedCode.category == category,
                SiteEmbedCode.title == title,
            )
            .first()
        )
        if exists:
            continue
        db.add(
            SiteEmbedCode(
                platform=platform,
                category=category,
                title=title,
                placement=placement,
                content="",
                hint=hint,
                is_active=True,
                sort_order=sort_order,
            )
        )
        n += 1
    if n:
        db.commit()
    return n


def deactivate_nanoai_try_on_embeds(db: Session) -> int:
    """Xóa dòng nanoai/try_on — không còn script riêng; PDP/video dùng chung embed chat + data-primary."""
    rows = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.platform == "nanoai",
            SiteEmbedCode.category == "try_on",
        )
        .all()
    )
    n = len(rows)
    for row in rows:
        db.delete(row)
    if n:
        db.commit()
    return n


def list_embed_codes(db: Session, include_inactive: bool = True) -> List[SiteEmbedCode]:
    q = db.query(SiteEmbedCode).order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
    if not include_inactive:
        q = q.filter(SiteEmbedCode.is_active.is_(True))
    return q.all()


def get_embed_code(db: Session, embed_id: int) -> Optional[SiteEmbedCode]:
    return db.query(SiteEmbedCode).filter(SiteEmbedCode.id == embed_id).first()


def get_nanoai_inbox_row(db: Session) -> Optional[SiteEmbedCode]:
    return (
        db.query(SiteEmbedCode)
        .filter(SiteEmbedCode.platform == "nanoai")
        .filter(SiteEmbedCode.category == "inbox_link")
        .order_by(SiteEmbedCode.id.asc())
        .first()
    )


def get_nanoai_inbox_url(db: Session) -> str:
    row = get_nanoai_inbox_row(db)
    return (row.content or "").strip() if row else ""


def create_embed_code(db: Session, data: SiteEmbedCodeCreate) -> SiteEmbedCode:
    row = SiteEmbedCode(
        platform=data.platform.strip().lower()[:32],
        category=(data.category or "custom").strip()[:64],
        title=data.title.strip()[:255],
        placement=_normalize_placement(data.placement),
        content=(data.content or "").strip(),
        hint=(data.hint or "").strip() or None,
        is_active=data.is_active,
        sort_order=data.sort_order,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    invalidate_public_embeds_cache()
    return row


def update_embed_code(db: Session, embed_id: int, data: SiteEmbedCodeUpdate) -> Optional[SiteEmbedCode]:
    row = get_embed_code(db, embed_id)
    if not row:
        return None
    payload = data.model_dump(exclude_unset=True)
    if "platform" in payload and payload["platform"] is not None:
        row.platform = str(payload["platform"]).strip().lower()[:32]
    if "category" in payload and payload["category"] is not None:
        row.category = str(payload["category"]).strip()[:64]
    if "title" in payload and payload["title"] is not None:
        row.title = str(payload["title"]).strip()[:255]
    if "placement" in payload and payload["placement"] is not None:
        row.placement = _normalize_placement(str(payload["placement"]))
    if "content" in payload and payload["content"] is not None:
        s = (payload["content"] or "").strip()
        if (row.category or "").lower() == "capi_token" and (row.platform or "").lower() in ("facebook", "tiktok") and not s:
            # Giữ token cũ khi admin gửi rỗng (không lộ ra GET)
            pass
        else:
            row.content = s
    if "hint" in payload:
        row.hint = (payload["hint"] or "").strip() or None
    if "is_active" in payload and payload["is_active"] is not None:
        row.is_active = bool(payload["is_active"])
    if "sort_order" in payload and payload["sort_order"] is not None:
        row.sort_order = int(payload["sort_order"])
    db.commit()
    db.refresh(row)
    invalidate_public_embeds_cache()
    return row


def delete_embed_code(db: Session, embed_id: int) -> bool:
    row = get_embed_code(db, embed_id)
    if not row:
        return False
    db.delete(row)
    db.commit()
    invalidate_public_embeds_cache()
    return True


def _normalize_placement(p: str) -> str:
    p = (p or "").strip().lower()
    if p in ("head", "body_open", "body_close"):
        return p
    if p in ("body-start", "body_start", "start"):
        return "body_open"
    if p in ("body-end", "body_end", "end"):
        return "body_close"
    return "head"


def collect_public_snippets(db: Session, validate_placement: bool = True):
    rows = (
        db.query(SiteEmbedCode)
        .filter(SiteEmbedCode.is_active.is_(True))
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .all()
    )
    head, body_open, body_close = collect_expanded_fragments(rows)
    return head, body_open, body_close


_AW_TOKEN = re.compile(r"^AW-\d+$", re.I)
_AW_IN_HTML = re.compile(r"\bAW-\d+\b", re.I)


def get_active_google_ads_aw_ids(db: Session) -> List[str]:
    """Các mã AW- từ dòng embed admin google/ads (đang bật), thứ tự sort_order → id."""
    rows = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "google",
            SiteEmbedCode.category == "ads",
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .all()
    )
    out: List[str] = []
    for row in rows:
        raw = (row.content or "").strip()
        if not raw:
            continue
        token = raw.upper().replace(" ", "")
        if _AW_TOKEN.match(token):
            if token not in out:
                out.append(token)
            continue
        for m in _AW_IN_HTML.finditer(raw):
            tid = m.group(0).upper()
            if tid not in out:
                out.append(tid)
    return out


_PDP_CONV_SEND_TO = re.compile(r"^AW-\d+/[A-Za-z0-9_-]+$", re.I)
# Trích từ ô admin / dán nhầm cả dòng send_to hoặc snippet — chỉ cần AW-…/label
_AW_CONVERSION_LABEL_IN_TEXT = re.compile(r"AW-\d+/[A-Za-z0-9_-]+", re.I)


def _normalize_aw_conversion_label(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    m = _AW_CONVERSION_LABEL_IN_TEXT.search(text)
    if not m:
        compact = re.sub(r"\s+", "", text)
        m = _AW_CONVERSION_LABEL_IN_TEXT.search(compact)
    if not m:
        return ""
    token = m.group(0)
    if not _PDP_CONV_SEND_TO.match(token):
        return ""
    slash = token.index("/")
    return f"{token[:slash].upper()}/{token[slash + 1:]}"


def _get_active_conversion_send_to_for_category(db: Session, category: str) -> str:
    row = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "google",
            SiteEmbedCode.category == category,
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    if not row:
        return ""
    return _normalize_aw_conversion_label(row.content or "")


def get_google_ads_web_conversions(db: Session) -> GoogleAdsWebConversions:
    return GoogleAdsWebConversions(
        pdp=_get_active_conversion_send_to_for_category(db, "ads_pdp_conversion"),
        add_to_cart=_get_active_conversion_send_to_for_category(db, "ads_conversion_add_to_cart"),
        begin_checkout=_get_active_conversion_send_to_for_category(db, "ads_conversion_begin_checkout"),
        deposit_page=_get_active_conversion_send_to_for_category(db, "ads_conversion_deposit_page"),
        purchase=_get_active_conversion_send_to_for_category(db, "ads_conversion_purchase"),
    )


def normalize_zalo_personal_url(raw: str) -> Optional[str]:
    """Số điện thoại hoặc https://zalo.me/… → link chat. None nếu không phải Zalo cá nhân/OA số."""
    text = (raw or "").strip()
    if not text or any(ch in text for ch in "<>\"'"):
        return None
    match = re.search(r"(?:https?://)?(?:www\.)?zalo\.me/([0-9]{9,20})/?", text, re.IGNORECASE)
    if match:
        digits = match.group(1)
    else:
        compact = re.sub(r"[\s.\-()]", "", text)
        if compact.startswith("+"):
            compact = compact[1:]
        if not compact.isdigit():
            return None
        digits = compact
    if digits.startswith("84") and len(digits) in (11, 12):
        digits = "0" + digits[2:]
    if not digits.isdigit() or not (9 <= len(digits) <= 20):
        return None
    if len(digits) <= 11 and not digits.startswith("0"):
        digits = "0" + digits
        if len(digits) > 11:
            return None
    return f"https://zalo.me/{digits}"


def get_zalo_oa_chat_url(db: Session) -> Optional[str]:
    """https://zalo.me/<OA ID> khi mục Zalo chat đang bật."""
    row = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "zalo",
            SiteEmbedCode.category == "chat",
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    if not row:
        return None
    digits = re.sub(r"\D", "", row.content or "")
    if not digits.isdigit() or not (6 <= len(digits) <= 20):
        return None
    return f"https://zalo.me/{digits}"


def get_zalo_click_target(db: Session) -> tuple[str, Optional[str], Optional[str]]:
    """(chế độ personal|oa, link cá nhân, link nút sẽ mở)."""
    from app.services.site_embed_templates import zalo_personal_opens_chat

    personal_row = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "zalo",
            SiteEmbedCode.category == "personal",
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    personal_url = normalize_zalo_personal_url(personal_row.content or "") if personal_row else None
    opens_personal = bool(personal_row and personal_url and zalo_personal_opens_chat(personal_row))
    oa_url = get_zalo_oa_chat_url(db)
    if opens_personal:
        return "personal", personal_url, personal_url
    return "oa", personal_url, oa_url


def get_zalo_personal_chat_url(db: Session) -> Optional[str]:
    """Link Zalo cá nhân đang bật (zalo/personal). Rỗng hoặc sai định dạng thì None."""
    row = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "zalo",
            SiteEmbedCode.category == "personal",
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    if not row:
        return None
    return normalize_zalo_personal_url(row.content or "")


def get_google_customer_reviews_merchant_id(db: Session) -> Optional[int]:
    """Merchant Center ID — huy hiệu đánh giá + opt-in sau đơn (google/customer_reviews)."""
    row = (
        db.query(SiteEmbedCode)
        .filter(
            SiteEmbedCode.is_active.is_(True),
            SiteEmbedCode.platform == "google",
            SiteEmbedCode.category == "customer_reviews",
        )
        .order_by(SiteEmbedCode.sort_order.asc(), SiteEmbedCode.id.asc())
        .first()
    )
    if not row:
        return None
    raw = (row.content or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None
