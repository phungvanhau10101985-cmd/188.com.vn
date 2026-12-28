"""Nhật ký nhắc khách: giỏ chưa đặt (cart) và đơn chưa cọc (deposit)."""

from sqlalchemy import Column, DateTime, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import Base


class CustomerReminderLog(Base):
    """Mỗi dòng = một lần nhắc. UNIQUE (flow, subject_key, step) chống gửi trùng khi cron chạy chồng."""

    __tablename__ = "customer_reminder_logs"
    __table_args__ = (
        UniqueConstraint("flow", "subject_key", "step", name="uq_customer_reminder_flow_subject_step"),
    )

    id = Column(Integer, primary_key=True, index=True)
    flow = Column(String(20), nullable=False, index=True)  # cart | deposit
    subject_key = Column(String(120), nullable=False, index=True)
    step = Column(Integer, nullable=False)  # 1, 2, 3; 9 = hỏi lại đơn tồn đọng
    user_id = Column(Integer, nullable=True, index=True)
    email = Column(String(255), nullable=False, index=True)
    # plain: không ưu đãi | offer: tặng 10% | wallet: nhắc mã có sẵn | holdout: nhóm đối chứng
    variant = Column(String(20), nullable=False, default="plain")
    is_backlog = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="sending", index=True)  # sending | sent | failed
    attempts = Column(Integer, nullable=False, default=1)
    order_id = Column(Integer, nullable=True, index=True)
    grant_id = Column(Integer, nullable=True)
    offer_amount = Column(Numeric(12, 2), nullable=True)
    offer_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True, index=True)
