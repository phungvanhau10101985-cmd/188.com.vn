"""Nguồn đơn ngoài: link cổng xuất «đơn đã cọc» (vd shop SaaS trên nanoai.vn).

188 gọi link định kỳ, upsert đơn theo (source_id, id đơn bên nguồn) vào luồng
Quản lý đơn đặt và gửi. Hợp đồng dữ liệu: contracts/deposited-orders-export-v1.md
"""
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from app.db.base import Base


class ExternalOrderSource(Base):
    __tablename__ = "external_order_sources"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False, default="")
    kind = Column(String(20), nullable=False, default="nanoai")
    # Link chứa token bí mật — không trả nguyên văn ra API danh sách.
    url = Column(Text, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    shop_name = Column(String(255), nullable=True)
    # Mốc updated_since cho lần kéo sau = server_time của lần chạy thành công trước.
    cursor = Column(String(40), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    last_ok = Column(Boolean, nullable=True)
    last_error = Column(Text, nullable=True)
    last_stats = Column(Text, nullable=True)  # JSON
    # Cổng xuất ngược đơn đã gửi & trạng thái xử lý cho đối tác (contracts/partner-fulfillment-sync-v1.md).
    outbound_token = Column(String(80), nullable=True, unique=True, index=True)
    outbound_enabled = Column(Boolean, nullable=False, default=True)
    outbound_rotated_at = Column(DateTime(timezone=True), nullable=True)
    outbound_last_access_at = Column(DateTime(timezone=True), nullable=True)
    # Trạng thái lần đẩy tức thời gần nhất (POST <url>/fulfillment-sync).
    last_push_at = Column(DateTime(timezone=True), nullable=True)
    last_push_ok = Column(Boolean, nullable=True)
    last_push_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
