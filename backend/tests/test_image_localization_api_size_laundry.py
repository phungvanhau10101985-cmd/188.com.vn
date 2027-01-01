"""Bảng size / giặt tẩy: local vẽ chữ, không xóa ảnh."""
import sys
from pathlib import Path
from unittest.mock import patch

_TOOL = Path(__file__).resolve().parents[1] / "app" / "services" / "image_localization_tool"
if str(_TOOL) not in sys.path:
    sys.path.insert(0, str(_TOOL))

from text_translator import TextTranslator  # noqa: E402


def _translator() -> TextTranslator:
    return TextTranslator()


SIZE_OCR = [
    {"text": "尺码表", "bbox": [0, 0, 100, 20]},
    {"text": "胸围", "bbox": [0, 30, 50, 50]},
    {"text": "S", "bbox": [60, 30, 80, 50]},
    {"text": "M", "bbox": [90, 30, 110, 50]},
    {"text": "L", "bbox": [120, 30, 140, 50]},
]

LAUNDRY_OCR = [
    {"text": "洗涤说明", "bbox": [0, 0, 120, 20]},
    {"text": "手洗", "bbox": [0, 30, 60, 50]},
    {"text": "不可漂白", "bbox": [0, 60, 100, 80]},
]


PARAM_OCR = [
    {"text": "PRODUCT PARAMETERS", "bbox": [80, 0, 220, 18]},
    {"text": "商品参数", "bbox": [100, 20, 180, 36]},
    {"text": "版型指数：", "bbox": [0, 50, 80, 66]},
    {"text": "紧身", "bbox": [10, 74, 40, 90]},
    {"text": "合体", "bbox": [50, 74, 80, 90]},
    {"text": "宽松", "bbox": [90, 74, 120, 90]},
    {"text": "柔软指数：", "bbox": [160, 50, 240, 66]},
    {"text": "超柔", "bbox": [220, 74, 250, 90]},
    {"text": "厚度指数：", "bbox": [0, 110, 80, 126]},
    {"text": "薄款", "bbox": [50, 134, 80, 150]},
    {"text": "超薄", "bbox": [90, 134, 120, 150]},
    {"text": "弹力指数：", "bbox": [160, 110, 240, 126]},
    {"text": "无弹", "bbox": [160, 134, 190, 150]},
    {"text": "超弹", "bbox": [220, 134, 250, 150]},
]


def test_product_parameter_chart_is_a_sheet():
    flags = _translator().size_laundry_flags(PARAM_OCR)
    assert flags.is_params is True
    assert flags.is_size is False
    assert flags.is_laundry is False
    assert flags.is_size_or_laundry is True


def test_comprehensive_poster_needs_size_and_laundry():
    tr = _translator()
    flags = tr.size_laundry_flags(SIZE_OCR + LAUNDRY_OCR)
    assert flags.is_size is True
    assert flags.is_laundry is True
    assert flags.comprehensive is True
    assert tr.size_laundry_flags(SIZE_OCR).comprehensive is False
    assert tr.size_laundry_flags(LAUNDRY_OCR).is_laundry is True
    assert tr.size_laundry_flags(LAUNDRY_OCR).comprehensive is False


def test_size_table_drawn_on_local_path():
    tr = _translator()
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Ngực"):
        result = tr.classify_and_process_blocks(SIZE_OCR, delete_size_and_laundry=True)
    assert result is not None
    processed, _ignore = result
    assert any(block[0] == "Ngực" for block in processed)


def test_size_table_preserved_when_api_mode_local_fallback():
    tr = _translator()
    assert tr.has_size_or_laundry_context(SIZE_OCR) is True
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Ngực"):
        result = tr.classify_and_process_blocks(SIZE_OCR, delete_size_and_laundry=False)
    assert result is not None


def test_laundry_drawn_locally_and_detected_for_api():
    tr = _translator()
    assert tr.has_size_or_laundry_context(LAUNDRY_OCR) is True
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Giặt tay"):
        local = tr.classify_and_process_blocks(LAUNDRY_OCR, delete_size_and_laundry=True)
        kept = tr.classify_and_process_blocks(LAUNDRY_OCR, delete_size_and_laundry=False)
    assert local is not None and kept is not None
    assert any(block[0] == "Giặt tay" for block in local[0])


def test_forbidden_still_deletes_even_when_preserve_size_laundry():
    tr = _translator()
    ocr = [{"text": "一件代发", "bbox": [0, 0, 100, 20]}]
    assert tr.classify_and_process_blocks(ocr, delete_size_and_laundry=False) is None


def test_empty_deepseek_keeps_original_instead_of_erasing():
    tr = _translator()
    ocr = [{"text": "精美立体压花", "bbox": [10, 20, 100, 40]}]
    with patch.object(tr, "call_deepseek_for_translation_single", return_value=""):
        result = tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True)
    assert result is not None
    processed, ignore = result
    assert processed == []
    assert len(ignore) == 1
    assert ignore[0][0] == "精美立体压花"
    assert list(ignore[0][1]) == [10, 20, 100, 40]


def test_deepseek_payload_disables_v4_thinking():
    tr = _translator()
    captured = {}

    class _Resp:
        status_code = 200
        content = b'{"choices":[{"message":{"content":"ok"}}]}'

        def json(self):
            return {"choices": [{"message": {"content": "Chất lượng cao"}}]}

    def _fake_completions(payload, **kwargs):
        captured.update(payload)
        return _Resp()

    with patch("text_translator.DEEPSEEK_API_KEY", "test-key"), patch(
        "text_translator.deepseek_chat_completions", _fake_completions
    ), patch("text_translator.deepseek_message_text", lambda body: "Chất lượng cao"):
        out = tr.call_deepseek_for_translation_single("高品质")
    assert out == "Chất lượng cao"
    assert captured.get("thinking") == {"type": "disabled"}
    assert captured.get("temperature") == 0.1
    assert captured.get("max_tokens") == 400
    user = captured["messages"][1]["content"]
    assert "REQUIREMENTS:" in user
    assert "Preserve all measurements" in user


def test_poster_label_asks_for_a_short_phrase_and_size_table_does_not():
    tr = _translator()
    poster = [{"text": "摇粒绒面料", "bbox": [20, 20, 160, 52]}]
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Vải nỉ") as translate:
        tr.classify_and_process_blocks(poster)
    budget = translate.call_args.kwargs.get("max_chars")
    assert isinstance(budget, int) and 8 <= budget <= 48

    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Vòng ngực") as translate:
        tr.classify_and_process_blocks(SIZE_OCR)
    assert translate.call_args.kwargs.get("max_chars") is None


def test_domain_on_label_keeps_image_and_blanks_url():
    """Tem SP có www… không được xóa cả ảnh biến thể."""
    tr = _translator()
    ocr = [
        {"text": "www.yongchuang.com", "bbox": [0, 0, 80, 20]},
        {"text": "好阀选永创", "bbox": [0, 40, 120, 60]},
    ]
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Van tốt"):
        result = tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True)
    assert result is not None
    processed, _ignore = result
    assert ("", (0, 0, 80, 20)) in processed or ("", [0, 0, 80, 20]) in processed
    assert any(block[0] == "Van tốt" for block in processed)


def test_dropship_keyword_still_deletes_image():
    tr = _translator()
    ocr = [{"text": "www.shop.com 一件代发", "bbox": [0, 0, 100, 20]}]
    assert tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True) is None


def test_return_phrase_is_erased_and_image_is_kept():
    tr = _translator()
    ocr = [
        {"text": "特殊靴子订制都不退换", "bbox": [0, 0, 180, 24]},
        {"text": "商品信息", "bbox": [0, 40, 80, 64]},
    ]
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Thông tin sản phẩm"):
        result = tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True)
    assert result is not None
    processed, _ignore = result
    assert processed[0][0] == ""
    assert any(block[0] == "Thông tin sản phẩm" for block in processed)


def test_classifier_keeps_size_chart_that_mentions_no_return():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    ocr = [
        {"text": "上筒宽", "bbox": [10, 10, 80, 30]},
        {"text": "特殊靴子订制都不退换", "bbox": [10, 200, 240, 230]},
        {"text": "尺码", "bbox": [10, 360, 80, 390]},
    ]
    result = clf.classify_image(ocr, [], "https://example.com/boot-detail.png")
    assert result.get("type") != "delete"


def test_exchange_word_without_return_still_deletes_image():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    result = clf.classify_image(
        [{"text": "换货", "bbox": [0, 0, 40, 20]}],
        [],
        "https://example.com/exchange.jpg",
    )
    assert result.get("type") == "delete"


def test_year_number_is_erased_and_other_text_is_translated():
    tr = _translator()
    assert tr._without_year_numbers("220225230235") is None
    assert tr._without_year_numbers("2022") == ""
    assert tr._without_year_numbers("2022年新款") == "新款"
    ocr = [
        {"text": "2022", "bbox": [0, 0, 40, 20]},
        {"text": "2024年新款", "bbox": [0, 30, 120, 50]},
        {"text": "220225230235240245250", "bbox": [0, 60, 200, 80]},
    ]
    assert tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True) is None


def test_classifier_keeps_size_chart_when_numbers_contain_a_year_span():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    ocr = [
        {"text": "上筒宽", "bbox": [10, 10, 80, 30]},
        {"text": "47cm", "bbox": [90, 10, 140, 30]},
        {"text": "220225230235240245250255260265", "bbox": [10, 400, 400, 430]},
        {"text": "尺码对照表", "bbox": [10, 360, 80, 390]},
    ]
    result = clf.classify_image(ocr, [], "https://example.com/shoe.png")
    assert result.get("type") != "delete"


def test_classifier_avoids_false_deletes_on_skus_and_benign_product_phrases():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    for benign in (
        [{"text": "货号 K2026-1 羊毛面料", "bbox": [0, 0, 160, 30]}],
        [{"text": "高性价比羊毛西服", "bbox": [0, 0, 160, 30]}],
        [{"text": "秋冬换季必备外套", "bbox": [0, 0, 160, 30]}],
        [{"text": "内衬方便换洗", "bbox": [0, 0, 160, 30]}],
        [{"text": "推荐体重 50-60kg 尺码推荐", "bbox": [0, 0, 200, 30]}],
        [{"text": "slick 顺滑面料", "bbox": [0, 0, 160, 30]}],
    ):
        res = clf.classify_image(benign, [], "https://example.com/good.jpg")
        assert res.get("type") != "delete", f"Xóa oan: {benign} -> {res}"

    for forbidden in (
        [{"text": "2022年新款上市", "bbox": [0, 0, 160, 30]}],
        [{"text": "热荐爆款", "bbox": [0, 0, 100, 30]}],
        [{"text": "批发价 99", "bbox": [0, 0, 100, 30]}],
        [{"text": "Click here 抢购", "bbox": [0, 0, 120, 30]}],
        [{"text": "购买须知 买家承担运费", "bbox": [0, 0, 180, 30]}],
    ):
        res = clf.classify_image(forbidden, [], "https://example.com/bad.jpg")
        assert res.get("type") == "delete", f"Không xóa: {forbidden} -> {res}"


def test_batch_deepseek_translates_multi_block_image_in_one_call():
    tr = _translator()
    ocr = [
        {"text": "枪驳领设计", "bbox": [10, 10, 150, 40]},
        {"text": "自然外翻挺括有型", "bbox": [10, 50, 220, 80]},
        {"text": "修身版型", "bbox": [10, 90, 140, 120]},
    ]
    batch_calls = []

    class _Resp:
        status_code = 200
        content = b"ok"

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"translations":[{"id":0,"text":"Thiết kế ve nhọn"},{"id":1,"text":"Ve lật tự nhiên đứng phom"},{"id":2,"text":"Phom ôm gọn"}]}'
                        }
                    }
                ]
            }

    def _fake_completions(payload, **kwargs):
        batch_calls.append(payload)
        return _Resp()

    with patch("text_translator.DEEPSEEK_API_KEY", "test-key"), patch(
        "text_translator.deepseek_chat_completions", _fake_completions
    ), patch("text_translator.deepseek_message_text", lambda b: b["choices"][0]["message"]["content"]):
        result = tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True)
    assert result is not None
    processed, _ignore = result
    assert [t for t, _ in processed] == [
        "Thiết kế ve nhọn",
        "Ve lật tự nhiên đứng phom",
        "Phom ôm gọn",
    ]
    assert len(batch_calls) == 1
    assert batch_calls[0].get("response_format") == {"type": "json_object"}
    assert batch_calls[0].get("thinking") == {"type": "disabled"}


def test_manufacturer_line_is_cleared_and_image_is_kept():
    tr = _translator()
    ocr = [
        {"text": "源头工厂", "bbox": [0, 0, 80, 24]},
        {"text": "不易起球", "bbox": [0, 40, 90, 64]},
    ]
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Không xù"):
        result = tr.classify_and_process_blocks(ocr, delete_size_and_laundry=True)
    assert result is not None
    processed, _ignore = result
    assert processed[0][0] == ""
    assert list(processed[0][1]) == [0, 0, 80, 24]
    assert any(block[0] == "Không xù" for block in processed)


def test_classifier_keeps_image_that_only_mentions_factory():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    ocr = [
        {"text": "源头工厂", "bbox": [8, 8, 80, 28]},
        {"text": "贡丝锦面料", "bbox": [8, 40, 120, 68]},
    ]
    result = clf.classify_image(ocr, [], "https://example.com/suit.jpg")
    assert result.get("type") != "delete"


def test_classifier_does_not_delete_product_photo_for_label_domain():
    from image_classifier import ImageClassifier

    clf = ImageClassifier()
    ocr = [
        {"text": "www.yongchuang.com", "bbox": [10, 10, 90, 30]},
        {"text": "好阀选永创", "bbox": [10, 200, 200, 240]},
    ]
    result = clf.classify_image(ocr, [], "https://example.com/valve.jpg")
    assert result.get("type") != "delete"


def test_chinese_jin_weight_converts_to_kg_and_spares_cm_column():
    tr = _translator()
    assert tr.process_jin_weight_text("94斤") == "47kg"
    assert tr.process_jin_weight_text("95斤") == "47.5kg"
    assert tr.process_jin_weight_text("90-100斤") == "45-50kg"
    items = [
        ("体重", (200, 10, 250, 30)),
        ("98", (205, 40, 240, 58)),
        ("胸围", (40, 10, 90, 30)),
        ("84", (45, 40, 80, 58)),
        ("体重/47kg", (20, 80, 140, 100)),
    ]
    replaced = tr.chinese_weight_replacements(items)
    assert replaced[1] == "49kg"
    assert 3 not in replaced
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Cân nặng"):
        processed, _ignored = tr.classify_and_process_blocks(
            [{"text": text, "bbox": list(bbox)} for text, bbox in items],
            delete_size_and_laundry=False,
        )
    drawn = {text for text, _bbox in processed}
    assert "49kg" not in drawn
    assert "84" not in drawn
    assert "Cân nặng" in drawn


def test_gpt_size_laundry_review_rejects_chinese_and_accepts_kg():
    tr = _translator()
    source = [
        {"text": "身高/165cm", "bbox": [10, 10, 120, 30]},
        {"text": "体重/47kg", "bbox": [130, 10, 220, 30]},
        {"text": "体重", "bbox": [200, 40, 250, 58]},
        {"text": "98", "bbox": [205, 70, 240, 88]},
    ]
    bad = [{"text": "Chiều cao/165cm 体重 98", "bbox": [10, 10, 200, 40]}]
    problems = tr.review_localized_size_laundry(source, bad)
    assert any("chữ Trung" in item for item in problems)
    assert any("49" in item for item in problems)

    good = [
        {"text": "Chiều cao/165cm", "bbox": [10, 10, 160, 30]},
        {"text": "Cân nặng/47kg", "bbox": [170, 10, 280, 30]},
        {"text": "Cân nặng (kg)", "bbox": [200, 40, 280, 58]},
        {"text": "49kg", "bbox": [205, 70, 250, 88]},
    ]
    assert tr.review_localized_size_laundry(source, good) == []


def test_laundry_ocr_noise_is_erased_and_hang_dry_is_corrected():
    tr = _translator()
    assert tr._is_ocr_noise_char("汹") is True
    assert tr._is_ocr_noise_char("薄") is False
    with patch.object(tr, "call_deepseek_for_translation_single", return_value="Phơi treo") as translate:
        processed, _ignored = tr.classify_and_process_blocks(
            [
                {"text": "汹", "bbox": [0, 0, 20, 20]},
                {"text": "悬挂明干", "bbox": [30, 0, 120, 24]},
            ],
            delete_size_and_laundry=False,
        )
    assert all(text != "汹" for text, _bbox in processed)
    assert translate.call_args[0][0] == "悬挂晾干"
