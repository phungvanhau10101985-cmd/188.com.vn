"""Unit tests cho Template Vector Sheet Renderer (bảng size / giặt tẩy / thông số)."""
import sys
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.services.image_localization_tool.nano_rules import apparel_sheet_kinds  # noqa: E402
from app.services.image_localization_tool.sheet_template_renderer import (  # noqa: E402
    _vivid_photo_ratio,
    detect_index_bar_active_indices,
    render_sheet_template_bgr,
    sanitize_and_validate_sheet_doc,
    try_render_sheet_template,
)


def _draw_synthetic_index_bars(scale: float = 1.0):
    """Tạo ảnh tổng hợp có 2 cột thanh chỉ số (4 thanh) tại vị trí 0, 1, 2, 1 để test bất biến độ phân giải."""
    w, h = int(round(750 * scale)), int(round(500 * scale))
    img = np.full((h, w, 3), 255, np.uint8)
    specs = [
        ("厚度指数", ["偏薄", "适中", "偏厚"], 0, 40, 120),
        ("长度指数", ["短款", "常规", "长款"], 1, 400, 120),
        ("弹力指数", ["无弹", "微弹", "超弹"], 2, 40, 280),
        ("柔软指数", ["偏硬", "适中", "柔软"], 1, 400, 280),
    ]
    blocks = []
    for key, opts, active_idx, bx0, by0 in specs:
        lx1 = int(round(bx0 * scale))
        ly1 = int(round(by0 * scale))
        lx2 = int(round((bx0 + 75) * scale))
        ly2 = int(round((by0 + 24) * scale))
        blocks.append({"text": key, "bbox": [lx1, ly1, lx2, ly2]})

        bar_x1 = int(round((bx0 + 95) * scale))
        bar_x2 = int(round((bx0 + 305) * scale))
        bar_y = int(round((by0 + 16) * scale))
        cv2.line(img, (bar_x1, bar_y), (bar_x2, bar_y), (160, 160, 160), max(2, int(round(2 * scale))))

        seg = (bar_x2 - bar_x1) / 3.0
        tx = int(round(bar_x1 + seg * active_idx + seg * 0.5))
        tri_h = max(6, int(round(10 * scale)))
        tri_w = max(5, int(round(8 * scale)))
        pts = np.array(
            [[tx, bar_y - 2], [tx - tri_w, bar_y - 2 - tri_h], [tx + tri_w, bar_y - 2 - tri_h]],
            dtype=np.int32,
        )
        cv2.fillPoly(img, [pts], (30, 30, 30))

        opt_y1 = int(round((by0 + 26) * scale))
        opt_y2 = int(round((by0 + 46) * scale))
        for oi, tok in enumerate(opts):
            ox1 = int(round(bar_x1 + seg * oi + 4 * scale))
            ox2 = int(round(bar_x1 + seg * (oi + 1) - 4 * scale))
            blocks.append({"text": tok, "bbox": [ox1, opt_y1, ox2, opt_y2]})
    return img, blocks


def test_detect_index_bars_resolution_invariant():
    for scale in (1.0, 2.0):
        img, blocks = _draw_synthetic_index_bars(scale=scale)
        detected = detect_index_bar_active_indices(img, blocks)
        assert detected == {
            "厚度指数": 0,
            "长度指数": 1,
            "弹力指数": 2,
            "柔软指数": 1,
        }, f"scale={scale} detected={detected}"


def test_sanitize_rejects_hanzi_and_missing_cm():
    ocr = [{"text": "衣长 72cm", "bbox": [0, 0, 80, 20]}]
    doc_hanzi = {
        "title": "BẢNG SIZE 尺码",
        "specs": [{"label": "Dài áo", "value": "72cm"}],
    }
    clean, errs = sanitize_and_validate_sheet_doc(doc_hanzi, ocr)
    assert clean is None
    assert any("chữ Hán" in e for e in errs)

    doc_missing_cm = {
        "title": "BẢNG SIZE",
        "specs": [{"label": "Dài áo", "value": "70cm"}],
    }
    clean2, errs2 = sanitize_and_validate_sheet_doc(doc_missing_cm, ocr)
    assert clean2 is None
    assert any("72" in e for e in errs2)


def test_sanitize_converts_jin_dedupes_notes_and_overrides_cv_bars():
    raw = {
        "title": "THÔNG TIN SẢN PHẨM",
        "specs": [
            {"label": "Chất liệu:", "value": "97, 5% Len □ + 2, 5% Lycra"},
            {"label": "Cân nặng gợi ý", "value": "100-120斤 (mẫu 94斤)"},
        ],
        "laundry_icons": [
            {"icon": "no_bleach", "label": "Không tẩy trắng"},
            {"icon": "no_bleach", "label": "Không tẩy trắng"},
            {"icon": "iron_110", "label": "Nhiệt độ đế bàn là tối đa 110\u2103"},
            {"icon": "dry_clean", "label": "Giặt khô chuyên nghiệp"},
        ],
        "care_notes": [
            "Không tẩy trắng",
            "Hướng dẫn giặt ủi",
            "Không ngâm lâu trong nước xà phòng.",
            "Không ngâm lâu trong nước xà phòng.",
            "Sai số đo tay 1-3cm",
        ],
        "index_bars": [
            {"label": "Độ dày", "source_key": "", "options": ["Mỏng", "Vừa phải", "Dày"], "active_index": 0},
            {"label": "Độ mềm", "source_key": "柔软指数", "options": ["Cứng", "Vừa", "Mềm mại"], "active_index": 0},
        ],
        "footer_note": "Sai số đo tay 1-3cm",
    }
    clean, errs = sanitize_and_validate_sheet_doc(
        raw,
        [{"text": "衣长 1-3cm", "bbox": [0, 0, 50, 20]}],
        cv_bars={"厚度指数": 1, "柔软指数": 2},
    )
    assert errs == [] and clean is not None
    assert clean["specs"][0]["value"] == "97.5% Len + 2.5% Lycra"
    assert clean["specs"][1]["value"] == "50-60kg (mẫu 47kg)"
    assert len(clean["laundry_icons"]) == 3
    assert clean["laundry_icons"][1]["label"] == "Nhiệt độ đế bàn là tối đa 110°C"
    assert clean["care_notes"] == ["Không ngâm lâu trong nước xà phòng."]
    assert clean["index_bars"][0]["active_index"] == 1
    assert clean["index_bars"][1]["active_index"] == 2


def test_product_photo_never_triggers_template_sheet():
    # Một chữ giặt lẻ trên ảnh sản phẩm KHÔNG được tính là strict sheet
    assert apparel_sheet_kinds([{"text": "可机洗", "bbox": [10, 10, 80, 30]}]) == []

    # Ảnh sản phẩm màu sắc sống động + JSON thưa (không bảng size, không thanh chỉ số) phải bị từ chối
    vivid_photo = np.zeros((600, 600, 3), np.uint8)
    vivid_photo[:, :] = (30, 80, 210)  # đỏ/cam bão hòa cao
    assert _vivid_photo_ratio(vivid_photo) > 0.9

    sparse_doc = {
        "title": "THÔNG TIN",
        "specs": [{"label": "Màu sắc", "value": "Đỏ đô"}, {"label": "Chất liệu", "value": "Cotton"}],
        "laundry_icons": [],
        "care_notes": [],
        "index_bars": [],
    }
    with patch(
        "app.services.image_localization_tool.sheet_template_renderer._call_deepseek_sheet_json",
        return_value=sparse_doc,
    ):
        out, reason = try_render_sheet_template(
            vivid_photo,
            [{"text": "颜色: 酒红", "bbox": [10, 10, 100, 30]}],
            language="vi",
        )
    assert out is None
    assert reason == "photo_dominant_or_sparse_sheet"


def test_render_full_sheet_outputs_crisp_1000px_image():
    doc = {
        "title": "BẢNG SIZE & HƯỚNG DẪN GIẶT ỦI",
        "subtitle": "Đơn vị: cm (sai số 1-2cm)",
        "specs": [
            {"label": "Định lượng vải siêu dài", "value": "520g/m vải len pha cao cấp chống nhăn"},
            {"label": "Chất liệu", "value": "70% Len + 27.5% Polyester + 2.5% Lycra"},
        ],
        "size_table": {
            "headers": ["Size", "46\n165/88A", "48\n170/92A", "50\n175/96A", "52\n180/100A", "54\n185/104A", "56\n190/108A"],
            "rows": [
                ["Vai", "43", "44", "45.5", "47", "48.5", "50"],
                ["Ngực", "94", "98", "102", "106", "110", "114"],
                ["Dài áo", "68", "70", "72", "74", "76", "78"],
            ],
        },
        "laundry_icons": [
            {"icon": "no_wash", "label": "Không giặt nước"},
            {"icon": "no_bleach", "label": "Không tẩy"},
            {"icon": "no_tumble_dry", "label": "Không sấy máy"},
            {"icon": "hang_dry", "label": "Treo nơi mát"},
            {"icon": "no_sun", "label": "Tránh nắng gắt"},
            {"icon": "steam_iron", "label": "Ủi hơi nước"},
            {"icon": "dry_clean", "label": "Giặt khô"},
        ],
        "care_notes": ["Nên giặt khô định kỳ để giữ phom áo chuẩn."],
        "index_bars": [
            {"label": "Độ dày", "options": ["Mỏng", "Vừa phải", "Dày"], "active_index": 1},
            {"label": "Độ co giãn", "options": ["Không co giãn", "Co giãn nhẹ", "Co giãn nhiều"], "active_index": 1},
        ],
        "footer_note": "Thông số đo thực tế có thể chênh lệch 1-2cm tùy phương pháp đo thủ công.",
    }
    bgr = render_sheet_template_bgr(doc, language="vi")
    assert bgr.shape[1] == 1000
    assert bgr.shape[0] >= 560
    # Nền trắng ở mép ngoài và có mực đậm ở phần nội dung
    assert int(bgr[8, 8].min()) >= 250
    assert int(bgr.min()) < 40
