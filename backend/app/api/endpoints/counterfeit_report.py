"""Báo cáo admin: sản phẩm nghi hàng giả, hàng đã kiểm và batch Gemini."""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.security import (
    require_module_permission,
    require_module_permission_with_destructive_step_up,
)
from app.db.session import get_db
from app.models.admin import AdminUser
from app.services.counterfeit_report import (
    COUNTERFEIT_LIST_STATUSES,
    build_counterfeit_export_xlsx,
    counterfeit_list_item,
    counterfeit_products_query,
    counterfeit_status_counts,
    counterfeit_status_query,
    delete_flagged_products,
)

router = APIRouter()


class CounterfeitDeleteBody(BaseModel):
    product_ids: List[str] = Field(default_factory=list)
    all_flagged: bool = False
    q: str = ""


@router.get("/admin/counterfeit-report/overview")
def counterfeit_report_overview(
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("products")),
):
    from app.services.counterfeit_gemini_batch import public_batch_status

    return {"counts": counterfeit_status_counts(db), "batch": public_batch_status()}


@router.post("/admin/counterfeit-report/batch")
def counterfeit_report_send_batch(
    _: AdminUser = Depends(require_module_permission("products", need="update")),
):
    from app.services.counterfeit_gemini_batch import request_admin_batch

    return request_admin_batch()


@router.post("/admin/counterfeit-report/delete")
def counterfeit_report_delete(
    body: CounterfeitDeleteBody,
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission_with_destructive_step_up("products", need="delete")),
):
    if not body.all_flagged and not [item for item in body.product_ids if str(item).strip()]:
        raise HTTPException(status_code=400, detail="Chọn sản phẩm cần xóa hoặc xóa tất cả hàng giả.")
    if not body.all_flagged and len(body.product_ids) > 500:
        raise HTTPException(status_code=400, detail="Mỗi lần xóa tối đa 500 sản phẩm. Dùng xóa tất cả nếu cần nhiều hơn.")
    return delete_flagged_products(
        db,
        body.product_ids,
        all_flagged=body.all_flagged,
        q=body.q,
    )


@router.get("/admin/counterfeit-report")
def list_counterfeit_report(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    q: str = Query(""),
    status: str = Query("flagged"),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("products")),
):
    list_status = status if status in COUNTERFEIT_LIST_STATUSES else "flagged"
    from app.services.counterfeit_gemini_batch import batch_busy_product_ids

    query = counterfeit_status_query(db, list_status, q)
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    busy = batch_busy_product_ids() if list_status == "unchecked" else set()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "status": list_status,
        "items": [
            counterfeit_list_item(row, in_batch=str(row.product_id or "") in busy)
            for row in rows
        ],
    }


@router.get("/admin/counterfeit-report/export")
def export_counterfeit_report(
    q: str = Query(""),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("products")),
):
    products = counterfeit_products_query(db, q).all()
    payload = build_counterfeit_export_xlsx(products)
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="bao-cao-hang-gia.xlsx"'},
    )
