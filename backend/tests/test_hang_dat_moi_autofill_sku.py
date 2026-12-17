"""Tests parse mã đặt Hàng Đặt Mới (cột Q)."""
from app.services.google_sheets_hang_dat_moi_autofill import parse_order_sku_base


def test_parse_order_sku_accepts_base_and_slash_variants():
    assert parse_order_sku_base("C0156/") == "C0156"
    assert parse_order_sku_base("C0156/XL") == "C0156"
    assert parse_order_sku_base("C0156/XL/2") == "C0156"
    assert parse_order_sku_base("c0156/xl/2") == "C0156"
    assert parse_order_sku_base("H9287/39/1") == "H9287"
    assert parse_order_sku_base("  T0116/2XL/1  ") == "T0116"


def test_parse_order_sku_rejects_other_formats():
    assert parse_order_sku_base("") is None
    assert parse_order_sku_base("C0156") is None  # thiếu /
    assert parse_order_sku_base("ABC") is None
    assert parse_order_sku_base("0156") is None
    assert parse_order_sku_base("C015") is None
    assert parse_order_sku_base("C01566") is None
    assert parse_order_sku_base("CC0156") is None
    assert parse_order_sku_base("mã đặc biệt") is None
    assert parse_order_sku_base("ZALO") is None
    assert parse_order_sku_base("709384705862") is None


def test_autofill_columns_include_s_and_t():
    from app.services import google_sheets_hang_dat_moi_autofill as m

    assert m._COL_S == "S"
    assert m._COL_T == "T"
    assert m._COL_U == "U"
    assert m._COL_W == "W"
    assert m._COL_AB == "AB"


def test_phone_match_key_normalizes_vn_numbers():
    from app.services.google_sheets_hang_dat_moi_autofill import phone_match_key

    assert phone_match_key("913284582") == "913284582"
    assert phone_match_key("0913284582") == "913284582"
    assert phone_match_key("+84 913.284.582") == "913284582"
    assert phone_match_key("12345") == ""
    assert phone_match_key("") == ""


def _run_row(cur_t, phone, order_cache, backfill_only=False):
    from types import SimpleNamespace
    from app.services import google_sheets_hang_dat_moi_autofill as m

    prod = SimpleNamespace(
        name="Áo", price=100000, link_default="http://x", shop_name_chinese="shop", shop_name=""
    )
    updates, stats = [], {k: 0 for k in (
        "matched", "skipped_format", "filled", "cleared", "unchanged", "not_found", "phone_mismatch"
    )}
    m._apply_row_update(
        t_esc="'S'", rnum=5, q_raw="C0156/XL/1", phone_raw=phone,
        cur_s="", cur_t=cur_t, cur_u="", cur_w="", cur_ab="",
        backfill_only=backfill_only, product_cache={"C0156": prod},
        order_cache=order_cache, db=None, updates=updates, stats=stats,
    )
    return {u["range"].split("!")[1]: u["values"][0][0] for u in updates}, stats


def test_order_code_filled_only_when_phone_matches():
    cache = {("C0156", "913284582"): "DH2318", ("C0156", "999999999"): ""}
    got, _ = _run_row("", "0913284582", cache)
    assert got["T5"] == "DH2318"

    got, stats = _run_row("", "999999999", cache)
    assert "T5" not in got and stats["phone_mismatch"] == 1
    assert got["S5"] == "Áo"  # các cột khác vẫn điền

    got, _ = _run_row("", "", cache)  # chưa có SĐT
    assert "T5" not in got


def test_phone_mismatch_keeps_manual_t_but_clears_stale_auto_code():
    cache = {("C0156", "999999999"): ""}
    got, _ = _run_row("ZALO", "999999999", cache)
    assert "T5" not in got
    got, _ = _run_row("DH2000", "999999999", cache)
    assert got["T5"] == ""
    got, _ = _run_row("", "999999999", cache, backfill_only=True)
    assert "T5" not in got
