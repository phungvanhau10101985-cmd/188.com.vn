from datetime import date, datetime, timedelta, timezone
from io import BytesIO

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.marketing_banner import MarketingBannerAsset
from app.models.user import User
from app.services import marketing_banner as svc


def _allow_bunny_probe(monkeypatch):
    monkeypatch.setattr(svc, "_probe_bunny_before_image", lambda **kwargs: None)


def _skip_gpt(monkeypatch):
    """Banner sinh nhật thử GPT trước. Test giữ đường Gemini, không gọi OpenAI."""

    def _no_gpt(_prompt):
        raise RuntimeError("gpt skipped in test")

    monkeypatch.setattr(svc, "gpt_generate_image_from_text", _no_gpt)


def _png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (2100, 900), "#ea580c").save(stream, format="PNG")
    return stream.getvalue()


def _session(*, with_users: bool = False):
    engine = create_engine("sqlite:///:memory:")
    if with_users:
        User.__table__.create(engine)
    MarketingBannerAsset.__table__.create(engine)
    return sessionmaker(bind=engine)()


def test_campaign_key_reuses_month_day_and_changes_with_real_discount():
    assert svc.campaign_key("sale", 9, 9, 6) == "sale-09-09-p6"
    assert svc.campaign_key("sale", 9, 9, 8) == "sale-09-09-p8"
    assert svc.campaign_key("birthday", 1, 2, 10) == "birthday-02-01-p10"
    assert svc.campaign_key("warehouse", 0, 0, 30) == "warehouse-p30"
    assert svc.campaign_key("warehouse", 0, 0, 30.0) == "warehouse-p30"
    assert svc.campaign_key("warehouse", 0, 0, 60) == "warehouse-p60"


def test_fit_banner_bytes_shrinks_wide_image_and_keeps_narrow_bytes():
    wide = svc.fit_banner_bytes(_png_bytes())
    with Image.open(BytesIO(wide)) as image:
        assert image.size == (1600, 686)
        assert image.format == "JPEG"
    narrow_buf = BytesIO()
    Image.new("RGB", (800, 400), "#ffffff").save(narrow_buf, format="PNG")
    narrow = narrow_buf.getvalue()
    assert svc.fit_banner_bytes(narrow) == narrow


def test_prompts_lock_date_percent_and_single_21_9_image():
    sale = svc.build_banner_prompt(
        kind="sale",
        day=9,
        month=9,
        discount_percent=6,
        copy={
            "verse": "Deal vui đúng hẹn - chọn liền hôm nay",
            "cta": "SĂN DEAL NGAY",
            "art_direction": "editorial tối giản",
        },
    )
    birthday = svc.build_banner_prompt(
        kind="birthday", day=5, month=9, discount_percent=10
    )
    assert "21:9" in sale
    assert "SALE 9.9 - GIẢM 6%" in sale
    assert "Deal vui đúng hẹn - chọn liền hôm nay" in sale
    assert "Nút CTA ghi nguyên văn" in sale
    assert "MỪNG SINH NHẬT 05/09 - TẶNG 10%" in birthday
    assert "Không ghi tên khách" in birthday
    assert "Nút CTA ghi nguyên văn" in birthday
    warehouse = svc.build_banner_prompt(
        kind="warehouse",
        day=0,
        month=0,
        discount_percent=30,
        copy={
            "verse": "Hàng kho giá sốc - chốt liền hôm nay",
            "cta": "SĂN HÀNG KHO",
            "art_direction": "lửa nóng cháy hàng",
        },
    )
    assert "SALE KHO - GIẢM 30%" in warehouse
    assert "Hàng kho giá sốc - chốt liền hôm nay" in warehouse
    assert "SĂN HÀNG KHO" in warehouse
    assert "Nút CTA ghi nguyên văn" in warehouse
    for prompt in (sale, birthday, warehouse):
        lowered = prompt.lower()
        assert "mobile" not in lowered
        assert "desktop" not in lowered
        assert "điện thoại" not in lowered
        assert "smartphone" not in lowered
        assert "mockup" not in lowered


def test_generate_deduplicates_and_force_replaces_previous_image(monkeypatch):
    db = _session()
    raw = _png_bytes()
    deleted_urls: list[str] = []
    _allow_bunny_probe(monkeypatch)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", lambda *a, **k: raw)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": f"Câu sáng tạo phiên bản {kwargs['version']}",
            "cta": "MUA NGAY",
            "art_direction": f"phong cách {kwargs['version']}",
        },
    )
    monkeypatch.setattr(
        svc,
        "_upload_banner",
        lambda data, *, kind, key, version: f"https://cdn.test/{key}/v{version}.png",
    )
    def _capture_deleted(urls):
        items = list(urls)
        deleted_urls.extend(items)
        return len(items)

    monkeypatch.setattr(svc, "delete_bunny_storage_objects_for_urls", _capture_deleted)
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)

    first = svc.generate_banner(
        db,
        kind="sale",
        day=9,
        month=9,
        discount_percent=6,
    )
    first_id = first.id
    first_url = first.image_url
    reused = svc.generate_banner(
        db,
        kind="sale",
        day=9,
        month=9,
        discount_percent=6,
    )
    replacement = svc.generate_banner(
        db,
        kind="sale",
        day=9,
        month=9,
        discount_percent=6,
        force=True,
    )

    assert reused.id == first_id
    assert replacement.id != first_id
    assert replacement.version == 2
    assert "Câu sáng tạo phiên bản 2" in replacement.prompt
    assert replacement.is_active is True
    remaining = db.query(MarketingBannerAsset).all()
    assert [row.id for row in remaining] == [replacement.id]
    assert db.query(MarketingBannerAsset).filter_by(id=first_id).first() is None
    assert first_url in deleted_urls
    assert replacement.image_width == 1600
    assert replacement.image_height == 686


def test_failed_force_keeps_previous_ready_image(monkeypatch):
    db = _session()
    raw = _png_bytes()
    _allow_bunny_probe(monkeypatch)
    _skip_gpt(monkeypatch)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", lambda *a, **k: raw)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Deal vui đúng hẹn - chọn liền hôm nay",
            "cta": "MUA NGAY",
            "art_direction": "editorial tối giản",
        },
    )
    monkeypatch.setattr(
        svc,
        "_upload_banner",
        lambda data, *, kind, key, version: f"https://cdn.test/{key}/v{version}.png",
    )
    monkeypatch.setattr(svc, "delete_bunny_storage_objects_for_urls", lambda urls: 0)
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)

    first = svc.generate_banner(
        db,
        kind="birthday",
        day=9,
        month=9,
        discount_percent=10,
    )

    def _boom(*_a, **_k):
        raise RuntimeError("gemini down")

    monkeypatch.setattr(svc, "gemini_generate_image_from_text", _boom)
    try:
        svc.generate_banner(
            db,
            kind="birthday",
            day=9,
            month=9,
            discount_percent=10,
            force=True,
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("force generate phải thất bại")

    ready = (
        db.query(MarketingBannerAsset)
        .filter(MarketingBannerAsset.status == "ready")
        .all()
    )
    assert len(ready) == 1
    assert ready[0].id == first.id
    assert ready[0].is_active is True
    failed = (
        db.query(MarketingBannerAsset)
        .filter(MarketingBannerAsset.status == "failed")
        .all()
    )
    assert len(failed) == 1


def test_ensure_daily_banners_creates_at_most_one_and_reports_pending(monkeypatch):
    db = _session(with_users=True)
    db.add_all(
        [
            User(email="a@example.com", date_of_birth=date(1990, 9, 7), is_active=True),
            User(email="b@example.com", date_of_birth=date(1991, 9, 8), is_active=True),
            User(email="c@example.com", date_of_birth=date(1992, 9, 9), is_active=True),
        ]
    )
    db.commit()
    raw = _png_bytes()
    _allow_bunny_probe(monkeypatch)
    _skip_gpt(monkeypatch)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", lambda *a, **k: raw)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Tuổi mới an vui - quà riêng trao tay",
            "cta": "NHẬN QUÀ CỦA TÔI",
            "art_direction": "ấm áp sang trọng",
        },
    )
    monkeypatch.setattr(
        svc,
        "_upload_banner",
        lambda data, *, kind, key, version: f"https://cdn.test/{key}/v{version}.png",
    )
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)
    monkeypatch.setattr(svc, "list_upcoming_events", lambda db, limit=12: [])
    monkeypatch.setattr(svc, "upcoming_holiday_codes", lambda db, today, ahead_days=14: [])

    import app.services.warehouse_clearance as warehouse_svc

    monkeypatch.setattr(
        warehouse_svc,
        "get_warehouse_clearance_settings",
        lambda db: (False, 0),
    )

    first = svc.ensure_daily_banners(
        db, today=date(2026, 9, 7), max_create=1, notify_admin=False
    )
    assert first["sale_icons"]["skipped"] == 1
    assert first["birthday"]["created"] == 1
    assert first["birthday"]["reused"] == 0
    assert first["birthday"]["pending"] == 2
    assert first["birthday"]["failed"] == 0

    second = svc.ensure_daily_banners(
        db, today=date(2026, 9, 7), max_create=1, notify_admin=False
    )
    assert second["birthday"]["created"] == 1
    assert second["birthday"]["reused"] == 1
    assert second["birthday"]["pending"] == 1

    rest = svc.ensure_daily_banners(
        db, today=date(2026, 9, 7), max_create=8, notify_admin=False
    )
    assert rest["birthday"]["created"] == 1
    assert rest["birthday"]["reused"] == 2
    assert rest["birthday"]["pending"] == 0
    ready = (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == "birthday",
            MarketingBannerAsset.status == "ready",
        )
        .count()
    )
    assert ready == 3


def test_bunny_401_is_recorded_and_skips_image_model(monkeypatch):
    db = _session()
    image_calls = {"n": 0}

    def _image(*_a, **_k):
        image_calls["n"] += 1
        return _png_bytes()

    monkeypatch.setattr(svc, "gemini_generate_image_from_text", _image)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Tuổi mới an vui - quà riêng trao tay",
            "cta": "NHẬN QUÀ CỦA TÔI",
            "art_direction": "ấm áp sang trọng",
        },
    )
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ZONE_NAME", "zone-test")
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ACCESS_KEY", "bad-key")
    monkeypatch.setattr(svc.settings, "BUNNY_CDN_PUBLIC_BASE", "https://cdn.test")

    def _put(**_kwargs):
        raise RuntimeError("Bunny PUT 401: Unauthorized")

    monkeypatch.setattr(svc, "upload_file_to_zone", _put)
    deleted = {"n": 0}
    monkeypatch.setattr(svc, "delete_file_from_zone", lambda **_kwargs: deleted.__setitem__("n", deleted["n"] + 1))
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)
    sent = {"n": 0}
    monkeypatch.setattr(
        svc,
        "_notify_banner_error",
        lambda db, row, *, reason: sent.__setitem__("n", sent["n"] + 1),
    )

    try:
        svc.generate_banner(db, kind="birthday", day=7, month=9, discount_percent=10, notify_admin=False)
    except RuntimeError as exc:
        assert "401" in str(exc)
        assert "Không gọi model ảnh" in str(exc)
    else:
        raise AssertionError("probe 401 phải dừng trước Gemini")

    assert image_calls["n"] == 0
    assert deleted["n"] == 0
    failed = db.query(MarketingBannerAsset).filter_by(status="failed").one()
    assert "401" in (failed.error_message or "")
    assert sent["n"] == 1


def test_bunny_probe_deletes_small_file_after_successful_write(monkeypatch):
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ZONE_NAME", "zone-test")
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ACCESS_KEY", "good-key")
    monkeypatch.setattr(svc.settings, "BUNNY_CDN_PUBLIC_BASE", "https://cdn.test")
    uploaded = {}

    def _put(**kwargs):
        uploaded["path"] = kwargs["remote_path"]
        uploaded["data"] = kwargs["data"]

    deleted = {"n": 0, "path": ""}
    monkeypatch.setattr(svc, "upload_file_to_zone", _put)

    def _delete(**kwargs):
        deleted["n"] += 1
        deleted["path"] = kwargs["remote_path"]
        return True

    monkeypatch.setattr(svc, "delete_file_from_zone", _delete)

    svc._probe_bunny_before_image(kind="sale", key="sale-10-10-p8", version=1)
    assert uploaded["data"] == b"ok"
    assert uploaded["path"].endswith("/marketing-banners/_probe/write-check.txt")
    assert deleted["path"] == uploaded["path"]
    assert deleted["n"] == 1


def test_bunny_probe_retries_delete_so_the_file_does_not_stay(monkeypatch):
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ZONE_NAME", "zone-test")
    monkeypatch.setattr(svc.settings, "BUNNY_STORAGE_ACCESS_KEY", "good-key")
    monkeypatch.setattr(svc.settings, "BUNNY_CDN_PUBLIC_BASE", "https://cdn.test")
    monkeypatch.setattr(svc, "upload_file_to_zone", lambda **kwargs: None)
    calls = {"n": 0}

    def _delete(**_kwargs):
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(svc, "delete_file_from_zone", _delete)
    svc._probe_bunny_before_image(kind="sale", key="sale-10-10-p8", version=1)
    assert calls["n"] == 2


def test_banner_stops_after_three_failures_and_emails_admin_once(monkeypatch):
    db = _session(with_users=True)
    db.add(User(email="a@example.com", date_of_birth=date(1990, 9, 7), is_active=True))
    db.commit()
    calls = {"image": 0, "email": []}

    def _boom(*_a, **_k):
        calls["image"] += 1
        raise RuntimeError("gemini down")

    _allow_bunny_probe(monkeypatch)
    _skip_gpt(monkeypatch)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", _boom)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Tuổi mới an vui - quà riêng trao tay",
            "cta": "NHẬN QUÀ CỦA TÔI",
            "art_direction": "ấm áp sang trọng",
        },
    )
    monkeypatch.setattr(svc, "_admin_recipient_emails", lambda db: ["admin@example.com"])
    monkeypatch.setattr(
        svc,
        "send_email",
        lambda to, subject, body, html_body, prevent_threading=True: calls["email"].append(subject),
    )
    monkeypatch.setattr(svc, "list_upcoming_events", lambda db, limit=12: [])
    monkeypatch.setattr(svc, "upcoming_holiday_codes", lambda db, today, ahead_days=14: [])

    import app.services.warehouse_clearance as warehouse_svc

    monkeypatch.setattr(warehouse_svc, "get_warehouse_clearance_settings", lambda db: (False, 0))

    for _ in range(3):
        result = svc.ensure_daily_banners(db, today=date(2026, 9, 7), max_create=1, notify_admin=False)
        assert result["birthday"]["failed"] == 1
        assert result["birthday"]["stopped"] == 0
    assert calls["image"] == 3
    assert calls["email"] == [
        "[188.com.vn] Banner sinh nhật 09-07 lỗi lần 1",
        "[188.com.vn] Banner sinh nhật 09-07 lỗi lần 2",
        "[188.com.vn] Banner sinh nhật 09-07 lỗi lần 3 — dừng tạo",
    ]

    stopped = svc.ensure_daily_banners(db, today=date(2026, 9, 7), max_create=1, notify_admin=False)
    assert stopped["birthday"]["stopped"] == 1
    assert stopped["birthday"]["failed"] == 0
    assert calls["image"] == 3
    assert len(calls["email"]) == 3


def test_birthday_targets_only_dates_with_active_customers():
    db = _session(with_users=True)
    db.add_all(
        [
            User(email="active@example.com", date_of_birth=date(1990, 9, 12), is_active=True),
            User(email="inactive@example.com", date_of_birth=date(1991, 9, 13), is_active=False),
            User(email="later@example.com", date_of_birth=date(1992, 9, 20), is_active=True),
        ]
    )
    db.commit()

    targets = svc._birthday_dates_with_customers(db, date(2026, 9, 5))
    assert targets == [date(2026, 9, 12)]


def test_february_29_customer_uses_february_28_in_non_leap_year():
    db = _session(with_users=True)
    db.add(
        User(
            email="leap@example.com",
            date_of_birth=date(1992, 2, 29),
            is_active=True,
        )
    )
    db.commit()

    targets = svc._birthday_dates_with_customers(db, date(2026, 2, 21))
    assert targets == [date(2026, 2, 28)]


def test_birthday_test_prefers_existing_asset_inside_next_seven_days():
    db = _session()
    row = MarketingBannerAsset(
        kind="birthday",
        campaign_key=svc.campaign_key("birthday", 9, 9, 10),
        date_key="09-09",
        discount_percent=10,
        image_url="https://cdn.test/birthday-09-09.png",
        aspect_ratio="21:9",
        prompt="test",
        provider="gemini",
        model="gemini-test",
        status="ready",
        version=1,
        is_active=True,
    )
    db.add(row)
    db.commit()

    found, event_date = svc.find_test_birthday_asset(db, today=date(2026, 9, 5))
    assert found is not None
    assert found.id == row.id
    assert event_date == date(2026, 9, 9)


def test_warehouse_banner_reuses_percent_and_creates_new_percent(monkeypatch):
    db = _session()
    raw = _png_bytes()
    _allow_bunny_probe(monkeypatch)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", lambda *a, **k: raw)
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Hàng kho giá sốc - chốt liền hôm nay",
            "cta": "SĂN HÀNG KHO",
            "art_direction": "lửa nóng cháy hàng",
        },
    )
    monkeypatch.setattr(
        svc,
        "_upload_banner",
        lambda data, *, kind, key, version: f"https://cdn.test/{key}/v{version}.png",
    )
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)

    first = svc.ensure_warehouse_banner(db, discount_percent=30)
    reused = svc.ensure_warehouse_banner(db, discount_percent=30)
    sixty = svc.ensure_warehouse_banner(db, discount_percent=60)
    hidden = svc.ensure_warehouse_banner(db, discount_percent=0)

    assert first is not None
    assert reused is not None
    assert sixty is not None
    assert reused.id == first.id
    assert sixty.id != first.id
    assert first.campaign_key == "warehouse-p30"
    assert sixty.campaign_key == "warehouse-p60"
    assert first.date_key == "kho"
    assert "SALE KHO - GIẢM 30%" in first.prompt
    assert "SALE KHO - GIẢM 60%" in sixty.prompt
    assert hidden is None
    assert svc.find_active_warehouse_asset(db, 30).id == first.id


def test_holiday_campaign_key_has_no_date_or_percent():
    assert svc.campaign_key("holiday", 0, 0, 12, occasion_code="tet") == "holiday-tet"
    assert svc.campaign_key("holiday", 14, 2, 8, occasion_code="valentine") == "holiday-valentine"
    assert svc.holiday_code_from_campaign_key("holiday-phu-nu-83") == "phu-nu-83"


def test_holiday_prompt_names_occasion_without_dates():
    from app.services.holiday_schedule import BANNER_HEADLINES, CATALOG

    for code in ("tet", "valentine", "phu-nu-83", "phu-nu-2010", "nha-giao", "dai-le", "thieu-nhi"):
        prompt = svc.build_banner_prompt(
            kind="holiday",
            day=0,
            month=0,
            discount_percent=8,
            occasion_code=code,
            occasion_name=CATALOG[code].name,
            copy={
                "verse": "Dịp lễ rộn ràng - chọn đồ mới ngay",
                "cta": "SĂN DEAL LỄ",
                "art_direction": "lễ hội thời trang",
            },
        )
        assert BANNER_HEADLINES[code] in prompt
        lowered = prompt.lower()
        assert "21:9" in prompt
        assert "không 14/2" in lowered or "cấm ghi ngày" in lowered
        assert "giảm 8%" not in lowered
        assert "2026" not in prompt
        assert "14/2" not in BANNER_HEADLINES[code]
        assert "8/3" not in BANNER_HEADLINES[code]
        assert "20/10" not in BANNER_HEADLINES[code]


def test_birthday_banner_prefers_gpt_and_falls_back_to_gemini(monkeypatch):
    raw = _png_bytes()
    gemini_calls = {"n": 0}

    def _gemini(*_a, **_k):
        gemini_calls["n"] += 1
        return raw

    monkeypatch.setattr(svc, "gpt_generate_image_from_text", lambda _prompt: raw)
    monkeypatch.setattr(svc, "gemini_generate_image_from_text", _gemini)

    _data, provider, model = svc._render_banner_pixels("banner sinh nhật", kind="birthday")
    assert provider == "openai"
    assert model == svc._gpt_image_model()
    assert gemini_calls["n"] == 0

    def _no_gpt(_prompt):
        raise RuntimeError("gpt down")

    monkeypatch.setattr(svc, "gpt_generate_image_from_text", _no_gpt)
    _data, provider, model = svc._render_banner_pixels("banner sinh nhật", kind="birthday")
    assert provider == "gemini"
    assert model == svc._gemini_image_model()
    assert gemini_calls["n"] == 1


def test_generate_holiday_banner_reuses_and_batch_skips_ready(monkeypatch):
    db = _session()
    raw = _png_bytes()
    _allow_bunny_probe(monkeypatch)
    monkeypatch.setattr(svc, "_render_banner_pixels", lambda prompt, *, kind: (raw, "openai", "gpt-image-2"))
    monkeypatch.setattr(
        svc,
        "generate_dynamic_copy",
        lambda **kwargs: {
            "verse": "Dịp lễ rộn ràng - chọn đồ mới ngay",
            "cta": "SĂN DEAL LỄ",
            "art_direction": "lễ hội thời trang",
        },
    )
    monkeypatch.setattr(
        svc,
        "_upload_banner",
        lambda data, *, kind, key, version: f"https://cdn.test/{key}/v{version}.png",
    )
    monkeypatch.setattr(svc, "_admin_preview_email", lambda db, row: None)

    first = svc.generate_banner(db, kind="holiday", occasion_code="tet")
    reused = svc.generate_banner(db, kind="holiday", occasion_code="tet")
    assert first.campaign_key == "holiday-tet"
    assert first.date_key == "le"
    assert reused.id == first.id
    assert "SALE TẾT" in first.prompt
    assert "2026" not in first.prompt
    assert first.provider == "openai"

    batch = svc.generate_all_holiday_banners(db, force=False, notify_admin=False)
    tet = next(item for item in batch["items"] if item["code"] == "tet")
    assert tet["status"] == "ready"
    assert batch["holiday"]["reused"] >= 1
    assert svc.find_active_holiday_asset(db, "tet").id == first.id


def test_banner_billing_402_backs_off_then_retries_after_cooldown(monkeypatch):
    db = _session(with_users=True)
    recent = datetime.now(timezone.utc) - timedelta(minutes=10)
    for version in (1, 2, 3):
        db.add(
            MarketingBannerAsset(
                kind="sale",
                campaign_key="sale-12-12-p8",
                date_key="12-12",
                discount_percent=8,
                aspect_ratio="21:9",
                prompt="test",
                provider="gemini",
                model="gemini-test",
                status="failed",
                version=version,
                is_active=False,
                error_message="Gemini HTTP 402: Your prepayment credits are depleted. [đã báo admin]",
                created_at=recent,
                updated_at=recent,
            )
        )
    db.commit()

    monkeypatch.setattr(
        svc,
        "list_upcoming_events",
        lambda db, limit=12: [{"event_date": "2026-12-12", "discount_percent": 8.0}],
    )
    import app.services.warehouse_clearance as warehouse_svc
    import app.services.marketing_icon as icon_svc

    monkeypatch.setattr(warehouse_svc, "get_warehouse_clearance_settings", lambda db: (False, 0))
    monkeypatch.setattr(
        icon_svc,
        "ensure_daily_sale_icons",
        lambda *a, **k: {"created": 0, "reused": 0, "failed": 0, "pending": 0, "skipped": 1, "stopped": 0},
    )

    called = {"n": 0}

    def _fake_generate(db, **kwargs):
        called["n"] += 1
        return MarketingBannerAsset(status="ready")

    monkeypatch.setattr(svc, "generate_banner", _fake_generate)

    # Trong 12h cooldown: tạm dừng, không gọi Gemini.
    during_cooldown = svc.ensure_daily_banners(db, today=date(2026, 12, 12), max_create=1, notify_admin=False)
    assert during_cooldown["sale"]["stopped"] == 1
    assert called["n"] == 0

    # Sau 12h: tự thử lại và tạo mới.
    old = datetime.now(timezone.utc) - timedelta(hours=13)
    db.query(MarketingBannerAsset).update({"created_at": old, "updated_at": old})
    db.commit()

    after_cooldown = svc.ensure_daily_banners(db, today=date(2026, 12, 12), max_create=1, notify_admin=False)
    assert after_cooldown["sale"]["created"] == 1
    assert after_cooldown["sale"]["stopped"] == 0
    assert called["n"] == 1


def test_banner_non_billing_failure_after_billing_retries_keeps_three_attempts():
    db = _session()
    old = datetime.now(timezone.utc) - timedelta(hours=13)
    for version in (1, 2, 3, 4):
        db.add(
            MarketingBannerAsset(
                kind="sale",
                campaign_key="sale-12-12-p8",
                date_key="12-12",
                discount_percent=8,
                aspect_ratio="21:9",
                prompt="test",
                provider="gemini",
                model="gemini-test",
                status="failed",
                version=version,
                is_active=False,
                error_message="Gemini HTTP 402: credits are depleted",
                created_at=old,
                updated_at=old,
            )
        )
    db.add(
        MarketingBannerAsset(
            kind="sale",
            campaign_key="sale-12-12-p8",
            date_key="12-12",
            discount_percent=8,
            aspect_ratio="21:9",
            prompt="test",
            provider="gemini",
            model="gemini-test",
            status="failed",
            version=5,
            is_active=False,
            error_message="Tạo ảnh bị treo (generating quá hạn).",
            created_at=old,
            updated_at=old,
        )
    )
    db.commit()

    blocked, _ = svc._banner_auto_retry_blocked(db, kind="sale", key="sale-12-12-p8")
    assert blocked is False
