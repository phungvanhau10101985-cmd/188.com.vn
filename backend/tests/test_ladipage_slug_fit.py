from types import SimpleNamespace

from app.services.ladipage_bootstrap import (
    LADIPAGE_SLUG_MAX,
    fit_ladipage_slug,
    single_product_ladipage_slug_source,
)


def test_fit_ladipage_slug_keeps_short_value():
    assert fit_ladipage_slug("ao-khoac") == "ao-khoac"


def test_fit_ladipage_slug_caps_length_and_reserves_suffix():
    raw = "a" * 400
    fitted = fit_ladipage_slug(raw, reserve=8)
    assert len(fitted) <= LADIPAGE_SLUG_MAX - 8
    assert not fitted.endswith("-")


def test_single_product_slug_uses_identifier_not_variant_name():
    product = SimpleNamespace(
        id=68045,
        product_id="A959201773951A188U7211",
        code="U7211",
        name="Áo khoác " + "biến thể " * 80,
    )
    assert single_product_ladipage_slug_source(product) == "A959201773951A188U7211"


def test_single_product_slug_falls_back_to_id():
    product = SimpleNamespace(id=12, product_id="", code=None, name="Tên rất dài")
    assert single_product_ladipage_slug_source(product) == "sp-12"
