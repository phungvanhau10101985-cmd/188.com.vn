"""Khách đã đăng nhập đọc lịch sử tìm kiếm: không được trả ORM của phiên DB đã đóng."""
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints import user_behavior
from app.models.user import UserSearchHistory
from app.schemas.user import SearchHistoryResponse


def test_logged_in_search_history_survives_closed_session(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    UserSearchHistory.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add(UserSearchHistory(id=1, user_id=7, search_query="áo khoác", search_results_count=3))
        db.add(UserSearchHistory(id=2, user_id=8, search_query="người khác", search_results_count=1))
        db.commit()

    def dispose(sess):
        # Giống production: rollback làm hết hạn thuộc tính rồi đóng phiên.
        sess.rollback()
        sess.close()

    monkeypatch.setattr(user_behavior, "SessionLocal", factory)
    monkeypatch.setattr(user_behavior, "_dispose_session", dispose)

    rows = user_behavior.get_search_history(
        limit=20, current_user=SimpleNamespace(id=7), db=None, x_guest_session_id=None
    )

    payload = [SearchHistoryResponse.model_validate(r, from_attributes=True).model_dump() for r in rows]
    assert [(p["id"], p["search_query"], p["search_results_count"]) for p in payload] == [(1, "áo khoác", 3)]
