"""Kiểm thử feed Meta Commerce TSV: chất liệu, thông số sản phẩm, giới hạn ký tự và chống rò rỉ dữ liệu nội bộ."""

from app.models.product import Product
from app.services.social_catalog_feed_tsv import META_TSV_COLUMNS, meta_row_values


def _product(**kwargs) -> Product:
    p = Product()
    for k, v in kwargs.items():
        setattr(p, k, v)
    return p


def _meta_dict(product: Product) -> dict[str, str]:
    row = meta_row_values(
        product,
        "https://188.com.vn",
        "https://188.com.vn",
        "VND",
        fb_product_category="Apparel & Accessories",
        google_product_category_default="Apparel & Accessories",
    )
    assert len(row) == len(META_TSV_COLUMNS)
    return {name: row[i] for i, name in enumerate(META_TSV_COLUMNS)}


def test_meta_feed_exports_material_column_and_full_product_specs():
    p = _product(
        id=62888,
        product_id="A834599388456a188X4005",
        code="X4005",
        name="Giày Mary Jane nữ đế bằng quai chéo",
        description="<p>Giày Mary Jane mềm mại, thanh lịch. Xem thêm https://example.com/spam</p>",
        price=600_000,
        available=100,
        category="Giày dép Nữ",
        subcategory="Giày búp bê",
        material="Mặt giày nhung, đế cao su, lót PU",
        style="Thanh lịch, nhẹ nhàng",
        occasion="Đi làm, dạo phố",
        color="",
        colors=[
            {"name": "Đỏ rượu", "img": "https://cdn.example/1.jpg", "price_cny": 55},
            {"name": "Màu đen", "img": "https://cdn.example/2.jpg", "price_cny": 55},
            {"name": "Màu nâu", "img": "https://cdn.example/3.jpg", "price_cny": 60},
        ],
        sizes=["35", "36", "37", "38", "39"],
        weight="0.6",
        origin="Nội địa Trung Quốc",
        features=["Chống trượt", "Êm chân"],
        cost_cny=55.0,
        shop_name="Xưởng Quảng Châu 1688",
        shop_name_chinese="广州鞋厂",
        product_info={
            "product_info": {
                "sku": "X4005",
                "material_vi": "Mặt giày nhung, đế cao su, lót PU",
                "target_audience_suggestion_vi": "Nữ 20-35 tuổi, công sở",
            },
            "specifications": {
                "upper_material": "Nhung mịn cao cấp",
                "thong_so_kich_thuoc_vi": "Mũi tròn cổ thấp, form chuẩn châu Á, sai số 1-2cm",
                "heel_height": "Gót thấp dưới 3cm",
                "weight_note_vi": "Nhẹ, thoáng chân",
                "style": "Thanh lịch, nhẹ nhàng",
                "occasion": "Đi làm, dạo phố",
            },
            "variants": {
                "colors": "Đỏ rượu, Màu đen, Màu nâu",
                "sizes": "35, 36, 37, 38, 39",
                "price_pairs": [
                    {"color": "Đỏ rượu", "size": "35", "price": 600000, "price_cny": 55, "sku_code": "5585889509554"},
                    {"color": "Màu nâu", "size": "39", "price": 650000, "price_cny": 60, "sku_code": "5585889509599"},
                ],
            },
        },
        consult_image_text={
            "_counterfeit": {"risk": False, "by_url": {}, "source": "gemini-3.8-flash", "checked": True},
            "https://img.example/size.jpg": [
                {"src": "鞋跟高度2.5cm", "vi": "Chiều cao gót 2.5cm"},
                {"src": "内里柔软透气", "vi": "Lót trong mềm thoáng khí"},
                {"src": "微信: abc12345", "vi": "WeChat abc12345"},
            ],
        },
    )

    cols = _meta_dict(p)

    # Dedicated Meta columns populated
    assert "material" in META_TSV_COLUMNS
    assert "Mặt giày nhung, đế cao su, lót PU" in cols["material"]
    assert "Nhung mịn cao cấp" in cols["material"]
    assert cols["color"] == "Đỏ rượu, Màu đen, Màu nâu"
    assert cols["size"] == "35, 36, 37, 38, 39"

    # Rich description contains all customer-facing consulting fields
    desc = cols["description"]
    assert "Mã sản phẩm: X4005" in desc
    assert "Chất liệu: Mặt giày nhung, đế cao su, lót PU; Nhung mịn cao cấp" in desc
    assert "Thông số & kích thước: Mũi tròn cổ thấp, form chuẩn châu Á, sai số 1-2cm" in desc
    assert "Chiều cao gót: Gót thấp dưới 3cm" in desc
    assert "Trọng lượng / độ dày: Nhẹ, thoáng chân; 0.6 kg" in desc
    assert "Màu sắc: Đỏ rượu, Màu đen, Màu nâu" in desc
    assert "Size: 35, 36, 37, 38, 39" in desc
    assert "Giá theo phân loại: 600.000đ – 650.000đ" in desc
    assert "Phong cách: Thanh lịch, nhẹ nhàng" in desc
    assert "Dịp sử dụng: Đi làm, dạo phố" in desc
    assert "Đối tượng phù hợp: Nữ 20-35 tuổi, công sở" in desc
    assert "Đặc điểm nổi bật: Chống trượt; Êm chân" in desc
    assert "Xuất xứ: Nội địa Trung Quốc" in desc
    assert "Danh mục: Giày dép Nữ > Giày búp bê" in desc
    assert "Chiều cao gót 2.5cm" in desc
    assert "Lót trong mềm thoáng khí" in desc

    # Must NOT leak internal/CNY/counterfeit/URL/WeChat data
    assert "https://" not in desc
    assert "price_cny" not in desc
    assert "5585889509554" not in desc
    assert "Xưởng Quảng Châu" not in desc
    assert "广州鞋厂" not in desc
    assert "_counterfeit" not in desc
    assert "abc12345" not in desc
    assert "\t" not in desc
    assert "\n" not in desc


def test_meta_feed_caps_long_title_color_size_and_preserves_full_info_in_description():
    long_name = "Áo khoác nam dáng dài lót lông cừu " + "siêu ấm chống gió mùa đông cao cấp " * 8
    many_colors = [{"name": f"Màu đặc biệt số {i}"} for i in range(1, 25)]
    many_sizes = [f"{s}【Đề xuất {50 + i * 5}-{55 + i * 5}kg】" for i, s in enumerate(["S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "6XL", "7XL"])]
    p = _product(
        id=99,
        product_id="A1072203524092a188Z1295",
        name=long_name,
        description="",
        price=1_540_000,
        colors=many_colors,
        sizes=many_sizes,
        is_warehouse_clearance=True,
    )

    cols = _meta_dict(p)

    assert len(cols["title"]) <= 200
    assert cols["title"].endswith("…")
    assert len(cols["color"]) <= 200
    assert len(cols["size"]) <= 200
    assert len(cols["description"]) <= 9500
    # Full title, short SKU after a188, last color, last size, and warehouse note preserved in description
    assert "Tên đầy đủ:" in cols["description"]
    assert "Mã sản phẩm: Z1295" in cols["description"]
    assert "Màu đặc biệt số 24" in cols["description"]
    assert "7XL【Đề xuất 95-100kg】" in cols["description"]
    assert "Hàng thanh lý kho có sẵn tại Việt Nam" in cols["description"]


def test_meta_feed_skips_blankish_material_and_never_emits_empty_description():
    p = _product(
        id=100,
        product_id="P100",
        name="Thắt lưng da nam khóa tự động",
        description="nan",
        material="NaN",
        color="null",
        price=350_000,
        product_info={"product_info": {"material_vi": "n/a"}, "specifications": {"upper_material": "-"}},
    )

    cols = _meta_dict(p)
    assert cols["material"] == ""
    assert cols["color"] == ""
    assert "Chất liệu:" not in cols["description"]
    assert "nan" not in cols["description"].lower()
    assert cols["description"] != ""
