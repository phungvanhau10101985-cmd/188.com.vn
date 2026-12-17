"""Đo RAM một lượt bản địa hóa 1 sản phẩm trên DB local. Không upload CDN."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import psutil

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from sqlalchemy import or_  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.models.product import Product  # noqa: E402
from app.services.image_localization_service import (  # noqa: E402
    LegacyImageLocalizationPipeline,
    ProductImageLocalizationService,
)


_PROC = psutil.Process()


def _mem_mb() -> tuple[int, int, int, int]:
    info = _PROC.memory_info()
    mb = 1024 * 1024
    return (
        int(info.rss // mb),
        int(getattr(info, "peak_wset", info.rss) // mb),
        int(getattr(info, "pagefile", 0) // mb),
        int(getattr(info, "peak_pagefile", 0) // mb),
    )


_stop = threading.Event()
_samples: list[tuple[int, int]] = []


def _tree_rss_mb() -> int:
    total = _PROC.memory_info().rss
    for child in _PROC.children(recursive=True):
        try:
            total += child.memory_info().rss
        except psutil.Error:
            continue
    return int(total // (1024 * 1024))


def _sampler() -> None:
    while not _stop.is_set():
        ws, _peak, commit, _pcommit = _mem_mb()
        _samples.append((max(ws, _tree_rss_mb()), commit))
        _stop.wait(0.25)


def _no_upload(self, product, image_bytes, filename=""):
    del self, product, image_bytes, filename
    return "local-measure://not-uploaded"


def main() -> None:
    LegacyImageLocalizationPipeline._upload_bytes = _no_upload
    ProductImageLocalizationService._upload_to_bunny = _no_upload

    before = _mem_mb()
    print(f"RAM trước khi chọn SP: working_set={before[0]}MB commit={before[2]}MB", flush=True)

    db = SessionLocal()
    try:
        rows = (
            db.query(Product)
            .filter(Product.is_active.is_(True))
            .filter(
                or_(
                    Product.image_localization_status.is_(None),
                    Product.image_localization_status.in_(["", "pending", "failed"]),
                )
            )
            .limit(200)
            .all()
        )
        service_probe = ProductImageLocalizationService(language="vi", dry_run=True, allow_ai_image_models=False)
        picked = None
        picked_n = 0
        for row in rows:
            n = len({r.url for r in service_probe._collect_refs(row) if r.url})
            if 8 <= n <= 20 and n > picked_n:
                picked = row
                picked_n = n
        service_probe.close()
        if picked is None:
            print("Không thấy SP pending có 4–12 ảnh", flush=True)
            return
        product_pk = picked.id
        product_id = picked.product_id
        old_status = picked.image_localization_status
        old_lang = picked.image_localization_language
        old_err = picked.image_localization_error
        print(f"Chạy SP {product_id} ảnh={picked_n} status={old_status!r} dry_run", flush=True)
    finally:
        db.close()

    sampler = threading.Thread(target=_sampler, daemon=True)
    sampler.start()
    started = time.perf_counter()
    result = None
    try:
        db = SessionLocal()
        try:
            product = db.query(Product).filter(Product.id == product_pk).one()
            service = ProductImageLocalizationService(
                language="vi",
                force=False,
                dry_run=True,
                gemini_mode="api",
                allow_ai_image_models=False,
            )
            try:
                result = service.process_product(
                    db,
                    product,
                    progress_cb=lambda msg: print(f"  {msg} ws={_mem_mb()[0]}MB", flush=True),
                )
            finally:
                service.close()
        finally:
            db.close()
    finally:
        _stop.set()
        sampler.join(timeout=2)
        db = SessionLocal()
        try:
            db.query(Product).filter(Product.id == product_pk).update(
                {
                    Product.image_localization_status: old_status,
                    Product.image_localization_language: old_lang,
                    Product.image_localization_error: old_err,
                },
                synchronize_session=False,
            )
            db.commit()
            print(f"Đã trả status SP về {old_status!r}", flush=True)
        finally:
            db.close()

    elapsed = time.perf_counter() - started
    ws, peak_ws, commit, peak_commit = _mem_mb()
    sample_peak_ws = max((s[0] for s in _samples), default=0)
    sample_peak_commit = max((s[1] for s in _samples), default=0)
    print(
        "RESULT "
        f"product={product_id} images={picked_n} seconds={elapsed:.0f} "
        f"status={None if result is None else result.get('status')} "
        f"message={None if result is None else result.get('message')} "
        f"peak_working_set_mb={max(peak_ws, sample_peak_ws)} "
        f"end_working_set_mb={ws} "
        f"peak_commit_mb={max(peak_commit, sample_peak_commit)} "
        f"end_commit_mb={commit}",
        flush=True,
    )


if __name__ == "__main__":
    main()
