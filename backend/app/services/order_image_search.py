"""
Tìm đơn bằng ảnh: mọi ảnh sản phẩm trong đơn được đổi sẵn ra vector (Gemini Embedding), ảnh gửi lên
đổi ra vector rồi so trực tiếp với các ảnh đó, giống nhất xếp trước.

Vài nghìn ảnh nên so bằng numpy trong một lượt (vài chục ms), không cần chỉ mục vector riêng.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests
from PIL import Image, ImageOps
from sqlalchemy import and_, func, or_

from app.core.config import settings
from app.models.order import OrderItem
from app.models.order_image_vector import OrderImageVector
from app.services.gemini_http import gemini_auth_headers
from app.services.public_image_fetch import PublicImageFetchError, fetch_public_image_bytes

logger = logging.getLogger(__name__)

MODEL = "gemini-embedding-2"
DIM = 768
IMAGE_SIDE = 512
# Đổi model / số chiều / cỡ ảnh thì vector cũ không so được nữa → tự tạo lại.
MODEL_VERSION = f"{MODEL}:{DIM}:{IMAGE_SIDE}"
_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:embedContent"

MAX_ATTEMPTS = 4
RETRY_AFTER = timedelta(hours=1)
BATCH_SIZE = 32
WORKERS = 4
IDLE_SECONDS = 20

MAX_RESULTS = 300
MIN_RESULTS = 20
# Chỉ giữ ảnh có điểm sát ảnh giống nhất; điểm chữ–ảnh nằm trong dải hẹp hơn ảnh–ảnh.
IMAGE_SCORE_MARGIN = 0.20
TEXT_SCORE_MARGIN = 0.06


class EmbeddingError(RuntimeError):
    """Gemini không trả vector (hết lượt, sai khóa, mất mạng) — không phải lỗi của ảnh."""


def is_configured() -> bool:
    return bool((settings.GEMINI_API_KEY or "").strip())


def _embed(part: Dict[str, Any], *, retries: int = 2) -> np.ndarray:
    detail = ""
    for attempt in range(retries + 1):
        try:
            res = requests.post(
                _URL,
                headers=gemini_auth_headers(settings.GEMINI_API_KEY),
                json={"content": {"parts": [part]}, "outputDimensionality": DIM},
                timeout=25,
            )
        except requests.RequestException as exc:
            detail = type(exc).__name__
        else:
            if res.status_code == 200:
                vec = np.asarray(res.json()["embedding"]["values"], dtype=np.float32)
                norm = float(np.linalg.norm(vec))
                if vec.shape != (DIM,) or norm == 0:
                    raise EmbeddingError("Gemini trả vector không hợp lệ")
                return vec / norm
            detail = f"HTTP {res.status_code}: {res.text[:200]}"
            if res.status_code == 400 and "inlineData" in part:
                raise ValueError(detail)  # ảnh này Gemini không đọc được
            if res.status_code != 429 and res.status_code < 500:
                break
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise EmbeddingError(detail)


def embed_image(raw: bytes) -> np.ndarray:
    """ValueError nếu không phải ảnh đọc được."""
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            opened.draft("RGB", (IMAGE_SIDE * 2, IMAGE_SIDE * 2))
            img = ImageOps.exif_transpose(opened)  # ảnh điện thoại hay lưu xoay ngang
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                img = Image.new("RGB", rgba.size, "white")
                img.paste(rgba, mask=rgba.split()[-1])
            img = img.convert("RGB")
            img.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("File không phải ảnh đọc được") from exc
    data = base64.b64encode(buf.getvalue()).decode("ascii")
    return _embed({"inlineData": {"mimeType": "image/jpeg", "data": data}})


def embed_text(text: str) -> np.ndarray:
    return _embed({"text": text})


# ---------- Tạo sẵn vector cho ảnh trong đơn ----------


def _absolute_url(url: str) -> str:
    u = url.strip()
    if u.startswith("//"):
        return f"https:{u}"
    if u.startswith("/"):
        return f"https://188.com.vn{u}"
    return u


def _pending_urls(db, limit: int) -> List[str]:
    """Ảnh chưa có vector, đơn mới trước. Ảnh lỗi thử lại sau 1 giờ, tối đa MAX_ATTEMPTS lần."""
    vec = OrderImageVector
    retry_before = datetime.now(timezone.utc) - RETRY_AFTER
    rows = (
        db.query(OrderItem.product_image)
        .outerjoin(vec, vec.image_url == OrderItem.product_image)
        .filter(OrderItem.product_image.isnot(None), OrderItem.product_image != "")
        .filter(
            or_(
                vec.id.is_(None),
                vec.model_version != MODEL_VERSION,
                and_(vec.vector.is_(None), vec.attempts < MAX_ATTEMPTS, vec.updated_at < retry_before),
            )
        )
        .group_by(OrderItem.product_image)
        .order_by(func.max(OrderItem.id).desc())
        .limit(limit)
    )
    return [r[0] for r in rows]


def _vector_for_url(url: str) -> Tuple[Optional[np.ndarray], Optional[str]]:
    try:
        raw, _mime = fetch_public_image_bytes(_absolute_url(url), max_bytes=15 * 1024 * 1024)
        return embed_image(raw), None
    except EmbeddingError:
        raise  # Gemini hỏng: dừng cả lượt, không tính là lỗi của ảnh
    except Exception as exc:
        # Lỗi của riêng ảnh này (kể cả đứt mạng giữa chừng) không được làm mất vector các ảnh khác đã trả tiền.
        if not isinstance(exc, (PublicImageFetchError, ValueError)):
            logger.warning("order-image-vector %s: %r", url[:200], exc)
        return None, (str(exc) or type(exc).__name__)[:500]


def embed_pending_images(session_factory, batch_size: int = BATCH_SIZE) -> int:
    """Tạo vector cho một lượt ảnh. Trả về số ảnh đã xử lý; EmbeddingError khi Gemini không phục vụ."""
    db = session_factory()
    try:
        urls = _pending_urls(db, batch_size)
    finally:
        db.close()  # không giữ kết nối DB trong lúc chờ mạng
    if not urls:
        return 0

    outage: Optional[EmbeddingError] = None
    results: Dict[str, Tuple[Optional[np.ndarray], Optional[str]]] = {}
    with ThreadPoolExecutor(WORKERS, thread_name_prefix="order-image-vector") as pool:
        futures = {url: pool.submit(_vector_for_url, url) for url in urls}
        for url, future in futures.items():
            try:
                results[url] = future.result()
            except EmbeddingError as exc:
                outage = exc

    db = session_factory()
    try:
        existing = {
            row.image_url: row
            for row in db.query(OrderImageVector).filter(OrderImageVector.image_url.in_(list(results)))
        }
        for url, (vector, error) in results.items():
            row = existing.get(url)
            if row is None:
                row = OrderImageVector(image_url=url, attempts=0)
                db.add(row)
            elif row.model_version != MODEL_VERSION:
                row.attempts = 0
            row.model_version = MODEL_VERSION
            row.attempts = (row.attempts or 0) + 1
            row.vector = vector.astype(np.float32).tobytes() if vector is not None else None
            row.error = error
            row.updated_at = datetime.now(timezone.utc)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    if outage is not None:
        raise outage
    return len(results)


_daemon_lock = threading.Lock()
_daemon_started = False


def _daemon_loop() -> None:
    from app.db.session import SessionLocal

    time.sleep(15)
    wait = IDLE_SECONDS
    while True:
        try:
            done = embed_pending_images(SessionLocal)
            wait = 1 if done else IDLE_SECONDS
        except EmbeddingError as exc:
            wait = min(max(wait, 30) * 2, 900)
            logger.warning("Vector ảnh đơn: Gemini chưa phục vụ, thử lại sau %ss: %s", wait, exc)
        except Exception:
            wait = 120
            logger.exception("Vector ảnh đơn: lỗi khi tạo vector")
        time.sleep(wait)


def start_order_image_vector_daemon_if_enabled() -> bool:
    global _daemon_started
    if os.getenv("ORDER_IMAGE_VECTORS_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    if not is_configured():
        return False
    with _daemon_lock:
        if not _daemon_started:
            _daemon_started = True
            threading.Thread(target=_daemon_loop, name="order-image-vector", daemon=True).start()
    return True


# ---------- Tìm ----------


def rank_order_items(db, query_vector: np.ndarray, *, margin: float) -> List[int]:
    """order_items.id theo ảnh giống nhất trước; cùng một ảnh thì đơn mới trước."""
    vectors = [
        (url, np.frombuffer(blob, dtype=np.float32))
        for url, blob in db.query(OrderImageVector.image_url, OrderImageVector.vector).filter(
            OrderImageVector.vector.isnot(None), OrderImageVector.model_version == MODEL_VERSION
        )
    ]
    if not vectors:
        return []
    scores = np.stack([v for _, v in vectors]) @ query_vector
    score_of = {url: float(s) for (url, _), s in zip(vectors, scores)}
    items = [
        (score_of[url], item_id)
        for item_id, url in db.query(OrderItem.id, OrderItem.product_image)
        if url in score_of
    ]
    items.sort(reverse=True)
    if not items:
        return []
    floor = items[0][0] - margin
    return [
        item_id
        for pos, (score, item_id) in enumerate(items[:MAX_RESULTS])
        if pos < MIN_RESULTS or score >= floor
    ]


def vector_progress(db) -> Tuple[int, int]:
    """(số ảnh đã xử lý, tổng số ảnh trong đơn)."""
    has_image = and_(OrderItem.product_image.isnot(None), OrderItem.product_image != "")
    total = db.query(func.count(func.distinct(OrderItem.product_image))).filter(has_image).scalar() or 0
    ready = (
        db.query(func.count(func.distinct(OrderItem.product_image)))
        .join(OrderImageVector, OrderImageVector.image_url == OrderItem.product_image)
        .filter(has_image, OrderImageVector.model_version == MODEL_VERSION)
        .scalar()
        or 0
    )
    return ready, total
