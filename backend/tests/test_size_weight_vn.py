import json
from pathlib import Path

import pytest

from app.services.import_vipomall_scraper import vipomall_api_detail_to_product_data
from app.services.product_info_web_compact import compact_product_info_for_web
from app.services.size_weight_vn import (
    apply_vn_kg_to_scraped_sizes,
    convert_size_label_chinese_weight_to_vn_kg,
    size_labels_to_vn_kg,
)

CASES = json.loads((Path(__file__).parent / "fixtures" / "size_weight_cases.json").read_text(encoding="utf-8"))


def test_kg_labels_stay_and_jin_becomes_half():
    assert (
        convert_size_label_chinese_weight_to_vn_kg("2XL [đề nghị 100-115 kg]")
        == "2XL [đề nghị 100-115 kg]"
    )
    assert (
        convert_size_label_chinese_weight_to_vn_kg("3XL [đề nghị 115-130 kg]")
        == "3XL [đề nghị 115-130 kg]"
    )
    assert (
        convert_size_label_chinese_weight_to_vn_kg("4XL [khuyến nghị 130-145 kg]")
        == "4XL [khuyến nghị 130-145 kg]"
    )
    assert (
        convert_size_label_chinese_weight_to_vn_kg("5XL [đề nghị 145-160 kg]")
        == "5XL [đề nghị 145-160 kg]"
    )
    assert (
        convert_size_label_chinese_weight_to_vn_kg("L [khuyến nghị 75-90 kg]")
        == "L [khuyến nghị 75-90 kg]"
    )
    assert (
        convert_size_label_chinese_weight_to_vn_kg("XL [khuyến nghị 90-100 kg]")
        == "XL [khuyến nghị 90-100 kg]"
    )
    assert convert_size_label_chinese_weight_to_vn_kg("M 【 40-52.5kg 】") == "M 【 40-52.5 kg 】"
    assert convert_size_label_chinese_weight_to_vn_kg("2XL 建议115-130斤") == "2XL đề nghị 57.5-65 kg"
    assert convert_size_label_chinese_weight_to_vn_kg("L [đề nghị 80-95 kg]") == "L [đề nghị 80-95 kg]"
    assert convert_size_label_chinese_weight_to_vn_kg("M 建议50-60公斤") == "M đề nghị 50-60 kg"
    assert convert_size_label_chinese_weight_to_vn_kg("XL 推荐 90-100 kg") == "XL khuyến nghị 90-100 kg"


def test_metric_jin_gongjin_stays_and_plain_size_untouched():
    assert convert_size_label_chinese_weight_to_vn_kg("38") == "38"
    assert convert_size_label_chinese_weight_to_vn_kg("dài 80-90 cm") == "dài 80-90 cm"


@pytest.mark.parametrize("product", CASES["products"], ids=lambda p: p["offer"])
def test_real_vipomall_labels_follow_the_chinese_original(product):
    pairs = [(x["label"], x["original"]) for x in product["items"]]
    assert size_labels_to_vn_kg(pairs) == product["kg"]


@pytest.mark.parametrize("group", CASES["groups"], ids=lambda g: g["labels"][0])
def test_labels_without_original_are_judged_per_product(group):
    assert size_labels_to_vn_kg([(x, "") for x in group["labels"]]) == group["kg"]
    # Đã là kg thì chạy lại không bị chia đôi lần nữa.
    assert size_labels_to_vn_kg([(x, "") for x in group["kg"]]) == group["kg"]


def _api_detail(sizes):
    return {
        "product_name": "Áo",
        "product_sku_info_list": [
            {
                "sku_id": str(i),
                "price": 135,
                "stock": 500,
                "sku_prop_list": [
                    {"prop_name": "Màu sắc", "original_prop_name": "颜色", "value_name": "Đen", "original_value_name": "Đen"},
                    {"prop_name": "Kích cỡ", "original_prop_name": "尺码", "value_name": label, "original_value_name": zh},
                ],
            }
            for i, (label, zh) in enumerate(sizes)
        ],
    }


@pytest.mark.parametrize(
    "translated",
    [("170/M ( 50-60kg )", "175/L ( 60-70kg )"), ("170/M ( 100-120 kg )", "175/L ( 120-140 cân )")],
    ids=["da-doi-sang-kg", "chua-doi"],
)
def test_vipomall_api_import_ends_in_real_kg(translated):
    detail = _api_detail(list(zip(translated, ("170/M（100-120斤）", "175/L（120-140斤）"))))
    product = vipomall_api_detail_to_product_data(detail, "https://vipomall.vn/san-pham/810507973447", "810507973447")
    # Bước lưu nháp và bước đăng đều gọi lại hàm này.
    apply_vn_kg_to_scraped_sizes(product)
    apply_vn_kg_to_scraped_sizes(product)
    assert [s.replace(" ", "") for s in product["sizes"]] == ["170/M(50-60kg)", "175/L(60-70kg)"]
    pairs = product["product_info"]["variants"]["price_pairs"]
    assert {p["size"] for p in pairs} == set(product["sizes"])


def test_two_sizes_sharing_one_broken_translation_stay_separate():
    junk = "B5-05=giá trị thông số Kd, (cài 2)"
    detail = _api_detail([(junk, "185/2XL【推荐155-170斤】"), (junk, "195/4XL【推荐185-200斤】")])
    product = vipomall_api_detail_to_product_data(detail, "https://vipomall.vn/san-pham/1", "1")
    assert product["sizes"] == ["185/2XL【khuyến nghị 77.5-85 kg】", "195/4XL【khuyến nghị 92.5-100 kg】"]


def test_apply_updates_sizes_and_pairs_once_and_flag_survives_compact():
    product = {
        "sizes": ["2XL [đề nghị 115-130 kg]", "L [đề nghị 80-95 kg]", "M 建议80-105斤"],
        "product_info": {
            "variants": {
                "sizes": "2XL [đề nghị 115-130 kg], L [đề nghị 80-95 kg]",
                "price_pairs": [
                    {"color": "Tím", "size": "2XL [đề nghị 115-130 kg]", "price": 1},
                    {"color": "Be", "size": "M 建议80-105斤", "price": 1},
                ],
            }
        },
    }
    apply_vn_kg_to_scraped_sizes(product)
    apply_vn_kg_to_scraped_sizes(product)
    assert product["sizes"] == ["2XL [đề nghị 57.5-65 kg]", "L [đề nghị 40-47.5 kg]", "M đề nghị 40-52.5 kg"]
    variants = product["product_info"]["variants"]
    assert variants["sizes"] == "2XL [đề nghị 57.5-65 kg], L [đề nghị 40-47.5 kg]"
    assert [p["size"] for p in variants["price_pairs"]] == ["2XL [đề nghị 57.5-65 kg]", "M đề nghị 40-52.5 kg"]
    product["product_info"]["variants"]["source"] = "vipomall"
    compact_product_info_for_web(product)
    assert product["product_info"]["variants"]["size_weight_vn_kg"] is True
