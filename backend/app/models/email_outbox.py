"""Hàng đợi email: mail đơn hàng gửi lỗi chờ gửi lại, mail nhắc / khuyến mãi chờ gửi giãn cách."""

from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.db.base import Base


class EmailOutbox(Base):
    __tablename__ = "email_outbox"
    __table_args__ = (Index("ix_email_outbox_due", "status", "priority", "next_attempt_at"),)

    id = Column(Integer, primary_key=True, index=True)
    # 0 = đơn hàng, 10 = tài khoản, 20 = nhắc / khuyến mãi (số nhỏ gửi trước)
    priority = Column(Integer, nullable=False)
    kind = Column(String(40), nullable=False)
    to_email = Column(String(255), nullable=False)
    subject = Column(Text, nullable=False)
    text_body = Column(Text, nullable=False, default="")
    html_body = Column(Text, nullable=True)
    message_id = Column(String(255), nullable=False)  # giữ nguyên khi gửi lại để hộp thư nhận ra mail trùng
    status = Column(String(20), nullable=False, default="pending")  # pending | sending | sent | failed | skipped
    attempts = Column(Integer, nullable=False, default=0)
    throttled = Column(Boolean, nullable=False, default=False)  # lần lỗi gần nhất do vượt hạn mức gửi
    last_error = Column(String(500), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
