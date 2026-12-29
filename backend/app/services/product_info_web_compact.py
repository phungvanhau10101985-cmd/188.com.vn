"""
Thu gọn JSON cột AK (`product_info`) cho hiển thị tab «Thông tin sản phẩm» trên web.

Loại dữ liệu thô scrape (Mông Cổ, pairs, swatches, slug nội bộ…) — giữ bản tóm tắt tiếng Việt
đã merge (specifications / variants colors+sizes / danh mục).
"""
from __future__ import annotations

import copy
from typing import Any, Dict

from app.services.import_source_ids import (
    legacy_draft_source_name,
    market_info_has_legacy_mnt_footprint,
)


_INNER_WEB_KEYS = frozenset(
    {
        "sku",
        "name",
        "brand",
        "category",
        "target_audience_suggestion_vi",
        "name_vi",
        "display_name_vi",
        "material_vi",
    }
)

_SPEC_WEB_KEYS = frozenset(
    {
        "upper_material",
        "lining_material",
        "outsole_material",
        "style",
        "occasion",
        "heel_height",
        "thong_so_kich_thuoc_vi",
        "weight_note_vi",
        "weight_grams",
    }
)


def _truthy(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, dict):
        return bool(val)
    if isinstance(val, (list, tuple, set)):
        return len(val) > 0
    return True


def _should_compact_import_style_product_info(pi: Dict[str, Any]) -> bool:
    """Nhận diện bản scrape catalog Vipomall/PandaMall/listing — gồm footprint draft legacy."""
    inner_chk = pi.get("product_info")
    if isinstance(inner_chk, dict):
        src_inner = str(inner_chk.get("source") or "").lower()
        if src_inner in {"vipomall", "pandamall"} or src_inner == legacy_draft_source_name():
            return True
        if str(inner_chk.get("origin") or "").lower() == "1688" and inner_chk.get("listing_sku_hint"):
            return True
    var_chk = pi.get("variants")
    if isinstance(var_chk, dict):
        src_var = str(var_chk.get("source") or "").lower()
        if src_var in {"vipomall", "pandamall"} or src_var == legacy_draft_source_name():
            return True
    mk = pi.get("market_info")
    if isinstance(mk, dict):
        if str(mk.get("currency") or "").strip().upper() == "MNT":
            return True
        if market_info_has_legacy_mnt_footprint(mk):
            return True
    return False


def compact_product_info_for_web(product_data: Dict[str, Any]) -> None:
    """
    Mutate `product_data['product_info']` thành cấu trúc gọn cho PDP.

    Chỉ áp dụng khi payload nhận diện là import Vipomall/PandaMall/listing
    (`_should_compact_import_style_product_info`), để không làm mất cấu trúc cột AK do Excel nhập tay.

    Không giữ `supplier_specs_excerpt` / legacy specs excerpt, `vipomall_info_texts`,
    `import_taxonomy_meta`, `pairs`, `color_swatches`, `vipomall_rows`, link ảnh/source URL…;
    `market_info.note` không đưa ra web (ghi chú máy scrape).
    """
    pi = product_data.get("product_info")
    if not isinstance(pi, dict):
        return

    if not _should_compact_import_style_product_info(pi):
        return

    slim_inner: Dict[str, Any] = {}
    inner_src = pi.get("product_info")
    if isinstance(inner_src, dict):
        for k in _INNER_WEB_KEYS:
            if k not in inner_src:
                continue
            v = inner_src[k]
            if not _truthy(v):
                continue
            if k == "category" and isinstance(v, dict):
                if not any((vv is not None and str(vv).strip()) for vv in v.values()):
                    continue
            slim_inner[k] = copy.deepcopy(v)

    slim_spec: Dict[str, Any] = {}
    spec_src = pi.get("specifications")
    if isinstance(spec_src, dict):
        for k in _SPEC_WEB_KEYS:
            if k not in spec_src:
                continue
            v = spec_src[k]
            if not _truthy(v):
                continue
            slim_spec[k] = copy.deepcopy(v)

    slim_var: Dict[str, Any] = {}
    var_src = pi.get("variants")
    if isinstance(var_src, dict):
        for k in ("colors", "sizes", "price_pairs", "size_weight_vn_kg"):
            if k not in var_src:
                continue
            v = var_src[k]
            if not _truthy(v):
                continue
            slim_var[k] = copy.deepcopy(v)

    new_pi: Dict[str, Any] = {}
    if slim_inner:
        new_pi["product_info"] = slim_inner
    if slim_spec:
        new_pi["specifications"] = slim_spec
    if slim_var:
        new_pi["variants"] = slim_var
    ta = pi.get("target_audience")
    if isinstance(ta, dict) and ta:
        new_pi["target_audience"] = copy.deepcopy(ta)

    product_data["product_info"] = new_pi if new_pi else {}
