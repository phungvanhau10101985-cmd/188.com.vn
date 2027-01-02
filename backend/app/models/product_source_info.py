"""Thông số đầy đủ của trang nguồn và chữ đọc trên ảnh gốc, theo mã nguồn. Chỉ để NanoAI tư vấn, không hiện trên web."""

from sqlalchemy import JSON, Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from app.db.base import Base


class ProductSourceInfo(Base):
    __tablename__ = "product_source_info"

    id = Column(Integer, primary_key=True)
    # «A<số>» 1688, «T<số>» Taobao/Tmall. Hàng không có mã nguồn: product_id, chỉ lưu chữ ảnh.
    source_key = Column(String(255), nullable=False, unique=True, index=True)
    platform = Column(String(20), nullable=True)
    source_url = Column(Text, nullable=True)
    raw = Column(JSON, nullable=True)
    sizes = Column(JSON, nullable=True)
    # [[url, [[chữ, x0, y0, x1, y1], ...]], ...]
    images = Column(JSON, nullable=True)
    # Trang nguồn đã trả bảng thông số và đã lưu đủ.
    specs_done_at = Column(DateTime(timezone=True), nullable=True)
    # Mọi ảnh của sản phẩm đã đọc chữ xong.
    ocr_done_at = Column(DateTime(timezone=True), nullable=True)
    captured_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
