"""Danh sách sản phẩm nghi hàng giả: mail admin và file export đủ cột catalog."""
from __future__ import annotations

import html
import logging
import threading
from io import BytesIO
from typing import Any, Dict, List

from sqlalchemy import String, and_, case, cast, func, or_
from sqlalchemy.orm import Query, Session

from app.core.config import settings
from app.models.product import Product
from app.services.consult_image_text import (
    COUNTERFEIT_IMAGE_KEY,
    counterfeit_hit_labels,
    counterfeit_was_checked,
    image_counterfeit_risk,
)

logger = logging.getLogger(__name__)


COUNTERFEIT_LIST_STATUSES = ("unchecked", "checked", "clean", "flagged")


def _flag_text():
    """NULL khi sản phẩm chưa từng ghi cờ — phải coalesce, NOT (NULL IN ...) không khớp dòng."""
    flag = Product.consult_image_text[COUNTERFEIT_IMAGE_KEY]
    checked = flag["checked"]
    risk = flag["risk"]
    if hasattr(checked, "astext"):
        return checked.astext, risk.astext
    return cast(checked, String), cast(risk, String)


def _status_clauses():
    """unchecked: chưa có kết quả. checked: đã chạy. clean: đã chạy, không logo. flagged: đang gắn cờ."""
    checked_text, risk_text = _flag_text()
    checked_ok = func.coalesce(checked_text, "").in_(("true", "True"))
    risk_on = func.coalesce(risk_text, "false").in_(("true", "True"))
    not_done = and_(~checked_ok, ~risk_on)
    has_image = and_(Product.main_image.isnot(None), func.trim(Product.main_image) != "")
    return {
        "unchecked": not_done,
        "checked": or_(checked_ok, risk_on),
        "clean": and_(checked_ok, ~risk_on),
        "flagged": risk_on,
        "batchable": and_(Product.is_active.is_(True), has_image, not_done),
    }


def _apply_product_search(query: Query, q: str) -> Query:
    text = (q or "").strip()
    if not text:
        return query
    like = f"%{text}%"
    return query.filter(
        or_(
            Product.name.ilike(like),
            Product.product_id.ilike(like),
            Product.code.ilike(like),
        )
    )


def counterfeit_status_query(db: Session, status: str, q: str = "") -> Query:
    key = status if status in COUNTERFEIT_LIST_STATUSES else "flagged"
    query = db.query(Product).filter(_status_clauses()[key])
    return _apply_product_search(query, q).order_by(Product.id.desc())


def counterfeit_products_query(db: Session, q: str = "") -> Query:
    return counterfeit_status_query(db, "flagged", q)


def counterfeit_status_counts(db: Session) -> Dict[str, int]:
    clauses = _status_clauses()
    row = db.query(
        func.count(Product.id),
        func.coalesce(func.sum(case((clauses["unchecked"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((clauses["checked"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((clauses["clean"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((clauses["flagged"], 1), else_=0)), 0),
        func.coalesce(func.sum(case((clauses["batchable"], 1), else_=0)), 0),
    ).one()

    def _as_int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    return {
        "total": _as_int(row[0]),
        "unchecked": _as_int(row[1]),
        "checked": _as_int(row[2]),
        "clean": _as_int(row[3]),
        "flagged": _as_int(row[4]),
        "batchable": _as_int(row[5]),
    }


def delete_flagged_products(db: Session, product_ids: List[str], *, all_flagged: bool, q: str = "") -> Dict[str, Any]:
    """Xóa sản phẩm gắn cờ khỏi catalog. all_flagged xóa mọi dòng đang lọc, không chỉ trang hiện tại."""
    from app.crud.product import bulk_delete_products_by_excel_product_ids

    if all_flagged:
        rows = counterfeit_status_query(db, "flagged", q).with_entities(Product.product_id).all()
        ids = [str(row[0]).strip() for row in rows if row and str(row[0] or "").strip()]
    else:
        wanted: List[str] = []
        seen: set[str] = set()
        for raw in product_ids:
            pid = str(raw or "").strip()
            if pid and pid not in seen:
                seen.add(pid)
                wanted.append(pid)
        if not wanted:
            ids = []
        else:
            rows = (
                counterfeit_status_query(db, "flagged", "")
                .filter(Product.product_id.in_(wanted))
                .with_entities(Product.product_id)
                .all()
            )
            ids = [str(row[0]).strip() for row in rows if row and str(row[0] or "").strip()]
    deleted: List[str] = []
    errors: List[dict] = []
    for start in range(0, len(ids), 50):
        chunk = ids[start : start + 50]
        try:
            ok, errs = bulk_delete_products_by_excel_product_ids(db, chunk, admin_force=True)
        except Exception as exc:
            db.rollback()
            logger.exception("counterfeit delete chunk")
            errors.append({"product_id": chunk[0], "status": 500, "detail": str(exc)[:300]})
            continue
        deleted.extend(ok)
        errors.extend(errs)
    if deleted:
        try:
            from app.services.counterfeit_gemini_batch import forget_queued_products

            forget_queued_products(deleted)
        except Exception:
            logger.exception("counterfeit delete: không gỡ được hàng đợi batch")
    return {
        "deleted_count": len(deleted),
        "error_count": len(errors),
        "errors": errors[:20],
    }


def counterfeit_image_rows(stored: Any) -> List[Dict[str, Any]]:
    if not image_counterfeit_risk(stored):
        return []
    flag = stored.get(COUNTERFEIT_IMAGE_KEY) or {}
    rows: List[Dict[str, Any]] = []
    for url, hits in (flag.get("by_url") or {}).items():
        if not isinstance(url, str) or not url.strip() or not isinstance(hits, list):
            continue
        names = [str(hit).strip() for hit in hits if str(hit).strip()]
        if names:
            rows.append({"url": url.strip(), "hits": names})
    return rows


def counterfeit_list_item(product: Product, *, in_batch: bool = False) -> Dict[str, Any]:
    stored = getattr(product, "consult_image_text", None)
    risk = image_counterfeit_risk(stored)
    return {
        "id": product.id,
        "product_id": product.product_id,
        "code": product.code or "",
        "name": product.name or "",
        "price": product.price or 0,
        "is_active": bool(product.is_active),
        "slug": product.slug or "",
        "main_image": product.main_image or "",
        "hits": counterfeit_hit_labels(stored),
        "images": counterfeit_image_rows(stored),
        "checked": counterfeit_was_checked(stored) or risk,
        "risk": risk,
        "in_batch": bool(in_batch),
    }


def _recipient_emails() -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    extra = getattr(settings, "VPS_BACKUP_NOTIFY_EMAILS", None) or []
    for raw in extra:
        email = str(raw).strip().lower()
        if email and "@" in email and email not in seen:
            seen.add(email)
            out.append(email)
    try:
        from app.services.auth_failure_alert import _get_admin_recipient_emails

        for addr in _get_admin_recipient_emails():
            email = (addr or "").strip().lower()
            if email and "@" in email and email not in seen:
                seen.add(email)
                out.append(email)
    except Exception as exc:
        logger.warning("counterfeit report: không đọc email admin (%s)", exc)
    return out


def _report_url() -> str:
    base = (
        getattr(settings, "FRONTEND_BASE_URL", None)
        or getattr(settings, "WEBSITE_URL", None)
        or "https://188.com.vn"
    ).strip().rstrip("/")
    return f"{base}/admin/products/hang-gia"


def schedule_counterfeit_payload(payload: Dict[str, Any]) -> None:
    """Gửi sau khi đã lưu DB. Không chặn job bản địa hóa."""
    threading.Thread(target=_send_counterfeit_email, args=(payload,), daemon=True).start()


def _send_counterfeit_email(payload: Dict[str, Any]) -> None:
    recipients = _recipient_emails()
    if not recipients:
        logger.warning("counterfeit report skip: không có email admin")
        return
    if not settings.is_smtp_configured():
        logger.warning("counterfeit report skip: SMTP chưa cấu hình")
        return
    from app.services.email_service import send_email

    product_id = payload.get("product_id") or ""
    name = payload.get("name") or ""
    hits = payload.get("hits") or []
    images = payload.get("images") or []
    link = _report_url()
    hit_line = ", ".join(hits) or "—"
    image_lines = []
    for row in images:
        image_lines.append(f"- {row.get('url')}: {', '.join(row.get('hits') or [])}")
    image_block = "\n".join(image_lines) or "—"
    subject = f"[188.com.vn] Nghi hàng giả: {product_id}"
    text_body = (
        f"Sản phẩm có dấu hiệu hàng giả khi kiểm tra ảnh.\n\n"
        f"Mã: {product_id}\n"
        f"SKU: {payload.get('code') or '—'}\n"
        f"Tên: {name}\n"
        f"Dấu hiệu: {hit_line}\n\n"
        f"Ảnh:\n{image_block}\n\n"
        f"Sản phẩm không đưa vào nguồn cấp dữ liệu.\n"
        f"Báo cáo: {link}\n"
    )
    image_html = "".join(
        f"<li>{html.escape(str(row.get('url') or ''))}: {html.escape(', '.join(row.get('hits') or []))}</li>"
        for row in images
    ) or "<li>—</li>"
    html_body = (
        f"<p>Sản phẩm có dấu hiệu hàng giả khi kiểm tra ảnh.</p>"
        f"<p><b>Mã:</b> {html.escape(product_id)}<br>"
        f"<b>Tên:</b> {html.escape(name)}<br>"
        f"<b>Dấu hiệu:</b> {html.escape(hit_line)}</p>"
        f"<ul>{image_html}</ul>"
        f"<p>Sản phẩm không đưa vào nguồn cấp dữ liệu.</p>"
        f'<p><a href="{html.escape(link)}">Mở báo cáo hàng giả</a></p>'
    )
    for addr in recipients:
        try:
            send_email(addr, subject, text_body, html_body)
        except Exception:
            logger.warning("counterfeit report: gửi mail lỗi %s", addr, exc_info=True)


def build_counterfeit_export_xlsx(products: List[Product]) -> bytes:
    """Cùng cột export catalog, thêm dấu hiệu và ảnh nghi."""
    import pandas as pd

    from app.crud.product import product_to_excel_row
    from app.services.excel_importer import PRODUCT_EXCEL_EXPORT_COLUMNS

    hit_col = "Dấu hiệu hàng giả"
    image_col = "Ảnh nghi hàng giả"
    rows = []
    for product in products:
        row = product_to_excel_row(product) or {"id": getattr(product, "product_id", "") or ""}
        stored = getattr(product, "consult_image_text", None)
        row[hit_col] = ", ".join(counterfeit_hit_labels(stored))
        row[image_col] = " | ".join(
            f"{item['url']} ({', '.join(item['hits'])})" for item in counterfeit_image_rows(stored)
        )
        rows.append(row)
    columns = list(PRODUCT_EXCEL_EXPORT_COLUMNS) + [hit_col, image_col]
    frame = pd.DataFrame(rows, columns=columns)
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Hang gia", index=False)
    return buf.getvalue()
