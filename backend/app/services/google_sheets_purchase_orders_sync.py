"""
Đồng bộ thời gian thực bảng «Quản lý đơn đặt và gửi» (/admin/orders/unshipped)
sang Google Sheet (mặc định tab «Đồng bộ từ web», gid=1240407427).

Thiết kế an toàn cho production:
- Mọi thao tác trên đơn hàng (tạo đơn ngoài, xác nhận cọc, kéo đơn Gudo, nhập mã đơn/VC TQ,
  đánh dấu hết hàng / về kho / đang đóng hàng, sửa KL/COD, gửi EMS, sửa COD vận chuyển, xác nhận hoàn)
  đều gọi `schedule_purchase_orders_sheet_sync(reason=...)` (non-blocking, debounce 3s).
- Nếu có thay đổi mới khi đang chạy đồng bộ → tự xếp thêm 1 lượt nối tiếp ngay sau khi xong.
- Lưu hash SHA-256 của dữ liệu lần ghi gần nhất để tránh ghi đè trùng lặp (tiết kiệm quota Google API).
- Worker nền kiểm tra định kỳ (mặc định 180s) làm lưới an toàn nếu có thay đổi từ luồng khác (SePay/cron).
- Mặc định TẮT ở local (`GOOGLE_SHEETS_PURCHASE_ORDERS_SYNC_ENABLED=false`) để tránh DB test local
  ghi đè Google Sheet vận hành thật; bật `=true` trên VPS production.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

try:
    import fcntl  # type: ignore[attr-defined]
except ImportError:  # Windows
    fcntl = None

from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.models.order import Order, OrderItem, OrderStatus
from app.services.google_sheets_client import (
    _column_letters_one_based,
    _escape_sheet_title,
    _get_sheets_service,
    _sheet_title_for_gid,
)
from app.services.order_sla import enrich_admin_orders_external_source
from app.services.purchase_ems_dispatch import order_effective_weight_grams
from app.services.purchase_flow import (
    _EXPORT_CHANNEL_LABELS,
    _export_item_status_label,
    all_orders_clause,
    tags_from_db,
)

logger = logging.getLogger(__name__)

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
_ROWS_PER_REQUEST = 500
_MAX_SYNC_ORDERS = 5000

PURCHASE_SHEET_HEADERS: List[str] = [
    "STT",
    "Ngày đặt",
    "Giờ đặt",
    "Ngày cọc",
    "Số ngày chờ",
    "Mã đơn",
    "Kênh / Shop",
    "Kho",
    "Tên khách hàng",
    "SĐT",
    "Địa chỉ giao hàng",
    "Mã SP",
    "Tên sản phẩm",
    "Màu",
    "Size",
    "SL",
    "Đơn giá",
    "Thành tiền SP",
    "Link TQ",
    "Shop TQ",
    "Mã đơn TQ",
    "Mã VC TQ",
    "Trạng thái dòng",
    "Tag đơn",
    "Mã EMS / Gửi",
    "Ngày gửi EMS",
    "KL (g)",
    "Tổng tiền đơn",
    "Đã cọc",
    "Cần thu (COD)",
    "Ghi chú khách",
    "Ghi chú nội bộ",
    "Ảnh SP",
]

_COL_WIDTHS_PX: List[int] = [
    48,   # STT
    96,   # Ngày đặt
    126,  # Giờ đặt
    126,  # Ngày cọc
    84,   # Số ngày chờ
    92,   # Mã đơn
    96,   # Kênh / Shop
    52,   # Kho
    150,  # Tên khách hàng
    112,  # SĐT
    250,  # Địa chỉ giao hàng
    120,  # Mã SP
    240,  # Tên sản phẩm
    110,  # Màu
    72,   # Size
    48,   # SL
    96,   # Đơn giá
    104,  # Thành tiền SP
    220,  # Link TQ
    170,  # Shop TQ
    136,  # Mã đơn TQ
    136,  # Mã VC TQ
    120,  # Trạng thái dòng
    150,  # Tag đơn
    126,  # Mã EMS / Gửi
    126,  # Ngày gửi EMS
    72,   # KL (g)
    112,  # Tổng tiền đơn
    104,  # Đã cọc
    112,  # Cần thu (COD)
    180,  # Ghi chú khách
    220,  # Ghi chú nội bộ
    200,  # Ảnh SP
]

# Các cột tiền tệ cần format số #,##0 (0-based index)
_MONEY_COL_INDICES = (16, 17, 27, 28, 29)

_sync_lock = threading.Lock()
_sched_lock = threading.Lock()
_debounce_timer: Optional[threading.Timer] = None
_pending_resync = False
_daemon_started = False
_styled_sheet_key: Optional[Tuple[str, int]] = None
_last_payload_hash: Optional[str] = None

_status_state: Dict[str, Any] = {
    "syncing": False,
    "last_synced_at": None,
    "last_attempt_at": None,
    "last_row_count": 0,
    "last_order_count": 0,
    "last_duration_ms": None,
    "last_error": None,
    "last_reason": None,
    "sheet_title": None,
}

_RUNTIME_DIR = Path(__file__).resolve().parents[2] / "runtime"
_STATE_FILE = _RUNTIME_DIR / "purchase_sheet_sync_state.json"
_LOCK_FILE = _RUNTIME_DIR / "purchase_sheet_sync.lock"


def _read_shared_state() -> Dict[str, Any]:
    try:
        if not _STATE_FILE.exists():
            return {}
        raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_shared_state(payload: Dict[str, Any]) -> None:
    try:
        _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _STATE_FILE)
    except Exception:
        pass


@contextmanager
def _cross_worker_lock(*, blocking: bool = True) -> Iterator[bool]:
    """Khóa dùng chung giữa các worker uvicorn (fcntl.flock trên Linux) để tránh 2 worker ghi trùng Google Sheet."""
    if fcntl is None:
        yield True
        return
    fp = None
    acquired = False
    try:
        _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        fp = open(_LOCK_FILE, "a+", encoding="utf-8")
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fp.fileno(), flags)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    except Exception:
        yield True
    finally:
        if fp is not None:
            if acquired:
                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                fp.close()
            except Exception:
                pass


def is_purchase_orders_sheet_sync_enabled() -> bool:
    return bool(getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_SYNC_ENABLED", False))


def get_purchase_orders_sheet_config() -> Tuple[str, int]:
    sid = (getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_SPREADSHEET_ID", "") or "").strip()
    gid = int(getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_SHEET_GID", 0) or 0)
    return sid, gid


def get_purchase_orders_sheet_url() -> str:
    sid, gid = get_purchase_orders_sheet_config()
    if not sid:
        return ""
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit?gid={gid}#gid={gid}"


def get_purchase_orders_sheet_sync_status() -> Dict[str, Any]:
    sid, gid = get_purchase_orders_sheet_config()
    merged = dict(_status_state)
    shared = _read_shared_state()
    # Ưu tiên trạng thái mới hơn từ file dùng chung giữa các worker uvicorn
    shared_ts = shared.get("last_attempt_at") or shared.get("last_synced_at") or ""
    local_ts = merged.get("last_attempt_at") or merged.get("last_synced_at") or ""
    if shared and (not local_ts or str(shared_ts) >= str(local_ts)):
        for k in (
            "last_synced_at",
            "last_attempt_at",
            "last_row_count",
            "last_order_count",
            "last_duration_ms",
            "last_error",
            "last_reason",
            "sheet_title",
        ):
            if k in shared:
                merged[k] = shared[k]
    return {
        "enabled": is_purchase_orders_sheet_sync_enabled(),
        "spreadsheet_id": sid,
        "sheet_gid": gid,
        "sheet_url": get_purchase_orders_sheet_url(),
        "debounce_seconds": float(getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_DEBOUNCE_SECONDS", 3.0)),
        **merged,
    }


def _to_vn_dt(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(VN_TZ)


def _fmt_date(dt: Optional[datetime]) -> str:
    vn = _to_vn_dt(dt)
    return vn.strftime("%d/%m/%Y") if vn else ""


def _fmt_datetime(dt: Optional[datetime]) -> str:
    vn = _to_vn_dt(dt)
    return vn.strftime("%d/%m/%Y %H:%M") if vn else ""


def _safe_text(val: Any) -> str:
    s = "" if val is None else str(val).strip()
    if not s:
        return ""
    # Chặn công thức ngoài ý muốn trên Google Sheets khi tên/ghi chú bắt đầu bằng = + - @
    if s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _safe_phone(raw: Any) -> str:
    """Ép kiểu chuỗi bằng dấu ' để Google Sheets giữ số 0 đầu và không biến mã 18 chữ số thành số mũ."""
    s = "" if raw is None else str(raw).strip()
    if not s:
        return ""
    return "'" + s if not s.startswith("'") else s


def _safe_code(raw: Any) -> str:
    return _safe_phone(raw)


def _is_order_shipped(order: Order) -> bool:
    st = getattr(order.status, "value", order.status) or ""
    return bool(
        st in (OrderStatus.SHIPPING.value, OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value, OrderStatus.RETURNED.value)
        or order.shipped_at is not None
        or (order.tracking_number or "").strip()
    )


def _item_status_label_for_sheet(order: Order, it: Optional[OrderItem]) -> str:
    base = _export_item_status_label(order, it)
    if (
        it is not None
        and getattr(it, "packing_at", None) is not None
        and base not in ("Đã gửi", "Đơn hoàn", "Hết hàng", "Hàng lỗi", "Khách huỷ")
    ):
        return "Đang đóng hàng"
    return base


def _waiting_days(order: Order, now_vn: datetime) -> Any:
    if _is_order_shipped(order):
        return ""
    anchor = _to_vn_dt(order.deposit_paid_at or order.created_at)
    if anchor is None:
        return ""
    return max(0, (now_vn.date() - anchor.date()).days)


def build_purchase_orders_sheet_matrix(
    db: Session,
    *,
    limit: int = _MAX_SYNC_ORDERS,
) -> Tuple[List[List[Any]], int, int]:
    """Tạo ma trận [header, *rows] khớp hoàn toàn trang Quản lý đơn đặt và gửi (mới nhất lên trên)."""
    orders: List[Order] = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(all_orders_clause())
        .order_by(Order.created_at.desc(), Order.id.desc())
        .limit(max(1, int(limit)))
        .all()
    )
    enrich_admin_orders_external_source(db, orders)

    now_vn = datetime.now(VN_TZ)
    rows: List[List[Any]] = [list(PURCHASE_SHEET_HEADERS)]
    stt = 0

    for order in orders:
        items = list(order.items or [])
        channel = (
            (getattr(order, "external_source_name", None) or "").strip()
            or _EXPORT_CHANNEL_LABELS.get((order.order_channel or "web").strip().lower(), "Web")
        )
        route = "TQ" if (order.fulfillment_source or "").lower() == "china" else "VN"
        created_date = _safe_code(_fmt_date(order.created_at or order.deposit_paid_at))
        created_dt = _safe_code(_fmt_datetime(order.created_at or order.deposit_paid_at))
        deposit_dt = _safe_code(_fmt_datetime(order.deposit_paid_at))
        shipped_dt = _safe_code(_fmt_datetime(order.shipped_at))
        wait_days = _waiting_days(order, now_vn)
        tags_str = ", ".join(tags_from_db(order.admin_tags))
        ems_code = _safe_code(order.tracking_number)
        weight_g = order_effective_weight_grams(order)
        total_amt = int(round(float(order.total_amount or 0)))
        dep_amt = int(round(float(order.deposit_paid or 0)))
        cod_amt = max(0, total_amt - dep_amt)
        cust_note = _safe_text(order.customer_note)
        adm_note_parts = [
            p.strip()
            for p in (getattr(order, "purchase_note", None), order.admin_notes)
            if p and str(p).strip()
        ]
        adm_note = _safe_text("\n".join(adm_note_parts))

        row_items: List[Optional[OrderItem]] = items if items else [None]
        for idx, it in enumerate(row_items):
            stt += 1
            is_first = idx == 0
            qty = int(it.quantity or 0) if it else 0
            unit_p = int(round(float(it.unit_price or 0))) if it else 0
            line_p = int(round(float(it.total_price or (unit_p * qty)))) if it else 0
            rows.append(
                [
                    stt,
                    created_date,
                    created_dt,
                    deposit_dt,
                    wait_days,
                    order.order_code or "",
                    _safe_text(channel),
                    route,
                    _safe_text(order.customer_name),
                    _safe_phone(order.customer_phone),
                    _safe_text(order.customer_address),
                    _safe_code(it.product_sku) if it else "",
                    _safe_text(it.product_name) if it else "",
                    _safe_text(it.selected_color_name or it.selected_color) if it else "",
                    _safe_text(it.selected_size) if it else "",
                    qty,
                    unit_p,
                    line_p,
                    (it.product_url or "").strip() if it else "",
                    _safe_text(it.shop_name_chinese) if it else "",
                    _safe_code(it.tq_order_no) if it else "",
                    _safe_code(it.tq_tracking_no) if it else "",
                    _item_status_label_for_sheet(order, it),
                    _safe_text(tags_str) if is_first else "",
                    ems_code if is_first else "",
                    shipped_dt if is_first else "",
                    weight_g if is_first else "",
                    total_amt if is_first else "",
                    dep_amt if is_first else "",
                    cod_amt if is_first else "",
                    cust_note if is_first else "",
                    adm_note if is_first else "",
                    (it.product_image or "").strip() if it else "",
                ]
            )

    return rows, len(orders), stt


def _matrix_hash(matrix: List[List[Any]]) -> str:
    encoded = json.dumps(matrix, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _ensure_grid_and_style(
    service: Any,
    spreadsheet_id: str,
    sheet_gid: int,
    *,
    min_rows: int,
    min_cols: int,
    apply_style: bool,
) -> int:
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheet_props = None
    for s in meta.get("sheets", []):
        props = s.get("properties") or {}
        if props.get("sheetId") == sheet_gid:
            sheet_props = props
            break
    if sheet_props is None:
        raise ValueError(f"Không tìm thấy tab sheetId={sheet_gid} trong spreadsheet.")

    grid = sheet_props.get("gridProperties") or {}
    cur_rows = int(grid.get("rowCount") or 0)
    cur_cols = int(grid.get("columnCount") or 0)
    need_rows = max(cur_rows, min_rows)
    need_cols = max(cur_cols, min_cols)

    requests: List[Dict[str, Any]] = []
    if need_rows != cur_rows or need_cols != cur_cols:
        requests.append(
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_gid,
                        "gridProperties": {
                            "rowCount": need_rows,
                            "columnCount": need_cols,
                        },
                    },
                    "fields": "gridProperties.rowCount,gridProperties.columnCount",
                }
            }
        )

    if apply_style:
        # Cố định hàng tiêu đề + bộ lọc tự động + tô màu header cam thương hiệu 188
        requests.append(
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_gid,
                        "gridProperties": {"frozenRowCount": 1},
                    },
                    "fields": "gridProperties.frozenRowCount",
                }
            }
        )
        requests.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_gid,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": min_cols,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 0.918, "green": 0.345, "blue": 0.047},
                            "horizontalAlignment": "CENTER",
                            "verticalAlignment": "MIDDLE",
                            "wrapStrategy": "WRAP",
                            "textFormat": {
                                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                                "bold": True,
                                "fontSize": 10,
                            },
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,wrapStrategy,textFormat)",
                }
            }
        )
        requests.append(
            {
                "setBasicFilter": {
                    "filter": {
                        "range": {
                            "sheetId": sheet_gid,
                            "startRowIndex": 0,
                            "startColumnIndex": 0,
                            "endColumnIndex": min_cols,
                        }
                    }
                }
            }
        )
        for col_idx in _MONEY_COL_INDICES:
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_gid,
                            "startRowIndex": 1,
                            "startColumnIndex": col_idx,
                            "endColumnIndex": col_idx + 1,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "numberFormat": {"type": "NUMBER", "pattern": "#,##0"},
                            }
                        },
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }
            )
        for col_idx, px in enumerate(_COL_WIDTHS_PX[:min_cols]):
            requests.append(
                {
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": sheet_gid,
                            "dimension": "COLUMNS",
                            "startIndex": col_idx,
                            "endIndex": col_idx + 1,
                        },
                        "properties": {"pixelSize": px},
                        "fields": "pixelSize",
                    }
                }
            )

    if requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests},
        ).execute()
    return need_rows


def sync_purchase_orders_to_google_sheet(
    db: Optional[Session] = None,
    *,
    force: bool = False,
    reason: str = "manual",
    service_factory: Any = None,
    close_db_after_read: bool = False,
    non_blocking_lock: bool = False,
    db_factory: Any = None,
    db_closer: Any = None,
) -> Dict[str, Any]:
    """Đồng bộ toàn bộ bảng Quản lý đơn đặt và gửi lên Google Sheet."""
    global _styled_sheet_key, _last_payload_hash

    sid, gid = get_purchase_orders_sheet_config()
    if not sid:
        raise ValueError("Chưa cấu hình GOOGLE_SHEETS_PURCHASE_ORDERS_SPREADSHEET_ID")

    use_shared_state = service_factory is None
    t0 = time.monotonic()
    with _sync_lock:
        with _cross_worker_lock(blocking=not non_blocking_lock) as locked:
            if not locked:
                if db is not None and close_db_after_read:
                    try:
                        db.close()
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "synced": False,
                    "skipped_unchanged": True,
                    "skipped_busy": True,
                    "orders_count": _status_state.get("last_order_count", 0),
                    "rows_count": _status_state.get("last_row_count", 0),
                    "sheet_title": _status_state.get("sheet_title"),
                    "sheet_url": get_purchase_orders_sheet_url(),
                    "synced_at": _status_state.get("last_synced_at"),
                    "duration_ms": 0,
                }
            if use_shared_state:
                shared = _read_shared_state()
                if shared.get("last_payload_hash"):
                    _last_payload_hash = str(shared["last_payload_hash"])
                if isinstance(shared.get("styled_sheet_key"), list) and len(shared["styled_sheet_key"]) == 2:
                    _styled_sheet_key = (str(shared["styled_sheet_key"][0]), int(shared["styled_sheet_key"][1]))
                for k in ("last_synced_at", "sheet_title", "last_order_count", "last_row_count"):
                    if shared.get(k) is not None:
                        _status_state[k] = shared[k]

            _status_state["syncing"] = True
            _status_state["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
            _status_state["last_reason"] = reason
            try:
                # Chỉ mở DB ngay lúc đọc dữ liệu bên trong lock (tránh giữ connection khi đợi worker khác),
                # và trả connection về pool NGAY trước khi gọi mạng Google Sheets.
                owned_db = None
                read_db = db
                if read_db is None:
                    if db_factory is None:
                        from app.db.export_session import close_export_session, get_export_db_session

                        owned_db = get_export_db_session()
                        db_closer = db_closer or close_export_session
                    else:
                        owned_db = db_factory()
                    read_db = owned_db
                try:
                    matrix, orders_count, item_rows_count = build_purchase_orders_sheet_matrix(read_db)
                finally:
                    if owned_db is not None:
                        if db_closer is not None:
                            db_closer(owned_db)
                        else:
                            try:
                                owned_db.close()
                            except Exception:
                                pass
                    elif close_db_after_read:
                        try:
                            read_db.close()
                        except Exception:
                            pass
                    else:
                        from app.db.session import release_read_transaction

                        release_read_transaction(read_db)
                payload_hash = _matrix_hash(matrix)
                if not force and _last_payload_hash == payload_hash:
                    dur_ms = int((time.monotonic() - t0) * 1000)
                    _status_state["last_duration_ms"] = dur_ms
                    _status_state["last_error"] = None
                    return {
                        "ok": True,
                        "synced": False,
                        "skipped_unchanged": True,
                        "orders_count": orders_count,
                        "rows_count": item_rows_count,
                        "sheet_title": _status_state.get("sheet_title"),
                        "sheet_url": get_purchase_orders_sheet_url(),
                        "synced_at": _status_state.get("last_synced_at"),
                        "duration_ms": dur_ms,
                    }

                svc = service_factory() if service_factory else _get_sheets_service()
                title = _sheet_title_for_gid(svc, sid, gid)
                escaped = _escape_sheet_title(title)
                num_cols = len(PURCHASE_SHEET_HEADERS)
                end_col = _column_letters_one_based(num_cols)
                total_rows = len(matrix)

                style_key = (sid, gid)
                need_style = _styled_sheet_key != style_key or force
                grid_rows = _ensure_grid_and_style(
                    svc,
                    sid,
                    gid,
                    min_rows=max(total_rows + 50, 200),
                    min_cols=num_cols,
                    apply_style=need_style,
                )
                _styled_sheet_key = style_key

                # Ghi từng khối 500 dòng (USER_ENTERED để link tự bấm được và số tính SUM được)
                for start_idx in range(0, total_rows, _ROWS_PER_REQUEST):
                    chunk = matrix[start_idx : start_idx + _ROWS_PER_REQUEST]
                    r_start = start_idx + 1
                    r_end = start_idx + len(chunk)
                    rng = f"{escaped}!A{r_start}:{end_col}{r_end}"
                    svc.spreadsheets().values().update(
                        spreadsheetId=sid,
                        range=rng,
                        valueInputOption="USER_ENTERED",
                        body={"values": chunk},
                    ).execute()

                # Xoá các dòng thừa bên dưới nếu số đơn giảm
                if grid_rows > total_rows:
                    clear_rng = f"{escaped}!A{total_rows + 1}:{end_col}{grid_rows}"
                    svc.spreadsheets().values().clear(
                        spreadsheetId=sid,
                        range=clear_rng,
                        body={},
                    ).execute()

                now_iso = datetime.now(timezone.utc).isoformat()
                dur_ms = int((time.monotonic() - t0) * 1000)
                _last_payload_hash = payload_hash
                _status_state.update(
                    {
                        "last_synced_at": now_iso,
                        "last_row_count": item_rows_count,
                        "last_order_count": orders_count,
                        "last_duration_ms": dur_ms,
                        "last_error": None,
                        "sheet_title": title,
                    }
                )
                if use_shared_state:
                    _write_shared_state(
                        {
                            **_status_state,
                            "syncing": False,
                            "last_payload_hash": payload_hash,
                            "styled_sheet_key": [sid, gid],
                        }
                    )
                logger.info(
                    "[PURCHASE_SHEET_SYNC] OK (%s): %s đơn / %s dòng → «%s» trong %sms",
                    reason,
                    orders_count,
                    item_rows_count,
                    title,
                    dur_ms,
                )
                return {
                    "ok": True,
                    "synced": True,
                    "skipped_unchanged": False,
                    "orders_count": orders_count,
                    "rows_count": item_rows_count,
                    "sheet_title": title,
                    "sheet_url": get_purchase_orders_sheet_url(),
                    "synced_at": now_iso,
                    "duration_ms": dur_ms,
                }
            except Exception as exc:
                _status_state["last_error"] = str(exc)[:500]
                if use_shared_state:
                    _write_shared_state({**_read_shared_state(), "last_error": _status_state["last_error"], "last_attempt_at": _status_state["last_attempt_at"]})
                logger.warning("[PURCHASE_SHEET_SYNC] Lỗi (%s): %s", reason, exc)
                raise
            finally:
                _status_state["syncing"] = False


def _run_scheduled_sync(reason: str) -> None:
    global _debounce_timer, _pending_resync
    with _sched_lock:
        _debounce_timer = None
    if not is_purchase_orders_sheet_sync_enabled():
        return

    from app.db.export_session import close_export_session, get_export_db_session

    while True:
        with _sched_lock:
            _pending_resync = False
        try:
            sync_purchase_orders_to_google_sheet(
                None,
                force=False,
                reason=reason,
                db_factory=get_export_db_session,
                db_closer=close_export_session,
            )
        except Exception:
            pass

        with _sched_lock:
            if not _pending_resync:
                return
            reason = "queued_realtime"


def schedule_purchase_orders_sheet_sync(reason: str = "order_change") -> None:
    """Xếp hàng đồng bộ Google Sheet ngay (non-blocking, gộp thay đổi liên tiếp trong 3 giây)."""
    global _debounce_timer, _pending_resync
    if not is_purchase_orders_sheet_sync_enabled():
        return
    delay = max(
        0.5,
        float(getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_DEBOUNCE_SECONDS", 3.0) or 3.0),
    )
    with _sched_lock:
        if _status_state.get("syncing"):
            _pending_resync = True
            return
        if _debounce_timer is not None:
            _debounce_timer.cancel()
        t = threading.Timer(delay, _run_scheduled_sync, args=(reason,))
        t.daemon = True
        _debounce_timer = t
        t.start()


def _periodic_safety_loop() -> None:
    # Đồng bộ 1 lượt ngay sau khi khởi động (trễ 12s để API sẵn sàng)
    time.sleep(12.0)
    from app.db.export_session import close_export_session, get_export_db_session

    while True:
        if is_purchase_orders_sheet_sync_enabled():
            try:
                sync_purchase_orders_to_google_sheet(
                    None,
                    force=False,
                    reason="periodic",
                    non_blocking_lock=True,
                    db_factory=get_export_db_session,
                    db_closer=close_export_session,
                )
            except Exception:
                pass
        interval = max(
            30.0,
            float(getattr(settings, "GOOGLE_SHEETS_PURCHASE_ORDERS_POLL_SECONDS", 180.0) or 180.0),
        )
        time.sleep(interval)


def start_purchase_orders_sheet_sync_daemon_if_enabled() -> bool:
    """Bật worker nền đồng bộ định kỳ (lưới an toàn cùng trigger real-time)."""
    global _daemon_started
    if not is_purchase_orders_sheet_sync_enabled():
        return False
    with _sched_lock:
        if _daemon_started:
            return True
        _daemon_started = True
    t = threading.Thread(target=_periodic_safety_loop, name="purchase-sheet-sync", daemon=True)
    t.start()
    return True
