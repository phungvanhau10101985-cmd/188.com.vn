"""
Cân nặng trong nhãn size (cột Size / cột N của Excel catalog) luôn lưu bằng kg.

Trang Trung Quốc ghi thân người bằng 斤 (1斤 = 0,5 kg). Trang trung gian (Vipomall,
PandaMall…) dịch nhãn này không nhất quán. Cùng một nguồn trả lẫn hai kiểu:

  gốc «M85-110斤» → «M 42.5-55kg»   số đã đổi sang kg: giữ nguyên
  gốc «M80-105斤» → «M80-105 kg»    chỉ đổi chữ, số vẫn là 斤: phải chia đôi

Vì vậy chữ «kg» không đủ để kết luận. Thứ tự quyết định:

1. Có nhãn gốc tiếng Trung (API Vipomall `original_value_name`): lấy số theo nhãn gốc.
2. Không có nhãn gốc: 斤/jin luôn chia đôi, 公斤/千克 giữ nguyên, còn «kg»/«cân» thì so
   với cân nặng hợp lý của size đó (M ≈ 50 kg, nên «M 90-110 kg» là 斤).
"""

from __future__ import annotations

import math
import re
from statistics import median
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

# Gắn trên variants khi size đã chuẩn hoá — compact giữ lại; tab thông tin ẩn khóa này.
SIZE_WEIGHT_VN_KG_FLAG = "size_weight_vn_kg"

_NUM = r"\d+(?:[.,]\d+)?"
_SEP = r"(?:[-~–—－～至到]+|đến|tới)"
_CLOSE = r"[\s\]】)）}」]*"
_JIN_UNITS = r"市斤|斤+|jins?\b|catty\b|catties\b|pounds?\b|lbs?\b|bảng(?:\s+anh)?\b"
_TRUE_KG_UNITS = r"公斤|千克"
# «cân» là từ trang trung gian hay dùng để dịch 斤; «cân nặng» thì không phải đơn vị.
_VAGUE_UNITS = r"kgs?\b|kilograms?\b|kilo\b|k[ýí]\b|cân\b(?!\s*nặng)"
# Chỉ tin khi nhãn gốc xác nhận chỗ đó là đơn vị cân nặng (斤 bị dịch thành «mèo», «thẻ»…).
_MISTRANSLATED_UNITS = r"thẻ\b|chiếc\b|cái\b|miếng\b|calo\b|mèo\b|nin\b"

_UNIT = rf"(?:{_TRUE_KG_UNITS}|{_JIN_UNITS}|{_VAGUE_UNITS})"
_ANY_UNIT = rf"(?:{_TRUE_KG_UNITS}|{_JIN_UNITS}|{_VAGUE_UNITS}|{_MISTRANSLATED_UNITS})"


def _weight_re(unit: str, *, unit_required: bool) -> "re.Pattern[str]":
    tail = "" if unit_required else "?"
    return re.compile(
        rf"(?<![\d.,])(?P<a>{_NUM})"
        rf"(?:\s*{unit})?"
        rf"(?:\s*{_SEP}\s*(?P<b>{_NUM}))?"
        rf"(?![\d]|[.,]\d)"
        rf"(?:(?P<close>{_CLOSE})(?P<unit>{unit})){tail}",
        re.IGNORECASE,
    )


_TOKEN_RE = _weight_re(_UNIT, unit_required=True)
_LOOSE_TOKEN_RE = _weight_re(_ANY_UNIT, unit_required=False)
_JIN_RE = re.compile(_JIN_UNITS, re.IGNORECASE)
_TRUE_KG_RE = re.compile(_TRUE_KG_UNITS)
# Chú thích quy đổi chèn vào từng số ở dữ liệu cũ: «90-110jin, 2jin=1kg)».
_JIN_NOTE_RE = re.compile(r"\s*[,，(（]?\s*2\s*(?:jin|斤)\s*=\s*1\s*(?:kg|公斤)\s*[)）]?", re.IGNORECASE)

# Cụm dài trước. Không dịch chữ size Latin (S/M/L/XL).
_SIZE_ZH_PHRASES: Tuple[Tuple[str, str], ...] = (
    ("建议体重", "đề nghị"),
    ("推荐体重", "khuyến nghị"),
    ("适合体重", "phù hợp"),
    ("建议", "đề nghị"),
    ("推薦", "khuyến nghị"),
    ("推荐", "khuyến nghị"),
    ("適合", "phù hợp"),
    ("适合", "phù hợp"),
    ("体重", "cân nặng"),
    ("大約", "khoảng"),
    ("大概", "khoảng"),
    ("大约", "khoảng"),
    ("左右", ""),
    ("约", "khoảng"),
)


class _Weight(NamedTuple):
    lo: float
    hi: Optional[float]
    unit: str
    match: "re.Match[str]"

    @property
    def mid(self) -> float:
        return self.lo if self.hi is None else (self.lo + self.hi) / 2.0


def _fmt_kg(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    # Nửa thì làm tròn lên (38.75 → 38.8); bản TypeScript ở nanoai tính y hệt.
    return f"{math.floor(value * 10 + 0.5) / 10:.1f}".rstrip("0").rstrip(".")


def _to_float(raw: str) -> float:
    return float(raw.replace(",", "."))


def _weights(pattern: "re.Pattern[str]", text: str) -> List[_Weight]:
    out: List[_Weight] = []
    for m in pattern.finditer(text or ""):
        hi = m.group("b")
        out.append(_Weight(_to_float(m.group("a")), _to_float(hi) if hi else None, m.group("unit") or "", m))
    return out


def _render(weight: _Weight, factor: float) -> str:
    if factor == 1.0:
        # Đã là kg: giữ nguyên chữ số nguồn, kẻo «0.48kg» thành «0.5 kg».
        lo, hi = (raw.replace(",", ".") if raw else None for raw in weight.match.group("a", "b"))
    else:
        lo, hi = (None if v is None else _fmt_kg(v * factor) for v in (weight.lo, weight.hi))
    numbers = f"{lo}-{hi}" if hi is not None else str(lo)
    # Giữ ngoặc đóng nằm giữa số và đơn vị: «M [80-105] Jin» → «M [40-52.5] kg».
    close = (weight.match.group("close") or "").strip()
    return f"{numbers}{close} kg"


def _replace_spans(text: str, edits: Iterable[Tuple["re.Match[str]", str]]) -> str:
    out = text
    for match, replacement in sorted(edits, key=lambda e: e[0].start(), reverse=True):
        out = out[: match.start()] + replacement + out[match.end() :]
    return out


def _tidy_label(text: str) -> str:
    out = text or ""
    for zh, vi in _SIZE_ZH_PHRASES:
        if zh in out:
            out = out.replace(zh, f"{vi} " if vi else "")
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def _strip_jin_note(label: str) -> str:
    """«90-110jin, 2jin=1kg)» → «90-110jin»."""
    return re.sub(r"(?:jin){2,}", "jin", _JIN_NOTE_RE.sub("jin", label), flags=re.IGNORECASE)


def convert_size_label_chinese_weight_to_vn_kg(text: str) -> str:
    """Đổi riêng một nhãn, chỉ dựa vào đơn vị ghi rõ: 115-130斤 → «57.5-65 kg», kg giữ nguyên số."""
    label = _strip_jin_note(text or "")
    edits = [
        (w.match, _render(w, 0.5 if _JIN_RE.fullmatch(w.unit) else 1.0)) for w in _weights(_TOKEN_RE, label)
    ]
    return _tidy_label(_replace_spans(label, edits))


def convert_size_label_with_original(label: str, original: str) -> Optional[str]:
    """
    Đổi nhãn đã dịch theo nhãn gốc tiếng Trung. None = nhãn gốc không ghi cân nặng có đơn vị,
    hoặc không khớp được số giữa hai nhãn.
    """
    source = _weights(_TOKEN_RE, original)
    if not source:
        return None
    candidates = _weights(_LOOSE_TOKEN_RE, label)
    used: set = set()
    edits: List[Tuple["re.Match[str]", str]] = []
    for src in source:
        source_to_kg = 0.5 if _JIN_RE.fullmatch(src.unit) else 1.0
        found: Optional[Tuple[int, float]] = None
        # Ưu tiên chỗ có đơn vị đi kèm, tránh nhầm với số chiều cao trùng giá trị.
        order = sorted(range(len(candidates)), key=lambda i: not candidates[i].unit)
        for factor_in_label in (1.0, 0.5):
            for i in order:
                if i not in used and _same_numbers(candidates[i], src, factor_in_label):
                    # Nhãn còn số gốc → nhân hệ số nguồn; nhãn đã chia đôi → giữ số.
                    found = (i, source_to_kg if factor_in_label == 1.0 else 1.0)
                    break
            if found or source_to_kg == 1.0:
                break
        if found is None:
            return None
        used.add(found[0])
        cand = candidates[found[0]]
        edits.append((cand.match, _render(cand, found[1])))
    return _tidy_label(_replace_spans(label, edits))


def _rebuild_from_original(original: str) -> Optional[str]:
    """Bản dịch làm mất số («185/2XL( <ne2> )») → dựng lại từ nhãn gốc nếu không còn chữ Trung."""
    if not _weights(_TOKEN_RE, original):
        return None
    rebuilt = convert_size_label_chinese_weight_to_vn_kg(original)
    return None if re.search(r"[\u4e00-\u9fff]", rebuilt) else rebuilt


def _same_numbers(label: _Weight, source: _Weight, factor: float) -> bool:
    if (label.hi is None) != (source.hi is None):
        return False
    if abs(label.lo - source.lo * factor) > 0.51:
        return False
    return label.hi is None or abs(label.hi - (source.hi or 0) * factor) <= 0.51


# --- Không có nhãn gốc: so với cân nặng hợp lý của size ---

# Nhẹ hơn mức này là trọng lượng món hàng («Trọng lượng tịnh 1.2 kg»), không phải thân người.
_MIN_BODY_KG = 5.0
# Điểm dưới mức này: số đang ghi đã vừa với size, chia đôi nữa thì thành vô lý.
_ALREADY_KG_SCORE = 0.15

_LETTER_KG = {"XXS": 40.0, "XS": 42.0, "S": 46.0, "M": 52.0, "L": 59.0, "XL": 66.0, "2XL": 73.0}
_HEIGHT_KG = ((80, 11), (90, 13), (100, 16), (110, 19), (120, 23), (130, 28), (140, 34), (150, 42), (160, 50))
_LETTER_RE = re.compile(r"(?<![A-Z0-9À-ỹ])(?:(\d{1,2})\s*X{1,2}L|(X{2,8})L|(X{0,2})(S)|(X?)(M|L))(?![A-ZÀ-ỹ])", re.IGNORECASE)
_BODY_CUE_RE = re.compile(
    r"cân nặng|trọng lượng|nặng|khuyến nghị|khuyên|đề nghị|đề xuất|gợi ý|giới thiệu|phù hợp|thích hợp|tham khảo|"
    r"free|one\s*size|đồng phục|tự do|một cỡ|均码|建议|推荐|适合|体重",
    re.IGNORECASE,
)


def _uses_chest_sizes(labels: Iterable[str]) -> bool:
    """Size ngực người lớn đi bước 5 (105, 110, 115); chiều cao trẻ em đi bước 10."""
    return any(re.search(r"(?<![\d.,-])(?:8|9|10|11|12)5(?![\d.])", _TOKEN_RE.sub(" ", x)) for x in labels)


def _expected_kg(label: str, *, chest_sizes: bool) -> Optional[float]:
    """Cân nặng hợp lý cho size; None = không có dấu hiệu đây là size theo thân người."""
    # Bỏ mọi cụm cân nặng, kẻo «90» trong «80-90kg (80-90kg)» bị đọc thành chiều cao trẻ em.
    rest = _TOKEN_RE.sub(" ", label)
    height = next((int(n) for n in re.findall(r"(?<![\d.])(\d{2,3})(?![\d.])", rest) if 80 <= int(n) <= 155), None)
    if height is not None and not chest_sizes and not re.search(r"\d{2,3}\s*/\s*\d{2,3}\s*[ABCY]", rest, re.IGNORECASE):
        return float(min(_HEIGHT_KG, key=lambda hk: abs(hk[0] - height))[1])
    m = _LETTER_RE.search(rest)
    if m:
        count = int(m.group(1)) if m.group(1) else (len(m.group(2)) if m.group(2) else 0)
        if count >= 2:
            return 73.0 + 8.0 * (min(count, 12) - 2)
        if count == 1:
            return _LETTER_KG["XL"]
        key = f"{m.group(3) or ''}S" if m.group(4) else f"{m.group(5) or ''}{m.group(6)}"
        return _LETTER_KG.get(key.upper(), 59.0)
    tall = next((int(n) for n in re.findall(r"(?<![\d.])(\d{3})(?![\d.])", rest) if 156 <= int(n) <= 205), None)
    if tall is not None:
        return 50.0 + (tall - 160) * 1.1
    waist = next((int(n) for n in re.findall(r"(?<![\d.])(\d{2})(?![\d.])", rest) if 24 <= int(n) <= 46), None)
    if waist is not None:
        return 45.0 + (waist - 27) * 4.0
    return 62.0 if (chest_sizes and height) or _BODY_CUE_RE.search(rest) else None


def _jin_score(label: str, weight: _Weight, *, chest_sizes: bool) -> Optional[float]:
    """log2(số ghi / kg hợp lý): quanh 0 là kg thật, quanh 1 là 斤 chưa đổi."""
    expected = _expected_kg(label, chest_sizes=chest_sizes)
    if not expected or weight.mid < _MIN_BODY_KG:
        return None
    return math.log2(weight.mid / expected)


def _has_half(weight: _Weight) -> bool:
    return any(abs(v - round(v)) > 1e-6 for v in (weight.lo, weight.hi) if v is not None)


def _convert_label_group(labels: Sequence[str]) -> Dict[str, str]:
    """Đổi các nhãn size của cùng một sản phẩm khi không có nhãn gốc."""
    prepared = {label: _strip_jin_note(label) for label in labels}
    weights = {label: _weights(_TOKEN_RE, text) for label, text in prepared.items()}

    # Trang trung gian hầu như dịch cả sản phẩm theo một kiểu, nên quyết định chung cho mọi
    # size: riêng một nhãn «5XL 115-125 kg» thì mơ hồ, cả dãy size thì không. Ngoại lệ là
    # nhãn tự nó đã rõ là kg («2XL 65-70 kg» cạnh «L 110-120 cân»).
    chest_sizes = _uses_chest_sizes(prepared.values())
    scores: List[float] = []
    for label, items in weights.items():
        for w in items:
            if _JIN_RE.fullmatch(w.unit) or _TRUE_KG_RE.fullmatch(w.unit):
                continue
            score = _jin_score(prepared[label], w, chest_sizes=chest_sizes)
            if score is not None:
                # 斤 hầu như không có số lẻ ,5; có lẻ là dấu hiệu đã chia đôi.
                scores.append(score - (0.5 if _has_half(w) else 0.0))
    vague_is_jin = bool(scores) and median(scores) > 0.5

    out: Dict[str, str] = {}
    for label, items in weights.items():
        edits = []
        for w in items:
            if _TRUE_KG_RE.fullmatch(w.unit):
                factor = 1.0
            elif _JIN_RE.fullmatch(w.unit):
                factor = 0.5
            else:
                own = _jin_score(prepared[label], w, chest_sizes=chest_sizes)
                already_kg = own is not None and own < _ALREADY_KG_SCORE
                # Trên 400 là số dính liền do nguồn lỗi («50060 kg»), không đụng vào.
                factor = 0.5 if vague_is_jin and not already_kg and _MIN_BODY_KG <= w.lo <= 400 else 1.0
            edits.append((w.match, _render(w, factor)))
        out[label] = _tidy_label(_replace_spans(prepared[label], edits))
    return out


def size_labels_to_vn_kg(pairs: Sequence[Tuple[str, str]]) -> List[str]:
    """(nhãn đã dịch, nhãn gốc hoặc «») của MỘT sản phẩm → nhãn ghi kg, cùng thứ tự."""
    exact = [
        convert_size_label_with_original(label, original) or _rebuild_from_original(original)
        for label, original in pairs
    ]
    guessed = _convert_label_group([label for (label, _), done in zip(pairs, exact) if done is None])
    return [done if done is not None else guessed[label] for (label, _), done in zip(pairs, exact)]


def size_label_has_weight(label: str) -> bool:
    return bool(_weights(_TOKEN_RE, label or ""))


_PAIR_KEYS = ("price_pairs", "pairs", "vipomall_rows", "pandamall_rows")


def _collect_labels(*size_fields: Any) -> List[str]:
    labels: List[str] = []
    for value in size_fields:
        if isinstance(value, str):
            labels.extend(part.strip() for part in value.split(", "))
        elif isinstance(value, list):
            labels.extend(item for item in value if isinstance(item, str))
    return [label for label in labels if label]


def _map_size_field(value: Any, mapping: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return ", ".join(mapping.get(part.strip(), part) for part in value.split(", "))
    if isinstance(value, list):
        return [mapping.get(item, item) if isinstance(item, str) else item for item in value]
    return value


def apply_vn_kg_to_scraped_sizes(product_data: dict) -> None:
    """Chuẩn hoá size của sản phẩm vừa cào về kg. Chạy lại không đổi thêm lần nữa."""
    if not isinstance(product_data, dict):
        return
    pi = product_data.get("product_info")
    if not isinstance(pi, dict):
        pi = {}
        product_data["product_info"] = pi
    variants = pi.get("variants")
    if not isinstance(variants, dict):
        if variants:
            return
        variants = pi["variants"] = {}
    if variants.get(SIZE_WEIGHT_VN_KG_FLAG):
        return

    rows = [
        row
        for key in _PAIR_KEYS
        for row in (variants.get(key) if isinstance(variants.get(key), list) else [])
        if isinstance(row, dict) and isinstance(row.get("size"), str)
    ]
    labels = _collect_labels(product_data.get("sizes"), variants.get("sizes"), [r["size"] for r in rows])
    mapping = dict(zip(labels, size_labels_to_vn_kg([(label, "") for label in labels])))

    if "sizes" in product_data:
        product_data["sizes"] = _map_size_field(product_data.get("sizes"), mapping)
    if "sizes" in variants:
        variants["sizes"] = _map_size_field(variants.get("sizes"), mapping)
    for row in rows:
        row["size"] = mapping.get(row["size"], row["size"])
    variants[SIZE_WEIGHT_VN_KG_FLAG] = True
