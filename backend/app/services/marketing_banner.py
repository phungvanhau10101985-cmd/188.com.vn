from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import re
import time
import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from PIL import Image
import requests
from sqlalchemy import extract, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.gemini_http import gemini_auth_headers
from app.models.admin import AdminUser
from app.models.marketing_banner import MarketingBannerAsset
from app.models.user import User
from app.services.birthday_discount import BIRTHDAY_DISCOUNT_PERCENT
from app.services.bunny_storage import (
    build_public_object_url,
    delete_bunny_storage_objects_for_urls,
    delete_file_from_zone,
    upload_file_to_zone,
)
from app.services.category_size_guide_gemini import gemini_generate_image_from_text
from app.services.email_service import send_email
from app.services.sale_calendar import list_upcoming_events

logger = logging.getLogger(__name__)
VN_TZ = timezone(timedelta(hours=7))
ASPECT_RATIO = "21:9"
# Banner vẽ 2K (~3168px) nhưng ô web tối đa ~1200px CSS. Giữ q90, chỉ hạ pixel khi vượt 1600.
WEB_BANNER_MAX_WIDTH = 1600
WEB_BANNER_JPEG_QUALITY = 90
BANNER_KINDS = ("sale", "birthday", "warehouse", "holiday")
WAREHOUSE_DATE_KEY = "kho"
HOLIDAY_DATE_KEY = "le"
MAX_BANNER_CREATE_ATTEMPTS = 3
BILLING_RETRY_AFTER = timedelta(hours=12)
ADMIN_NOTIFIED_MARKER = "[đã báo admin]"


def _pct_key(value: float | Decimal) -> str:
    normalized = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return normalized.replace(".", "_")


def campaign_key(
    kind: str,
    day: int,
    month: int,
    discount_percent: float,
    occasion_code: Optional[str] = None,
) -> str:
    if kind == "warehouse":
        return f"warehouse-p{_pct_key(discount_percent)}"
    if kind == "holiday":
        code = re.sub(r"[^a-z0-9-]+", "-", (occasion_code or "").strip().lower()).strip("-")
        if not code:
            raise ValueError("Banner ngày lễ cần mã dịp")
        return f"holiday-{code}"
    return f"{kind}-{month:02d}-{day:02d}-p{_pct_key(discount_percent)}"


def holiday_code_from_campaign_key(key: str) -> Optional[str]:
    raw = (key or "").strip().lower()
    if not raw.startswith("holiday-"):
        return None
    code = raw[len("holiday-") :]
    return code or None


def _display_pct(value: float | Decimal) -> str:
    return f"{float(value):g}%"


def _fallback_dynamic_copy(
    *, kind: str, day: int, month: int, version: int
) -> Dict[str, str]:
    sale_options = [
        ("Ngày đôi ưu đãi - chốt ngay kẻo lỡ", "SĂN DEAL NGAY", "năng lượng tốc độ, ánh sáng chuyển động"),
        ("Giá hời đúng hẹn - mua liền hôm nay", "CHỐT DEAL 9.9", "sân khấu thời trang hiện đại, tương phản mạnh"),
        ("Một ngày giá tốt - bỏ lỡ tiếc lâu", "MUA NGAY HÔM NAY", "premium editorial, sản phẩm nổi bật"),
    ]
    birthday_options = [
        ("Tuổi mới an vui - quà riêng trao tay", "NHẬN QUÀ CỦA TÔI", "ấm áp sang trọng, quà tặng tinh tế"),
        ("Ngày vui rạng rỡ - quà chờ bạn mở", "MỞ QUÀ SINH NHẬT", "lễ hội thanh lịch, confetti tối giản"),
        ("Thêm tuổi thêm duyên - nhận liền quà riêng", "NHẬN QUÀ NGAY", "mềm mại cao cấp, ánh sáng studio"),
    ]
    warehouse_options = [
        ("Hàng kho giá sốc - chốt liền hôm nay", "SĂN HÀNG KHO", "lửa nóng cháy hàng, ánh sáng bùng nổ"),
        ("Thanh lý gấp - deal lớn trao tay", "MUA NGAY HÔM NAY", "kho hàng rực lửa, sản phẩm phát sáng"),
        ("Kho xả giá mạnh - bỏ lỡ tiếc lâu", "VÀO KHO SALE", "sân khấu cam đỏ, tương phản cực mạnh"),
    ]
    holiday_options = [
        ("Dịp lễ rộn ràng - chọn đồ mới ngay", "SĂN DEAL LỄ", "lễ hội thời trang, ánh sáng ấm"),
        ("Ưu đãi ngày lễ - chốt liền hôm nay", "MUA NGAY", "sân khấu lễ hội, sản phẩm nổi"),
        ("Mùa lễ đang về - sắm đồ kịp lúc", "VÀO SHOP NGAY", "editorial lễ hội, tương phản mạnh"),
    ]
    if kind == "birthday":
        options = birthday_options
    elif kind == "warehouse":
        options = warehouse_options
    elif kind == "holiday":
        options = holiday_options
    else:
        options = sale_options
    verse, cta, art_direction = options[(day + month + version) % len(options)]
    if kind == "sale" and "9.9" in cta:
        cta = f"CHỐT DEAL {day}.{month}"
    return {"verse": verse, "cta": cta, "art_direction": art_direction}


def generate_dynamic_copy(
    *,
    kind: str,
    day: int,
    month: int,
    discount_percent: float,
    version: int,
    occasion_code: Optional[str] = None,
    occasion_name: Optional[str] = None,
) -> Dict[str, str]:
    """Gemini text sáng tác copy mới; ngày và % vẫn do hệ thống khóa ở headline."""
    fallback = _fallback_dynamic_copy(
        kind=kind, day=day, month=month, version=version
    )
    if kind == "holiday":
        from app.services.holiday_schedule import banner_art_direction

        fallback = {
            **fallback,
            "art_direction": banner_art_direction(occasion_code or ""),
        }
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        return fallback
    model = (getattr(settings, "GEMINI_MODEL", "") or "gemini-2.5-flash").strip()
    label = f"{day:02d}/{month:02d}"
    pct = _display_pct(discount_percent)
    if kind == "sale":
        campaign = f"sale ngày trùng tháng {day}.{month}, giảm thật {pct}"
    elif kind == "warehouse":
        campaign = f"sale kho thanh lý, giảm thật {pct}, hàng hoàn trong kho"
    elif kind == "holiday":
        holiday_name = (occasion_name or "ngày lễ").strip()
        campaign = (
            f"dịp {holiday_name}. Chỉ nhắc tên dịp lễ, tuyệt đối không viết ngày, tháng, năm "
            "hay số ngày"
        )
    else:
        campaign = f"sinh nhật khách ngày {label}, quà giảm giá {pct}"
    prompt = (
        "Bạn là copywriter thương mại điện tử Việt Nam. "
        f"Sáng tác nội dung mới cho banner {campaign}. Đây là lần tạo phiên bản {version}. "
        "Trả về đúng JSON gồm verse, cta, art_direction. "
        "verse là một câu có nhịp/vần tự nhiên, 7-12 từ, không sáo rỗng, không lặp lại ngày hoặc %. "
        "cta 2-5 từ, thúc đẩy hành động nhưng không gây hiểu nhầm. "
        "art_direction mô tả phong cách hình ảnh độc đáo trong tối đa 12 từ. "
        "Không thêm mức giảm, thời hạn hay điều kiện không được cung cấp. "
        f"Mã biến thể sáng tạo: {kind}-{day:02d}{month:02d}-v{version}-{time.time_ns()}."
    )
    try:
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers=gemini_auth_headers(api_key),
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 1.1,
                },
            },
            timeout=45,
        )
        response.raise_for_status()
        text = (
            response.json().get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        parsed = json.loads(text)
        verse = re.sub(r"\s+", " ", str(parsed.get("verse") or "")).strip()
        cta = re.sub(r"\s+", " ", str(parsed.get("cta") or "")).strip()
        art_direction = re.sub(
            r"\s+", " ", str(parsed.get("art_direction") or "")
        ).strip()
        if not (8 <= len(verse) <= 100 and 3 <= len(cta) <= 40):
            return fallback
        return {
            "verse": verse,
            "cta": cta.upper(),
            "art_direction": art_direction[:120] or fallback["art_direction"],
        }
    except Exception as exc:
        logger.warning("Gemini text không tạo được copy banner, dùng fallback: %s", exc)
        return fallback


def build_banner_prompt(
    *,
    kind: str,
    day: int,
    month: int,
    discount_percent: float,
    copy: Optional[Dict[str, str]] = None,
    occasion_code: Optional[str] = None,
    occasion_name: Optional[str] = None,
) -> str:
    label = f"{day:02d}/{month:02d}"
    pct = _display_pct(discount_percent)
    dynamic = copy or _fallback_dynamic_copy(
        kind=kind, day=day, month=month, version=1
    )
    verse = dynamic["verse"]
    cta = dynamic["cta"]
    art_direction = dynamic["art_direction"]
    shared = (
        "Tạo một banner thương mại điện tử siêu rộng 21:9, chất lượng 2K. "
        "Phong cách cao cấp, ấn tượng, chuyển đổi cao, màu cam-đỏ-trắng theo thương hiệu 188.com.vn. "
        "Logo chữ 188.com.vn rõ ràng. Chữ tiếng Việt phải lớn, ít, đúng chính tả, "
        "độ tương phản cao; không thêm mức giảm khác. Không dùng watermark hoặc logo hãng khác. "
    )
    if kind == "sale":
        return shared + (
            f'Bắt buộc ghi nguyên văn: "SALE {day}.{month} - GIẢM {pct}". '
            f'Ghi nguyên văn câu sáng tác mới: "{verse}". '
            f'Nút CTA ghi nguyên văn: "{cta}". '
            f"Định hướng mỹ thuật riêng cho phiên bản này: {art_direction}. "
            "Dùng hình sản phẩm thời trang, giày dép, phụ kiện hiện đại; tạo cảm giác khẩn cấp."
        )
    if kind == "warehouse":
        return shared + (
            f'Bắt buộc ghi nguyên văn: "SALE KHO - GIẢM {pct}". '
            f'Ghi nguyên văn câu sáng tác mới: "{verse}". '
            f'Nút CTA ghi nguyên văn: "{cta}". '
            f"Định hướng mỹ thuật riêng cho phiên bản này: {art_direction}. "
            "Banner sale kho phải cực ấn tượng, chuyển đổi cao: nền đỏ-cam rực, tia lửa, "
            "ánh sáng xuyên tâm, cảm giác cháy hàng và khẩn cấp. Xếp túi xách, giày, "
            "đồng hồ, áo vest quanh chữ lớn, mỗi món có viền lửa/phát sáng. Không ghi ngày tháng."
        )
    if kind == "holiday":
        from app.services.holiday_schedule import banner_headline

        headline = banner_headline(occasion_code or "")
        name = (occasion_name or "ngày lễ").strip()
        return shared + (
            f'Bắt buộc ghi nguyên văn: "{headline}". '
            f'Ghi nguyên văn câu sáng tác mới: "{verse}". '
            f'Nút CTA ghi nguyên văn: "{cta}". '
            f"Định hướng mỹ thuật cho dịp {name}: {art_direction}. "
            "Chỉ nhắc tên dịp lễ. Cấm ghi ngày, tháng, năm, số ngày "
            "(không viết dạng ngày/tháng như lễ 8 tháng 3 hay Noel 24 tháng 12). "
            "Không ghi phần trăm giảm. Dùng hình thời trang, quà, không watermark."
        )
    return shared + (
        f'Bắt buộc ghi nguyên văn: "MỪNG SINH NHẬT {label} - TẶNG {pct}". '
        f'Ghi nguyên văn câu thơ mới: "{verse}". '
        f'Nút CTA ghi nguyên văn: "{cta}". '
        f"Định hướng mỹ thuật riêng cho phiên bản này: {art_direction}. "
        "Không ghi tên khách và không ghi năm sinh. Trang trí quà tặng, bánh sinh nhật, "
        "confetti vừa đủ, sang trọng và ấm áp."
    )


def _image_dimensions(data: bytes) -> tuple[Optional[int], Optional[int], str]:
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            fmt = (image.format or "PNG").lower()
            ext = ".jpg" if fmt in ("jpeg", "jpg") else f".{fmt}"
            return width, height, ext if ext in (".png", ".jpg", ".webp") else ".png"
    except Exception:
        return None, None, ".png"


def _delete_bunny_probe(zone: str, access_key: str, remote_path: str) -> None:
    """Xóa file thử ngay. Cùng một path nên lần sau ghi đè nếu lần xóa này chưa kịp."""
    for attempt in range(3):
        try:
            if delete_file_from_zone(
                zone_name=zone,
                access_key=access_key,
                remote_path=remote_path,
                timeout_sec=20,
            ):
                return
        except Exception:
            logger.warning(
                "Xóa file thử Bunny lần %s lỗi: %s", attempt + 1, remote_path, exc_info=True
            )
    logger.warning("Đã ghi file thử Bunny nhưng không xóa được %s", remote_path)


def _probe_bunny_before_image(*, kind: str, key: str, version: int) -> None:
    """Ghi một file nhỏ lên Bunny trước khi gọi model ảnh, rồi xóa ngay. 401 thì dừng."""
    zone = (getattr(settings, "BUNNY_STORAGE_ZONE_NAME", "") or "").strip()
    access_key = (getattr(settings, "BUNNY_STORAGE_ACCESS_KEY", "") or "").strip()
    public_base = (getattr(settings, "BUNNY_CDN_PUBLIC_BASE", "") or "").strip()
    if not zone or not access_key or not public_base:
        raise RuntimeError("Thiếu cấu hình Bunny Storage/CDN cho banner. Chưa gọi model ảnh.")
    prefix = (getattr(settings, "BUNNY_UPLOAD_PATH_PREFIX", "") or "site").strip("/")
    remote_path = f"{prefix}/marketing-banners/_probe/write-check.txt"
    uploaded = False
    try:
        upload_file_to_zone(
            zone_name=zone,
            access_key=access_key,
            remote_path=remote_path,
            data=b"ok",
            content_type="text/plain",
            timeout_sec=20,
        )
        uploaded = True
    except RuntimeError as exc:
        message = str(exc)
        if "Bunny PUT 401" in message:
            raise RuntimeError(
                "Bunny từ chối ghi file thử (401). Không gọi model ảnh. Kiểm tra BUNNY_STORAGE_ACCESS_KEY."
            ) from exc
        raise RuntimeError(f"Không ghi được file thử lên Bunny. Chưa gọi model ảnh. {message}") from exc
    finally:
        if uploaded:
            _delete_bunny_probe(zone, access_key, remote_path)


def crop_to_banner_aspect(data: bytes, ratio_w: int = 21, ratio_h: int = 9) -> bytes:
    """Cắt giữa ảnh về 21:9 trước khi thu về kích thước web."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                return data
            target = ratio_w / ratio_h
            current = width / height
            if abs(current - target) < 0.02:
                return data
            if current > target:
                new_w = max(1, round(height * target))
                left = max(0, (width - new_w) // 2)
                cropped = image.crop((left, 0, left + new_w, height))
            else:
                new_h = max(1, round(width / target))
                top = max(0, (height - new_h) // 2)
                cropped = image.crop((0, top, width, top + new_h))
            buf = io.BytesIO()
            cropped.convert("RGB").save(buf, format="JPEG", quality=WEB_BANNER_JPEG_QUALITY, optimize=True)
            return buf.getvalue()
    except Exception:
        logger.warning("Không cắt được banner về 21:9, giữ file gốc", exc_info=True)
        return data


def gpt_generate_image_from_text(prompt: str) -> bytes:
    """Text → ảnh GPT Image (OpenAI /v1/images/generations)."""
    import base64

    key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if len(key) < 10:
        from app.services.ai_run_alert import notify_ai_down

        notify_ai_down("OpenAI", "Thiếu OPENAI_API_KEY cho banner.")
        raise RuntimeError("Thiếu OPENAI_API_KEY cho banner.")
    model = (
        getattr(settings, "IMAGE_LOCALIZATION_OPENAI_IMAGE_MODEL", "") or "gpt-image-2"
    ).strip() or "gpt-image-2"
    timeout = max(60, int(getattr(settings, "IMAGE_LOCALIZATION_OPENAI_IMAGE_TIMEOUT_SEC", 300) or 300))
    connect_timeout = min(20, timeout)
    quality = (
        getattr(settings, "IMAGE_LOCALIZATION_OPENAI_DEFAULT_IMAGE_QUALITY", "") or "high"
    ).strip() or "high"
    payload: Dict[str, Any] = {
        "model": model,
        "prompt": prompt.strip(),
        "n": 1,
        "size": "1536x1024",
        "quality": quality if quality in ("high", "medium", "low", "auto") else "high",
    }
    response = requests.post(
        "https://api.openai.com/v1/images/generations",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=(connect_timeout, timeout),
    )
    if response.status_code != 200:
        detail = (response.text or "")[:800]
        try:
            err_obj = response.json().get("error") or {}
            if isinstance(err_obj, dict) and err_obj.get("message"):
                detail = str(err_obj.get("message"))[:800]
        except Exception:
            pass
        raise RuntimeError(f"OpenAI images/generations HTTP {response.status_code}: {detail}")
    rows = response.json().get("data") or []
    if not rows:
        raise RuntimeError("OpenAI không trả data ảnh.")
    b64 = rows[0].get("b64_json")
    if not b64:
        raise RuntimeError("OpenAI không trả b64_json (kiểm tra model GPT Image).")
    return base64.b64decode(b64)


def _gemini_image_model() -> str:
    return (
        getattr(settings, "IMAGE_LOCALIZATION_GEMINI_IMAGE_MODEL", "")
        or "gemini-3-pro-image-preview"
    ).strip() or "gemini-3-pro-image-preview"


def _gpt_image_model() -> str:
    return (
        getattr(settings, "IMAGE_LOCALIZATION_OPENAI_IMAGE_MODEL", "") or "gpt-image-2"
    ).strip() or "gpt-image-2"


def _render_with_gemini(prompt: str) -> tuple[bytes, str, str]:
    model = _gemini_image_model()
    raw = gemini_generate_image_from_text(
        prompt,
        image_model=model,
        image_size="2K",
        aspect_ratio=ASPECT_RATIO,
    )
    return raw, "gemini", model


def _render_banner_pixels(prompt: str, *, kind: str) -> tuple[bytes, str, str]:
    """Sinh pixel banner. Sinh nhật và ngày lễ ưu tiên GPT; lỗi thì Gemini 21:9."""
    if kind in ("birthday", "holiday"):
        gpt_model = _gpt_image_model()
        try:
            raw = gpt_generate_image_from_text(prompt)
            return crop_to_banner_aspect(raw), "openai", gpt_model
        except Exception as exc:
            logger.warning("GPT banner %s lỗi, dùng Gemini: %s", kind, exc)
            return _render_with_gemini(prompt)
    return _render_with_gemini(prompt)


def fit_banner_bytes(data: bytes) -> bytes:
    """Thu banner về tối đa 1600px, JPEG q90. File đã đủ nhỏ thì giữ nguyên byte."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width <= WEB_BANNER_MAX_WIDTH or height <= 0:
                return data
            new_h = max(1, round(height * (WEB_BANNER_MAX_WIDTH / width)))
            fitted = image.convert("RGB").resize(
                (WEB_BANNER_MAX_WIDTH, new_h),
                Image.Resampling.LANCZOS,
            )
            buf = io.BytesIO()
            save_kwargs = {
                "format": "JPEG",
                "quality": WEB_BANNER_JPEG_QUALITY,
                "optimize": True,
                "subsampling": 0,
            }
            try:
                fitted.save(buf, **save_kwargs)
            except TypeError:
                save_kwargs.pop("subsampling", None)
                buf = io.BytesIO()
                fitted.save(buf, **save_kwargs)
            return buf.getvalue()
    except Exception:
        logger.warning("Không thu được kích thước banner, giữ file gốc", exc_info=True)
        return data


def _is_managed_banner_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith("188.com.vn") or host.endswith(".b-cdn.net")


def ensure_banner_web_size(
    db: Session,
    row: Optional[MarketingBannerAsset],
) -> Optional[MarketingBannerAsset]:
    """Banner cũ còn bản 2K thì xuất một file vừa khung web rồi đổi URL. Ảnh đã ≤1600px không encode lại."""
    if row is None or not (row.image_url or "").strip():
        return row
    if row.image_width and int(row.image_width) <= WEB_BANNER_MAX_WIDTH:
        return row
    if not _is_managed_banner_url(row.image_url):
        return row
    image_url = row.image_url
    kind = row.kind
    key = row.campaign_key
    version = int(row.version or 1)
    row_id = row.id
    from app.db.session import release_db_connection_for_slow_work

    release_db_connection_for_slow_work(db)
    try:
        response = requests.get(image_url, timeout=20)
        response.raise_for_status()
        raw = response.content
        if not raw or len(raw) > 12_000_000:
            return row
        fitted = fit_banner_bytes(raw)
        width, height, _ = _image_dimensions(fitted)
        if fitted == raw:
            if width and row.image_width != width:
                row.image_width = width
                row.image_height = height
                db.commit()
            return row
        if not width or width > WEB_BANNER_MAX_WIDTH:
            return row
        image_url = _upload_banner(
            fitted,
            kind=kind,
            key=key,
            version=version,
        )
        row.image_url = image_url
        row.image_width = width
        row.image_height = height
        db.commit()
        logger.info(
            "Đã thu banner %s về %sx%s (%s byte)",
            row_id,
            width,
            height,
            len(fitted),
        )
    except Exception:
        logger.warning("Giữ banner gốc id=%s vì không thu được file web", getattr(row, "id", None), exc_info=True)
    return row


def _upload_banner(data: bytes, *, kind: str, key: str, version: int) -> str:
    zone = (getattr(settings, "BUNNY_STORAGE_ZONE_NAME", "") or "").strip()
    access_key = (getattr(settings, "BUNNY_STORAGE_ACCESS_KEY", "") or "").strip()
    public_base = (getattr(settings, "BUNNY_CDN_PUBLIC_BASE", "") or "").strip()
    if not zone or not access_key or not public_base:
        raise RuntimeError("Thiếu cấu hình Bunny Storage/CDN cho banner.")
    _, _, ext = _image_dimensions(data)
    safe_key = re.sub(r"[^a-zA-Z0-9_-]+", "-", key).strip("-")
    digest = hashlib.sha1(data).hexdigest()[:12]
    prefix = (getattr(settings, "BUNNY_UPLOAD_PATH_PREFIX", "") or "site").strip("/")
    remote_path = (
        f"{prefix}/marketing-banners/{kind}/{safe_key}/"
        f"v{version}-{int(time.time())}-{digest}{ext}"
    )
    upload_file_to_zone(
        zone_name=zone,
        access_key=access_key,
        remote_path=remote_path,
        data=data,
        content_type="image/jpeg" if ext == ".jpg" else f"image/{ext.lstrip('.')}",
    )
    return build_public_object_url(public_base, remote_path)


def serialize_asset(row: MarketingBannerAsset) -> Dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "campaign_key": row.campaign_key,
        "date_key": row.date_key,
        "discount_percent": float(row.discount_percent),
        "image_url": row.image_url,
        "aspect_ratio": row.aspect_ratio,
        "image_width": row.image_width,
        "image_height": row.image_height,
        "prompt": row.prompt,
        "provider": row.provider,
        "model": row.model,
        "status": row.status,
        "error_message": row.error_message,
        "version": row.version,
        "is_active": bool(row.is_active),
        "generated_at": row.generated_at.isoformat() if row.generated_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def find_active_asset(
    db: Session,
    *,
    kind: str,
    day: int,
    month: int,
    discount_percent: float,
) -> Optional[MarketingBannerAsset]:
    key = campaign_key(kind, day, month, discount_percent)
    return (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
            MarketingBannerAsset.status == "ready",
            MarketingBannerAsset.is_active.is_(True),
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )


def find_active_holiday_asset(db: Session, occasion_code: str) -> Optional[MarketingBannerAsset]:
    key = campaign_key("holiday", 0, 0, 0, occasion_code=occasion_code)
    return (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == "holiday",
            MarketingBannerAsset.campaign_key == key,
            MarketingBannerAsset.status == "ready",
            MarketingBannerAsset.is_active.is_(True),
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )


def upcoming_holiday_codes(db: Session, today: date, ahead_days: int = 14) -> list[str]:
    """Dịp lễ đang hiện hoặc sắp vào cửa sổ trong `ahead_days` ngày."""
    from app.crud.holiday_theme import merged_rules
    from app.services.holiday_schedule import next_core

    codes: list[str] = []
    try:
        rules = merged_rules(db)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return codes
    for rule in rules:
        if not rule.enabled:
            continue
        span = next_core(rule, today)
        if span is None:
            continue
        lead = max(0, min(60, int(rule.lead_days or 0)))
        after = max(0, min(60, int(rule.after_days or 0)))
        window_start = span[0] - timedelta(days=lead)
        window_end = span[1] + timedelta(days=after)
        if today <= window_end and window_start <= today + timedelta(days=ahead_days):
            codes.append(rule.code)
    return codes


def generate_all_holiday_banners(
    db: Session,
    *,
    force: bool = False,
    notify_admin: bool = False,
) -> Dict[str, Any]:
    """Tạo đủ banner mọi dịp lễ. Ảnh cũ ready được giữ nếu không force."""
    from app.db.retry import safe_rollback
    from app.services.holiday_schedule import CATALOG

    stats = _empty_kind_stats()
    items: list[Dict[str, Any]] = []
    for rule in CATALOG.values():
        key = campaign_key("holiday", 0, 0, 0, occasion_code=rule.code)
        try:
            if not force:
                existing = find_active_holiday_asset(db, rule.code)
                if existing:
                    stats["reused"] += 1
                    items.append({"code": rule.code, "status": "ready", "id": existing.id})
                    continue
                generating = _find_generating_asset(db, kind="holiday", key=key)
                if generating and not _is_stale_generating(generating):
                    stats["pending"] += 1
                    items.append({"code": rule.code, "status": "generating", "id": generating.id})
                    continue
            row = generate_banner(
                db,
                kind="holiday",
                occasion_code=rule.code,
                discount_percent=float(rule.sale_percent or 0),
                force=force,
                notify_admin=notify_admin,
            )
            status = getattr(row, "status", None) or "pending"
            if status == "ready":
                stats["created"] += 1
            else:
                stats["pending"] += 1
            items.append({"code": rule.code, "status": status, "id": getattr(row, "id", None)})
        except Exception as exc:
            safe_rollback(db)
            stats["failed"] += 1
            items.append({"code": rule.code, "status": "failed", "error": str(exc)[:300]})
            logger.exception("Tạo banner dịp lễ %s thất bại", rule.code)
    return {"holiday": stats, "items": items}


def generate_all_holiday_banners_job(*, force: bool = False) -> None:
    """Mỗi dịp một session — GPT/Gemini chạy vài phút, không dùng chung transaction."""
    from app.db.retry import safe_rollback
    from app.db.session import SessionLocal
    from app.services.holiday_schedule import CATALOG

    for rule in CATALOG.values():
        db = SessionLocal()
        try:
            generate_banner(
                db,
                kind="holiday",
                occasion_code=rule.code,
                discount_percent=float(rule.sale_percent or 0),
                force=force,
                notify_admin=False,
            )
        except Exception:
            logger.exception("Tạo banner dịp lễ %s thất bại", rule.code)
            safe_rollback(db)
        finally:
            db.close()


def find_active_warehouse_asset(
    db: Session,
    discount_percent: float,
) -> Optional[MarketingBannerAsset]:
    return find_active_asset(
        db,
        kind="warehouse",
        day=0,
        month=0,
        discount_percent=discount_percent,
    )


def ensure_warehouse_banner(
    db: Session,
    *,
    discount_percent: float,
    force: bool = False,
    notify_admin: bool = True,
) -> Optional[MarketingBannerAsset]:
    """Tái sử dụng ảnh sale kho theo %, chỉ tạo mới khi chưa có hoặc force."""
    pct = float(discount_percent)
    if pct <= 0:
        return None
    if not force:
        existing = find_active_warehouse_asset(db, pct)
        if existing:
            return existing
        generating = (
            db.query(MarketingBannerAsset)
            .filter(
                MarketingBannerAsset.kind == "warehouse",
                MarketingBannerAsset.campaign_key == campaign_key("warehouse", 0, 0, pct),
                MarketingBannerAsset.status == "generating",
            )
            .first()
        )
        if generating:
            return generating
    return generate_banner(
        db,
        kind="warehouse",
        day=0,
        month=0,
        discount_percent=pct,
        force=force,
        notify_admin=notify_admin,
    )


def generate_warehouse_banner_job(discount_percent: float, *, force: bool = False) -> None:
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        ensure_warehouse_banner(
            db,
            discount_percent=discount_percent,
            force=force,
            notify_admin=True,
        )
    except Exception:
        logger.exception("Tạo banner sale kho %s%% thất bại", discount_percent)
    finally:
        db.close()


def find_test_birthday_asset(
    db: Session,
    *,
    today: date,
    discount_percent: float = BIRTHDAY_DISCOUNT_PERCENT,
) -> tuple[Optional[MarketingBannerAsset], Optional[date]]:
    """Test CMSN ưu tiên ảnh thật trong 7 ngày tới; fallback ảnh active mới nhất."""
    for offset in range(8):
        target = today + timedelta(days=offset)
        row = find_active_asset(
            db,
            kind="birthday",
            day=target.day,
            month=target.month,
            discount_percent=discount_percent,
        )
        if row:
            return row, target

    row = (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == "birthday",
            MarketingBannerAsset.status == "ready",
            MarketingBannerAsset.is_active.is_(True),
            MarketingBannerAsset.discount_percent == discount_percent,
        )
        .order_by(
            MarketingBannerAsset.generated_at.desc(),
            MarketingBannerAsset.id.desc(),
        )
        .first()
    )
    if not row:
        return None, None
    try:
        month, day = (int(part) for part in row.date_key.split("-", 1))
        target = date(today.year, month, day)
        if target < today:
            target = date(today.year + 1, month, day)
    except (TypeError, ValueError):
        target = today
    return row, target


def _admin_recipient_emails(db: Session) -> list[str]:
    return [
        email
        for (email,) in (
            db.query(AdminUser.email)
            .filter(AdminUser.is_active.is_(True))
            .order_by(AdminUser.id.asc())
            .limit(10)
            .all()
        )
        if email
    ]


def _is_billing_exhausted(message: str) -> bool:
    blob = (message or "").lower()
    return any(
        needle in blob
        for needle in (
            "402",
            "prepayment credits",
            "credits are depleted",
            "resource_exhausted",
            "payment required",
        )
    )


def _latest_campaign_banner(
    db: Session, *, kind: str, key: str
) -> Optional[MarketingBannerAsset]:
    return (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )


def _banner_auto_retry_blocked(
    db: Session,
    *,
    kind: str,
    key: str,
    now: Optional[datetime] = None,
) -> tuple[bool, Optional[MarketingBannerAsset]]:
    """Hết credit thì nghỉ 12 giờ rồi tự thử lại. Lỗi khác dừng sau 3 lần."""
    latest = _latest_campaign_banner(db, kind=kind, key=key)
    if latest is None:
        return False, None
    if (latest.status or "") != "failed":
        return False, latest
    if _is_billing_exhausted(latest.error_message or ""):
        updated = _aware_utc(latest.updated_at) or _aware_utc(latest.created_at)
        if updated is None:
            return True, latest
        current = now or datetime.now(timezone.utc)
        return (current - updated < BILLING_RETRY_AFTER), latest
    failed_rows = (
        db.query(MarketingBannerAsset.error_message)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
            MarketingBannerAsset.status == "failed",
        )
        .all()
    )
    has_billing_failure = any(_is_billing_exhausted(msg or "") for (msg,) in failed_rows)
    if has_billing_failure:
        non_billing_failures = sum(
            1 for (msg,) in failed_rows if not _is_billing_exhausted(msg or "")
        )
        return non_billing_failures >= MAX_BANNER_CREATE_ATTEMPTS, latest
    return int(latest.version or 0) >= MAX_BANNER_CREATE_ATTEMPTS, latest


def _campaign_attempt_count(db: Session, *, kind: str, key: str) -> int:
    latest = (
        db.query(MarketingBannerAsset.version)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )
    if not latest:
        return 0
    return int(latest[0] or 0)


def _notify_banner_error(db: Session, row: MarketingBannerAsset, *, reason: str) -> None:
    """Báo admin mỗi lần tạo banner lỗi. Cùng một bản ghi chỉ gửi một email."""
    try:
        _send_banner_error_email(db, row, reason=reason)
    except Exception:
        logger.exception("Không gửi được email lỗi banner %s", row.campaign_key)
        db.rollback()


def _send_banner_error_email(db: Session, row: MarketingBannerAsset, *, reason: str) -> None:
    current = row.error_message or ""
    if ADMIN_NOTIFIED_MARKER in current:
        return
    title = {"birthday": "sinh nhật", "warehouse": "sale kho", "holiday": "ngày lễ"}.get(row.kind, "sale")
    admin_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/admin/promotions#ai-banners"
    reason_text = (reason or current or "Không tạo được ảnh.").strip()
    if ADMIN_NOTIFIED_MARKER in reason_text:
        reason_text = reason_text.replace(ADMIN_NOTIFIED_MARKER, "").strip()
    attempt = int(row.version or 0)
    billing_error = _is_billing_exhausted(reason_text)
    stopped = (not billing_error) and attempt >= MAX_BANNER_CREATE_ATTEMPTS
    if billing_error:
        subject = f"[188.com.vn] Banner {title} {row.date_key} tạm dừng vì hết credit Gemini"
        follow = "Hệ thống sẽ tự thử lại sau 12 giờ khi đã nạp lại credit."
    elif stopped:
        subject = f"[188.com.vn] Banner {title} {row.date_key} lỗi lần {attempt} — dừng tạo"
        follow = "Hệ thống không tự tạo thêm. Có thể tạo lại thủ công."
    else:
        subject = f"[188.com.vn] Banner {title} {row.date_key} lỗi lần {attempt}"
        follow = f"Hệ thống sẽ thử lại, tối đa {MAX_BANNER_CREATE_ATTEMPTS} lần."
    body = (
        f"Banner {title} {row.date_key}, giảm {float(row.discount_percent):g}% "
        f"lỗi ở lần tạo {attempt}.\n"
        f"Lỗi: {reason_text[:1000]}\n"
        f"{follow}\n{admin_url}"
    )
    html_body = (
        f"<p>Banner <strong>{html.escape(title)} {html.escape(row.date_key)}</strong>, "
        f"giảm <strong>{float(row.discount_percent):g}%</strong> "
        f"lỗi ở lần tạo <strong>{attempt}</strong>.</p>"
        f"<p>Lỗi: {html.escape(reason_text[:1000])}</p>"
        f"<p>{html.escape(follow)}</p>"
        f'<p><a href="{html.escape(admin_url, quote=True)}">Mở quản trị banner</a></p>'
    )
    for recipient in _admin_recipient_emails(db):
        try:
            send_email(recipient, subject, body, html_body, prevent_threading=True)
        except Exception:
            logger.exception("Không gửi được email lỗi banner tới %s", recipient)
            return
    note = current
    if ADMIN_NOTIFIED_MARKER not in note:
        note = f"{note}\n{ADMIN_NOTIFIED_MARKER}".strip()
    row.error_message = note[:4000]
    db.commit()


def _admin_preview_email(db: Session, row: MarketingBannerAsset) -> None:
    recipients = _admin_recipient_emails(db)
    if not recipients:
        return
    admin_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/admin/promotions#ai-banners"
    title = {"birthday": "sinh nhật", "warehouse": "sale kho", "holiday": "ngày lễ"}.get(row.kind, "sale")
    subject = f"[188.com.vn] Banner {title} {row.date_key} vừa được tạo"
    safe_url = html.escape(row.image_url or "", quote=True)
    body = (
        f"Banner {title} {row.date_key}, giảm {float(row.discount_percent):g}% "
        f"(phiên bản {row.version}) vừa được tạo.\nXem và tạo lại: {admin_url}"
    )
    html_body = (
        f"<p>Banner <strong>{title} {html.escape(row.date_key)}</strong>, "
        f"giảm <strong>{float(row.discount_percent):g}%</strong> vừa được tạo.</p>"
        "<p>Preview desktop:</p>"
        f'<img src="{safe_url}" alt="Desktop preview" style="width:100%;max-width:900px;height:auto">'
        "<p>Preview mobile:</p>"
        f'<img src="{safe_url}" alt="Mobile preview" style="width:360px;max-width:100%;height:auto">'
        f'<p><a href="{html.escape(admin_url, quote=True)}">Xem hoặc tạo lại trong quản trị</a></p>'
    )
    for recipient in recipients:
        try:
            send_email(recipient, subject, body, html_body, prevent_threading=True)
        except Exception:
            logger.exception("Không gửi được email preview banner tới %s", recipient)


STALE_GENERATING_AFTER = timedelta(minutes=20)


def _aware_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_stale_generating(row: MarketingBannerAsset) -> bool:
    started = _aware_utc(row.created_at) or _aware_utc(row.updated_at)
    if started is None:
        return True
    return datetime.now(timezone.utc) - started >= STALE_GENERATING_AFTER


def _mark_stale_generating(db: Session, row: MarketingBannerAsset) -> None:
    row.status = "failed"
    row.is_active = False
    row.error_message = "Tạo banner bị treo (generating quá hạn)."
    db.commit()
    _notify_banner_error(db, row, reason=row.error_message)


def _find_generating_asset(
    db: Session, *, kind: str, key: str
) -> Optional[MarketingBannerAsset]:
    return (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
            MarketingBannerAsset.status == "generating",
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )


def _reload_asset(db: Session, asset_id: int) -> MarketingBannerAsset:
    """Tải lại banner sau GPT/Gemini — rollback + đóng connection nếu SSL đã chết."""
    from app.db.retry import is_transient_db_error, safe_rollback

    last_exc: Optional[BaseException] = None
    for attempt in range(3):
        try:
            return (
                db.query(MarketingBannerAsset)
                .filter(MarketingBannerAsset.id == asset_id)
                .one()
            )
        except Exception as exc:
            last_exc = exc
            safe_rollback(db)
            try:
                db.close()
            except Exception:
                pass
            if not is_transient_db_error(exc) or attempt >= 2:
                raise
            logger.warning(
                "Tải lại banner %s lần %s vì DB rớt kết nối: %s",
                asset_id,
                attempt + 1,
                exc,
            )
    assert last_exc is not None
    raise last_exc


def _delete_superseded_campaign_assets(
    db: Session, *, kind: str, key: str, keep_id: int
) -> None:
    """Sau khi ảnh mới ready: xóa mọi bản cũ của cùng campaign, gồm file CDN."""
    old_rows = (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
            MarketingBannerAsset.id != keep_id,
        )
        .all()
    )
    if not old_rows:
        return
    urls = [row.image_url for row in old_rows if row.image_url]
    for row in old_rows:
        db.delete(row)
    db.commit()
    if not urls:
        return
    try:
        delete_bunny_storage_objects_for_urls(urls)
    except Exception:
        logger.exception("Không xóa được ảnh banner cũ trên CDN cho %s", key)


def generate_banner(
    db: Session,
    *,
    kind: str,
    day: int = 0,
    month: int = 0,
    discount_percent: float = 0,
    occasion_code: Optional[str] = None,
    force: bool = False,
    notify_admin: bool = True,
) -> MarketingBannerAsset:
    if kind not in BANNER_KINDS:
        raise ValueError("kind phải là sale, birthday, warehouse hoặc holiday")
    if kind == "warehouse" and float(discount_percent) <= 0:
        raise ValueError("Banner sale kho chỉ tạo khi giảm giá lớn hơn 0%.")
    holiday_name = None
    if kind == "holiday":
        from app.services.holiday_schedule import CATALOG

        code = (occasion_code or "").strip().lower()
        if code not in CATALOG:
            raise ValueError("Dịp lễ không có trong danh sách")
        occasion_code = code
        holiday_name = CATALOG[code].name
        discount_percent = float(discount_percent or CATALOG[code].sale_percent or 0)
        day, month = 0, 0
    key = campaign_key(kind, day, month, discount_percent, occasion_code=occasion_code)
    if not force:
        existing = (
            find_active_holiday_asset(db, occasion_code)
            if kind == "holiday"
            else find_active_asset(
                db,
                kind=kind,
                day=day,
                month=month,
                discount_percent=discount_percent,
            )
        )
        if existing:
            return existing
        generating = _find_generating_asset(db, kind=kind, key=key)
        if generating and not _is_stale_generating(generating):
            return generating
        if generating:
            _mark_stale_generating(db, generating)
        if _campaign_attempt_count(db, kind=kind, key=key) >= MAX_BANNER_CREATE_ATTEMPTS:
            latest_stopped = (
                db.query(MarketingBannerAsset)
                .filter(
                    MarketingBannerAsset.kind == kind,
                    MarketingBannerAsset.campaign_key == key,
                )
                .order_by(MarketingBannerAsset.version.desc())
                .first()
            )
            if latest_stopped is not None:
                _notify_banner_error(
                    db,
                    latest_stopped,
                    reason=latest_stopped.error_message or "Đã hết 3 lần tạo.",
                )
                return latest_stopped

    latest = (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == kind,
            MarketingBannerAsset.campaign_key == key,
        )
        .order_by(MarketingBannerAsset.version.desc())
        .first()
    )
    version = int(latest.version if latest else 0) + 1
    if kind in ("birthday", "holiday"):
        model = _gpt_image_model()
        provider = "openai"
        date_key = HOLIDAY_DATE_KEY if kind == "holiday" else f"{month:02d}-{day:02d}"
    elif kind == "warehouse":
        model = _gemini_image_model()
        provider = "gemini"
        date_key = WAREHOUSE_DATE_KEY
    else:
        model = _gemini_image_model()
        provider = "gemini"
        date_key = f"{month:02d}-{day:02d}"
    # Nhả connection trước Gemini text — tránh idle-in-transaction timeout ~35s.
    db.commit()
    dynamic_copy = generate_dynamic_copy(
        kind=kind,
        day=day,
        month=month,
        discount_percent=discount_percent,
        version=version,
        occasion_code=occasion_code,
        occasion_name=holiday_name,
    )
    prompt = build_banner_prompt(
        kind=kind,
        day=day,
        month=month,
        discount_percent=discount_percent,
        copy=dynamic_copy,
        occasion_code=occasion_code,
        occasion_name=holiday_name,
    )
    row = MarketingBannerAsset(
        kind=kind,
        campaign_key=key,
        date_key=date_key,
        discount_percent=discount_percent,
        prompt=prompt,
        provider=provider,
        model=model,
        version=version,
        status="generating",
        is_active=False,
    )
    db.add(row)
    try:
        db.flush()
        asset_id = int(row.id)
        db.commit()
    except IntegrityError:
        db.rollback()
        concurrent = (
            db.query(MarketingBannerAsset)
            .filter(
                MarketingBannerAsset.kind == kind,
                MarketingBannerAsset.campaign_key == key,
            )
            .order_by(MarketingBannerAsset.version.desc())
            .first()
        )
        if concurrent:
            return concurrent
        raise

    try:
        _probe_bunny_before_image(kind=kind, key=key, version=version)
        raw, provider_used, model_used = _render_banner_pixels(prompt, kind=kind)
        fitted = fit_banner_bytes(raw)
        width, height, _ = _image_dimensions(fitted)
        image_url = _upload_banner(fitted, kind=kind, key=key, version=version)
        row = _reload_asset(db, asset_id)
        (
            db.query(MarketingBannerAsset)
            .filter(
                MarketingBannerAsset.kind == kind,
                MarketingBannerAsset.campaign_key == key,
                MarketingBannerAsset.id != row.id,
            )
            .update({"is_active": False}, synchronize_session=False)
        )
        row.image_url = image_url
        row.image_width = width
        row.image_height = height
        row.provider = provider_used
        row.model = model_used
        row.status = "ready"
        row.is_active = True
        row.generated_at = datetime.now(timezone.utc)
        row.error_message = None
        db.commit()
        db.refresh(row)
        _delete_superseded_campaign_assets(
            db, kind=kind, key=key, keep_id=int(row.id)
        )
        row = _reload_asset(db, asset_id)
        if notify_admin:
            _admin_preview_email(db, row)
        return row
    except Exception as exc:
        from app.db.retry import safe_rollback

        safe_rollback(db)
        try:
            row = _reload_asset(db, asset_id)
            row.status = "failed"
            row.error_message = str(exc)[:4000]
            row.is_active = False
            db.commit()
            if notify_admin:
                _notify_banner_error(db, row, reason=str(exc))
        except Exception:
            logger.exception("Không ghi được trạng thái failed cho banner %s", key)
            safe_rollback(db)
        logger.exception("Tạo banner %s thất bại", key)
        raise


def _birthday_dates_with_customers(db: Session, today: date) -> list[date]:
    targets = [today + timedelta(days=offset) for offset in range(8)]
    clauses = []
    for target in targets:
        clause = (
            (extract("month", User.date_of_birth) == target.month)
            & (extract("day", User.date_of_birth) == target.day)
        )
        if target.month == 2 and target.day == 28 and not calendar.isleap(target.year):
            clause = clause | (
                (extract("month", User.date_of_birth) == 2)
                & (extract("day", User.date_of_birth) == 29)
            )
        clauses.append(clause)
    rows = (
        db.query(User.date_of_birth)
        .filter(
            User.is_active.is_(True),
            User.date_of_birth.isnot(None),
            or_(*clauses),
        )
        .distinct()
        .all()
    )
    present = {(dob.month, dob.day) for (dob,) in rows if dob}
    return [
        target
        for target in targets
        if (target.month, target.day) in present
        or (
            target.month == 2
            and target.day == 28
            and not calendar.isleap(target.year)
            and (2, 29) in present
        )
    ]


def _empty_kind_stats(*, extra: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    stats = {"created": 0, "reused": 0, "failed": 0, "pending": 0, "stopped": 0}
    if extra:
        stats.update(extra)
    return stats


def ensure_daily_banners(
    db: Session,
    *,
    today: Optional[date] = None,
    max_create: int = 1,
    notify_admin: bool = True,
) -> Dict[str, Any]:
    """Tạo tối đa `max_create` ảnh mới mỗi lần — cron bắt tiếp các ngày còn thiếu."""
    current = today or datetime.now(VN_TZ).date()
    result: Dict[str, Any] = {
        "birthday": _empty_kind_stats(),
        "sale": _empty_kind_stats(),
        "warehouse": _empty_kind_stats(extra={"skipped": 0}),
        "holiday": _empty_kind_stats(extra={"skipped": 0}),
        "sale_icons": _empty_kind_stats(extra={"skipped": 0}),
    }
    budget = max(0, int(max_create))

    def _try_create(kind: str, day: int, month: int, pct: float, bucket: str) -> None:
        nonlocal budget
        existing = find_active_asset(
            db,
            kind=kind,
            day=day,
            month=month,
            discount_percent=pct,
        )
        if existing:
            result[bucket]["reused"] += 1
            return
        key = campaign_key(kind, day, month, pct)
        generating = _find_generating_asset(db, kind=kind, key=key)
        if generating and not _is_stale_generating(generating):
            result[bucket]["pending"] += 1
            return
        if generating:
            _mark_stale_generating(db, generating)
        blocked, latest_stopped = _banner_auto_retry_blocked(db, kind=kind, key=key)
        if blocked:
            if latest_stopped is not None:
                _notify_banner_error(
                    db,
                    latest_stopped,
                    reason=latest_stopped.error_message or "Đã hết 3 lần tạo.",
                )
            result[bucket]["stopped"] += 1
            return
        if budget <= 0:
            result[bucket]["pending"] += 1
            return
        try:
            row = generate_banner(
                db,
                kind=kind,
                day=day,
                month=month,
                discount_percent=pct,
                notify_admin=notify_admin,
            )
            if getattr(row, "status", None) == "ready":
                result[bucket]["created"] += 1
            else:
                result[bucket]["pending"] += 1
                return
        except Exception:
            result[bucket]["failed"] += 1
        budget -= 1

    for target in _birthday_dates_with_customers(db, current):
        _try_create(
            "birthday",
            target.day,
            target.month,
            float(BIRTHDAY_DISCOUNT_PERCENT),
            "birthday",
        )

    upcoming = list_upcoming_events(db, limit=12)
    matching_event = None
    for event in upcoming:
        event_date = date.fromisoformat(str(event["event_date"])[:10])
        if event_date.day == event_date.month:
            matching_event = (event, event_date)
            break
    if matching_event:
        event, event_date = matching_event
        _try_create("sale", event_date.day, event_date.month, float(event["discount_percent"]), "sale")

    from app.services.warehouse_clearance import get_warehouse_clearance_settings

    warehouse_enabled, warehouse_pct = get_warehouse_clearance_settings(db)
    if not warehouse_enabled or warehouse_pct <= 0:
        result["warehouse"]["skipped"] += 1
    else:
        _try_create("warehouse", 0, 0, float(warehouse_pct), "warehouse")

    # Banner lễ tạo một lượt từ trang quản trị — cron ngày không vẽ để khỏi treo nút tạo tất cả.
    result["holiday"]["skipped"] += 1

    from app.services.marketing_icon import ensure_daily_sale_icons

    if matching_event:
        event, event_date = matching_event
        result["sale_icons"] = ensure_daily_sale_icons(
            db,
            day=event_date.day,
            month=event_date.month,
            discount_percent=float(event["discount_percent"]),
            max_create=budget,
            notify_admin=notify_admin,
        )
    else:
        result["sale_icons"]["skipped"] += 1
    return result
