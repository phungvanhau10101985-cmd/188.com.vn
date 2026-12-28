"""
Tìm sản phẩm trong danh sách đơn theo mô tả: «áo khoác nữ, size xl, màu đen, dài tay».

Mỗi dòng hàng (order_items) có sẵn cột `search_text` đã chuẩn hóa, dạng các từ cách nhau một dấu cách:
  v:1            phiên bản quy tắc chuẩn hóa (đổi quy tắc → tăng SEARCH_TEXT_VERSION để backfill lại)
  áo ~ao         từ mô tả có dấu và bản không dấu («đỏ» không lẫn «đồ», gõ «ao khoac» vẫn ra)
  t:túi ~t:tui   LOẠI HÀNG (áo, quần, váy, giày, dép, túi…) — «quần túi hộp» là quần, không phải túi
  c:đen ~c:den   màu KHÁCH ĐẶT (không lấy mọi màu mà sản phẩm có bán)
  s:xl           size KHÁCH ĐẶT (xxl → 2xl)
"""
from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.exc import SQLAlchemyError

from app.utils.vietnamese import remove_vietnamese_accents

logger = logging.getLogger(__name__)

SEARCH_TEXT_VERSION = 2
VERSION_TOKEN = f"v:{SEARCH_TEXT_VERSION}"

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_BRACKET_RE = re.compile(r"[\[(【（{<]")
_SIZE_LETTER_RE = re.compile(r"^(?:xxs|xs|s|m|l|xl|[2-9]xl)$")
_SIZE_ALIASES = {"xxl": "2xl", "xxxl": "3xl", "xxxxl": "4xl", "xxxxxl": "5xl"}

# Kiểu đặt dấu cũ/mới: hòa ↔ hoà, khỏe ↔ khoẻ, thủy ↔ thuỷ — quy về một kiểu.
_TONE_PLACEMENT = {
    "òa": "oà", "óa": "oá", "ỏa": "oả", "õa": "oã", "ọa": "oạ",
    "òe": "oè", "óe": "oé", "ỏe": "oẻ", "õe": "oẽ", "ọe": "oẹ",
    "ùy": "uỳ", "úy": "uý", "ủy": "uỷ", "ũy": "uỹ", "ụy": "uỵ",
}
_TONE_RE = re.compile("|".join(_TONE_PLACEMENT))

_WORD_ALIASES = {"jeans": "jean", "sneakers": "sneaker", "boots": "boot"}
# Từ gọi khác cùng một loại hàng — thêm vào dữ liệu để gõ cách nào cũng khớp.
_EXTRA_WORDS = {"đầm": "váy", "thun": "phông"}

_COLOR_ALIASES = {
    "black": "đen", "white": "trắng", "red": "đỏ", "blue": "xanh", "green": "xanh",
    "yellow": "vàng", "brown": "nâu", "gray": "xám", "grey": "xám", "ghi": "xám",
    "pink": "hồng", "purple": "tím", "beige": "be", "cream": "kem", "orange": "cam",
    "silver": "bạc",
}
_COLORS = frozenset(
    {"đen", "trắng", "đỏ", "xanh", "vàng", "nâu", "xám", "hồng", "tím", "cam", "be", "kem", "bạc"}
)
# Không dấu chỉ nhận là màu khi không nhầm nghĩa («do» = đồ/đỏ, «tim» = tìm/tím… thì cần gõ «mau do»).
_BARE_COLORS_NO_ACCENT = frozenset({"den", "trang", "xanh", "nau", "xam"})

# Từ trong tên → loại hàng. Loại là từ xuất hiện ĐẦU TIÊN trong tên.
_TYPE_OF_WORD = {
    "áo": ("áo",), "blazer": ("áo",), "hoodie": ("áo",), "sweater": ("áo",), "cardigan": ("áo",),
    "quần": ("quần",), "jean": ("quần",), "legging": ("quần",),
    "váy": ("váy",), "đầm": ("váy", "đầm"),
    "giày": ("giày",), "giầy": ("giày",), "sneaker": ("giày",), "boot": ("giày",), "bốt": ("giày",),
    "dép": ("dép",), "sandal": ("dép", "giày"), "guốc": ("dép", "giày"),
    "túi": ("túi",), "clutch": ("túi",), "balo": ("balo", "túi"), "cặp": ("cặp", "túi"),
    "ví": ("ví",), "mũ": ("mũ",), "nón": ("mũ",), "khăn": ("khăn",), "tất": ("tất",), "vớ": ("tất",),
    "ốp": ("ốp",), "kính": ("kính",), "thắt": ("thắt",), "đồng": ("đồng",),
}
_NO_COLOR_WORDS = frozenset({"màu", "mầu", "sắc", "như", "ảnh", "hình", "mẫu", "một", "size"})
_SET_WORDS = frozenset({"bộ", "set", "combo", "đồ"})
# Người dùng gõ các từ này thì hiểu là đang nói loại hàng.
_QUERY_TYPES = {
    "áo": "áo", "quần": "quần", "váy": "váy", "đầm": "đầm", "giày": "giày", "giầy": "giày", "dép": "dép",
    "túi": "túi", "balo": "balo", "ví": "ví", "mũ": "mũ", "nón": "mũ", "khăn": "khăn", "tất": "tất", "vớ": "tất",
}
_QUERY_TYPES_PLAIN = {remove_vietnamese_accents(k): v for k, v in _QUERY_TYPES.items()}
# Cụm chỉ chung: «giày dép» = giày hoặc dép; «túi xách» = mọi loại túi.
_QUERY_TYPE_PAIRS = {
    ("giày", "dép"): "giày|dép", ("giầy", "dép"): "giày|dép", ("túi", "xách"): "túi",
    ("quần", "áo"): "quần|áo", ("áo", "quần"): "áo|quần",
}
_QUERY_TYPE_PAIRS_PLAIN = {
    tuple(remove_vietnamese_accents(w) for w in k): v for k, v in _QUERY_TYPE_PAIRS.items()
}


def _item_types(*texts: Any) -> List[str]:
    """Loại hàng theo tên; tên không nói rõ thì xét văn bản kế tiếp (tên web, danh mục)."""
    for text in texts:
        words = _words(text)
        found = [t for w in words for t in _TYPE_OF_WORD.get(w, ())]
        if found:
            if _SET_WORDS.intersection(words[:2]):
                return list(dict.fromkeys(found))
            first = next(w for w in words if w in _TYPE_OF_WORD)
            return list(_TYPE_OF_WORD[first])
    return []


_FILLERS = frozenset({"có", "và", "loại", "cái", "chiếc", "tìm", "cần", "với", "cho"})
_SIZE_WORDS = frozenset({"size", "sz", "cỡ"})
_COLOR_WORDS = frozenset({"màu", "mầu"})

_SKIP_SPEC_KEY_RE = re.compile(r"colou?r|size|mau_|màu|variant|price|gia_", re.IGNORECASE)


def normalize_text(value: Any) -> str:
    s = unicodedata.normalize("NFC", str(value or "")).lower()
    return _TONE_RE.sub(lambda m: _TONE_PLACEMENT[m.group(0)], s)


def _words(value: Any) -> List[str]:
    return [_WORD_ALIASES.get(w, w) for w in _WORD_RE.findall(normalize_text(value))]


def _size_word(word: str) -> str:
    return _SIZE_ALIASES.get(word, word)


def _color_word(word: str) -> str:
    return _COLOR_ALIASES.get(word, word)


def _size_words(value: Any) -> List[str]:
    """«XL【50-55kg】» → xl; ngoặc là gợi ý cân nặng nên chỉ dùng khi ngoài ngoặc trống."""
    raw = str(value or "")
    outside = _words(_BRACKET_RE.split(raw, maxsplit=1)[0])
    return [_size_word(w) for w in (outside or _words(raw))]


def _flatten(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, sub in value.items():
            if not _SKIP_SPEC_KEY_RE.search(str(key)):
                yield from _flatten(sub)
    elif isinstance(value, (list, tuple)):
        for sub in value:
            yield from _flatten(sub)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


def _product_texts(product: Optional[Dict[str, Any]]) -> Iterable[str]:
    """Thông tin mô tả từ sản phẩm. Bỏ đoạn quảng cáo dài («dễ phối với quần âu…» làm áo khớp «quần»)."""
    if not product:
        return
    for key in ("name", "category", "subcategory", "sub_subcategory", "material", "style", "occasion", "features"):
        yield from _flatten(product.get(key))
    info = product.get("product_info")
    if isinstance(info, dict):
        yield from _flatten(info.get("specifications"))
        inner = info.get("product_info")
        if isinstance(inner, dict):
            for key in ("name_vi", "material_vi", "category"):
                yield from _flatten(inner.get(key))


PRODUCT_SEARCH_COLUMNS = (
    "name", "category", "subcategory", "sub_subcategory",
    "material", "style", "occasion", "features", "product_info",
)


def build_item_search_text(
    *,
    product_name: Any,
    selected_size: Any = None,
    selected_color: Any = None,
    selected_color_name: Any = None,
    short_ems_name: Any = None,
    product: Optional[Dict[str, Any]] = None,
) -> str:
    out: Dict[str, None] = {VERSION_TOKEN: None}

    def add(word: str, tag: str = "") -> None:
        out[f"{tag}{word}"] = None
        out[f"~{tag}{remove_vietnamese_accents(word)}"] = None

    for text in (product_name, short_ems_name, *_product_texts(product)):
        for word in _words(text):
            add(word)
            if word in _EXTRA_WORDS:
                add(_EXTRA_WORDS[word])

    prod = product or {}
    types = _item_types(
        product_name, prod.get("name"), short_ems_name,
        prod.get("sub_subcategory"), prod.get("subcategory"), prod.get("category"),
    )
    for word in types:
        add(word, "t:")

    colors = [_color_word(w) for t in (selected_color, selected_color_name) for w in _words(t)]
    if "phê" in colors:
        colors.append("nâu")
    if all(w in _NO_COLOR_WORDS or any(ch.isdigit() for ch in w) for w in colors):
        # Khách không chọn màu / «Như ảnh (1)» / chỉ có mã mẫu: đành lấy màu ghi trong tên.
        colors += [c for c in map(_color_word, _words(product_name)) if c in _COLORS]
    for word in colors:
        if word not in _COLOR_WORDS:
            add(word)
            add(word, "c:")

    for word in _size_words(selected_size):
        add(word, "s:")
        if len(word) > 3:  # «iPhone17Pro Max» — gõ như chữ thường cũng ra
            add(word)
    if {"giày", "dép"}.intersection(types):
        # «29 Phù hợp (42-43 yard)»: khách và kho đều gọi là size 42 / 43.
        for word in _words(selected_size):
            if word.isdigit() and 30 <= int(word) <= 48:
                add(word, "s:")

    return " " + " ".join(out) + " "


# ---------- Phân tích câu tìm ----------


@dataclass(frozen=True)
class _Term:
    kind: str  # word | type | color | size | size_or_word
    word: str


def parse_description(query: str) -> List[_Term]:
    """Tách câu mô tả thành các ý. Rỗng nếu câu chỉ toàn số (đang tra mã / SĐT)."""
    words = _words(query)
    if not any(not w.isdigit() for w in words):
        return []
    accented = any(remove_vietnamese_accents(w) != w for w in words)
    terms: List[_Term] = []
    types = _QUERY_TYPES if accented else _QUERY_TYPES_PLAIN
    pairs = _QUERY_TYPE_PAIRS if accented else _QUERY_TYPE_PAIRS_PLAIN
    has_type = False
    i = 0
    while i < len(words):
        word = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        size_next = nxt is not None and (any(ch.isdigit() for ch in nxt) or _SIZE_LETTER_RE.match(_size_word(nxt)))
        # Chỉ từ chỉ loại đầu tiên là loại hàng: «quần túi hộp» → loại quần, có chữ «túi».
        if not has_type and word in types and (accented or i == 0):
            has_type = True
            pair = pairs.get((word, nxt))
            terms.append(_Term("type", pair or types[word]))
            i += 1 if pair else 0
        elif word in _SIZE_WORDS or (word in ("số", "so") and nxt is not None and nxt.isdigit()):
            if size_next:
                terms.append(_Term("size", _size_word(nxt)))
                i += 1
        elif word in _COLOR_WORDS or (word == "mau" and nxt is not None and not accented):
            if nxt is not None:
                terms.append(_Term("color", _color_word(nxt)))
                i += 1
        elif _SIZE_LETTER_RE.match(_size_word(word)):
            terms.append(_Term("size", _size_word(word)))
        elif _color_word(word) in _COLORS or (not accented and word in _BARE_COLORS_NO_ACCENT):
            terms.append(_Term("color", _color_word(word)))
        elif word.isdigit() and len(word) <= 3:
            # Đã nói loại hàng thì «31» là size, không phải số lạc trong tên / thông số.
            is_size = any(t.kind == "type" for t in terms) and 20 <= int(word) <= 50
            terms.append(_Term("size" if is_size else "size_or_word", word))
        elif word not in _FILLERS:
            terms.append(_Term("word", word))
        i += 1
    return list(dict.fromkeys(terms))


def like_groups(query: str, *, prefix_last: bool = False, ignore_accents: bool = False) -> List[List[str]]:
    """Mỗi ý → các mẫu LIKE thay thế nhau trên `search_text`. Một dòng khớp khi mọi ý đều khớp."""
    terms = parse_description(query)
    typed_accents = any(remove_vietnamese_accents(w) != w for w in _words(query))
    plain = ignore_accents or not typed_accents
    groups: List[List[str]] = []
    for idx, term in enumerate(terms):
        end = "%" if prefix_last and idx == len(terms) - 1 else " %"
        word = remove_vietnamese_accents(term.word) if plain else term.word
        mark = "~" if plain else ""
        patterns = []
        if term.kind == "type":
            patterns.extend(f"% {mark}t:{w} %" for w in word.split("|"))
        if term.kind in ("size", "size_or_word"):
            patterns.append(f"% s:{term.word}{end}")
        if term.kind == "color":
            patterns.append(f"% {mark}c:{word}{end}")
        if term.kind in ("word", "size_or_word"):
            patterns.append(f"% {mark}{word}{end}")
        groups.append(patterns)
    return groups


def partial_min_score(group_count: int) -> Optional[int]:
    """Số ý tối thiểu phải trúng khi không dòng nào khớp hết. None = câu quá ngắn, không đoán."""
    if group_count < 3:
        return None
    return math.ceil(group_count * 0.6)


# ---------- Ghi cột search_text ----------

ITEM_SOURCE_FIELDS = (
    "product_id", "product_name", "selected_size", "selected_color",
    "selected_color_name", "short_ems_name_snapshot",
)


def search_text_for_row(row: Any, product: Optional[Dict[str, Any]]) -> str:
    return build_item_search_text(
        product_name=row.product_name,
        selected_size=row.selected_size,
        selected_color=row.selected_color,
        selected_color_name=row.selected_color_name,
        short_ems_name=row.short_ems_name_snapshot,
        product=product,
    )


def _load_products(connection, product_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    from sqlalchemy import select

    from app.models.product import Product

    ids = {int(p) for p in product_ids if p is not None}
    if not ids:
        return {}
    table = Product.__table__
    stmt = select(table.c.id, *(table.c[c] for c in PRODUCT_SEARCH_COLUMNS)).where(table.c.id.in_(ids))
    return {row["id"]: dict(row) for row in connection.execute(stmt).mappings()}


def refresh_item_before_save(connection, item: Any) -> None:
    """Gọi từ sự kiện before_insert / before_update của OrderItem."""
    products: Dict[int, Dict[str, Any]] = {}
    if item.product_id is not None:
        try:
            # Savepoint: lỗi khi lấy mô tả để tìm kiếm không được làm hỏng việc lưu đơn.
            with connection.begin_nested():
                products = _load_products(connection, [item.product_id])
        except SQLAlchemyError:
            logger.warning("search_text: không đọc được SP id=%s", item.product_id, exc_info=True)
    item.search_text = search_text_for_row(item, products.get(item.product_id))


def backfill_search_text(connection, batch_size: int = 500) -> int:
    """Chuẩn hóa các dòng cũ chưa có hoặc khác phiên bản quy tắc. Trả về số dòng đã ghi."""
    from sqlalchemy import bindparam, or_, select, update

    from app.models.order import OrderItem

    table = OrderItem.__table__
    stmt = (
        select(table.c.id, *(table.c[f] for f in ITEM_SOURCE_FIELDS))
        .where(or_(table.c.search_text.is_(None), table.c.search_text.notlike(f" {VERSION_TOKEN} %")))
        .order_by(table.c.id)
        .limit(batch_size)
    )
    write = update(table).where(table.c.id == bindparam("row_id")).values(search_text=bindparam("doc"))
    total = 0
    while True:
        rows = connection.execute(stmt).all()
        if not rows:
            return total
        products = _load_products(connection, [r.product_id for r in rows])
        connection.execute(
            write,
            [{"row_id": r.id, "doc": search_text_for_row(r, products.get(r.product_id))} for r in rows],
        )
        connection.commit()
        total += len(rows)
