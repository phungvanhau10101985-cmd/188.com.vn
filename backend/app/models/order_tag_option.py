"""Danh sách tag có sẵn để gắn cho đơn (trang Quản lý đơn đặt và gửi).

Admin tự thêm; tag đã thêm là cố định, không xoá. is_deleted chỉ còn ở các tag xoá từ trước.
"""
from sqlalchemy import Boolean, Column, DateTime, Integer, String
from sqlalchemy.sql import func

from app.db.base import Base


class OrderTagOption(Base):
    __tablename__ = "order_tag_options"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(30), nullable=False)
    sort_order = Column(Integer, nullable=False, default=0)
    is_deleted = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
