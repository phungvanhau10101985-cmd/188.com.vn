"""Vẽ mới 100% ảnh bảng size, hướng dẫn giặt tẩy và bảng thông số (Template Vector Renderer).

CHỈ dùng cho ảnh dạng phiếu/bảng dữ liệu (`size`, `laundry`, `params`) — KHÔNG dùng cho ảnh sản phẩm.
Luồng:
  1. Dò chính xác vị trí mũi tên tam giác `▼` trên các thanh chỉ số (OpenCV, bất biến độ phân giải).
  2. Gửi kết quả OCR + tọa độ sang DeepSeek JSON mode (`temperature=0`, `thinking=disabled`).
  3. Hậu kiểm nghiêm ngặt: 0 chữ Hán còn sót, tự quy đổi 斤 -> kg, kiểm tra đủ số đo quan trọng.
  4. Vẽ mới hoàn toàn bằng Pillow siêu lấy mẫu 2x (2000px -> LANCZOS 1000px) sắc nét như vector.
  5. Nếu JSON không đạt kiểm định thì trả về None để pipeline tự fallback an toàn sang AI ảnh / vẽ đè local.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

HANZI_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")
_BOX_NOISE_RE = re.compile(r"[\u25a0-\u25a9\u25fb-\u25fe\ufffd□▪▫]+")

LANGUAGE_LABELS = {
    "vi": "Vietnamese",
    "en": "English",
    "th": "Thai",
    "id": "Indonesian",
}

SECTION_LABELS = {
    "vi": {
        "default_title": "THÔNG TIN SẢN PHẨM",
        "laundry": "HƯỚNG DẪN GIẶT ỦI",
        "index": "CHỈ SỐ CHẤT LIỆU & FORM DÁNG",
    },
    "en": {
        "default_title": "PRODUCT INFORMATION",
        "laundry": "CARE & WASHING INSTRUCTIONS",
        "index": "FABRIC & FIT INDEX",
    },
    "th": {
        "default_title": "ข้อมูลสินค้า",
        "laundry": "คำแนะนำการซักรีด",
        "index": "ดัชนีเนื้อผ้าและทรง",
    },
    "id": {
        "default_title": "INFORMASI PRODUK",
        "laundry": "PETUNJUK PERAWATAN",
        "index": "INDEKS BAHAN & POTONGAN",
    },
}

_INDEX_BAR_KEYS = (
    "厚度指数",
    "长度指数",
    "弹力指数",
    "柔软指数",
    "版型指数",
    "透视指数",
    "透气指数",
    "舒适指数",
)

_INDEX_SCALE_TOKENS = {
    "偏薄", "适中", "偏厚", "加厚", "薄款", "常规", "厚款",
    "短款", "中长", "长款", "超长",
    "无弹", "微弹", "中弹", "高弹", "超弹",
    "偏硬", "较软", "柔软", "超柔",
    "紧身", "修身", "合身", "宽松", "oversize",
    "不透", "微透", "透明",
}


def template_sheet_renderer_enabled() -> bool:
    raw = (os.getenv("IMAGE_LOCALIZATION_TEMPLATE_SHEET_ENABLED") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _vivid_photo_ratio(img_bgr: Optional[np.ndarray]) -> float:
    """Tỉ lệ pixel ảnh chụp màu sống động (bỏ nền trắng/xám/đen/kem nhạt) để tránh vẽ đè ảnh sản phẩm."""
    if img_bgr is None or not hasattr(img_bgr, "shape") or img_bgr.size == 0:
        return 0.0
    small = cv2.resize(img_bgr, (200, 200), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]
    vivid = (sat > 65) & (val > 30) & (val < 238)
    return float(np.mean(vivid))


_LABEL_TO_INDEX_KEY_HINTS: List[Tuple[Tuple[str, ...], str]] = [
    (("do day", "thickness", "day mong", "mau day"), "厚度指数"),
    (("do dai", "chieu dai", "length"), "长度指数"),
    (("co gian", "dan hoi", "elastic", "stretch"), "弹力指数"),
    (("do mem", "mem mai", "soft"), "柔软指数"),
    (("form", "phom", "kieu dang", "fit", "silhouette"), "版型指数"),
    (("do trong", "xuyen thau", "sheer", "transparent"), "透视指数"),
    (("thoang khi", "breath"), "透气指数"),
]


def _resolve_cv_bar_active(
    src_key: str,
    label: str,
    cv_map: Dict[str, int],
    fallback: Any,
) -> Any:
    if src_key and src_key in cv_map:
        return cv_map[src_key]
    norm_lbl = unicodedata.normalize("NFD", str(label or "").lower())
    norm_lbl = "".join(ch for ch in norm_lbl if unicodedata.category(ch) != "Mn")
    norm_lbl = norm_lbl.replace("đ", "d")
    for hints, key in _LABEL_TO_INDEX_KEY_HINTS:
        if key in cv_map and any(h in norm_lbl for h in hints):
            return cv_map[key]
    return fallback


def _fit_font_size(
    draw: ImageDraw.ImageDraw,
    text: str,
    fonts: "_FontKit",
    max_w: int,
    start_px: int,
    min_px: int,
    bold: bool = False,
):
    for px in range(start_px, min_px - 1, -1):
        f = fonts.get(px, bold=bold)
        bb = draw.textbbox((0, 0), text, font=f)
        if bb[2] - bb[0] <= max_w:
            return f
    return fonts.get(min_px, bold=bold)


def _clean_text(text: Any) -> str:
    s = str(text or "")
    s = s.replace("\u2103", "°C").replace("\u2109", "°F")
    s = s.translate(str.maketrans({"：": ":", "，": ", ", "。": ".", "（": "(", "）": ")", "％": "%", "～": "-"}))
    s = _BOX_NOISE_RE.sub(" ", s)
    s = re.sub(r"(\d),\s+(\d)", r"\1.\2", s)
    return re.sub(r"\s+", " ", s).strip()


def _convert_jin_in_text(text: str) -> str:
    if not text or "斤" not in text:
        return text

    def _fmt_kg(raw_num: str) -> str:
        val = float(raw_num.replace(",", ".")) * 0.5
        return f"{int(round(val))}kg" if abs(val - round(val)) < 1e-6 else f"{val:.1f}kg"

    out = re.sub(
        r"(\d+(?:[.,]\d+)?)\s*[-~–—至到]\s*(\d+(?:[.,]\d+)?)\s*斤",
        lambda m: f"{_fmt_kg(m.group(1)).removesuffix('kg')}-{_fmt_kg(m.group(2))}",
        text,
    )
    out = re.sub(
        r"(\d+(?:[.,]\d+)?)\s*斤",
        lambda m: _fmt_kg(m.group(1)),
        out,
    )
    return out


def _normalize_ocr_list(ocr_results: Sequence[Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in ocr_results or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            bbox = list(item.get("bbox") or [])
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            text = str(item[0] or "").strip()
            bbox = list(item[1] or [])
        else:
            continue
        if not text:
            continue
        if len(bbox) >= 4:
            try:
                bb = [int(float(v)) for v in bbox[:4]]
            except Exception:
                bb = [0, 0, 0, 0]
        else:
            bb = [0, 0, 0, 0]
        rows.append({"text": text, "bbox": bb})
    return rows


def detect_index_bar_active_indices(
    img_bgr: Optional[np.ndarray],
    ocr_blocks: Sequence[Dict[str, Any]],
) -> Dict[str, int]:
    """Dò vị trí chính xác của tam giác `▼` (0 | 1 | 2) trên từng thanh chỉ số — bất biến theo độ phân giải."""
    if img_bgr is None or not hasattr(img_bgr, "shape") or img_bgr.size == 0:
        return {}
    h, w = int(img_bgr.shape[0]), int(img_bgr.shape[1])
    if h < 20 or w < 20:
        return {}
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)

    # Tìm tất cả block nhãn thanh chỉ số (VD: 厚度指数, 长度指数, 弹力指数, 柔软指数)
    label_nodes: List[Tuple[str, List[int]]] = []
    for b in ocr_blocks:
        compact = re.sub(r"\s+", "", b["text"])
        for key in _INDEX_BAR_KEYS:
            if key in compact:
                label_nodes.append((key, b["bbox"]))
                break
    if not label_nodes:
        return {}

    found: Dict[str, int] = {}
    for key, lbox in label_nodes:
        lx1, ly1, lx2, ly2 = lbox
        lh = max(12, ly2 - ly1)
        if lx2 <= lx1:
            continue

        # Giới hạn phải: dừng trước nhãn thanh chỉ số kế bên trên cùng hàng (nếu có 2 cột chỉ số)
        right_limit = w - 4
        for other_key, obox in label_nodes:
            if other_key == key:
                continue
            if obox[0] > lx2 and abs(((obox[1] + obox[3]) / 2) - ((ly1 + ly2) / 2)) <= lh * 2.2:
                right_limit = min(right_limit, obox[0] - 8)

        # Tìm các cụm chữ scale (偏薄 / 适中 / 偏厚...) nằm bên phải nhãn và ngang/dưới nhãn 1 chút
        scale_boxes: List[Tuple[int, int, int, int]] = []
        for b in ocr_blocks:
            bx1, by1, bx2, by2 = b["bbox"]
            if bx2 <= bx1 or bx1 < lx2 - 4 or bx2 > right_limit + 12:
                continue
            # Scale text nằm trong khoảng từ ly1 - 0.5*lh tới ly2 + 2.5*lh
            if by1 < ly1 - int(lh * 0.5) or by1 > ly2 + int(lh * 2.5):
                continue
            ct = re.sub(r"\s+", "", b["text"])
            if any(tok in ct for tok in _INDEX_SCALE_TOKENS):
                scale_boxes.append((bx1, by1, bx2, by2))

        if scale_boxes:
            opt_left = max(lx2 + 4, min(s[0] for s in scale_boxes) - max(4, int(lh * 0.3)))
            opt_right = min(right_limit, max(s[2] for s in scale_boxes) + max(4, int(lh * 0.3)))
            opt_top = min(s[1] for s in scale_boxes)
        else:
            opt_left = min(w - 2, lx2 + max(6, int(lh * 0.3)))
            opt_right = min(right_limit, lx2 + int(w * 0.30))
            opt_top = ly2

        if opt_right - opt_left < 24:
            continue

        # Quét dải nằm NGAY PHÍA TRÊN hàng chữ scale (chứa thanh kẻ ngang + tam giác ▼ nằm trên đường kẻ)
        strip_top = max(0, opt_top - max(20, int(lh * 1.45)))
        strip_bot = max(strip_top + 6, min(h, opt_top - 2))
        roi = gray[strip_top:strip_bot, opt_left:opt_right]
        if roi.size < 40:
            continue

        # Tìm hàng có đường kẻ ngang của thanh chỉ số (pixel xám/đậm trải dài ngang > 50% bề rộng thanh)
        row_nonwhite = np.mean(roi < 225, axis=1)
        bar_rows = np.where(row_nonwhite >= 0.45)[0]
        if bar_rows.size == 0:
            bar_y = int(np.argmax(row_nonwhite))
        else:
            bar_y = int(bar_rows[0])  # mép trên của đường kẻ thanh ngang

        # Dải chứa tam giác ▼ nằm NGAY PHÍA TRÊN bar_y (cao ~0.25..0.85 * lh)
        tri_top = max(0, bar_y - max(10, int(lh * 0.85)))
        tri_bot = max(tri_top + 2, bar_y - 1)
        above = roi[tri_top:tri_bot, :]
        if above.size < 10:
            continue

        # Tách pixel đậm của tam giác (đậm hơn nền trắng rõ rệt)
        ink_mask = (above < 175).astype(np.uint8)
        col_ink = np.sum(ink_mask, axis=0)
        if int(col_ink.max()) < 2:
            # Thử kiểm tra ngay DƯỚI đường kẻ nếu thiết kế đặt tam giác ▲ ở dưới
            below_top = min(roi.shape[0] - 1, int(bar_rows[-1] if bar_rows.size else bar_y) + 2)
            below_bot = min(roi.shape[0], below_top + max(10, int(lh * 0.85)))
            below = roi[below_top:below_bot, :]
            if below.size >= 10:
                col_ink = np.sum(below < 175, axis=0)
        if int(col_ink.max()) < 2:
            continue

        # Tâm ngang của cụm tam giác có mật độ mực lớn nhất
        xs = np.where(col_ink >= max(2, int(col_ink.max() * 0.5)))[0]
        if xs.size == 0:
            continue
        peak_rel_x = float(np.mean(xs))
        frac = peak_rel_x / float(max(1, roi.shape[1] - 1))
        idx = 0 if frac < 0.34 else (1 if frac < 0.66 else 2)
        found[key] = idx

    return found


def _build_extraction_prompt(language: str, ocr_blocks: List[Dict[str, Any]], img_w: int, img_h: int, cv_bars: Dict[str, int]) -> Tuple[str, str]:
    target = LANGUAGE_LABELS.get((language or "vi").strip().lower(), language or "Vietnamese")
    system = (
        f"You are a precise e-commerce apparel sheet data extractor and {target} translator.\n"
        "Given Google Vision OCR lines (with [x1,y1,x2,y2] coordinates) from a Chinese size chart, "
        "laundry care label, or product parameter sheet, extract ALL data into clean structured JSON.\n"
        "STRICT RULES:\n"
        "1. Output ONLY valid JSON (no markdown fences, no commentary).\n"
        "2. ZERO Chinese characters anywhere in any JSON string value (except `source_key` in `index_bars`).\n"
        "3. Preserve 100% of numeric measurements, size labels (S/M/L/48/170/96A...), percentages (2.5%, 0.5% tightly without spaces), and SKU codes verbatim.\n"
        "4. Convert every Chinese weight in 斤 (or bare body-weight numbers under 体重 without kg) using 1 斤 = 0.5 kg and write 'kg'. Do NOT convert cm measurements.\n"
        "5. Use accurate garment/textile terms (e.g. 支 -> S, 毛涤 -> len pha polyester, 导电纤维 -> sợi chống tĩnh điện, 莱卡 -> Lycra, 板司呢 -> vải len dệt chéo mịn, 贡丝锦 -> vải tuytsi gấm mịn). Always write °C instead of ℃.\n"
        "6. Map each laundry care icon/instruction to one exact key from:\n"
        "   no_wash, wash_30, hand_wash, no_bleach, no_tumble_dry, hang_dry, no_sun, steam_iron, iron_110, iron_150, dry_clean\n"
        "   If OCR merges two laundry phrases onto one line (e.g. '不可漂白不可翻转漂白'), SPLIT them into SEPARATE items in `laundry_icons` (e.g. `no_bleach` AND `no_tumble_dry`).\n"
        "7. In `care_notes`, include ONLY extra care advice sentences (do NOT repeat short icon labels already listed in `laundry_icons`).\n"
        "8. In `specs`, keep `label` concise (1-3 words, e.g. 'Mã hàng', 'Chất liệu', 'Định lượng', 'Màu sắc', 'Kiểu xẻ tà').\n"
        "9. Schema:\n"
        "{\n"
        '  "title": "UPPERCASE main title in target language",\n'
        '  "subtitle": "optional short subtitle or empty string",\n'
        '  "specs": [{"label": "string", "value": "string"}],\n'
        '  "size_table": null OR {"headers": ["Size", "48\\n170/96A", ...], "rows": [["Ngực", "96", "100", ...], ...]},\n'
        '  "laundry_icons": [{"icon": "dry_clean", "label": "string"}],\n'
        '  "care_notes": ["string"],\n'
        '  "index_bars": [{"label": "Độ dày", "source_key": "厚度指数", "options": ["Mỏng", "Vừa phải", "Dày"], "active_index": 1}],\n'
        '  "footer_note": "string or empty"\n'
        "}"
    )
    lines_desc = "\n".join(f"- {b['text']}  bbox={b['bbox']}" for b in ocr_blocks)
    user = (
        f"OCR lines from image ({img_w}x{img_h}):\n{lines_desc}\n\n"
        f"OpenCV-detected active_index for slider bars (MUST use these exact indices for matching source_key): "
        f"{json.dumps(cv_bars, ensure_ascii=False)}"
    )
    return system, user


def _call_deepseek_sheet_json(system: str, user: str) -> Optional[Dict[str, Any]]:
    api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    if not api_key:
        try:
            from config import DEEPSEEK_API_KEY as cfg_key
            api_key = (cfg_key or "").strip()
        except Exception:
            pass
    if not api_key:
        return None
    api_url = (os.getenv("DEEPSEEK_URL") or "https://api.deepseek.com/chat/completions").strip()
    model = (os.getenv("DEEPSEEK_MODEL") or "deepseek-v4-flash").strip() or "deepseek-v4-flash"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.0,
        "max_tokens": 2500,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
    }
    try:
        from app.services.deepseek_http import deepseek_chat_completions, deepseek_message_text

        resp = deepseek_chat_completions(payload, timeout=90, api_url=api_url, api_key=api_key)
        if resp.status_code >= 400:
            logger.warning("Template sheet DeepSeek HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
            return None
        content = deepseek_message_text(resp.json())
    except Exception:
        import requests

        resp = requests.post(
            api_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=90,
        )
        if resp.status_code >= 400:
            logger.warning("Template sheet DeepSeek HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
            return None
        msg = (resp.json().get("choices") or [{}])[0].get("message") or {}
        content = str(msg.get("content") or "").strip()
    if not content:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Template sheet JSON parse failed: %s", exc)
        return None


def _norm_compare(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]+", "", s)


def sanitize_and_validate_sheet_doc(
    doc: Dict[str, Any],
    ocr_blocks: Sequence[Dict[str, Any]],
    cv_bars: Optional[Dict[str, int]] = None,
    language: str = "vi",
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Chuẩn hóa, khử trùng lặp và kiểm định nghiêm ngặt JSON trước khi vẽ. Trả (doc, errors)."""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return None, ["JSON không phải object"]

    sec = SECTION_LABELS.get((language or "vi").lower(), SECTION_LABELS["vi"])
    title = _clean_text(_convert_jin_in_text(doc.get("title") or sec["default_title"]))
    subtitle = _clean_text(_convert_jin_in_text(doc.get("subtitle") or ""))
    footer_note = _clean_text(_convert_jin_in_text(doc.get("footer_note") or ""))

    # Clean specs
    specs: List[Dict[str, str]] = []
    for sp in doc.get("specs") or []:
        if not isinstance(sp, dict):
            continue
        lbl = _clean_text(_convert_jin_in_text(sp.get("label") or "")).rstrip(":：")
        val = _clean_text(_convert_jin_in_text(sp.get("value") or ""))
        if lbl and val:
            specs.append({"label": lbl, "value": val})

    # Clean laundry icons (deduplicate by icon+label)
    valid_icons = {
        "no_wash", "wash_30", "hand_wash", "no_bleach", "no_tumble_dry",
        "hang_dry", "no_sun", "steam_iron", "iron_110", "iron_150", "dry_clean",
    }
    laundry_icons: List[Dict[str, str]] = []
    seen_icons = set()
    for ic in doc.get("laundry_icons") or []:
        if not isinstance(ic, dict):
            continue
        icon_key = str(ic.get("icon") or "dry_clean").strip().lower()
        if icon_key not in valid_icons:
            icon_key = "dry_clean"
        lbl = _clean_text(_convert_jin_in_text(ic.get("label") or ""))
        sig = (icon_key, _norm_compare(lbl))
        if lbl and sig not in seen_icons:
            seen_icons.add(sig)
            laundry_icons.append({"icon": icon_key, "label": lbl})

    # Deduplicate care_notes: bỏ các câu chỉ lặp lại nhãn icon giặt, tiêu đề hoặc footer_note
    icon_norms = {_norm_compare(ic["label"]) for ic in laundry_icons}
    icon_norms.add(_norm_compare(sec["laundry"]))
    footer_norm = _norm_compare(footer_note)
    care_notes: List[str] = []
    seen_notes = set()
    for raw_note in doc.get("care_notes") or []:
        note = _clean_text(_convert_jin_in_text(raw_note))
        if not note:
            continue
        nn = _norm_compare(note)
        if not nn or nn in seen_notes or nn in icon_norms or (footer_norm and nn == footer_norm):
            continue
        # Bỏ note ngắn chỉ trùng 1 phần nhãn icon (VD: "Không tẩy trắng", "Treo phơi khô")
        if len(note) <= 28 and any(nn in inorm or inorm in nn for inorm in icon_norms if inorm):
            continue
        seen_notes.add(nn)
        care_notes.append(note)

    # Clean size_table
    size_table = None
    raw_table = doc.get("size_table")
    if isinstance(raw_table, dict):
        raw_headers = [
            "\n".join(_clean_text(_convert_jin_in_text(part)) for part in str(h or "").split("\n") if _clean_text(part))
            for h in (raw_table.get("headers") or [])
        ]
        raw_rows = raw_table.get("rows") or []
        if len(raw_headers) >= 2 and len(raw_rows) >= 1:
            n_cols = len(raw_headers)
            clean_rows: List[List[str]] = []
            for r in raw_rows:
                if not isinstance(r, list) or not r:
                    continue
                row_vals = [_clean_text(_convert_jin_in_text(c)) for c in r[:n_cols]]
                while len(row_vals) < n_cols:
                    row_vals.append("")
                if any(row_vals):
                    clean_rows.append(row_vals)
            if clean_rows:
                size_table = {"headers": raw_headers, "rows": clean_rows}

    # Clean index_bars and enforce OpenCV-detected active_index
    index_bars: List[Dict[str, Any]] = []
    cv_map = cv_bars or {}
    for bar in doc.get("index_bars") or []:
        if not isinstance(bar, dict):
            continue
        lbl = _clean_text(bar.get("label") or "")
        opts = [_clean_text(o) for o in (bar.get("options") or []) if _clean_text(o)][:3]
        if not lbl or len(opts) < 2:
            continue
        src_key = str(bar.get("source_key") or "").strip()
        active = _resolve_cv_bar_active(src_key, lbl, cv_map, bar.get("active_index", 1))
        try:
            active_idx = max(0, min(len(opts) - 1, int(active)))
        except Exception:
            active_idx = 1
        index_bars.append({"label": lbl, "options": opts, "active_index": active_idx})

    # Kiểm tra có đủ nội dung có nghĩa
    if not size_table and not specs and not laundry_icons and not index_bars:
        errors.append("JSON rỗng (không có bảng size, thông số, giặt ủi hay thanh chỉ số)")
        return None, errors

    # Kiểm tra 0 chữ Hán còn sót trên toàn bộ text hiển thị
    visible_texts: List[str] = [title, subtitle, footer_note]
    for sp in specs:
        visible_texts.extend([sp["label"], sp["value"]])
    for ic in laundry_icons:
        visible_texts.append(ic["label"])
    visible_texts.extend(care_notes)
    if size_table:
        visible_texts.extend(size_table["headers"])
        for r in size_table["rows"]:
            visible_texts.extend(r)
    for bar in index_bars:
        visible_texts.append(bar["label"])
        visible_texts.extend(bar["options"])

    joined_visible = " ".join(visible_texts)
    hanzi = HANZI_RE.findall(joined_visible)
    if hanzi:
        errors.append(f"Còn {len(hanzi)} chữ Hán chưa dịch: {''.join(hanzi[:8])}")
    if "斤" in joined_visible:
        errors.append("Còn đơn vị 斤 chưa đổi sang kg")

    # Hậu kiểm bảo toàn số đo cm từ OCR gốc
    source_text = " ".join(str(b.get("text") or "") for b in ocr_blocks)
    compact_out = joined_visible.replace(" ", "").replace(",", ".")
    missing_cm: List[str] = []
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(?:cm|厘米)", source_text, flags=re.IGNORECASE):
        tok = m.group(1).replace(",", ".").removesuffix(".0")
        if tok and re.search(rf"(?<!\d){re.escape(tok)}(?!\d)", compact_out) is None:
            missing_cm.append(tok)
    if missing_cm:
        errors.append(f"Thiếu số đo cm: {', '.join(dict.fromkeys(missing_cm[:6]))}")

    if errors:
        return None, errors

    return {
        "title": title or sec["default_title"],
        "subtitle": subtitle,
        "specs": specs,
        "size_table": size_table,
        "laundry_icons": laundry_icons,
        "care_notes": care_notes,
        "index_bars": index_bars,
        "footer_note": footer_note,
    }, []


def _find_fonts() -> Tuple[str, str]:
    system = platform.system()
    if system == "Windows":
        reg_cands = ["C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/tahoma.ttf"]
        bold_cands = ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/tahomabd.ttf"]
    elif system == "Linux":
        reg_cands = [
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        bold_cands = [
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
    else:
        reg_cands = ["/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf"]
        bold_cands = ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf"]

    reg = next((p for p in reg_cands if os.path.exists(p)), "arial.ttf")
    bold = next((p for p in bold_cands if os.path.exists(p)), reg)
    return reg, bold


class _FontKit:
    def __init__(self, scale: int = 2):
        self.reg_path, self.bold_path = _find_fonts()
        self.scale = scale
        self._cache: Dict[Tuple[int, bool], ImageFont.FreeTypeFont] = {}

    def get(self, size_px: int, bold: bool = False):
        key = (int(size_px), bool(bold))
        if key not in self._cache:
            path = self.bold_path if bold else self.reg_path
            try:
                self._cache[key] = ImageFont.truetype(path, max(8, int(size_px * self.scale)))
            except Exception:
                self._cache[key] = ImageFont.load_default()
        return self._cache[key]


def _wrap_px(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> List[str]:
    words = str(text or "").split()
    if not words:
        return []
    lines: List[str] = []
    cur: List[str] = []
    for w in words:
        cand = " ".join(cur + [w])
        bb = draw.textbbox((0, 0), cand, font=font)
        if bb[2] - bb[0] <= max_w or not cur:
            cur.append(w)
        else:
            lines.append(" ".join(cur))
            cur = [w]
    if cur:
        lines.append(" ".join(cur))
    return lines


def _draw_laundry_icon(draw: ImageDraw.ImageDraw, icon: str, cx: int, cy: int, s: int, fonts: _FontKit) -> None:
    """Vẽ icon giặt ủi chuẩn ISO sắc nét ở tọa độ (cx, cy) với hệ số siêu lấy mẫu `s`."""
    ink = (34, 34, 34)
    lw = max(2, int(round(2.2 * s)))
    r = 16 * s

    def pt(dx: float, dy: float) -> Tuple[int, int]:
        return (int(round(cx + dx * s)), int(round(cy + dy * s)))

    if icon in ("no_wash", "wash_30", "hand_wash"):
        # Chậu nước
        draw.line([pt(-16, -6), pt(-12, 12), pt(12, 12), pt(16, -6)], fill=ink, width=lw, joint="curve")
        draw.line([pt(-14, -1), pt(-6, -3), pt(0, -1), pt(6, -3), pt(14, -1)], fill=ink, width=max(1, int(round(1.7 * s))))
        if icon == "no_wash":
            draw.line([pt(-14, -12), pt(14, 14)], fill=ink, width=lw)
            draw.line([pt(14, -12), pt(-14, 14)], fill=ink, width=lw)
        elif icon == "wash_30":
            f = fonts.get(11, bold=True)
            draw.text(pt(0, 5), "30°", font=f, fill=ink, anchor="mm")
        else:
            draw.line([pt(0, -14), pt(0, 4)], fill=ink, width=lw)
    elif icon == "no_bleach":
        draw.polygon([pt(0, -14), pt(15, 13), pt(-15, 13)], outline=ink, width=lw)
        draw.line([pt(-14, -10), pt(14, 15)], fill=ink, width=lw)
        draw.line([pt(14, -10), pt(-14, 15)], fill=ink, width=lw)
    elif icon == "no_tumble_dry":
        draw.rectangle([pt(-14, -14), pt(14, 14)], outline=ink, width=lw)
        draw.ellipse([pt(-10, -10), pt(10, 10)], outline=ink, width=max(1, int(round(1.8 * s))))
        draw.line([pt(-15, -15), pt(15, 15)], fill=ink, width=lw)
        draw.line([pt(15, -15), pt(-15, 15)], fill=ink, width=lw)
    elif icon == "hang_dry":
        draw.rectangle([pt(-14, -14), pt(14, 14)], outline=ink, width=lw)
        draw.line([pt(-4, -8), pt(-4, 8)], fill=ink, width=lw)
        draw.line([pt(4, -8), pt(4, 8)], fill=ink, width=lw)
    elif icon == "no_sun":
        draw.ellipse([pt(-7, -7), pt(7, 7)], outline=ink, width=lw)
        for dx1, dy1, dx2, dy2 in [(0, -15, 0, -10), (0, 10, 0, 15), (-15, 0, -10, 0), (10, 0, 15, 0)]:
            draw.line([pt(dx1, dy1), pt(dx2, dy2)], fill=ink, width=lw)
        draw.line([pt(-12, -12), pt(12, 12)], fill=ink, width=lw)
        draw.line([pt(12, -12), pt(-12, 12)], fill=ink, width=lw)
    elif icon in ("steam_iron", "iron_110", "iron_150"):
        draw.line([pt(-10, -7), pt(7, -7), pt(14, 8), pt(-14, 8), pt(-12, 0), pt(-2, -1), pt(10, -1)], fill=ink, width=lw)
        if icon == "iron_150":
            draw.ellipse([pt(-5, 2), pt(-1, 6)], fill=ink)
            draw.ellipse([pt(1, 2), pt(5, 6)], fill=ink)
        else:
            draw.ellipse([pt(-2, 2), pt(2, 6)], fill=ink)
        if icon == "steam_iron":
            draw.line([pt(-7, 12), pt(-9, 17)], fill=ink, width=max(1, int(round(1.6 * s))))
            draw.line([pt(0, 12), pt(0, 17)], fill=ink, width=max(1, int(round(1.6 * s))))
            draw.line([pt(7, 12), pt(9, 17)], fill=ink, width=max(1, int(round(1.6 * s))))
    else:
        # dry_clean (P in circle)
        draw.ellipse([cx - r + 2 * s, cy - r + 2 * s, cx + r - 2 * s, cy + r - 2 * s], outline=ink, width=lw)
        draw.text((cx, cy), "P", font=fonts.get(15, bold=True), fill=ink, anchor="mm")


def render_sheet_template_bgr(doc: Dict[str, Any], language: str = "vi") -> np.ndarray:
    """Vẽ mới hoàn toàn tấm bảng size / thông số / giặt ủi (siêu lấy mẫu 2x -> 1000px sắc nét)."""
    S = 2  # 2x supersampling for crisp anti-aliased lines, circles, pills, and typography
    W_OUT = 1000
    W = W_OUT * S
    PAD = 54 * S
    sec = SECTION_LABELS.get((language or "vi").lower(), SECTION_LABELS["vi"])
    fonts = _FontKit(scale=S)

    # Bước 1: đo trước tổng chiều cao chính xác trên canvas tạm
    probe_img = Image.new("RGB", (W, 64), (255, 255, 255))
    probe = ImageDraw.Draw(probe_img)

    specs = doc.get("specs") or []
    icons = doc.get("laundry_icons") or []
    notes = doc.get("care_notes") or []
    table = doc.get("size_table")
    bars = doc.get("index_bars") or []
    subtitle = doc.get("subtitle") or ""
    footer_note = doc.get("footer_note") or ""

    # Tính độ rộng cột label động cho specs (tránh nhãn dài chạm giá trị!)
    f_spec_lbl = fonts.get(19, bold=True)
    f_spec_val = fonts.get(19, bold=False)
    spec_lbl_col_w = 210 * S
    if specs:
        max_lbl_w = max(
            probe.textbbox((0, 0), f"{sp['label']}:", font=f_spec_lbl)[2] for sp in specs
        )
        spec_lbl_col_w = max(180 * S, min(340 * S, max_lbl_w + 30 * S))
    spec_val_max_w = max(200 * S, (W - PAD * 2) - 56 * S - spec_lbl_col_w)

    spec_layout = []
    for sp in specs:
        lbl_lines = _wrap_px(probe, f"{sp['label']}:", f_spec_lbl, spec_lbl_col_w - 16 * S)
        val_lines = _wrap_px(probe, sp["value"], f_spec_val, spec_val_max_w)
        n_lines = max(1, len(lbl_lines), len(val_lines))
        spec_layout.append((lbl_lines, val_lines, n_lines))

    # Ước lượng chiều cao tổng
    y = 58 * S
    y += 48 * S  # title + accent bar
    if subtitle:
        y += 32 * S
    else:
        y += 12 * S

    if spec_layout:
        card_h = 26 * S
        for idx, (_ll, _vl, nl) in enumerate(spec_layout):
            card_h += nl * 28 * S + (20 * S if idx < len(spec_layout) - 1 else 16 * S)
        y += card_h + 32 * S

    f_icon_lbl = fonts.get(14, bold=False)
    icon_rows: List[List[Tuple[Dict[str, str], List[str]]]] = []
    icon_row_heights: List[int] = []
    if icons:
        per_row = min(len(icons), 6)
        col_w = (W - PAD * 2) // max(1, per_row)
        for start in range(0, len(icons), per_row):
            chunk = icons[start : start + per_row]
            row_items: List[Tuple[Dict[str, str], List[str]]] = []
            max_il = 1
            for ic in chunk:
                lns = _wrap_px(probe, ic["label"], f_icon_lbl, max(60 * S, col_w - 16 * S))
                row_items.append((ic, lns))
                max_il = max(max_il, len(lns))
            icon_rows.append(row_items)
            icon_row_heights.append(42 * S + 38 * S + max_il * 21 * S + 18 * S)
        y += 28 * S + 16 * S + sum(icon_row_heights) + 8 * S

    f_note = fonts.get(16, bold=False)
    note_wrapped: List[List[str]] = []
    if notes:
        for note in notes:
            note_wrapped.append(_wrap_px(probe, f"•  {note}", f_note, (W - PAD * 2) - 44 * S))
        total_nl = sum(max(1, len(lns)) for lns in note_wrapped)
        y += 22 * S + total_nl * 25 * S + 14 * S + 28 * S

    if table and table.get("headers") and table.get("rows"):
        y += 64 * S + len(table["rows"]) * 48 * S + 32 * S

    if bars:
        n_bar_rows = (len(bars) + 1) // 2
        y += 28 * S + 16 * S + 20 * S + n_bar_rows * (88 * S + 18 * S) + 12 * S

    f_footer = fonts.get(15, bold=False)
    footer_lines: List[str] = []
    if footer_note:
        footer_lines = _wrap_px(probe, f"* {footer_note}", f_footer, W - PAD * 2)
        y += 18 * S + len(footer_lines) * 23 * S + 12 * S
    else:
        y += 18 * S

    H = max(560 * S, y + 28 * S)
    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    # Bước 2: Vẽ thật
    y = 58 * S
    title_txt = (doc.get("title") or sec["default_title"]).upper()
    f_title = _fit_font_size(draw, title_txt, fonts, W - PAD * 2, 30, 20, bold=True)
    draw.text((W // 2, y), title_txt, font=f_title, fill=(24, 24, 27), anchor="mt")
    y += 44 * S
    draw.rounded_rectangle([W // 2 - 42 * S, y, W // 2 + 42 * S, y + 4 * S], radius=2 * S, fill=(24, 24, 27))
    y += 22 * S
    if subtitle:
        f_sub = _fit_font_size(draw, subtitle, fonts, W - PAD * 2, 17, 13, bold=False)
        draw.text((W // 2, y), subtitle, font=f_sub, fill=(113, 113, 122), anchor="mt")
        y += 32 * S
    else:
        y += 10 * S

    # Specs card
    if spec_layout:
        card_top = y
        card_h = 26 * S
        for idx, (_ll, _vl, nl) in enumerate(spec_layout):
            card_h += nl * 28 * S + (20 * S if idx < len(spec_layout) - 1 else 16 * S)
        draw.rounded_rectangle(
            [PAD, card_top, W - PAD, card_top + card_h],
            radius=14 * S,
            fill=(250, 250, 250),
            outline=(228, 228, 231),
            width=max(2, int(round(1.5 * S))),
        )
        sy = card_top + 22 * S
        for idx, (lbl_lines, val_lines, nl) in enumerate(spec_layout):
            for li, ln in enumerate(lbl_lines):
                draw.text((PAD + 28 * S, sy + li * 28 * S), ln, font=f_spec_lbl, fill=(63, 63, 70), anchor="lt")
            for li, ln in enumerate(val_lines):
                draw.text((PAD + 28 * S + spec_lbl_col_w, sy + li * 28 * S), ln, font=f_spec_val, fill=(24, 24, 27), anchor="lt")
            sy += nl * 28 * S
            if idx < len(spec_layout) - 1:
                sy += 9 * S
                draw.line([(PAD + 24 * S, sy), (W - PAD - 24 * S, sy)], fill=(228, 228, 231), width=S)
                sy += 11 * S
        y = card_top + card_h + 32 * S

    # Laundry icons section (supports >6 icons across multiple clean rows)
    if icon_rows:
        draw.text((PAD, y), sec["laundry"], font=fonts.get(19, bold=True), fill=(24, 24, 27), anchor="lt")
        y += 28 * S
        draw.line([(PAD, y), (W - PAD, y)], fill=(228, 228, 231), width=max(1, int(round(1.5 * S))))
        y += 16 * S
        for row_items, row_h_px in zip(icon_rows, icon_row_heights):
            cols = len(row_items)
            col_w = (W - PAD * 2) / max(1, cols)
            cy_icon = y + 32 * S
            for idx, (ic, lns) in enumerate(row_items):
                cx = int(round(PAD + col_w * idx + col_w / 2))
                _draw_laundry_icon(draw, ic["icon"], cx, cy_icon, S, fonts)
                for li, ln in enumerate(lns):
                    draw.text((cx, cy_icon + 34 * S + li * 21 * S), ln, font=f_icon_lbl, fill=(63, 63, 70), anchor="mt")
            y += row_h_px
        y += 8 * S

    # Care notes box
    if note_wrapped:
        ntop = y
        total_nl = sum(max(1, len(lns)) for lns in note_wrapped)
        nh = 22 * S + total_nl * 25 * S + 14 * S
        draw.rounded_rectangle([PAD, ntop, W - PAD, ntop + nh], radius=10 * S, fill=(244, 244, 245))
        ny = ntop + 18 * S
        for lns in note_wrapped:
            for ln in lns:
                draw.text((PAD + 22 * S, ny), ln, font=f_note, fill=(82, 82, 91), anchor="lt")
                ny += 25 * S
        y = ntop + nh + 28 * S

    # Size table
    if table and table.get("headers") and table.get("rows"):
        headers = table["headers"]
        rows = table["rows"]
        n_cols = len(headers)
        table_w = W - PAD * 2
        first_col_w = int(round(table_w * (0.17 if n_cols >= 7 else 0.22)))
        other_col_w = (table_w - first_col_w) / max(1, n_cols - 1)
        header_h = 64 * S
        row_h = 48 * S
        table_top = y

        # Dark header bar
        draw.rounded_rectangle([PAD, y, PAD + table_w, y + header_h], radius=10 * S, fill=(24, 24, 27))
        # Square off bottom corners of header
        draw.rectangle([PAD, y + header_h - 10 * S, PAD + table_w, y + header_h], fill=(24, 24, 27))

        for ci, hdr in enumerate(headers):
            col_cap = int((first_col_w if ci == 0 else other_col_w) - 10 * S)
            cx = int(round(PAD + first_col_w / 2 if ci == 0 else PAD + first_col_w + (ci - 1) * other_col_w + other_col_w / 2))
            segs = [seg.strip() for seg in str(hdr or "").split("\n") if seg.strip()]
            if len(segs) >= 2:
                f_top = _fit_font_size(draw, segs[0], fonts, col_cap, 19, 11, bold=True)
                f_bot = _fit_font_size(draw, segs[1], fonts, col_cap, 12, 9, bold=False)
                draw.text((cx, y + 22 * S), segs[0], font=f_top, fill=(255, 255, 255), anchor="mm")
                draw.text((cx, y + 46 * S), segs[1], font=f_bot, fill=(212, 212, 216), anchor="mm")
            else:
                f_hdr = _fit_font_size(draw, hdr, fonts, col_cap, 18, 11, bold=True)
                draw.text((cx, y + header_h // 2), hdr, font=f_hdr, fill=(255, 255, 255), anchor="mm")
        y += header_h

        for ri, row in enumerate(rows):
            bg = (255, 255, 255) if ri % 2 == 0 else (244, 244, 245)
            draw.rectangle([PAD, y, PAD + table_w, y + row_h], fill=bg)
            if ri < len(rows) - 1:
                draw.line([(PAD, y + row_h), (PAD + table_w, y + row_h)], fill=(228, 228, 231), width=S)
            for ci in range(n_cols):
                val = str(row[ci] if ci < len(row) else "")
                col_cap = int((first_col_w if ci == 0 else other_col_w) - 10 * S)
                cx = int(round(PAD + first_col_w / 2 if ci == 0 else PAD + first_col_w + (ci - 1) * other_col_w + other_col_w / 2))
                if ci == 0:
                    f_cell = _fit_font_size(draw, val, fonts, col_cap, 16, 10, bold=True)
                    draw.text((cx, y + row_h // 2), val, font=f_cell, fill=(24, 24, 27), anchor="mm")
                else:
                    f_cell = _fit_font_size(draw, val, fonts, col_cap, 17, 10, bold=False)
                    draw.text((cx, y + row_h // 2), val, font=f_cell, fill=(39, 39, 42), anchor="mm")
            y += row_h

        draw.rounded_rectangle(
            [PAD, table_top, PAD + table_w, y],
            radius=10 * S,
            outline=(212, 212, 216),
            width=max(2, int(round(1.5 * S))),
        )
        y += 30 * S

    # Index bars (2-column cards)
    if bars:
        draw.text((PAD, y), sec["index"], font=fonts.get(19, bold=True), fill=(24, 24, 27), anchor="lt")
        y += 28 * S
        draw.line([(PAD, y), (W - PAD, y)], fill=(228, 228, 231), width=max(1, int(round(1.5 * S))))
        y += 24 * S
        col_gap = 32 * S
        card_w = (W - PAD * 2 - col_gap) // 2
        card_h = 88 * S
        for bi, bar in enumerate(bars):
            r, c = divmod(bi, 2)
            bx = PAD + c * (card_w + col_gap)
            by = y + r * (card_h + 18 * S)
            draw.rounded_rectangle(
                [bx, by, bx + card_w, by + card_h],
                radius=10 * S,
                fill=(250, 250, 250),
                outline=(228, 228, 231),
                width=max(1, int(round(1.2 * S))),
            )
            draw.text((bx + 18 * S, by + 16 * S), bar["label"], font=fonts.get(16, bold=True), fill=(24, 24, 27), anchor="lt")
            opts = bar["options"][:3]
            active = max(0, min(len(opts) - 1, int(bar.get("active_index", 1))))
            seg_w = (card_w - 36 * S) / max(1, len(opts))
            for oi, opt in enumerate(opts):
                ox1 = int(round(bx + 18 * S + oi * seg_w + 3 * S))
                ox2 = int(round(bx + 18 * S + (oi + 1) * seg_w - 3 * S))
                is_act = oi == active
                pill_fill = (24, 24, 27) if is_act else (228, 228, 231)
                txt_fill = (255, 255, 255) if is_act else (113, 113, 122)
                draw.rounded_rectangle([ox1, by + 44 * S, ox2, by + 74 * S], radius=6 * S, fill=pill_fill)
                f_pill = _fit_font_size(draw, opt, fonts, max(24 * S, (ox2 - ox1) - 10 * S), 13, 9, bold=is_act)
                draw.text(((ox1 + ox2) // 2, by + 59 * S), opt, font=f_pill, fill=txt_fill, anchor="mm")
        n_bar_rows = (len(bars) + 1) // 2
        y += n_bar_rows * (card_h + 18 * S) + 10 * S

    if footer_lines:
        for fi, fln in enumerate(footer_lines):
            draw.text((W // 2, y + 10 * S + fi * 23 * S), fln, font=f_footer, fill=(113, 113, 122), anchor="mt")

    # Downsample 2x -> 1x with LANCZOS for razor-sharp anti-aliased output
    final_pil = canvas.resize((W_OUT, H // S), Image.Resampling.LANCZOS)
    return cv2.cvtColor(np.array(final_pil), cv2.COLOR_RGB2BGR)


def try_render_sheet_template(
    img_bgr: np.ndarray,
    ocr_results: Sequence[Any],
    language: str = "vi",
) -> Tuple[Optional[np.ndarray], str]:
    """Chạy toàn bộ pipeline Template Vector cho 1 ảnh bảng size/giặt/thông số.
    Trả về `(rendered_bgr, message)` nếu đạt chuẩn 100%, hoặc `(None, reason)` để fallback an toàn.
    """
    if not template_sheet_renderer_enabled():
        return None, "template_disabled"
    if img_bgr is None or not hasattr(img_bgr, "shape") or len(img_bgr.shape) < 2:
        return None, "invalid_image"
    blocks = _normalize_ocr_list(ocr_results)
    if not blocks:
        return None, "no_ocr_blocks"
    h, w = int(img_bgr.shape[0]), int(img_bgr.shape[1])
    cv_bars = detect_index_bar_active_indices(img_bgr, blocks)
    system, user = _build_extraction_prompt(language, blocks, w, h, cv_bars)
    raw_doc = _call_deepseek_sheet_json(system, user)
    if raw_doc is None:
        return None, "deepseek_json_failed"
    clean_doc, errors = sanitize_and_validate_sheet_doc(raw_doc, blocks, cv_bars=cv_bars, language=language)
    if clean_doc is None:
        reason = "; ".join(errors)
        logger.info("Template sheet fallback (%s)", reason)
        return None, f"validation_failed: {reason}"
    # Bảo vệ ảnh sản phẩm: nếu không có bảng size (>=2 dòng), không có >=2 thanh chỉ số,
    # và không có >=3 icon giặt, thì từ chối nếu ảnh chứa ảnh chụp sản phẩm màu sống động (>=25%)
    tbl = clean_doc.get("size_table")
    has_rich_sheet = (
        bool(tbl and len(tbl.get("rows") or []) >= 2)
        or len(clean_doc.get("index_bars") or []) >= 2
        or len(clean_doc.get("laundry_icons") or []) >= 3
    )
    if not has_rich_sheet:
        has_min_sheet = len(clean_doc.get("specs") or []) >= 3 or len(clean_doc.get("laundry_icons") or []) >= 2
        if not has_min_sheet or _vivid_photo_ratio(img_bgr) >= 0.25:
            logger.info("Template sheet fallback (photo_dominant_or_sparse_sheet)")
            return None, "photo_dominant_or_sparse_sheet"
    try:
        rendered = render_sheet_template_bgr(clean_doc, language=language)
        return rendered, "Template Vector bảng size/giặt/thông số (DeepSeek JSON + vẽ mới 100%, 0đ AI ảnh)"
    except Exception as exc:
        logger.warning("Template sheet render error: %s", exc)
        return None, f"render_error: {exc}"
