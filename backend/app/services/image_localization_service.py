import hashlib
import base64
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.secret_hygiene import redact_secrets
from app.services.gemini_http import gemini_auth_headers
from app.db.retry import preload_product_for_offline_use, release_db_session, run_db_write
from app.db.session import SessionLocal
from app.models.product import Product
from app.services.image_localization_temp_cleanup import (
    cleanup_merge_batch_files,
    cleanup_stale_image_localization_temp,
)
from app.services.image_localization_tool.nano_rules import (
    INK_BLEED_PROMPT,
    chinese_blocks_to_redraw,
    has_size_table_context,
    image_loc_gpt_verify_attempts,
    image_loc_ink_bleed_model,
    apparel_sheet_kinds,
    image_loc_sheet_kinds,
    language_prompt,
    localized_image_problem,
    parse_ink_bleed_verdict,
    remaining_chinese_on_localized_image,
    resolve_stored_image_loc_sheet,
    select_localization_engine,
)
from app.services.image_localization_tool.sheet_template_renderer import (
    template_sheet_renderer_enabled,
    try_render_sheet_template,
)
from app.services.shop_size_laundry_poster import (
    APPAREL_SHEET_RENDER_VERSION,
    collapse_repeated_poster_urls,
    lookup_stored_sheets,
    product_uses_apparel_size_laundry,
    resolve_poster_key,
    save_sheet_kinds,
)

logger = logging.getLogger(__name__)



def _image_edit_uses_gemini(engine: Optional[str], gemini_mode: str) -> bool:
    """Chuỗi gpt và openai đều là GPT Image. Các chế độ còn lại gọi Gemini."""
    mode = (engine or gemini_mode or "api").strip().lower()
    return mode not in {"openai", "gpt"}


def resolve_allows_ai_image_models(
    product: Optional[Product],
    *,
    job_override: Optional[bool] = None,
) -> bool:
    """
    Cho phép gọi Gemini/GPT Image trong job hiện tại.

    - job_override=False: ảnh thường chỉ OCR + DeepSeek + vẽ local.
      Quần áo vẫn gửi bảng size, hướng dẫn giặt và bảng thông số dáng/mềm/dày/co giãn qua GPT, rồi lưu kho theo shop Trung Quốc và danh mục cấp 2.
    - job_override=True: bật AI ảnh cho batch (vẫn cần key/cookie tùy chế độ).
    - job_override=None: mặc định tắt. Chỉ bật khi SP có product_info.image_localization.allow_ai_models.
      Ảnh thường vẫn vẽ local. Model ảnh chỉ nhận bảng kích thước, hướng dẫn giặt tẩy và bảng thông số.
    """
    if job_override is False:
        return False
    if job_override is True:
        return True
    if product is None:
        return False
    info = product.product_info if isinstance(product.product_info, dict) else {}
    loc = info.get("image_localization")
    if isinstance(loc, dict) and loc.get("allow_ai_models") is True:
        return True
    return False


def _has_chinese_text_blocks(blocks: List[Any]) -> bool:
    pattern = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")
    for item in blocks or []:
        text = item.get("text", "") if isinstance(item, dict) else (item[0] if item else "")
        if text and pattern.search(str(text)):
            return True
    return False


def _output_jpeg_quality() -> int:
    return int(getattr(settings, "IMAGE_LOCALIZATION_OUTPUT_JPEG_QUALITY", 95) or 95)


def _encode_image_bytes(image_data: Any, filename: str = "image.jpg") -> bytes:
    import cv2

    q = max(70, min(100, _output_jpeg_quality()))
    ok, encoded = cv2.imencode(".jpg", image_data, [cv2.IMWRITE_JPEG_QUALITY, q])
    if not ok:
        raise ImageLocalizationError("Không encode được ảnh sau xử lý")
    return encoded.tobytes()


_brand_logo_bgra_template: Optional[Any] = None
_brand_logo_template_unavailable: bool = False


def _get_brand_logo_bgra_template() -> Optional[Any]:
    """PNG logo (BGRA) gốc; scale theo từng ảnh khi dán. None = tắt hoặc không đọc được."""
    global _brand_logo_bgra_template, _brand_logo_template_unavailable
    if _brand_logo_template_unavailable:
        return None
    if _brand_logo_bgra_template is not None:
        return _brand_logo_bgra_template
    if not getattr(settings, "IMAGE_LOCALIZATION_BRAND_LOGO_ENABLED", True):
        _brand_logo_template_unavailable = True
        return None
    path = (getattr(settings, "IMAGE_LOCALIZATION_BRAND_LOGO_PATH", "") or "").strip()
    if not path or not os.path.isfile(path):
        logger.info("Logo bản địa hóa: không có file %s — bỏ overlay.", path or "(rỗng)")
        _brand_logo_template_unavailable = True
        return None
    import cv2

    logo = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    if logo is None:
        logger.warning("Logo bản địa hóa: không decode được %s", path)
        _brand_logo_template_unavailable = True
        return None
    if logo.ndim == 2:
        logo = cv2.cvtColor(logo, cv2.COLOR_GRAY2BGRA)
    elif logo.shape[2] == 3:
        logo = cv2.cvtColor(logo, cv2.COLOR_BGR2BGRA)
    _brand_logo_bgra_template = logo
    return logo


def _top_right_corner_has_artwork(roi: Any) -> bool:
    """Góc đã có icon/chữ (kể cả tiêu đề nét mảnh) thì không dán logo đè lên."""
    import cv2
    import numpy as np

    if roi is None or not hasattr(roi, "size") or roi.size == 0 or roi.ndim != 3:
        return False
    gray = cv2.cvtColor(roi[:, :, :3], cv2.COLOR_BGR2GRAY)
    std = float(np.std(gray))
    edges = cv2.Canny(gray, 70, 150)
    edge_ratio = float(np.count_nonzero(edges)) / float(max(1, edges.size))
    if std >= 10 and edge_ratio >= 0.005:
        return True
    # Phát hiện nét chữ mảnh tương phản rõ trên nền trơn (VD: tiêu đề trên cùng góc phải)
    med = float(np.median(gray))
    outlier_ratio = float(np.mean(np.abs(gray.astype(np.float32) - med) >= 42.0))
    return outlier_ratio >= 0.012 and edge_ratio >= 0.003


def apply_brand_logo_top_right_bgr(image_bgr: Any) -> Any:
    """
    Dán logo lên góc phải phía trên (giống banner mẫu). Chỉ gọi cho ảnh đã xử lý, trước encode/upload.
    """
    import cv2
    import numpy as np

    logo0 = _get_brand_logo_bgra_template()
    if logo0 is None or image_bgr is None:
        return image_bgr
    if not hasattr(image_bgr, "shape") or image_bgr.ndim != 3 or image_bgr.shape[2] < 3:
        return image_bgr
    h, w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
    if h < 16 or w < 48:
        return image_bgr
    try:
        frac = float(getattr(settings, "IMAGE_LOCALIZATION_BRAND_LOGO_MAX_WIDTH_FRAC", 0.22))
    except (TypeError, ValueError):
        frac = 0.22
    frac = max(0.05, min(0.9, frac))
    max_w = max(8, int(w * frac))
    lh, lw = int(logo0.shape[0]), int(logo0.shape[1])
    scale = min(1.0, max_w / float(max(lw, 1)))
    new_w = max(1, int(lw * scale))
    new_h = max(1, int(lh * scale))
    logo = (
        logo0
        if (new_w == lw and new_h == lh)
        else cv2.resize(logo0, (new_w, new_h), interpolation=cv2.INTER_AREA)
    )
    lh, lw = int(logo.shape[0]), int(logo.shape[1])
    try:
        mfrac = float(getattr(settings, "IMAGE_LOCALIZATION_BRAND_LOGO_MARGIN_FRAC", 0.012))
    except (TypeError, ValueError):
        mfrac = 0.012
    mfrac = max(0.0, min(0.2, mfrac))
    margin = max(4, int(min(h, w) * mfrac))
    x1 = w - lw - margin
    y1 = margin
    if x1 < 0 or y1 < 0 or y1 + lh > h or x1 + lw > w:
        return image_bgr
    roi = image_bgr[y1 : y1 + lh, x1 : x1 + lw]
    if _top_right_corner_has_artwork(roi):
        return image_bgr
    if logo.shape[2] == 4:
        alpha = logo[:, :, 3:4].astype(np.float32) / 255.0
        lbgr = logo[:, :, :3].astype(np.float32)
        blended = (1.0 - alpha) * roi.astype(np.float32) + alpha * lbgr
        image_bgr[y1 : y1 + lh, x1 : x1 + lw] = blended.astype(np.uint8)
    else:
        image_bgr[y1 : y1 + lh, x1 : x1 + lw] = logo[:, :, :3]
    return image_bgr


def _apply_brand_logo_to_image_bytes(image_bytes: bytes, filename: str = "") -> bytes:
    """Decode → logo (nếu bật) → luôn encode JPEG (đồng bộ định dạng đăng Bunny)."""
    import cv2
    import numpy as np

    if not image_bytes:
        return image_bytes
    arr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes
    logo = _get_brand_logo_bgra_template()
    if logo is not None:
        apply_brand_logo_top_right_bgr(img)
    q = max(70, min(100, _output_jpeg_quality()))
    ok, encoded = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])
    if not ok:
        return image_bytes
    return encoded.tobytes()


def _split_part_method(action: str, message: str) -> str:
    """Phân loại cách xử lý một phần ảnh sau split (cho báo cáo)."""
    msg_l = (message or "").lower()
    u = (message or "").upper()
    if action == "deleted":
        return "deleted"
    if action == "kept":
        return "kept"
    if action != "processed":
        return "unknown"
    if any(x in u for x in ("GEMINI", "GPT", "OPENAI", "NANO BANANA")):
        return "ai_image"
    if "deepseek" in msg_l or "vẽ lại" in msg_l or "local ocr" in msg_l:
        return "local_draw"
    return "processed_other"


def _split_merge_detail_vi(trail: List[Dict[str, Any]]) -> Tuple[str, str]:
    """
    (dòng tóm tắt ngắn, dòng chi tiết đầy đủ bằng tiếng Việt).
    """
    labels = {
        "ai_image": "model AI ảnh (Gemini/GPT) sinh/chỉnh cả khung ảnh",
        "local_draw": "OCR: DeepSeek dịch chữ + vẽ lại chữ lên ảnh (local)",
        "kept": "giữ nguyên pixel phần đó",
        "deleted": "đánh dấu xóa (không dùng khi ghép thành công)",
        "unknown": "đã xử lý (không phân loại được)",
        "processed_other": "đã xử lý (khác)",
    }
    segs_short = []
    segs_long = []
    for e in sorted(trail, key=lambda x: int(x.get("part_index", 0))):
        i = int(e.get("part_index", 0)) + 1
        n = int(e.get("total_parts", len(trail)))
        m = str(e.get("method") or "unknown")
        segs_short.append(f"P{i}/{n}: {labels.get(m, m)}")
        raw_msg = (e.get("message") or "").strip()
        extra = f' — "{raw_msg[:120]}{"…" if len(raw_msg) > 120 else ""}"' if raw_msg else ""
        segs_long.append(f"Phần {i}/{n}: {labels.get(m, m)}{extra}")
    return " · ".join(segs_short), "; ".join(segs_long)


def _merge_localized_split_parts_with_grid(
    parts: Dict[int, Any],
    total_parts: int,
    orig_shapes: Dict[int, Tuple[int, int]],
) -> Any:
    """
    Resize từng phần về đúng (H, W) của crop lúc cắt rồi vstack.
    Giúp các mép dọc của từng dải thẳng hàng (cùng lưới pixel) dù model trả ảnh khác kích thước.
    """
    import cv2
    import numpy as np

    ordered: List[Any] = []
    for i in range(total_parts):
        img = parts.get(i)
        if img is None:
            raise ValueError("Thiếu phần ảnh khi ghép split")
        sh = orig_shapes.get(i)
        if sh is None:
            raise ValueError(f"Thiếu orig_shapes cho phần {i}")
        oh, ow = int(sh[0]), int(sh[1])
        m = img
        if len(m.shape) == 2:
            m = cv2.cvtColor(m, cv2.COLOR_GRAY2BGR)
        elif len(m.shape) == 3 and m.shape[2] == 4:
            m = cv2.cvtColor(m, cv2.COLOR_BGRA2BGR)
        m = m.astype("uint8")
        th, tw = m.shape[:2]
        if (th, tw) != (oh, ow):
            m = cv2.resize(m, (ow, oh), interpolation=cv2.INTER_AREA)
        ordered.append(m)
    widths = {x.shape[1] for x in ordered}
    if len(widths) != 1:
        parts_adj = {i: ordered[i] for i in range(total_parts)}
        return _vstack_localized_split_parts(parts_adj, total_parts)
    return np.vstack(ordered)


def _vstack_localized_split_parts(parts: Dict[int, Any], total_parts: int) -> Any:
    """
    Ghép dọc các phần sau split khi không có đủ orig_shapes, hoặc các phần không cùng W sau chỉnh.
    Dùng chiều rộng lớn nhất và pad bên phải (nền trắng) để np.vstack hợp lệ.
    """
    import cv2
    import numpy as np

    ordered = [parts[i] for i in range(total_parts)]
    mats = []
    for img in ordered:
        if img is None:
            raise ValueError("Thiếu phần ảnh khi ghép split")
        m = img
        if len(m.shape) == 2:
            m = cv2.cvtColor(m, cv2.COLOR_GRAY2BGR)
        elif len(m.shape) == 3 and m.shape[2] == 4:
            m = cv2.cvtColor(m, cv2.COLOR_BGRA2BGR)
        mats.append(m.astype("uint8"))
    max_w = max(m.shape[1] for m in mats)
    padded = []
    for m in mats:
        _h, w = m.shape[:2]
        if w < max_w:
            m = cv2.copyMakeBorder(m, 0, 0, 0, max_w - w, cv2.BORDER_CONSTANT, value=(255, 255, 255))
        padded.append(m)
    return np.vstack(padded)


LANGUAGE_LABELS = {
    "vi": "Vietnamese",
    "en": "English",
    "th": "Thai",
    "id": "Indonesian",
}


@dataclass
class ImageRef:
    bucket: str
    index: Optional[int]
    url: str


@dataclass
class ImageProcessResult:
    original_url: str
    final_url: Optional[str]
    status: str
    message: str = ""
    # Lưu product_info.image_localization.results[].detail (vd. split_parts).
    detail: Optional[Dict[str, Any]] = None
    # None = lần chạy này không OCR ảnh (CDN / lỗi tải) — không đụng chữ tư vấn cũ.
    # List (kể cả rỗng) = đã OCR; rỗng sau lọc thì xóa chữ của đúng URL.
    consult_ocr_texts: Optional[List[str]] = None


@dataclass
class PartProcessOutcome:
    action: str
    image: Any = None
    message: str = ""
    final_url: Optional[str] = None
    detail: Optional[Dict[str, Any]] = None


def image_process_result_to_stash(res: ImageProcessResult) -> Dict[str, Any]:
    d: Dict[str, Any] = {"final_url": res.final_url, "status": res.status, "message": res.message}
    if res.detail:
        d["detail"] = res.detail
    return d


class ImageLocalizationError(RuntimeError):
    pass


class ImageLocalizationFatalDependencyError(ImageLocalizationError):
    pass


class ImageLocalizationVisionPausedError(ImageLocalizationError):
    """Vision 403 tạm thời. Job quay lại hàng đợi, không đánh lỗi sản phẩm."""


class ImageLocalizationGptStopError(ImageLocalizationFatalDependencyError):
    """Hết lần hậu kiểm hoặc GPT Image lỗi — dừng cả job."""

    def __init__(self, message: str):
        detail = str(message or "").strip() or "GPT Image dừng job"
        if "gpt_image_failed" not in detail:
            detail = f"IMAGE_LOCALIZATION_FATAL_DEPENDENCY:gpt_image_failed: {detail}"
        super().__init__(detail)


def is_image_localization_gpt_stop_error(exc: BaseException) -> bool:
    return isinstance(exc, ImageLocalizationGptStopError)


_APPAREL_BILLING_HALT_MARKERS = (
    "http 402",
    "resource_exhausted",
    "prepayment credits",
    "payment required",
    "insufficient balance",
    "quota exceeded",
)


def _apparel_gpt_stop_halts_job(exc: BaseException) -> bool:
    """Mực loang hoặc hết tiền API thì dừng cả job. Lỗi một ảnh thì giữ ảnh gốc."""
    text = str(exc).lower()
    if "mực loang vẫn còn sau" in text:
        return True
    return any(marker in text for marker in _APPAREL_BILLING_HALT_MARKERS)


_FATAL_DEPENDENCY_MARKERS = (
    "IMAGE_LOCALIZATION_FATAL_DEPENDENCY",
    "FatalDependencyError",
    "insufficient balance",
    "payment required",
    "resource_exhausted",
    "resource exhausted",
    "quota exceeded",
    "billing not enabled",
    "billing_disabled",
    "deepseek_missing_key",
    "gpt_image_failed",
    "AI_API_STOPPED",
)


SIZE_LAUNDRY_GPT_REVIEW_ATTEMPTS = 2


def parse_gemini_ink_smear(text: str) -> bool:
    """JSON Gemini: chỉ kết luận có vệt mực loang hay không."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    data = json.loads(raw)
    if not isinstance(data, dict) or "smear" not in data:
        raise ValueError("Gemini không trả smear")
    return bool(data.get("smear"))


def gemini_flash_sees_ink_smear(image_bytes: bytes) -> bool:
    """Gemini 2.5 Flash chỉ nhìn vệt mực loang, không vẽ lại ảnh."""
    import base64

    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if len(api_key) < 10:
        raise ImageLocalizationFatalDependencyError(
            "IMAGE_LOCALIZATION_FATAL_DEPENDENCY:gemini_review_failed: thiếu GEMINI_API_KEY để đọc lại ảnh"
        )
    model = (getattr(settings, "GEMINI_MODEL", "") or "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    if any(token in model.lower() for token in ("image", "tts", "audio", "embed")):
        model = "gemini-2.5-flash"
    prompt = (
        "Bạn chỉ tìm vệt mực loang, vệt mờ hoặc vết nhoè trên nền giấy của ảnh bảng size hoặc hướng dẫn giặt. "
        "Không xét chữ Trung, số đo, font hay câu dịch. "
        'Trả JSON {"smear": false} nếu nền giấy sạch, hoặc {"smear": true} nếu có vệt loang.'
    )
    gen_cfg = {
        "temperature": 0,
        "maxOutputTokens": 256,
        "responseMimeType": "application/json",
        "thinkingConfig": {"thinkingBudget": 0},
    }
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image_bytes).decode("ascii")}},
                ],
            }
        ],
        "generationConfig": gen_cfg,
    }
    url = f"{_GEMINI_AI_GENERATE_BASE}/models/{model}:generateContent"
    try:
        res = requests.post(url, headers=gemini_auth_headers(api_key), json=payload, timeout=60)
        if res.status_code in {400, 422} and "thinkingConfig" in gen_cfg:
            payload["generationConfig"] = {k: v for k, v in gen_cfg.items() if k != "thinkingConfig"}
            res = requests.post(url, headers=gemini_auth_headers(api_key), json=payload, timeout=60)
    except Exception as exc:
        raise ImageLocalizationFatalDependencyError(
            f"IMAGE_LOCALIZATION_FATAL_DEPENDENCY:gemini_review_failed: không gọi được Gemini đọc ảnh — {exc}"
        ) from exc
    if res.status_code != 200:
        raise ImageLocalizationFatalDependencyError(
            "IMAGE_LOCALIZATION_FATAL_DEPENDENCY:gemini_review_failed: "
            f"Gemini đọc ảnh lỗi HTTP {res.status_code}: {redact_secrets((res.text or '')[:300])}"
        )
    try:
        body = res.json()
        parts = ((body.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        text = "\n".join(str(part.get("text") or "") for part in parts if isinstance(part, dict))
        return parse_gemini_ink_smear(text)
    except ImageLocalizationFatalDependencyError:
        raise
    except Exception as exc:
        raise ImageLocalizationFatalDependencyError(
            f"IMAGE_LOCALIZATION_FATAL_DEPENDENCY:gemini_review_failed: Gemini đọc ảnh không trả JSON — {exc}"
        ) from exc


def _preview_jpeg_for_ink_bleed(image_bytes: bytes) -> bytes:
    import cv2
    import numpy as np

    arr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes
    height, width = img.shape[:2]
    long_edge = max(width, height)
    if long_edge > 1600:
        scale = 1600 / float(long_edge)
        img = cv2.resize(img, (max(1, int(width * scale)), max(1, int(height * scale))))
    ok, encoded = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        return image_bytes
    return encoded.tobytes()


def detect_ink_bleed(image_bytes: bytes) -> Dict[str, Any]:
    """Gemini Flash-Lite chỉ nhìn mực loang. Không vẽ lại ảnh."""
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if len(api_key) < 10:
        from app.services.ai_run_alert import raise_ai_stopped

        raise_ai_stopped("Gemini", "Thiếu GEMINI_API_KEY để kiểm tra mực loang.")
    model = image_loc_ink_bleed_model()
    jpeg = _preview_jpeg_for_ink_bleed(image_bytes)
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": INK_BLEED_PROMPT},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(jpeg).decode("ascii"),
                        }
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 120,
            "responseMimeType": "application/json",
        },
    }
    url = f"{_GEMINI_AI_GENERATE_BASE}/models/{model}:generateContent"
    try:
        res = requests.post(url, headers=gemini_auth_headers(api_key), json=payload, timeout=45)
    except Exception as exc:
        raise ImageLocalizationGptStopError(f"Kiểm tra mực loang lỗi: {exc}") from exc
    if res.status_code != 200:
        raise ImageLocalizationGptStopError(
            f"Kiểm tra mực loang lỗi HTTP {res.status_code}: {redact_secrets((res.text or '')[:300])}"
        )
    try:
        body = res.json()
        parts = ((body.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw = "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict))
    except Exception as exc:
        raise ImageLocalizationGptStopError(f"Kiểm tra mực loang không trả JSON dùng được: {exc}") from exc
    verdict = parse_ink_bleed_verdict(raw)
    if not verdict:
        raise ImageLocalizationGptStopError("Kiểm tra mực loang không trả JSON dùng được.")
    return verdict


def is_image_localization_fatal_dependency_error(exc: BaseException) -> bool:
    if is_vision_service_pause(exc):
        return False
    msg = f"{exc.__class__.__name__}: {exc}"
    return any(marker.lower() in msg.lower() for marker in _FATAL_DEPENDENCY_MARKERS)


def is_vision_service_pause(exc: BaseException) -> bool:
    """403 ACCESS_DENIED của Vision: chờ rồi chạy tiếp, không dừng cả lô."""
    if isinstance(exc, ImageLocalizationVisionPausedError):
        return True
    if exc.__class__.__name__ == "VisionServicePausedError":
        return True
    text = f"{exc.__class__.__name__}: {exc}".lower()
    if "image_localization_vision_paused" in text:
        return True
    return "403" in text and "access_denied" in text and "vision" in text


def _raise_if_fatal_dependency(exc: BaseException) -> None:
    if is_vision_service_pause(exc):
        if isinstance(exc, ImageLocalizationVisionPausedError):
            raise exc
        raise ImageLocalizationVisionPausedError(str(exc)) from exc
    if is_image_localization_fatal_dependency_error(exc):
        raise ImageLocalizationFatalDependencyError(str(exc)) from exc


def ensure_runtime_dir() -> Path:
    path = Path(settings.IMAGE_LOCALIZATION_RUNTIME_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_gcp_vision_credentials_json_path(runtime: Path) -> str:
    """
    Trả đường dẫn tuyệt đối tới JSON service account dùng cho Cloud Vision.
    Tránh OCR lỗi [Errno 2] khi GCP_KEY_FILE rỗng hoặc path tương đối sai cwd trên VPS.
    """
    configured = (getattr(settings, "IMAGE_LOCALIZATION_GCP_KEY_FILE", None) or "").strip()
    backend_root = Path(__file__).resolve().parents[2]

    searched: List[str] = []
    uniq_try: List[Path] = []

    def enqueue(p: Path) -> None:
        try:
            rp = p.expanduser()
            try:
                rp = rp.resolve(strict=False)
            except TypeError:
                rp = rp.resolve()
        except Exception:
            return
        s = str(rp)
        if s not in searched:
            searched.append(s)
        uniq_try.append(rp)

    if configured:
        cp = Path(configured).expanduser()
        if cp.is_file():
            return str(cp.resolve())
        enqueue(cp)
        if not cp.is_absolute():
            enqueue(backend_root / configured)
            enqueue(Path.cwd() / configured)

    for name in ("gcp-vision-service-account.json", "phungvanmanh.json"):
        enqueue((runtime / name).resolve())
    enqueue((runtime / "credentials" / "service-account-key.json").resolve())

    for cand in uniq_try:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except Exception:
            continue

    raise ImageLocalizationError(
        "Không tìm thấy JSON service account Google Cloud Vision "
        "(đường dẫn rỗng hoặc file không tồn tại). "
        "Trên VPS hãy: (1) đặt IMAGE_LOCALIZATION_GCP_KEY_FILE=<đường dẫn tuyệt đối tới file .json>; "
        "hoặc (2) sao chép service account vào "
        f"{runtime / 'gcp-vision-service-account.json'}; "
        "hoặc (3) đặt GOOGLE_APPLICATION_CREDENTIALS trỏ tới file đó. "
        "File local mẫu: backend/runtime/image_localization/gcp-vision-service-account.json (không commit — gitignore)."
    )


def normalize_image_url(url: str) -> str:
    s = (url or "").strip()
    if s.startswith("//"):
        return f"https:{s}"
    return s


def is_188_cdn_url(url: str) -> bool:
    try:
        host = urlparse(normalize_image_url(url)).netloc.lower()
    except Exception:
        return False
    public_host = urlparse(settings.BUNNY_CDN_PUBLIC_BASE).netloc.lower()
    return bool(host and (host == public_host or "188.com.vn" in host or "188comvn.b-cdn.net" in host))


def _language_prompt(language: str) -> str:
    target = LANGUAGE_LABELS.get(language, language or "Vietnamese")
    return f"""ROLE: E-commerce Image Localization Agent

Translate every Chinese text element in the attached product image into {target}. Erase each original text area with one flat color matched to the surrounding background, leaving no old letters, outlines, or glow. Preserve product details, layout, dimensions, aspect ratio, text placement, original colors, and image quality. Remove website URLs and domains from the image. Chinese weight in 斤 equals 0.5kg: divide by 2 and write kg. A bare number in a 体重 or 重量 column with no unit is also 斤 and must be converted the same way. Leave values already marked kg, 公斤, or 千克 unchanged. Return only the processed image file, with no explanation."""


def _mime_for_image_filename(filename: str) -> str:
    ext = (os.path.splitext(filename)[1] or ".jpg").lower()
    if ext in (".png",):
        return "image/png"
    if ext in (".webp",):
        return "image/webp"
    if ext in (".gif",):
        return "image/gif"
    return "image/jpeg"


def _sanitize_model_id(raw: Optional[str], fallback: str) -> str:
    s = (raw or "").strip()
    if not s or len(s) > 120:
        return fallback
    if not re.match(r"^[a-zA-Z0-9_.\-]+$", s):
        return fallback
    return s


def _normalize_gemini_image_size(raw: Optional[str]) -> Optional[str]:
    """Google imageConfig.imageSize — chỉ 2K / 4K. Giá trị cũ 512 / 1K được nâng lên 2K."""
    if not raw or not str(raw).strip():
        return None
    k = str(raw).strip().upper().replace(" ", "")
    if k in ("512", "0.5K", "1K"):
        return "2K"
    if k in ("2K",):
        return "2K"
    if k in ("4K",):
        return "4K"
    return None


def _normalize_openai_image_quality(raw: Optional[str]) -> Optional[str]:
    """Job chung chỉ high / auto. low và medium bị ép thành high."""
    s = (raw or "").strip().lower()
    if not s:
        return None
    if s in ("low", "medium"):
        return "high"
    if s in ("high", "auto"):
        return s
    return None


SIZE_LAUNDRY_GPT_QUALITY = "medium"


def gpt_edit_quality(override: Optional[str], adapter_quality: str) -> str:
    """Ảnh size/giặt truyền medium. Ảnh khác giữ chất lượng của adapter."""
    chosen = (override or "").strip().lower()
    if chosen in ("medium", "high", "auto", "low"):
        return chosen
    return adapter_quality or "high"


def _normalize_openai_image_size(raw: Optional[str], model: str) -> Optional[str]:
    """Bỏ kích cỡ vuông nhỏ; giữ auto và preset lớn (tương đương tinh thần 2K/4K Gemini)."""
    s = (raw or "").strip().lower()
    if not s:
        return None
    allowed = {
        "auto",
        "1024x1792",
        "1792x1024",
        "1536x1024",
        "1024x1536",
    }
    if s in allowed:
        return s
    if "gpt-image-2" in model.lower() and re.fullmatch(r"\d+x\d+", s):
        wp, hp = s.lower().split("x", 1)
        try:
            wi, hi = int(wp), int(hp)
            if wi <= 1024 and hi <= 1024:
                return None
        except ValueError:
            return None
        return s
    return None


def _extract_first_image_bytes_from_gemini_generate_response(data: Dict[str, Any]) -> Optional[bytes]:
    """Parse v1beta generateContent JSON (camelCase hoặc snake_case)."""
    import base64

    cands = data.get("candidates") or []
    if not cands:
        return None
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    for part in parts:
        if not isinstance(part, dict):
            continue
        inline = part.get("inline_data") or part.get("inlineData")
        if not isinstance(inline, dict):
            continue
        mime = str(inline.get("mime_type") or inline.get("mimeType") or "").lower()
        raw_b64 = inline.get("data")
        if raw_b64 and "image" in mime:
            try:
                return base64.b64decode(raw_b64)
            except Exception:
                continue
    for part in reversed(parts):
        if not isinstance(part, dict):
            continue
        inline = part.get("inline_data") or part.get("inlineData")
        if not isinstance(inline, dict):
            continue
        raw_b64 = inline.get("data")
        if not raw_b64:
            continue
        try:
            return base64.b64decode(raw_b64)
        except Exception:
            continue
    return None


_GEMINI_AI_GENERATE_BASE = "https://generativelanguage.googleapis.com/v1beta"


class GeminiApiImageAdapter:
    """Gemini Native Image (Nano Banana) qua REST — cần GEMINI_API_KEY; không dùng cookie trình duyệt."""

    def __init__(
        self,
        language: str,
        *,
        image_model: Optional[str] = None,
        image_size: Optional[str] = None,
        inference_tier: Optional[str] = None,
        apply_default_image_size: bool = True,
    ):
        self.language = language or "vi"
        default_model = (
            (getattr(settings, "IMAGE_LOCALIZATION_GEMINI_IMAGE_MODEL", "") or "gemini-3-pro-image-preview").strip()
            or "gemini-3-pro-image-preview"
        )
        if image_model and str(image_model).strip():
            self._image_model = _sanitize_model_id(str(image_model).strip(), default_model)
        else:
            self._image_model = _sanitize_model_id(default_model, "gemini-3-pro-image-preview")
        self._image_size = _normalize_gemini_image_size(image_size)
        # Pipeline AI ảnh: chỉ tier standard đầy đủ — không Flex / queue giá rẻ.
        self._inference_tier = "standard"
        if self._image_size is None and apply_default_image_size:
            ds = getattr(settings, "IMAGE_LOCALIZATION_GEMINI_API_DEFAULT_IMAGE_SIZE", "") or ""
            ds = ds.strip().upper().replace(" ", "")
            ds = ds if ds in ("2K", "4K") else "2K"
            self._image_size = _normalize_gemini_image_size(ds) or "2K"

    def check_auth(self) -> Dict[str, Any]:
        key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
        return {
            "ready": len(key) >= 10,
            "key_configured": bool(key),
            "model": self._image_model,
            "inference_tier": self._inference_tier,
        }

    def close(self) -> None:
        return None

    def process(
        self,
        image_bytes: bytes,
        filename: str,
        source_url: str,
        prompt: Optional[str] = None,
    ) -> Tuple[str, Optional[bytes], str]:
        import base64

        api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
        if len(api_key) < 10:
            from app.services.ai_run_alert import raise_ai_stopped

            raise_ai_stopped("Gemini", "Thiếu GEMINI_API_KEY cho chế độ Gemini API.")
        model = self._image_model
        timeout = max(30, int(getattr(settings, "IMAGE_LOCALIZATION_GEMINI_API_TIMEOUT_SEC", 300) or 300))
        url = f"{_GEMINI_AI_GENERATE_BASE}/models/{model}:generateContent"
        prompt = (prompt or "").strip() or _language_prompt(self.language)
        mime = _mime_for_image_filename(filename)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        gen_cfg: Dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        eff_size = self._image_size
        if eff_size:
            gen_cfg["imageConfig"] = {"imageSize": eff_size}
        payload: Dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime, "data": b64}},
                    ],
                }
            ],
            "generationConfig": gen_cfg,
        }
        res = requests.post(url, headers=gemini_auth_headers(api_key), json=payload, timeout=timeout)
        if res.status_code != 200:
            raise ImageLocalizationError(
                f"Gemini API ảnh lỗi HTTP {res.status_code}: {redact_secrets((res.text or '')[:500])}"
            )
        try:
            body = res.json()
        except Exception as exc:
            raise ImageLocalizationError(f"Gemini API trả JSON không đọc được: {exc}") from exc
        fb = body.get("promptFeedback") or {}
        br = fb.get("blockReason") or fb.get("block_reason")
        if br:
            raise ImageLocalizationError(f"Gemini API từ chối prompt: {br}")
        out = _extract_first_image_bytes_from_gemini_generate_response(body)
        if not out:
            raise ImageLocalizationError(
                "Gemini API không trả ảnh (kiểm tra model sinh ảnh, ví dụ gemini-3-pro-image-preview)."
            )
        return "processed", out, "Gemini API (Nano Banana) đã xử lý ảnh"


class OpenAiGptImageAdapter:
    """OpenAI GPT Image — POST /v1/images/edits (cần OPENAI_API_KEY)."""

    def __init__(
        self,
        language: str,
        *,
        image_model: Optional[str] = None,
        image_quality: Optional[str] = None,
        image_size: Optional[str] = None,
        inference_tier: Optional[str] = None,
    ):
        self.language = language or "vi"
        default_model = (
            (getattr(settings, "IMAGE_LOCALIZATION_OPENAI_IMAGE_MODEL", "") or "gpt-image-2").strip() or "gpt-image-2"
        )
        if image_model and str(image_model).strip():
            self._model = _sanitize_model_id(str(image_model).strip(), default_model)
        else:
            self._model = _sanitize_model_id(default_model, "gpt-image-2")
        self._quality = _normalize_openai_image_quality(image_quality)
        self._size = _normalize_openai_image_size(image_size, self._model)
        self._inference_tier = "standard"
        if self._quality is None:
            dq = getattr(settings, "IMAGE_LOCALIZATION_OPENAI_DEFAULT_IMAGE_QUALITY", "high") or "high"
            self._quality = _normalize_openai_image_quality(str(dq))
            if self._quality is None:
                self._quality = "high"

    def check_auth(self) -> Dict[str, Any]:
        key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
        return {
            "ready": len(key) >= 10,
            "key_configured": bool(key),
            "model": self._model,
            "inference_tier": self._inference_tier,
            "openai_flex_removed": True,
        }

    def close(self) -> None:
        return None

    def process(
        self,
        image_bytes: bytes,
        filename: str,
        source_url: str,
        prompt: Optional[str] = None,
        quality: Optional[str] = None,
    ) -> Tuple[str, Optional[bytes], str]:
        import base64
        import io

        key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
        if len(key) < 10:
            from app.services.ai_run_alert import raise_ai_stopped

            raise_ai_stopped("OpenAI", "Thiếu OPENAI_API_KEY cho chế độ GPT Image.")
        model = self._model
        timeout = max(60, int(getattr(settings, "IMAGE_LOCALIZATION_OPENAI_IMAGE_TIMEOUT_SEC", 300) or 300))
        mime = _mime_for_image_filename(filename)
        safe_name = os.path.basename(filename) or "product.jpg"
        if "." not in safe_name:
            safe_name = f"{safe_name}.jpg"
        prompt = (prompt or "").strip() or _language_prompt(self.language)
        url = "https://api.openai.com/v1/images/edits"
        buf = io.BytesIO(image_bytes)
        buf.seek(0)
        files = {"image": (safe_name, buf, mime)}
        data: Dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": "1",
        }
        is_g2 = "gpt-image-2" in model.lower()
        if is_g2:
            data["size"] = self._size or "auto"
        elif self._size:
            data["size"] = self._size
        if self._quality or quality:
            data["quality"] = gpt_edit_quality(quality, self._quality or "high")
        if not is_g2:
            data["input_fidelity"] = "high"
        res = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            files=files,
            data=data,
            timeout=timeout,
        )
        if res.status_code != 200:
            detail = (res.text or "")[:800]
            try:
                err_obj = res.json().get("error") or {}
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj.get("message"))[:800]
            except Exception:
                pass
            raise ImageLocalizationError(f"OpenAI images/edits lỗi HTTP {res.status_code}: {detail}")
        try:
            body = res.json()
        except Exception as exc:
            raise ImageLocalizationError(f"OpenAI trả JSON không đọc được: {exc}") from exc
        rows = body.get("data") or []
        if not rows:
            raise ImageLocalizationError("OpenAI không trả data ảnh.")
        b64 = rows[0].get("b64_json")
        if not b64:
            raise ImageLocalizationError("OpenAI không trả b64_json (kiểm tra model GPT Image).")
        try:
            out = base64.b64decode(b64)
        except Exception as exc:
            raise ImageLocalizationError(f"Không decode base64 ảnh OpenAI: {exc}") from exc
        return "processed", out, "OpenAI GPT Image đã xử lý ảnh"


def build_gemini_image_adapter(
    language: str,
    mode: Optional[str] = None,
    *,
    gemini_image_model: Optional[str] = None,
    gemini_image_size: Optional[str] = None,
    openai_image_model: Optional[str] = None,
    openai_image_quality: Optional[str] = None,
    openai_image_size: Optional[str] = None,
    inference_tier: Optional[str] = None,
) -> Any:
    raw = (mode or getattr(settings, "IMAGE_LOCALIZATION_GEMINI_MODE", "api") or "api").strip().lower()
    if raw == "web":
        logger.warning("gemini_mode=web không còn hỗ trợ — chuyển sang Gemini API.")
        raw = "api"
    if raw == "openai":
        return OpenAiGptImageAdapter(
            language,
            image_model=openai_image_model,
            image_quality=openai_image_quality,
            image_size=openai_image_size,
            inference_tier=inference_tier,
        )
    return GeminiApiImageAdapter(
        language,
        image_model=gemini_image_model,
        image_size=gemini_image_size,
        inference_tier=inference_tier,
    )


class _LegacySheetsAdapter:
    def extract_urls_from_data(self, data: Any) -> List[str]:
        if data is None:
            return []
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
        if isinstance(data, tuple):
            return [str(x).strip() for x in data if str(x).strip()]
        if isinstance(data, str):
            s = data.strip()
            if not s:
                return []
            try:
                raw = json.loads(s)
                if isinstance(raw, list):
                    return [str(x).strip() for x in raw if str(x).strip()]
            except Exception:
                pass
            return re.findall(r"https?://[^\s\]\"')]+|//[^\s\]\"')]+", s)
        return []


class LegacyImageLocalizationPipeline:
    """Run the old Google Vision/classifier/split/local pipeline against DB image URLs."""

    def __init__(
        self,
        language: str,
        gemini: Any,
        *,
        allows_ai_image_models: bool = True,
        gemini_mode: str = "api",
        poster_shop_norm: str = "",
        poster_cat2_slug: str = "",
        apparel_sheets: bool = False,
        explicit_other_ai: bool = False,
        size_laundry_ai_enabled: Optional[bool] = None,
        dry_run: bool = False,
    ):
        self.language = language
        self.gemini = gemini
        self.allows_ai_image_models = bool(allows_ai_image_models)
        self.gemini_mode = (gemini_mode or "api").strip().lower()
        self.use_gemini_api_for_rich_images = (
            self.allows_ai_image_models and self.gemini_mode == "api"
        )
        self.poster_shop_norm = (poster_shop_norm or "").strip()
        self.poster_cat2_slug = (poster_cat2_slug or "").strip()
        self.apparel_sheets = bool(apparel_sheets)
        self.explicit_other_ai = bool(explicit_other_ai)
        self.size_laundry_ai_enabled = (
            False if size_laundry_ai_enabled is None else bool(size_laundry_ai_enabled)
        )
        self.dry_run = bool(dry_run)
        self.size_laundry_gpt = (
            gemini if isinstance(gemini, OpenAiGptImageAdapter) else OpenAiGptImageAdapter(language)
        )
        self._modules = self._prepare_modules()
        self.ImageMerger = self._modules["ImageMerger"]
        self.ImageSplitter = self._modules["ImageSplitter"]
        self.OCRProcessor = self._modules["OCRProcessor"]
        self.TextTranslator = self._modules["TextTranslator"]
        self.ImageProcessor = self._modules["ImageProcessor"]
        self.image_classifier = self._modules["image_classifier"]
        self.sheets = _LegacySheetsAdapter()

    @staticmethod
    def available() -> bool:
        return Path(settings.IMAGE_LOCALIZATION_TOOL_DIR).exists()

    def _prepare_modules(self) -> Dict[str, Any]:
        tool_dir = Path(settings.IMAGE_LOCALIZATION_TOOL_DIR)
        if not tool_dir.exists():
            raise ImageLocalizationError(f"Không tìm thấy image localization tool: {tool_dir}")
        tool_dir_s = str(tool_dir)
        if tool_dir_s not in sys.path:
            sys.path.insert(0, tool_dir_s)

        import importlib

        module_names = [
            "config",
            "image_merger",
            "image_splitter",
            "ocr_processor",
            "text_translator",
            "image_processor",
            "image_classifier",
            "error_handler",
            "text_overlap_detector",
            "bunny_uploader",
            "gemini_post_checker",
            "utils_logger",
        ]
        for mod_name in module_names:
            loaded = sys.modules.get(mod_name)
            loaded_file = Path(getattr(loaded, "__file__", "") or "") if loaded else None
            if loaded_file and tool_dir not in loaded_file.parents:
                del sys.modules[mod_name]

        config_mod = importlib.import_module("config")
        runtime = ensure_runtime_dir()
        gcp_key = resolve_gcp_vision_credentials_json_path(runtime)
        overrides = {
            "BASE_DIR": runtime,
            "CREDENTIALS_PATH": gcp_key,
            "TEMP_DIR": str(runtime / "temp_images"),
            "TEMP_IMAGES_DIR": str(runtime / "temp_images"),
            "DOWNLOADS_DIR": str(runtime / "downloads"),
            "LOGS_DIR": str(runtime / "logs"),
            "CACHE_DIR": str(runtime / "processed_images_cache"),
            "GCP_KEY_FILE": gcp_key,
            "DEEPSEEK_API_KEY": settings.DEEPSEEK_API_KEY,
            "DEEPSEEK_URL": settings.DEEPSEEK_API_URL,
            "BUNNY_API_KEY": settings.BUNNY_STORAGE_ACCESS_KEY,
            "STORAGE_ZONE_NAME": settings.BUNNY_STORAGE_ZONE_NAME,
            "BUNNY_STORAGE_HOSTNAME": "storage.bunnycdn.com",
            "BATCH_SIZE": max(1, int(getattr(settings, "IMAGE_LOCALIZATION_BATCH_SIZE", 10) or 10)),
            "MERGE_MAX_PIXELS": max(
                1,
                int(getattr(settings, "IMAGE_LOCALIZATION_MERGE_MAX_PIXELS", 70_000_000) or 70_000_000),
            ),
            "OCR_SMART_RETRY_MAX_SLOW_WAITS": max(
                0, int(getattr(settings, "IMAGE_LOCALIZATION_OCR_MAX_SLOW_WAITS", 0) or 0)
            ),
        }
        for key, value in overrides.items():
            setattr(config_mod, key, value)
        for dirname in ("TEMP_DIR", "TEMP_IMAGES_DIR", "DOWNLOADS_DIR", "LOGS_DIR", "CACHE_DIR"):
            try:
                Path(getattr(config_mod, dirname)).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

        modules = {}
        for mod_name in ("image_merger", "image_splitter", "ocr_processor", "text_translator", "image_processor", "image_classifier"):
            mod = importlib.import_module(mod_name)
            for key, value in overrides.items():
                if hasattr(mod, key):
                    setattr(mod, key, value)
            modules[mod_name] = mod
        return {
            "ImageMerger": modules["image_merger"].ImageMerger,
            "ImageSplitter": modules["image_splitter"].ImageSplitter,
            "OCRProcessor": modules["ocr_processor"].OCRProcessor,
            "TextTranslator": modules["text_translator"].TextTranslator,
            "ImageProcessor": modules["image_processor"].ImageProcessor,
            "image_classifier": modules["image_classifier"].image_classifier,
        }

    def process_urls(
        self,
        product: Product,
        urls: List[str],
        should_cancel=None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, ImageProcessResult]:
        results: Dict[str, ImageProcessResult] = {}
        consult_raw: Dict[str, List[str]] = {}
        consult_ran: set = set()

        def _note_consult_ocr(url: str, ocr_results: Any) -> None:
            from app.services.consult_image_text import ocr_items_to_lines

            key = normalize_image_url(url)
            if not key:
                return
            consult_ran.add(key)
            consult_raw.setdefault(key, []).extend(ocr_items_to_lines(ocr_results))

        merger = self.ImageMerger()
        splitter = self.ImageSplitter()
        ocr = self.OCRProcessor()
        translator = self.TextTranslator()
        translator.target_language = self.language
        img_proc = self.ImageProcessor()

        def _note(msg: str) -> None:
            if not progress_cb:
                return
            try:
                progress_cb(msg)
            except Exception:
                logger.debug("imgloc progress_cb failed", exc_info=True)

        batches: Optional[Dict[str, Any]] = None
        try:
            if should_cancel and should_cancel():
                raise ImageLocalizationError("Job đã bị hủy")
            _note(f"tải/ghép {len(urls)} ảnh")
            batches = merger.merge_all_images_in_batches(urls, [], [], 0, self.sheets)
            for url, info in (batches.get("column_mapping") or {}).items():
                status = info.get("status")
                if status == "SKIPPED_188":
                    results[normalize_image_url(url)] = ImageProcessResult(normalize_image_url(url), normalize_image_url(url), "kept", "Ảnh đã ở CDN 188")
                elif status in {"TOO_SMALL", "DOWNLOAD_FAILED"}:
                    msg = "Ảnh quá nhỏ/thumbnail" if status == "TOO_SMALL" else "Tải ảnh lỗi/404"
                    results[normalize_image_url(url)] = ImageProcessResult(normalize_image_url(url), None, "deleted", msg)

            if should_cancel and should_cancel():
                raise ImageLocalizationError("Job đã bị hủy")

            all_ocr: Dict[int, List[Any]] = {}
            batch_list = list(batches.get("batches") or [])
            for bi, batch in enumerate(batch_list):
                if should_cancel and should_cancel():
                    raise ImageLocalizationError("Job đã bị hủy")
                _note(f"OCR lô {bi + 1}/{len(batch_list)}")
                with open(batch["merged_path"], "rb") as f:
                    all_ocr[batch["batch_index"]] = self._normalize_ocr(ocr.process_image(f.read()))

            split_results = splitter.process_all_batches(batches, all_ocr)
            handled_size_laundry = self._localize_size_laundry_originals(
                product,
                translator,
                img_proc,
                split_results,
                results,
                _note_consult_ocr,
            )
            split_buffer: Dict[str, Dict[str, Any]] = {}
            split_items = list(split_results.items())
            n_parts = len(split_items)

            for part_i, (part_url, data) in enumerate(split_items):
                if should_cancel and should_cancel():
                    raise ImageLocalizationError("Job đã bị hủy")
                if part_i == 0 or (part_i + 1) % 2 == 0 or part_i + 1 == n_parts:
                    _note(f"xử lý phần ảnh {part_i + 1}/{n_parts or 1}")
                orig_url = normalize_image_url(data.get("original_url") or part_url)
                if orig_url in handled_size_laundry:
                    continue
                if orig_url in results and results[orig_url].status == "deleted":
                    continue
                _note_consult_ocr(orig_url, data.get("ocr_results"))
                is_split = bool(data.get("is_split_part"))
                if is_split and orig_url not in split_buffer:
                    split_buffer[orig_url] = {
                        "parts": {},
                        "orig_shapes": {},
                        "part_trail": [],
                        "total_parts": int(data.get("total_parts") or 1),
                        "modified": False,
                        "deleted": False,
                        "delete_message": None,
                        "filename": (data.get("filename") or "image.jpg").split("_part")[0],
                    }

                if is_split:
                    buf = split_buffer[orig_url]
                    pi = int(data.get("part_index") or 0)
                    raw = data.get("image_data")
                    if raw is not None and getattr(raw, "shape", None) is not None:
                        buf["orig_shapes"][pi] = (int(raw.shape[0]), int(raw.shape[1]))

                outcome = self._process_image_part(data, translator, img_proc, product=product)
                action, final_image, message = outcome.action, outcome.image, outcome.message
                if outcome.final_url:
                    results[orig_url] = ImageProcessResult(
                        orig_url,
                        None if outcome.action == "deleted" else outcome.final_url,
                        "deleted" if outcome.action == "deleted" else "processed",
                        outcome.message,
                        detail=outcome.detail,
                    )
                    if is_split:
                        split_buffer.pop(orig_url, None)
                    continue
                if is_split:
                    buf = split_buffer[orig_url]
                    if action == "deleted":
                        buf["deleted"] = True
                        if not buf.get("delete_message") and message:
                            buf["delete_message"] = (
                                f"Phần {int(data.get('part_index') or 0) + 1}/{int(data.get('total_parts') or 1)}: {message}"
                            )
                    elif not buf["deleted"]:
                        pi = int(data.get("part_index") or 0)
                        tp = int(data.get("total_parts") or 1)
                        buf["parts"][pi] = final_image
                        if action == "processed":
                            buf["modified"] = True
                        trail = buf.setdefault("part_trail", [])
                        trail.append(
                            {
                                "part_index": pi,
                                "total_parts": tp,
                                "action": action,
                                "method": _split_part_method(action, message),
                                "message": (message or "")[:500],
                            }
                        )
                else:
                    results[orig_url] = self._result_from_part(
                        product,
                        orig_url,
                        data.get("filename") or "image.jpg",
                        outcome,
                    )

            for orig_url, info in split_buffer.items():
                if info["deleted"]:
                    detail = info.get("delete_message") or ""
                    msg = (
                        detail
                        if detail
                        else "Một phần ảnh dài bị yêu cầu xóa (không có message chi tiết — xem log pipeline)."
                    )
                    results[orig_url] = ImageProcessResult(orig_url, None, "deleted", msg)
                    continue
                if not info["modified"]:
                    results[orig_url] = ImageProcessResult(orig_url, orig_url, "kept", "Ảnh dài không cần xử lý")
                    continue
                parts = info["parts"]
                if len(parts) != info["total_parts"]:
                    results[orig_url] = ImageProcessResult(orig_url, orig_url, "kept", "Thiếu phần ảnh sau split, giữ ảnh gốc")
                    continue
                try:
                    orig_shapes = info.get("orig_shapes") or {}
                    total_p = info["total_parts"]
                    if len(orig_shapes) == total_p and all(i in orig_shapes for i in range(total_p)):
                        merged = _merge_localized_split_parts_with_grid(parts, total_p, orig_shapes)
                    else:
                        merged = _vstack_localized_split_parts(parts, total_p)
                except Exception as exc:
                    logger.warning("Ghép split lỗi (%s), giữ ảnh gốc: %s", orig_url, exc)
                    results[orig_url] = ImageProcessResult(orig_url, orig_url, "kept", f"Ghép phần ảnh lỗi: {exc}")
                    continue
                final_bytes = _encode_image_bytes(
                    apply_brand_logo_top_right_bgr(merged),
                    info["filename"] + ".jpg",
                )
                final_url = self._upload_bytes(product, final_bytes, info["filename"] + ".jpg")
                trail = sorted(
                    info.get("part_trail") or [],
                    key=lambda x: int(x.get("part_index", 0)),
                )
                short_vi, long_vi = _split_merge_detail_vi(trail)
                msg = "Đã split, xử lý và ghép lại ảnh dài. " + short_vi + " — " + long_vi
                detail = {"split_parts": trail, "split_detail_vi": long_vi}
                results[orig_url] = ImageProcessResult(
                    orig_url, final_url, "processed", msg, detail=detail
                )

            for url in urls:
                normalized = normalize_image_url(url)
                results.setdefault(normalized, ImageProcessResult(normalized, normalized, "kept", "Không cần xử lý"))
            for url in consult_ran:
                res = results.get(url)
                if res is not None and res.consult_ocr_texts is None:
                    res.consult_ocr_texts = list(consult_raw.get(url) or [])
            return results
        finally:
            cleanup_merge_batch_files(batches)

    def process_single_image(
        self,
        product: Product,
        url: str,
        image_bytes: bytes,
        filename: str,
    ) -> ImageProcessResult:
        """Một URL: OCR rồi local hoặc GPT Image. Bật AI thì mọi ảnh còn lại đi GPT."""
        from app.services.consult_image_text import ocr_items_to_lines

        normalized = normalize_image_url(url)
        translator = self.TextTranslator()
        translator.target_language = self.language
        img_proc = self.ImageProcessor()
        ocr = self.OCRProcessor()
        consult_lines: Optional[List[str]] = None
        try:
            norm_ocr = self._normalize_ocr(ocr.process_image(image_bytes))
            consult_lines = ocr_items_to_lines(norm_ocr)
        except Exception as exc:
            if is_vision_service_pause(exc):
                raise
            logger.warning("Fallback từng ảnh: OCR lỗi %s (%s)", normalized, exc)
            return ImageProcessResult(normalized, normalized, "error", f"OCR lỗi: {exc}")

        def _with_consult(res: ImageProcessResult) -> ImageProcessResult:
            res.consult_ocr_texts = consult_lines
            return res

        try:
            image = self._decode_image_bytes(image_bytes)
        except Exception as exc:
            return _with_consult(ImageProcessResult(normalized, normalized, "error", f"Decode ảnh lỗi: {exc}"))
        data = {
            "image_data": image,
            "ocr_results": norm_ocr,
            "original_url": normalized,
            "filename": filename,
            "is_split_part": False,
        }
        try:
            outcome = self._process_image_part(data, translator, img_proc, product=product)
        except Exception as exc:
            _raise_if_fatal_dependency(exc)
            logger.exception("Fallback từng ảnh: xử lý nội bộ lỗi %s", normalized)
            return _with_consult(ImageProcessResult(normalized, normalized, "error", str(exc)))
        return _with_consult(self._result_from_part(product, normalized, filename, outcome))

    def _result_from_part(
        self,
        product: Product,
        orig_url: str,
        filename: str,
        outcome: PartProcessOutcome,
    ) -> ImageProcessResult:
        if outcome.action == "deleted":
            return ImageProcessResult(orig_url, None, "deleted", outcome.message, detail=outcome.detail)
        if outcome.final_url:
            return ImageProcessResult(
                orig_url, outcome.final_url, "processed", outcome.message, detail=outcome.detail
            )
        if outcome.action == "processed" and outcome.image is not None:
            final_bytes = _encode_image_bytes(apply_brand_logo_top_right_bgr(outcome.image), filename)
            final_url = self._upload_bytes(product, final_bytes, filename)
            self._save_sheet_if_needed(product, outcome.detail, final_url)
            return ImageProcessResult(orig_url, final_url, "processed", outcome.message, detail=outcome.detail)
        return ImageProcessResult(orig_url, orig_url, "kept", outcome.message, detail=outcome.detail)

    def _wrap_local(self, local_res: Tuple[str, Any, str]) -> PartProcessOutcome:
        return PartProcessOutcome(local_res[0], local_res[1], local_res[2] or "")

    def _library_poster_outcome(self, kinds: List[str], *, apparel: bool = False) -> Optional[PartProcessOutcome]:
        if self.dry_run:
            return None
        if not apparel and not self.allows_ai_image_models:
            return None
        if not kinds or not self.poster_shop_norm or not self.poster_cat2_slug:
            return None
        stored = lookup_stored_sheets(
            self.poster_shop_norm,
            self.poster_cat2_slug,
            render_version=APPAREL_SHEET_RENDER_VERSION if apparel else None,
        )
        hit = resolve_stored_image_loc_sheet(kinds, stored)
        if not hit:
            return None
        return PartProcessOutcome(
            "processed",
            None,
            "Dùng ảnh size/giặt/thông số đã lưu cho cùng shop Trung Quốc và danh mục cấp 2",
            final_url=hit,
            detail={
                "library_poster": True,
                "library_hit": True,
                "sheet_kinds": list(kinds),
                "apparel_sheet": apparel,
            },
        )

    def _save_sheet_if_needed(self, product: Product, detail: Optional[Dict[str, Any]], final_url: str) -> None:
        info = detail or {}
        apparel = bool(info.get("apparel_sheet"))
        if self.dry_run or not final_url:
            return
        if self.apparel_sheets and not apparel:
            return
        if not self.allows_ai_image_models and not apparel:
            return
        kinds = list(info.get("sheet_kinds") or [])
        if not kinds or not self.poster_shop_norm or not self.poster_cat2_slug:
            return
        save_sheet_kinds(
            self.poster_shop_norm,
            self.poster_cat2_slug,
            kinds,
            final_url,
            getattr(product, "product_id", None),
            render_version=APPAREL_SHEET_RENDER_VERSION if apparel else None,
        )

    def _localize_size_laundry_originals(
        self,
        product: Product,
        translator: Any,
        img_proc: Any,
        split_results: Dict[str, Any],
        results: Dict[str, ImageProcessResult],
        note_consult,
    ) -> set:
        """Ảnh size/giặt xử lý cả khung (trước khi vẽ từng mảnh split). Poster đủ điều kiện được dịch trước để các ảnh cùng SP dùng kho."""
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for data in split_results.values():
            if not isinstance(data, dict):
                continue
            orig = normalize_image_url(data.get("original_url") or "")
            if not orig:
                continue
            grouped.setdefault(orig, []).append(data)

        candidates = []
        for orig, parts in grouped.items():
            if orig in results and results[orig].status == "deleted":
                continue
            ocr = self._ocr_blocks_on_full_image(parts)
            flags = translator.size_laundry_flags(ocr)
            if not flags.is_size_or_laundry and not apparel_sheet_kinds(ocr):
                continue
            candidates.append((0 if flags.comprehensive else 1, orig, parts, ocr, flags))
        candidates.sort(key=lambda item: (item[0], item[1]))

        handled = set()
        for _rank, orig, parts, ocr, _flags in candidates:
            try:
                image = self._full_image_array(parts)
                if image is None:
                    continue
                filename = str((parts[0].get("filename") or "image.jpg")).split("_part")[0] or "image.jpg"
                data = {
                    "image_data": image,
                    "ocr_results": ocr,
                    "original_url": orig,
                    "filename": filename,
                    "is_split_part": False,
                }
                outcome = self._process_image_part(data, translator, img_proc, product=product)
                results[orig] = self._result_from_part(product, orig, filename, outcome)
                note_consult(orig, ocr)
                handled.add(orig)
            except Exception as exc:
                _raise_if_fatal_dependency(exc)
                logger.warning("Ảnh size/giặt %s xử lý cả khung lỗi, đưa về từng phần: %s", orig[:120], exc)
        return handled

    @staticmethod
    def _ocr_blocks_on_full_image(parts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        blocks: List[Dict[str, Any]] = []
        for part in parts:
            yoff = int(part.get("y_offset") or 0) if part.get("is_split_part") else 0
            for item in part.get("ocr_results") or []:
                if isinstance(item, dict):
                    text = item.get("text", "")
                    bbox = item.get("bbox") or []
                else:
                    text = item[0] if item else ""
                    bbox = item[1] if len(item) > 1 else []
                if bbox and len(bbox) >= 4:
                    try:
                        x1, y1, x2, y2 = [int(float(v)) for v in list(bbox)[:4]]
                        bbox = [x1, y1 + yoff, x2, y2 + yoff]
                    except Exception:
                        bbox = []
                blocks.append({"text": text, "bbox": bbox})
        return blocks

    @staticmethod
    def _full_image_array(parts: List[Dict[str, Any]]) -> Any:
        import cv2
        import numpy as np

        if len(parts) == 1 and not parts[0].get("is_split_part"):
            return parts[0].get("image_data")
        path = next((p.get("original_path") for p in parts if p.get("original_path")), None)
        if path and os.path.exists(path):
            img = cv2.imread(path)
            if img is not None:
                return img
        ordered = sorted(parts, key=lambda p: int(p.get("part_index") or 0))
        imgs = [p.get("image_data") for p in ordered if p.get("image_data") is not None]
        if not imgs:
            return None
        if len(imgs) == 1:
            return imgs[0]
        width = max(int(im.shape[1]) for im in imgs)
        padded = []
        for im in imgs:
            if int(im.shape[1]) == width:
                padded.append(im)
                continue
            canvas = np.full((int(im.shape[0]), width, im.shape[2]), 255, dtype=im.dtype)
            canvas[:, : int(im.shape[1])] = im
            padded.append(canvas)
        return cv2.vconcat(padded)

    def _process_image_part(
        self,
        data: Dict[str, Any],
        translator: Any,
        img_proc: Any,
        product: Optional[Product] = None,
    ) -> PartProcessOutcome:
        norm_ocr = self._normalize_ocr(data.get("ocr_results") or [])
        cls = self.image_classifier.classify_image(norm_ocr, [], data.get("original_url") or "")
        image = data["image_data"]
        filename = data.get("filename") or "image.jpg"
        if cls.get("type") == "delete":
            return PartProcessOutcome(
                "deleted",
                None,
                f"Xóa theo classifier: {cls.get('details', {}).get('detected_keyword') or 'keyword'}",
            )
        kinds = image_loc_sheet_kinds(norm_ocr)
        strict_sheet_kinds = apparel_sheet_kinds(norm_ocr)
        apparel_kinds = strict_sheet_kinds if self.apparel_sheets else []
        if apparel_kinds and cls.get("type") != "keep":
            # Radio local: lấy kho nếu đã có; chưa có thì ưu tiên Template Vector (0đ AI ảnh), fallback GPT nếu không đạt kiểm định.
            if not self.allows_ai_image_models:
                library = self._library_poster_outcome(apparel_kinds, apparel=True)
                if library is not None:
                    return library
                if template_sheet_renderer_enabled():
                    rendered, tmpl_msg = try_render_sheet_template(image, norm_ocr, self.language)
                    if rendered is not None:
                        return PartProcessOutcome(
                            "processed",
                            rendered,
                            tmpl_msg,
                            detail={
                                "sheet_kinds": apparel_kinds,
                                "apparel_sheet": True,
                                "template_vector": True,
                            },
                        )
            force_gpt = not self.allows_ai_image_models
            detail = {"sheet_kinds": apparel_kinds, "apparel_sheet": True}
            logger.info(
                "%s bảng size/giặt/thông số quần áo: %s",
                "GPT Image" if force_gpt or getattr(self, "gemini_mode", "api") == "openai" else "Gemini",
                (data.get("original_url") or "")[:120],
            )
            try:
                outcome = self._run_gpt_image(
                    data,
                    translator,
                    img_proc,
                    image,
                    filename,
                    norm_ocr,
                    strip_photos=True,
                    engine="gpt" if force_gpt else None,
                )
            except ImageLocalizationGptStopError as exc:
                if _apparel_gpt_stop_halts_job(exc):
                    raise
                logger.warning("Model ảnh bảng size/giặt/thông số quần áo lỗi, giữ ảnh gốc: %s", exc)
                return PartProcessOutcome(
                    "kept",
                    image,
                    f"Model ảnh bảng size/giặt/thông số lỗi, giữ ảnh gốc: {exc}",
                )
            outcome.detail = {**(outcome.detail or {}), **detail}
            return outcome
        if cls.get("type") != "keep" and not self.allows_ai_image_models:
            library = self._library_poster_outcome(kinds)
            if library is not None:
                return library
            if strict_sheet_kinds and template_sheet_renderer_enabled():
                rendered, tmpl_msg = try_render_sheet_template(image, norm_ocr, self.language)
                if rendered is not None:
                    return PartProcessOutcome(
                        "processed",
                        rendered,
                        tmpl_msg,
                        detail={"sheet_kinds": strict_sheet_kinds, "template_vector": True},
                    )
        route = select_localization_engine(
            classification=str(cls.get("type") or ""),
            allows_ai=self.allows_ai_image_models,
            gemini_mode=getattr(self, "gemini_mode", "api") or "api",
            has_size_or_laundry=bool(kinds),
        )
        if route == "keep":
            return PartProcessOutcome("kept", image, "Không có chữ Trung cần xử lý")
        detail = {"sheet_kinds": kinds}
        if route == "ai":
            logger.info(
                "%s mọi ảnh: %s",
                "Gemini" if getattr(self, "gemini_mode", "api") != "openai" else "GPT Image",
                (data.get("original_url") or "")[:120],
            )
            outcome = self._run_gpt_image(
                data, translator, img_proc, image, filename, norm_ocr,
            )
            outcome.detail = {**(outcome.detail or {}), **detail}
            return outcome
        local = self._wrap_local(
            self._process_local(
                data, translator, img_proc, data.get("original_url") or "",
                delete_size_and_laundry=False,
            )
        )
        local.detail = {**(local.detail or {}), **detail}
        return local

    def _erase_return_clusters(self, img_proc: Any, image: Any, ocr_results: List[Any]) -> Any:
        """Cụm có chữ 退 bị xóa khỏi ảnh trước khi GPT dịch. Không dịch cụm đó."""
        for block in self._normalize_ocr(ocr_results):
            if "退" not in block["text"] or len(block["bbox"]) < 4:
                continue
            image = img_proc._erase_strokes_with_local_color(image, tuple(block["bbox"][:4]))
        return image

    def _gpt_edit(
        self,
        image_bytes: bytes,
        filename: str,
        url: str,
        prompt: str,
        quality: Optional[str] = None,
        engine: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        use_gemini = _image_edit_uses_gemini(engine, getattr(self, "gemini_mode", "api") or "api")
        try:
            if use_gemini:
                adapter = getattr(self, "gemini", None)
                if adapter is None or not hasattr(adapter, "process"):
                    raise ImageLocalizationGptStopError("Chưa có Gemini API cho ảnh size/giặt")
                _status, output_bytes, msg = adapter.process(
                    image_bytes, filename, url, prompt=prompt
                )
                fallback = "Gemini đã xử lý ảnh"
            else:
                _status, output_bytes, msg = self.size_laundry_gpt.process(
                    image_bytes, filename, url, prompt=prompt, quality=quality
                )
                fallback = "OpenAI GPT Image đã xử lý ảnh"
        except ImageLocalizationGptStopError:
            raise
        except ImageLocalizationError as exc:
            if exc.__class__.__name__ == "ImageLocalizationError" and str(exc) == "Job đã bị hủy":
                raise
            raise ImageLocalizationGptStopError(str(exc)) from exc
        except Exception as exc:
            _raise_if_fatal_dependency(exc)
            raise ImageLocalizationGptStopError(str(exc)) from exc
        if not output_bytes:
            who = "Gemini" if use_gemini else "GPT Image"
            raise ImageLocalizationGptStopError(f"{who} không trả ảnh")
        return output_bytes, msg or fallback

    def _run_gpt_image(
        self,
        data: Dict[str, Any],
        translator: Any,
        img_proc: Any,
        image: Any,
        filename: str,
        blocks: List[Dict[str, Any]],
        strip_photos: bool = False,
        engine: Optional[str] = None,
    ) -> PartProcessOutcome:
        """GPT Image, rồi hậu kiểm. Chữ Trung còn sót thì vẽ local và nhận ảnh. Chỉ mực loang mới tạo lại."""
        url = data.get("original_url") or ""
        prompt = language_prompt(
            self.language,
            remove_model=has_size_table_context(blocks) and not strip_photos,
            strip_photos=strip_photos,
        )
        regen_limit = image_loc_gpt_verify_attempts()
        sheet_quality = (
            SIZE_LAUNDRY_GPT_QUALITY
            if strip_photos or image_loc_sheet_kinds(blocks)
            else None
        )
        original_bytes = _encode_image_bytes(image, filename)
        output_bytes, message = self._gpt_edit(
            original_bytes, filename, url, prompt, quality=sheet_quality, engine=engine
        )
        current = self._decode_image_bytes(output_bytes)
        regen = 0
        while True:
            review_bytes = _encode_image_bytes(current, filename)
            bleed = detect_ink_bleed(review_bytes)
            if bleed.get("bleed"):
                regen += 1
                where = str(bleed.get("where") or "")
                if regen > regen_limit:
                    problem = localized_image_problem(bleed=True, where=where, chinese=[])
                    raise ImageLocalizationGptStopError(
                        f"Mực loang vẫn còn sau {regen_limit} lần tạo lại — {problem}"
                    )
                again_bytes, again_msg = self._gpt_edit(
                    original_bytes, filename, url, prompt, quality=sheet_quality, engine=engine
                )
                current = self._decode_image_bytes(again_bytes)
                message = f"{again_msg} (tạo lại lần {regen} vì mực loang)"
                continue
            try:
                post_ocr = self._normalize_ocr(self.OCRProcessor().process_image(review_bytes))
            except Exception as exc:
                _raise_if_fatal_dependency(exc)
                raise ImageLocalizationGptStopError(str(exc)) from exc
            chinese_blocks = chinese_blocks_to_redraw(post_ocr)
            chinese = remaining_chinese_on_localized_image([block["text"] for block in chinese_blocks])
            if chinese:
                loc = self._process_local(
                    {"image_data": current, "ocr_results": chinese_blocks},
                    translator,
                    img_proc,
                    url,
                    delete_size_and_laundry=False,
                )
                if loc[0] == "processed" and loc[1] is not None:
                    current = loc[1]
                    message = f"{message} + DeepSeek vẽ chữ Trung còn sót"
                else:
                    message = f"{message} + còn chữ Trung, giữ ảnh GPT"
            use_gemini = _image_edit_uses_gemini(engine, getattr(self, "gemini_mode", "api") or "api")
            return PartProcessOutcome(
                "processed",
                current,
                message,
                detail={
                    "gpt_image": not use_gemini,
                    "gemini_image": use_gemini,
                    "image_engine": "gemini" if use_gemini else "gpt",
                    "local_chinese_redraw": bool(chinese),
                },
            )

    def _run_gemini_image_edit(
        self,
        data: Dict[str, Any],
        translator: Any,
        img_proc: Any,
        image: Any,
        filename: str,
    ) -> Tuple[str, Any, str]:
        """Gọi Gemini hoặc GPT Image (adapter); tái sử dụng cho classifier gemini và leo thang sau overlap local."""
        url = data.get("original_url") or ""
        norm_ocr = self._normalize_ocr(data.get("ocr_results") or [])
        preserve_rich = (
            self.use_gemini_api_for_rich_images
            and translator.has_size_or_laundry_context(norm_ocr)
        )
        if not self.allows_ai_image_models:
            return "kept", image, "Không gọi Gemini/GPT (chưa chỉ định AI ảnh)"
        fail_suffix = ""
        try:
            status, output_bytes, msg = self.gemini.process(
                _encode_image_bytes(image, filename), filename, url
            )
            if status == "deleted":
                if preserve_rich:
                    return (
                        "kept",
                        image,
                        f"Giữ ảnh bảng size/giặt tẩy (Gemini API báo xóa): {msg}",
                    )
                return "deleted", None, msg
            if output_bytes:
                processed = self._decode_image_bytes(output_bytes)
                post_ocr = self._post_check_ocr(output_bytes)
                if _has_chinese_text_blocks(post_ocr):
                    loc = self._process_local(
                        {"image_data": processed, "ocr_results": post_ocr},
                        translator,
                        img_proc,
                        url,
                        delete_size_and_laundry=False,
                    )
                    if loc[0] == "processed":
                        return loc
                return "processed", processed, msg
            fail_suffix = " (không nhận được bytes ảnh từ model; kiểm tra chế độ API/OpenAI và quota)"
        except Exception as exc:
            _raise_if_fatal_dependency(exc)
            if is_vision_service_pause(exc):
                raise
            logger.warning("Gemini/GPT ảnh lỗi: %s", exc)
            fail_suffix = f" — {exc}"
        if preserve_rich:
            return (
                "kept",
                image,
                f"Gemini API không xử lý được — giữ ảnh bảng size/giặt tẩy{fail_suffix}",
            )
        return "kept", image, f"Gemini/GPT không tạo ảnh dùng được{fail_suffix}"

    def _process_local(
        self,
        data: Dict[str, Any],
        translator: Any,
        img_proc: Any,
        url: str,
        *,
        delete_size_and_laundry: bool = True,
    ) -> Tuple[str, Any, str]:
        valid_ocr = []
        for item in self._normalize_ocr(data.get("ocr_results") or []):
            bbox = item.get("bbox") or []
            if len(bbox) >= 4:
                valid_ocr.append({"text": item.get("text", ""), "bbox": [int(x) for x in bbox[:4]]})
        translated = translator.classify_and_process_blocks(
            valid_ocr, url, delete_size_and_laundry=delete_size_and_laundry
        )
        if translated is None:
            return "deleted", None, "Xóa theo keyword cấm trong local translator"
        if not translated:
            return "kept", data["image_data"], "Không có block local cần xử lý"
        processed_blocks, ignore_blocks = translated
        max_ratio = 0.0
        try:
            _, max_ratio = img_proc.check_processed_overlap(
                processed_blocks,
                data["image_data"].shape[1],
                data["image_data"].shape[0],
                0.01,
            )
            abort_th = getattr(settings, "IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD", None)
            if abort_th is not None and max_ratio > float(abort_th):
                return (
                    "kept",
                    data["image_data"],
                    f"Local overlap cao ({max_ratio:.0%} > {float(abort_th):.0%}), giữ ảnh gốc — "
                    "tắt IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD hoặc tăng ngưỡng nếu muốn vẫn vẽ.",
                )
            if max_ratio > 0.01 and abort_th is None:
                logger.info(
                    "Local: overlap bbox ước lượng tối đa %.1f%% — vẫn vẽ (không đặt IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD)",
                    max_ratio * 100,
                )
        except Exception:
            pass
        # Không dán watermark vào từng mảnh cắt; apply_brand_logo_top_right_bgr sẽ dán ĐÚNG 1 LẦN lên ảnh ghép hoàn chỉnh.
        final = img_proc.process_image_with_text(
            data["image_data"],
            processed_blocks,
            ignore_blocks,
            apply_watermark=False,
        )
        if final is not None:
            msg = "Đã xử lý local OCR + DeepSeek + vẽ lại chữ"
            if max_ratio > 0.01:
                msg += (
                    f" — các khối chữ dự kiến đè nhau ~{max_ratio:.0%} "
                    "(đã vẽ theo thứ tự inpaint; để giữ ảnh gốc khi đè nặng hãy đặt IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD)."
                )
            return "processed", final, msg
        return "kept", data["image_data"], "Local không tạo ảnh kết quả"

    def _post_check_ocr(self, image_bytes: bytes) -> List[Dict[str, Any]]:
        try:
            return self._normalize_ocr(self.OCRProcessor().process_image(image_bytes))
        except Exception as exc:
            if is_vision_service_pause(exc):
                raise
            logger.warning("Hậu kiểm OCR lỗi: %s", exc)
            return []

    @staticmethod
    def _normalize_ocr(ocr_results: List[Any]) -> List[Dict[str, Any]]:
        normalized = []
        for item in ocr_results or []:
            if isinstance(item, dict):
                text = str(item.get("text", ""))
                bbox = item.get("bbox", [])
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                text = str(item[0])
                bbox = item[1]
            else:
                continue
            try:
                bbox_list = [int(float(x)) for x in list(bbox)[:4]]
            except Exception:
                bbox_list = []
            normalized.append({"text": text, "bbox": bbox_list})
        return normalized

    @staticmethod
    def _decode_image_bytes(image_bytes: bytes) -> Any:
        import cv2
        import numpy as np

        arr = np.frombuffer(image_bytes, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            raise ImageLocalizationError("Không decode được ảnh Gemini trả về")
        return img

    def _upload_bytes(self, product: Product, image_bytes: bytes, filename: str) -> str:
        ext = ".jpg"
        digest = hashlib.sha1(image_bytes).hexdigest()[:12]
        safe_code = re.sub(r"[^a-zA-Z0-9_-]+", "-", product.product_id or product.code or "product").strip("-") or "product"
        remote_name = f"{safe_code}-{self.language}-{int(time.time())}-{digest}{ext}"
        prefix = settings.BUNNY_UPLOAD_PATH_PREFIX.strip("/") or "site"
        remote_path = f"{prefix}/localized-images/{safe_code}/{remote_name}"
        zone = settings.BUNNY_STORAGE_ZONE_NAME
        key = settings.BUNNY_STORAGE_ACCESS_KEY
        if not zone or not key:
            raise ImageLocalizationError("Thiếu BUNNY_STORAGE_ZONE_NAME hoặc BUNNY_STORAGE_ACCESS_KEY")
        res = requests.put(
            f"https://storage.bunnycdn.com/{zone}/{remote_path}",
            headers={"AccessKey": key, "Content-Type": "application/octet-stream"},
            data=image_bytes,
            timeout=60,
        )
        if res.status_code not in (200, 201, 409):
            raise ImageLocalizationError(f"Upload Bunny lỗi {res.status_code}: {res.text[:200]}")
        return f"{settings.BUNNY_CDN_PUBLIC_BASE.rstrip('/')}/{remote_path}"


class ProductImageLocalizationService:
    def __init__(
        self,
        language: str = "vi",
        force: bool = False,
        dry_run: bool = False,
        gemini_mode: Optional[str] = None,
        gemini_image_model: Optional[str] = None,
        gemini_image_size: Optional[str] = None,
        openai_image_model: Optional[str] = None,
        openai_image_quality: Optional[str] = None,
        openai_image_size: Optional[str] = None,
        inference_tier: Optional[str] = None,
        allow_ai_image_models: Optional[bool] = None,
    ):
        self.language = language or "vi"
        self.force = force
        self.dry_run = dry_run
        self.allow_ai_image_models_override = allow_ai_image_models
        self._apparel_sheets = False
        gm = (gemini_mode or getattr(settings, "IMAGE_LOCALIZATION_GEMINI_MODE", "api") or "api").strip().lower()
        if gm == "web":
            logger.warning("gemini_mode=web không còn hỗ trợ — job dùng Gemini API.")
            gm = "api"
        self.gemini_mode = gm if gm in ("api", "openai") else "api"
        self.session = requests.Session()
        self.inference_tier = "standard"  # Chỉ pipeline chất lượng đầy đủ; flex không còn dùng trong adapter.
        self.gemini = build_gemini_image_adapter(
            self.language,
            self.gemini_mode,
            gemini_image_model=gemini_image_model,
            gemini_image_size=gemini_image_size,
            openai_image_model=openai_image_model,
            openai_image_quality=openai_image_quality,
            openai_image_size=openai_image_size,
            inference_tier=self.inference_tier,
        )
        self._abort_requested = False

    def close(self) -> None:
        self.gemini.close()

    def force_abort(self) -> None:
        """Hủy ngay: đóng HTTP session + adapter AI ảnh đang xử lý SP dở."""
        self._abort_requested = True
        try:
            self.session.close()
        except Exception:
            pass
        try:
            gem = self.gemini
            if hasattr(gem, "force_abort"):
                gem.force_abort()
            else:
                gem.close()
        except Exception:
            pass

    def _abort_if_requested(self, should_cancel=None) -> None:
        if getattr(self, "_abort_requested", False):
            raise ImageLocalizationError("Job đã bị hủy")
        if should_cancel and should_cancel():
            raise ImageLocalizationError("Job đã bị hủy")

    def _allows_ai_image(self, product: Product) -> bool:
        return resolve_allows_ai_image_models(product, job_override=self.allow_ai_image_models_override)

    def _legacy_pipeline(self, allow_ai: bool) -> LegacyImageLocalizationPipeline:
        return LegacyImageLocalizationPipeline(
            self.language,
            self.gemini,
            allows_ai_image_models=allow_ai,
            gemini_mode=self.gemini_mode,
            poster_shop_norm=getattr(self, "_poster_shop_norm", "") or "",
            poster_cat2_slug=getattr(self, "_poster_cat2_slug", "") or "",
            apparel_sheets=bool(getattr(self, "_apparel_sheets", False)),
            dry_run=self.dry_run,
        )

    def _claim_product_for_processing(self, db: Session, product: Product) -> bool:
        status_filter = (
            Product.image_localization_status.is_(None)
            | (Product.image_localization_status != "processing")
        )
        if not self.force:
            status_filter = (
                Product.image_localization_status.is_(None)
                | (Product.image_localization_status.in_(["", "pending", "failed"]))
            )

        claimed = (
            db.query(Product)
            .filter(Product.id == product.id)
            .filter(status_filter)
            .update(
                {
                    Product.image_localization_status: "processing",
                    Product.image_localization_language: self.language,
                    Product.image_localization_error: None,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if not claimed:
            db.refresh(product)
            return False
        db.refresh(product)
        return True

    def _persist_product_fields(self, product_pk: int, apply_fn: Callable[[Product], None]) -> None:
        def write(db: Session) -> None:
            fresh = db.query(Product).filter(Product.id == product_pk).first()
            if fresh is None:
                raise ImageLocalizationError(f"Sản phẩm id={product_pk} không còn trong DB")
            apply_fn(fresh)

        run_db_write(SessionLocal, write)

    def process_product(
        self,
        db: Session,
        product: Product,
        should_cancel=None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        self._should_cancel = should_cancel
        self._abort_if_requested(should_cancel)

        from app.services.consult_image_text import image_counterfeit_risk

        if image_counterfeit_risk(getattr(product, "consult_image_text", None)):
            return {
                "status": "skipped",
                "processed_images": 0,
                "message": "Nghi hàng giả. Không bản địa hóa.",
            }

        if not self._claim_product_for_processing(db, product):
            current_status = (product.image_localization_status or "").strip() or "pending"
            msg = (
                "Bỏ qua vì sản phẩm đang được job bản địa hóa khác xử lý."
                if current_status == "processing"
                else f"Bỏ qua vì trạng thái hiện tại là {current_status}."
            )
            return {"status": "skipped", "processed_images": 0, "message": msg}

        product_pk = product.id
        from app.services.listing_facet_cache import snapshot_product_for_facet_refresh

        product_facet_snapshot = snapshot_product_for_facet_refresh(product)
        poster_shop, poster_cat2 = resolve_poster_key(db, product)
        self._poster_shop_norm = poster_shop
        self._poster_cat2_slug = poster_cat2
        self._apparel_sheets = product_uses_apparel_size_laundry(db, product)
        # Trả connection về pool trước bước xử lý ảnh lâu — tránh SSL idle timeout khi commit.
        preload_product_for_offline_use(product)
        release_db_session(db, detach_objects=(product,))

        refs = self._collect_refs(product)
        unique_urls = []
        seen = set()
        for ref in refs:
            u = normalize_image_url(ref.url)
            if not u or u in seen or u == "DELETED":
                continue
            seen.add(u)
            unique_urls.append(u)

        if not unique_urls:
            skip_msg = "Sản phẩm không có URL ảnh ở O/P/Q/T"

            def _apply_skipped(fresh: Product) -> None:
                fresh.image_localization_status = "skipped"
                fresh.image_localization_language = self.language
                fresh.image_localization_error = skip_msg

            self._persist_product_fields(product_pk, _apply_skipped)
            return {"status": "skipped", "processed_images": 0, "message": skip_msg}

        limit = max(0, int(getattr(settings, "IMAGE_LOCALIZATION_MAX_IMAGES_PER_PRODUCT", 80) or 80))
        if limit:
            unique_urls = unique_urls[:limit]

        results: Dict[str, ImageProcessResult] = {}
        if settings.IMAGE_LOCALIZATION_FULL_PIPELINE_ENABLED and LegacyImageLocalizationPipeline.available():
            allow_ai = self._allows_ai_image(product)
            try:
                results = self._legacy_pipeline(allow_ai).process_urls(
                    product,
                    unique_urls,
                    should_cancel=should_cancel,
                    progress_cb=progress_cb,
                )
            except Exception as exc:
                _raise_if_fatal_dependency(exc)
                logger.exception(
                    "Full pipeline lỗi (%s), fallback từng ảnh (Gemini/GPT chỉ khi có chỉ định AI) cho %s",
                    exc,
                    product.product_id,
                )
                fallback_pl = self._legacy_pipeline(allow_ai)
                results = {}
                n_urls = len(unique_urls)
                for ui, url in enumerate(unique_urls):
                    if should_cancel and should_cancel():
                        raise ImageLocalizationError("Job đã bị hủy")
                    if progress_cb:
                        try:
                            progress_cb(f"ảnh {ui + 1}/{n_urls} (fallback)")
                        except Exception:
                            pass
                    if not self.force and is_188_cdn_url(url):
                        results[url] = ImageProcessResult(url, url, "kept", "Ảnh đã ở CDN 188")
                        continue
                    try:
                        image_bytes, filename = self._download(url)
                        results[url] = fallback_pl.process_single_image(product, url, image_bytes, filename)
                    except Exception as exc2:
                        _raise_if_fatal_dependency(exc2)
                        logger.exception("Lỗi bản địa hóa ảnh %s cho product %s", url, product.product_id)
                        results[url] = ImageProcessResult(url, url, "error", str(exc2))
        else:
            n_urls = len(unique_urls)
            for ui, url in enumerate(unique_urls):
                if should_cancel and should_cancel():
                    raise ImageLocalizationError("Job đã bị hủy")
                if progress_cb:
                    try:
                        progress_cb(f"ảnh {ui + 1}/{n_urls}")
                    except Exception:
                        pass
                if not self.force and is_188_cdn_url(url):
                    results[url] = ImageProcessResult(url, url, "kept", "Ảnh đã ở CDN 188")
                    continue
                try:
                    results[url] = self._process_one(product, url)
                except Exception as exc:
                    _raise_if_fatal_dependency(exc)
                    logger.exception("Lỗi bản địa hóa ảnh %s cho product %s", url, product.product_id)
                    results[url] = ImageProcessResult(url, url, "error", str(exc))

        failed = [r for r in results.values() if r.status == "error"]
        changed = [r for r in results.values() if r.final_url and r.final_url != r.original_url]
        consult_updates: Dict[str, List[Dict[str, str]]] = {}
        if not self.dry_run:
            try:
                from app.services.consult_image_text import consult_updates_from_results

                consult_updates = consult_updates_from_results(results)
            except Exception:
                logger.exception("Không gom được chữ OCR tư vấn cho %s", product.product_id)
                consult_updates = {}

        if failed and not changed:
            self._abort_if_requested(should_cancel)
            fail_msg = failed[0].message[:2000]

            def _apply_failed(fresh: Product) -> None:
                fresh.image_localization_status = "failed"
                fresh.image_localization_language = self.language
                fresh.image_localization_error = fail_msg
                if consult_updates:
                    from app.services.consult_image_text import merge_consult_image_text

                    fresh.consult_image_text = merge_consult_image_text(
                        fresh.consult_image_text,
                        consult_updates,
                    )

            self._persist_product_fields(product_pk, _apply_failed)
            return {"status": "failed", "processed_images": 0, "message": fail_msg}

        if not self.dry_run:
            self._abort_if_requested(should_cancel)
            partial_err = failed[0].message[:2000] if failed else None
            localized_at = datetime.now(timezone.utc)

            post_localization_action: List[str] = []

            def _apply_localized(fresh: Product) -> None:
                self._apply_results(fresh, results)
                self._stash_originals(fresh, refs, results)
                if consult_updates:
                    from app.services.consult_image_text import merge_consult_image_text

                    fresh.consult_image_text = merge_consult_image_text(
                        fresh.consult_image_text,
                        consult_updates,
                    )
                fresh.image_localization_status = "localized"
                fresh.image_localization_language = self.language
                fresh.image_localized_at = localized_at
                fresh.image_localization_error = partial_err
                from sqlalchemy.orm import object_session

                from app.services.product_image_visibility import (
                    delete_product_if_no_variant_or_images,
                )

                sess = object_session(fresh)
                if sess is not None:
                    post_localization_action.append(
                        delete_product_if_no_variant_or_images(
                            sess,
                            fresh,
                            reason="sau bản địa hóa (Variant/ảnh rỗng)",
                        )
                    )

            self._persist_product_fields(product_pk, _apply_localized)

            if post_localization_action and post_localization_action[0] == "deleted":
                try:
                    from app.services.listing_facet_cache import refresh_caches_after_product_change

                    refresh_caches_after_product_change(SessionLocal(), product_facet_snapshot)
                except Exception:
                    pass
                return {
                    "status": "deleted",
                    "processed_images": len(changed),
                    "failed_images": len(failed),
                    "message": (
                        f"Đã cập nhật {len(changed)} ảnh nhưng SP bị xóa vì Variant/ảnh rỗng sau bản địa hóa"
                        + (f", lỗi {len(failed)} ảnh" if failed else "")
                    ),
                }

        return {
            "status": "localized",
            "processed_images": len(changed),
            "failed_images": len(failed),
            "message": f"Đã cập nhật {len(changed)} ảnh" + (f", lỗi {len(failed)} ảnh" if failed else ""),
        }

    def _process_one(self, product: Product, url: str) -> ImageProcessResult:
        if LegacyImageLocalizationPipeline.available():
            image_bytes, filename = self._download(url)
            return self._legacy_pipeline(self._allows_ai_image(product)).process_single_image(
                product, url, image_bytes, filename
            )
        return ImageProcessResult(
            url,
            url,
            "kept",
            "Không có pipeline OCR/DeepSeek để dịch ảnh local.",
        )

    def _download(self, url: str) -> Tuple[bytes, str]:
        normalized = normalize_image_url(url)
        headers = {"User-Agent": getattr(settings, "IMPORT_1688_USER_AGENT", "Mozilla/5.0")}
        res = self.session.get(normalized, headers=headers, timeout=45)
        res.raise_for_status()
        content_type = (res.headers.get("content-type") or "").lower()
        if "image" not in content_type and not re.search(r"\.(jpe?g|png|webp|gif)(?:$|\?)", normalized, re.I):
            raise ImageLocalizationError(f"URL không phải ảnh: {normalized}")
        parsed_name = os.path.basename(urlparse(normalized).path) or "image.jpg"
        if "." not in parsed_name:
            parsed_name = f"{parsed_name}.jpg"
        return res.content, parsed_name

    def _upload_to_bunny(self, image_bytes: bytes, source_filename: str, product: Product) -> str:
        image_bytes = _apply_brand_logo_to_image_bytes(image_bytes, source_filename)
        zone = settings.BUNNY_STORAGE_ZONE_NAME
        key = settings.BUNNY_STORAGE_ACCESS_KEY
        if not zone or not key:
            raise ImageLocalizationError("Thiếu BUNNY_STORAGE_ZONE_NAME hoặc BUNNY_STORAGE_ACCESS_KEY")
        ext = ".jpg"
        digest = hashlib.sha1(image_bytes).hexdigest()[:12]
        safe_code = re.sub(r"[^a-zA-Z0-9_-]+", "-", product.product_id or product.code or "product").strip("-") or "product"
        filename = f"{safe_code}-{self.language}-{int(time.time())}-{digest}{ext}"
        prefix = settings.BUNNY_UPLOAD_PATH_PREFIX.strip("/") or "site"
        remote_path = f"{prefix}/localized-images/{safe_code}/{filename}"
        upload_url = f"https://storage.bunnycdn.com/{zone}/{remote_path}"
        res = self.session.put(
            upload_url,
            headers={"AccessKey": key, "Content-Type": "application/octet-stream"},
            data=image_bytes,
            timeout=60,
        )
        if res.status_code not in (200, 201, 409):
            raise ImageLocalizationError(f"Upload Bunny lỗi {res.status_code}: {res.text[:200]}")
        return f"{settings.BUNNY_CDN_PUBLIC_BASE.rstrip('/')}/{remote_path}"

    def _collect_refs(self, product: Product) -> List[ImageRef]:
        refs: List[ImageRef] = []
        colors = product.colors if isinstance(product.colors, list) else []
        for idx, color in enumerate(colors):
            if isinstance(color, dict) and isinstance(color.get("img"), str):
                refs.append(ImageRef("colors", idx, color["img"]))
        images = product.images if isinstance(product.images, list) else []
        for idx, url in enumerate(images):
            if isinstance(url, str):
                refs.append(ImageRef("images", idx, url))
        gallery = product.gallery if isinstance(product.gallery, list) else []
        for idx, url in enumerate(gallery):
            if isinstance(url, str):
                refs.append(ImageRef("gallery", idx, url))
        if isinstance(product.main_image, str) and product.main_image.strip():
            refs.append(ImageRef("main_image", None, product.main_image))
        return refs

    def _apply_results(self, product: Product, results: Dict[str, ImageProcessResult]) -> None:
        def replacement(url: str) -> Optional[str]:
            r = results.get(normalize_image_url(url))
            if not r:
                return url
            return r.final_url

        colors = []
        for item in product.colors if isinstance(product.colors, list) else []:
            if isinstance(item, dict) and isinstance(item.get("img"), str):
                nxt = dict(item)
                new_url = replacement(item["img"])
                if new_url:
                    nxt["img"] = new_url
                # final_url rỗng = pipeline đánh dấu xóa. Giữ URL gốc trên biến thể:
                # bỏ img khiến storefront lấy gallery[index] và hiện nhầm ảnh SKU khác.
                colors.append(nxt)
            else:
                colors.append(item)
        product.colors = colors

        poster_urls = {
            r.final_url
            for r in results.values()
            if r.final_url and isinstance(r.detail, dict) and r.detail.get("library_poster")
        }
        images = product.images if isinstance(product.images, list) else []
        product.images = collapse_repeated_poster_urls(
            [new_url for url in images for new_url in [replacement(url)] if new_url],
            poster_urls,
        )
        gallery = product.gallery if isinstance(product.gallery, list) else []
        product.gallery = collapse_repeated_poster_urls(
            [new_url for url in gallery for new_url in [replacement(url)] if new_url],
            poster_urls,
        )
        if product.main_image:
            product.main_image = replacement(product.main_image)
        if product.main_image and product.main_image in poster_urls:
            product.images = [u for u in product.images if u != product.main_image]
            product.gallery = [u for u in product.gallery if u != product.main_image]
        from app.services.product_image_visibility import repair_main_image_from_library

        repair_main_image_from_library(product)

    def _stash_originals(self, product: Product, refs: List[ImageRef], results: Dict[str, ImageProcessResult]) -> None:
        info = product.product_info if isinstance(product.product_info, dict) else {}
        loc = info.get("image_localization")
        if not isinstance(loc, dict):
            loc = {}
        loc.update(
            {
                "language": self.language,
                "processed_at": datetime.now(timezone.utc).isoformat(),
                "originals": [
                    {"bucket": r.bucket, "index": r.index, "url": normalize_image_url(r.url)}
                    for r in refs
                    if normalize_image_url(r.url) in results
                ],
                "results": {url: image_process_result_to_stash(res) for url, res in results.items()},
            }
        )
        info["image_localization"] = loc
        product.product_info = info


def reset_stale_processing_before_fresh_job(db: Session) -> int:
    """SP kẹt `processing` sau job crash — trả về `pending` khi admin chạy job mới."""
    rows = (
        db.query(Product)
        .filter(Product.image_localization_status == "processing")
        .all()
    )
    for p in rows:
        p.image_localization_status = "pending"
        p.image_localization_error = None
    if rows:
        db.commit()
    return len(rows)


def reset_stale_processing_in_queue(
    db: Session,
    queue_product_ids: Iterable[str],
    processed_ids: Iterable[str],
) -> int:
    """SP còn trong hàng đợi nhưng kẹt `processing` (sau crash) → pending để resume."""
    processed = {str(x).strip() for x in processed_ids if str(x).strip()}
    ids = [str(x).strip() for x in queue_product_ids if str(x).strip() and str(x).strip() not in processed]
    if not ids:
        return 0
    rows = (
        db.query(Product)
        .filter(
            Product.product_id.in_(ids),
            Product.image_localization_status == "processing",
        )
        .all()
    )
    for p in rows:
        p.image_localization_status = "pending"
    if rows:
        db.commit()
    return len(rows)


def products_for_job_resume(
    db: Session,
    queue_product_ids: List[str],
    processed_ids: Iterable[str],
    force: bool,
) -> List[Product]:
    """Tiếp tục job: giữ thứ tự hàng đợi, bỏ SP đã xử lý (và đã localized nếu không force)."""
    processed = {str(x).strip() for x in processed_ids if str(x).strip()}
    remaining = [pid for pid in queue_product_ids if pid and pid not in processed]
    if not remaining:
        return []
    rows = db.query(Product).filter(Product.product_id.in_(remaining)).all()
    by_pid = {p.product_id: p for p in rows}
    pending_filter = (
        Product.image_localization_status.is_(None)
        | (Product.image_localization_status.in_(["", "pending", "failed"]))
    )
    out: List[Product] = []
    for pid in remaining:
        p = by_pid.get(pid)
        if not p:
            continue
        if not force:
            st = (p.image_localization_status or "").strip()
            if st == "localized":
                continue
            if st not in ("", "pending", "failed", "processing") and st:
                continue
        out.append(p)
    return out


def products_pending_localization(
    db: Session,
    product_ids: Optional[Iterable[str]],
    force: bool,
    limit: int,
    *,
    include_failed: bool = True,
) -> List[Product]:
    query = db.query(Product)
    allowed_statuses = ["", "pending", "failed"] if include_failed else ["", "pending"]
    pending_filter = (
        Product.image_localization_status.is_(None)
        | (Product.image_localization_status.in_(allowed_statuses))
    )
    if product_ids:
        ids = [str(x).strip() for x in product_ids if str(x).strip()]
        query = query.filter(Product.product_id.in_(ids))
        if not force:
            query = query.filter(pending_filter)
    elif not force:
        query = query.filter(pending_filter)
    query = query.filter(
        (Product.image_localization_status.is_(None))
        | (Product.image_localization_status != "processing")
    )
    query = query.order_by(Product.id.asc())
    if limit and limit > 0:
        query = query.limit(limit)
    return list(query.all())

