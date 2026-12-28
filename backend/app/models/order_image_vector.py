"""Vector ảnh (Gemini Embedding) của mọi ảnh sản phẩm có trong đơn — phục vụ nút «Tìm bằng ảnh»."""
from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, Text
from sqlalchemy.sql import func

from app.db.base import Base


class OrderImageVector(Base):
    __tablename__ = "order_image_vectors"

    id = Column(Integer, primary_key=True)
    # Đúng nguyên chuỗi order_items.product_image: nhiều đơn dùng chung một ảnh chỉ tạo vector một lần.
    image_url = Column(String(800), unique=True, index=True, nullable=False)
    # float32 đã chuẩn hóa độ dài 1; NULL = chưa tạo được (xem error).
    vector = Column(LargeBinary, nullable=True)
    model_version = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    error = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
