"""定位证据、读取原文量值及核对明确数字冲突。"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.])[+-]?(?:(?:\d{1,3}(?: \d{3})+|\d+)(?:\.\d+(?: \d{1,3})*)?|\.\d+)"
    r"(?:[eE][+-]?\d+|\s*(?:\\times|×|⋅|·|x)\s*10\s*\^?\s*\{?\s*[+-]?\d+\s*\}?)?"
    r"(?!\d|\.\d)"
)
_PROSE_OPERATOR = re.compile(
    r"(?P<operator><=|>=|[<>≤≥≈~≃]|\\(?:approx|sim|leq|geq)|约(?:为)?|不大于|不小于|小于|大于|不低于|不高于|低于|高于|"
    r"\b(?:approximately|approx|about|around|less than|greater than|at most|at least|up to|below|above)\b\.?)\s*$",
    re.I,
)
_TRAILING_OPERATOR = re.compile(r"\s*(?:或?以上|或?以下|or more\b|or less\b)", re.I)
_PROSE_RANGE = re.compile(r"\s*(?P<separator>[~–—至到±]|\\(?:pm|sim)|-(?=\s*[+-]?\d)|to\b)\s*", re.I)
_PAREN_UNCERTAINTY = re.compile(r"\s*\(\s*(?:±|\\pm)\s*")
_UNIT_SYMBOL = (
    r"(?:(?:da|[fpnumcdhkMGTµμ])?(?:mol|bar|Pa|Hz|eV|[gmlLsKAVWJCNTΩFS])|"
    r"min|rpm|psi|ppm|ppb|a\.u\.|(?:wt|vol|at)\s*%|Å|°[CF]?|deg[CF]|[%‰]|\\%|[ahdy]|天|年|小时|分钟|秒|倍|次)"
)
_UNIT_POWER = r"(?:\s*\^\s*\{?[+-]?\d+\}?|[+-]?\d+)?"
_UNIT_TERM = rf"{_UNIT_SYMBOL}{_UNIT_POWER}"
_UNIT_GROUP = rf"(?:{_UNIT_TERM}|\(\s*{_UNIT_TERM}(?:\s*[·⋅*/]\s*{_UNIT_TERM})*\s*\){_UNIT_POWER})"
_PROSE_UNIT = re.compile(
    rf"\s*{_UNIT_GROUP}(?:(?:\s*[·⋅*/]\s*|\s+(?={_UNIT_SYMBOL}\s*\^?\s*-\d)){_UNIT_GROUP})*"
    r"(?![A-Za-z0-9_/·⋅^])"
)
_SENTENCE_BREAK = re.compile(r"[。！？!?\n]+|(?<=\.)\s+(?=[A-Z])")
_SOURCE_MARKUP = re.compile(r"</?[A-Za-z][^>]*>|&(?:#[xX][0-9a-fA-F]+|#\d+|[A-Za-z]+);")


@dataclass
class _ProseValue:
    """保留可见正文位置以及对应的原始数量。"""

    value_span_id: str
    raw_start: int
    raw_end: int
    raw_sentence: str
    quantity: dict


def source_value_spans(source: dict, *, measured_only: bool = False, include_units: bool = False) -> list[dict]:
    """按可见正文顺序登记原值、邻近句及原字符串内的半开区间。"""
    values = _prose_layout(source)
    return [
        {
            "value_span_id": span.value_span_id, "start": span.raw_start, "end": span.raw_end,
            "raw_text": span.quantity["raw_text"], "sentence": span.raw_sentence,
            **({"unit": span.quantity["unit_raw"], "quantity": span.quantity}
               if include_units else {}),
        }
        for span in values if not measured_only or span.quantity["unit_raw"]
    ]


def quoted_position(refs, sources, quote, original=None):
    """在模型给定的原文片段中检查连续引文，并按原始字符位置判断是否包含旧读数。"""
    if not refs or refs[0] not in sources or sources[refs[0]]["origin"] != "text":
        return None
    primary = sources[refs[0]]
    text = primary["quote"]
    used = [refs[0]]
    literal = _literal_evidence(primary, quote)
    for ref in refs[1:]:
        if literal:
            break
        part = sources.get(ref)
        if not part or part["origin"] != "text" or part["start_char"] != sources[used[-1]].get("_next_text"):
            continue
        text += " " + part["quote"]
        used.append(ref)
        literal = _literal_evidence({"origin": "text", "quote": text}, quote)
    if not literal:
        return None
    if len(used) > 1 and _number_text(text).find(literal) >= len(_number_text(primary["quote"])):
        return None
    if original:
        def normalize(s):
            """忽略引文排版空白。"""
            return re.sub(r"\s+", "", _number_text(s))

        visible, needle = normalize(text), normalize(literal)
        start = visible.find(needle)
        left = len(normalize(primary["quote"][:original["start"]]))
        right = len(normalize(primary["quote"][:original["end"]]))
        if start < 0 or visible.count(needle) != 1 or not start <= left < right <= start + len(needle):
            return None
    return literal, used


def reviewed_measurement(member, anchor, source, positions, cell=None, column_unit=None, *, reread=False):
    """用正文位置的同一套读数规则核对裁决，保留原文和共用单位。"""
    value = member.get("value")
    position = anchor.get("value_span_id")
    if position and cell is None:
        ref = anchor["evidence_id"]
        if ref not in positions:
            positions[ref] = {v.value_span_id: v for v in _prose_layout(source)}
        span = positions[ref].get(position)
        if not span:
            return "原文量值编号不存在"
        anchor["quote"] = anchor.get("_excerpt") or span.raw_sentence
        readings = [span.quantity]
        text = span.quantity["raw_text"]
    else:
        text = cell
        if text is None:
            if not anchor["quote"] and not value and not reread and member.get("result") and source["quote"].strip():
                return ""
            text = anchor.get("_excerpt") or _literal_evidence(
                source, anchor["quote"], direct_label=anchor.get("_direct_label"),
            )
            if not text:
                return "指定原文引文或图中标注不存在"
        if not value and not reread:
            return ""
        readings = reviewed_readings(text)

    if not value or reread:
        if member.get("observation_type") == "reported_result":
            return ""
        if len(readings) != 1:
            return "新位置没有唯一可读取的量值，请指定数值或位置"
        value = dict(readings[0])
        value["unit_raw"] = value["unit_raw"] or column_unit
        if "basis" in member.get("value", {}):
            value["basis"] = member["value"]["basis"]
        member["value"] = value
    else:
        raw = value["raw_text"]
        if (member.get("fit_result") and "=" in raw and _compact(raw) in _compact(text)
                and value["kind"] == "scalar" and "uncertainty" not in value):
            numbers = _numbers(raw)
            expected = Decimal(str(value["value"]))
            if expected not in numbers and not (member.get("sign_convention") and -expected in numbers):
                return "方程与填报系数矛盾"
        else:
            if not any(_matches_reading(value, item, raw=True) for item in reviewed_readings(raw)):
                return "原始量值与填报数字、误差、限定符或单位矛盾"
            if not any(_matches_reading(value, item) for item in readings):
                return "原位不存在该读数或其单位、误差、限定符矛盾"
    if not position and cell is None and source["origin"] == "text" and not anchor.get("_excerpt"):
        ref = anchor["evidence_id"]
        if ref not in positions:
            positions[ref] = {v.value_span_id: v for v in _prose_layout(source)}
        matches = [s for s in positions[ref].values() if _matches_reading(value, s.quantity)]
        if len(matches) == 1 and _compact(matches[0].quantity["raw_text"]) in _compact(text):
            anchor["value_span_id"] = matches[0].value_span_id
    if column_unit and value["unit_raw"] and not same_reported_unit(column_unit, value["unit_raw"]):
        return "指定位置的明示单位矛盾"
    return ""


def reviewed_readings(text):
    """读取复核引文或单元格中的完整量值，斜线分量保留各自的数字。"""
    return [span.quantity for span in _prose_layout({"origin": "text", "quote": text}, reviewed=True)]


def same_observation_reading(left, right):
    """合并和原格替换按同一量值、误差、限定符和报告单位比较。"""
    return bool(left and right and same_reported_unit(left["unit_raw"], right["unit_raw"])
                and _matches_reading(left, right))


def _matches_reading(value, reading, *, raw=False):
    """原始摘录可以省略限定符，正式出处须与填报的限定符一致。"""
    return (value["kind"] == reading["kind"] and _quantity_numbers(value) == _quantity_numbers(reading)
            and (raw and "operator" not in reading
                 or _operator_key(value.get("operator", "")) == _operator_key(reading.get("operator", "")))
            and (not value["unit_raw"] or not reading["unit_raw"]
                 or same_reported_unit(value["unit_raw"], reading["unit_raw"])))


def reported_field_quantity_matches(value: dict, statement: str, *, headings: Iterable[str] = (), name: str = "") -> bool:
    """确认报告数量与声明一致，并从同一陈述或同列标题核对单位。"""
    raw = value["raw_text"]
    unit = value.get("unit_raw", value.get("unit"))
    if value.get("kind") in {"scalar", "range"}:
        expected = _quantity_numbers(value)
    elif isinstance(number := value.get("value"), (int, float)):
        expected = (Decimal(str(number)),)
    else:
        return not unit or _unit_key(unit) in _unit_key(statement)
    if not expected:
        return False
    if expected != (_numeric_cell(raw)[0] or _numbers(raw)):
        # 多个条件与基线共用一句时，要求同单位读数唯一，不截取区间、误差或有符号数的一部分。
        if headings or not unit or len(expected) != 1 or _compact(raw) not in _compact(statement):
            return False
        matches = [span.quantity for span in _prose_layout({"quote": raw, "origin": "text"})
                   if same_reported_unit(span.quantity["unit_raw"], unit)]
        return (len(matches) == 1 and _quantity_numbers(matches[0]) == expected
                and _operator_key(matches[0].get("operator", "")) == _operator_key(value.get("operator", "")))
    if headings:
        units = [label for heading in headings for label in _heading_units(heading, name, unit)]
        return _table_value_matches(value, statement, units)
    return not unit or _number_unit_present(expected, unit, statement)


def same_reported_unit(left: str | None, right: str | None) -> bool:
    """按报告单位的排版等价规则比较，保留大小写和数量级。"""
    return _unit_key(left) == _unit_key(right)


def is_reported_unit(label: str) -> bool:
    """只把可识别的完整量纲当作表头单位，保留化学价态等括注。"""
    return _PROSE_UNIT.fullmatch(_number_text(label)) is not None


def _literal_evidence(source, quote, *, direct_label=False):
    """只查找送审的连续引文，图片地址和未经确认的图像描述不算原文。"""
    literal = _number_text(quote)
    if not literal:
        return ""
    texts = []
    if source["origin"] != "table" and not source["quote"].lstrip().startswith(("![", "<img")):
        texts.append(source["quote"])
    if direct_label:
        texts.extend((source.get("figure_text", ""), source.get("figure_analysis", "")[:4500]))
    pattern = r"\s*".join(re.escape(part) for part in literal.split())
    if literal[0].isdigit() or literal[0] == ".":
        pattern = r"(?<![\d.+<>≤≥≈~-])" + pattern
    if literal[-1].isdigit():
        pattern += r"(?!\d|\.\d|[eE][+-]?\d|\s*±)"
    elif literal[-1].isascii() and literal[-1].isalpha():
        pattern += r"(?![a-zA-Z0-9/^])"
    for text in texts:
        normalized = _number_text(text)
        for match in re.finditer(pattern, normalized):
            prefix = normalized[:match.start()]
            if literal[0].isdigit() and re.search(r"(?:[+≥≤≈~-]|[<>]=?|\d\s)\s*$", prefix):
                continue
            return match.group()
    return ""


def _prose_layout(source: dict, *, reviewed=False) -> list[_ProseValue]:
    """扫描可见正文并将字符位置映射回同一份冻结原文。"""
    if source["origin"] != "text":
        return []
    original = source["quote"]
    pieces, offsets = [], []
    for match in re.finditer(rf"{_SOURCE_MARKUP.pattern}|[\s\S]", original):
        part = match[0]
        if len(part) > 1 and part.startswith("<"):
            continue
        normal = unicodedata.normalize("NFKC", html.unescape(part)).replace("−", "-")
        pieces.append(normal)
        offsets.extend([(match.start(), match.end())] * len(normal))
    text = "".join(pieces)
    values = []
    delimiters = [*(match.span() for match in _SENTENCE_BREAK.finditer(text)), (len(text), len(text))]
    sentence_start = 0
    for sentence_end, next_sentence in delimiters:
        cursor = sentence_start
        while first := _NUMBER.search(text, cursor, sentence_end):
            operator = _PROSE_OPERATOR.search(text, cursor, first.start())
            start = operator.start() if operator else first.start()
            last = first
            separator = _PROSE_RANGE.match(text, first.end(), sentence_end)
            parenthesized = _PAREN_UNCERTAINTY.match(text, first.end(), sentence_end)
            quantity_end = first.end()
            if separator and (second := _NUMBER.match(text, separator.end(), sentence_end)):
                last = second
                quantity_end = second.end()
            elif parenthesized and (second := _NUMBER.match(text, parenthesized.end(), sentence_end)):
                if closing := re.match(r"\s*\)", text[second.end():sentence_end]):
                    last = second
                    quantity_end = second.end() + closing.end()
            unit_start = quantity_end + int(text[quantity_end:quantity_end + 1] == "$")
            unit = _PROSE_UNIT.match(text, unit_start, sentence_end)
            unit_end = unit.end() if unit else quantity_end
            # 紧凑区间的横线也可能被读作单位负幂。仅在右端重复完整单位时重新分界。
            if last is first and unit and not operator:
                for dash in re.finditer(r"-(?=\d)", text[unit_start:unit_end]):
                    boundary = unit_start + dash.start()
                    prefix = _PROSE_UNIT.fullmatch(text, unit_start, boundary)
                    right = _NUMBER.match(text, boundary + 1, sentence_end)
                    if (prefix and right and (suffix_unit := _PROSE_UNIT.match(text, right.end(), sentence_end))
                            and _unit_key(prefix[0]) == _unit_key(suffix_unit[0])):
                        unit, unit_end = prefix, boundary
                        break
            # 双端都带单位时，只有单位相同、边界完整且有序才合为一个原文位置。
            if (last is first and unit and not operator
                    and (link := _PROSE_RANGE.match(text, unit_end, sentence_end))
                    and link["separator"] not in ("±", r"\pm")
                    and (second := _NUMBER.match(text, link.end(), sentence_end))
                    and (right_unit := _PROSE_UNIT.match(text, second.end(), sentence_end))
                    and _unit_key(unit[0]) == _unit_key(right_unit[0])
                    and not re.match(r"[A-Za-z0-9_]|[./·⋅^]\w|\s*[/·⋅^%‰]", text[right_unit.end():sentence_end])):
                try:
                    if _decimal(first[0]) <= _decimal(second[0]):
                        last, separator, unit_end = second, link, right_unit.end()
                        unit = right_unit
                except InvalidOperation:
                    pass
            trailing = _TRAILING_OPERATOR.match(text, unit_end, sentence_end)
            end = trailing.end() if trailing else unit_end
            cursor = end
            suffix = text[end:sentence_end]
            if not reviewed and re.match(r"[A-Za-z0-9_]|[./·⋅^]\w|\s*[/·⋅^%‰]|\s*\([A-Za-z]+\s*[/·⋅^]", suffix):
                continue
            try:
                left, right = _decimal(first[0]), _decimal(last[0])
            except InvalidOperation:
                continue
            if not all(math.isfinite(float(number)) for number in (left, right)):
                continue
            raw_start, raw_end = offsets[start][0], offsets[end - 1][1]
            if closing := re.match(r"(?:</(?:sup|sub)>)+", original[raw_end:], re.I):
                raw_end += closing.end()
            unit_raw = None
            if unit:
                raw_unit_end = offsets[unit_end - 1][1]
                closing_unit = re.match(r"(?:</(?:sup|sub)>)+", original[raw_unit_end:], re.I)
                if closing_unit:
                    raw_unit_end += closing_unit.end()
                unit_raw = original[offsets[unit.start()][0]:raw_unit_end].strip()
            quantity = {"raw_text": original[raw_start:raw_end], "unit_raw": unit_raw}
            if last is first or parenthesized or separator["separator"] in ("±", r"\pm"):
                quantity.update(kind="scalar", value=int(left) if left == int(left) else float(left))
                if last is not first:
                    if right < 0:
                        continue
                    quantity["uncertainty"] = float(right)
            else:
                if left > right:
                    continue
                quantity.update(kind="range", minimum=float(left), maximum=float(right))
            if operator or trailing:
                prefix_key = _operator_key(operator["operator"]) if operator else ""
                suffix_key = _operator_key(trailing[0].strip()) if trailing else ""
                if prefix_key and suffix_key and prefix_key != suffix_key:
                    continue
                quantity["operator"] = prefix_key or suffix_key
            raw_sentence = original[offsets[sentence_start][0]:offsets[sentence_end - 1][1]]
            values.append(_ProseValue(
                f"v{len(values) + 1}",
                raw_start, raw_end, raw_sentence, quantity,
            ))
        sentence_start = next_sentence
    return values


def _table_value_matches(value: dict, cell: str, unit_labels: list[str], *, exact_raw: bool = False) -> bool:
    """原数值必须完整出现在同一单元格，单位可来自同行列标签。"""
    expected = _quantity_numbers(value)
    if expected is None:
        return False
    unit = _unit_key(value.get("unit_raw", value.get("unit")))
    observed, suffix = _numeric_cell(cell)
    raw_text = value["raw_text"]
    if observed != expected or not set(expected) <= set(_numbers(raw_text)):
        return False
    if exact_raw:
        raw_numbers, raw_unit = _numeric_cell(raw_text)
        if raw_numbers != observed or raw_unit and _unit_key(raw_unit) != unit:
            return False
    prefix = re.match(r"(?:<=|>=|[<>≤≥≈~≃=])", _number_text(cell).strip("$ "))
    reported_operator = _operator_key(prefix[0] if prefix else "")
    if _operator_key(value.get("operator", "")) != reported_operator:
        return False
    units = {_unit_key(label) for label in unit_labels if label.strip()}
    if suffix:
        units.add(_unit_key(suffix))
    return units == {unit} or not unit and not units


def _quantity_numbers(value: dict) -> tuple[Decimal, ...] | None:
    """取得标量或范围的有序数量值。"""
    if value.get("kind") == "range":
        minimum, maximum = Decimal(str(value["minimum"])), Decimal(str(value["maximum"]))
        return (minimum, maximum) if minimum <= maximum else None
    values = (Decimal(str(value["value"])),)
    return (*values, Decimal(str(value["uncertainty"]))) if "uncertainty" in value else values


def _numeric_cell(cell: str) -> tuple[tuple[Decimal, ...], str]:
    """读取数值单元格中的量及其独立单位后缀。"""
    text = _number_text(cell).strip("$ ")
    first = _NUMBER.search(text)
    if first is None or not re.fullmatch(r"[\s<>=≤≥≈~≃]*", text[:first.start()]):
        return (), ""
    rest = text[first.end():]
    separator = re.match(r"\s*(?:[~～–—至到±]|-(?=\s*[+−-]?\d)|to\b)\s*", rest, re.I)
    if separator and (second := _NUMBER.match(rest, separator.end())):
        return (_decimal(first.group()), _decimal(second.group())), rest[second.end():].strip()
    return (_decimal(first.group()),), rest.strip()


def _number_unit_present(expected, unit: str, text: str, *, before: int | None = None) -> bool:
    """将报告单位限定在该数值之后，允许其后还有正文。"""
    normalized = _unit_key(unit)
    text = _number_text(text)
    for match in _NUMBER.finditer(text):
        if before is not None and match.end() > before:
            break
        if _decimal(match.group()) not in expected:
            continue
        suffix = text[match.end():].lstrip()
        # 先检查原文单位边界，再忽略单位排版空白。
        for end in range(1, min(len(suffix), max(32, len(unit) * 3)) + 1):
            if end < len(suffix) and re.match(r"[A-Za-z0-9/^+−-]", suffix[end]):
                continue
            if _unit_key(suffix[:end]) == normalized:
                return True
    return False


def _numbers(text: str) -> tuple[Decimal, ...]:
    """提取原文中的十进制数字，包括排版分组的数字。"""
    return tuple(_decimal(match.group()) for match in _NUMBER.finditer(_number_text(text)))


def _decimal(text: str) -> Decimal:
    """读取十进制或乘十幂写法。"""
    text = re.sub(r"\s*(?:\\times|×|⋅|·|x)\s*10\s*\^?\s*\{?\s*([+-]?\d+)\s*\}?", r"e\1", text)
    return Decimal(text.replace(" ", ""))


def _number_text(text: str) -> str:
    """统一数字中的兼容字符、空格与数学负号。"""
    return unicodedata.normalize("NFKC", _visible(text)).replace("−", "-")


def _heading_units(label: str, name: str, unit: str | None) -> list[str]:
    """读取同名表头用斜线或尾括号引出的单位。"""
    label = _number_text(label).strip("$ ").replace(r"\%", "%")
    wanted = _name(name)
    if label.endswith("%") and _name(label[:-1]) == wanted:
        return ["%"]
    for slash in re.finditer("/", label):
        prefix, suffix = label[:slash.start()], label[slash.end():].strip()
        if suffix and (_name(prefix) == wanted or _name(label) == wanted and _unit_key(suffix) == _unit_key(unit)):
            return [suffix]
    if bracket := re.search(r"\(([^()]*)\)\s*$", label):
        suffix = bracket[1].strip()
        if suffix and _name(label[:bracket.start()]) == wanted and (unit or re.search(r"\s\(", label)):
            return [suffix]
    return []


def _operator_key(operator: str) -> str:
    """等同数表中表达同一数量限定的符号和常见文字。"""
    key = _number_text(operator).casefold()
    return {
        "=": "", "exact": "", "<=": "≤", ">=": "≥", "~": "≈", "≃": "≈",
        "约": "≈", "约为": "≈", "approximately": "≈", "approximate": "≈", "approx": "≈", "approx.": "≈",
        "about": "≈", "around": "≈",
        r"\approx": "≈", r"\sim": "≈", r"\leq": "≤", r"\geq": "≥",
        "低于": "<", "高于": ">", "不低于": "≥", "不高于": "≤",
        "小于": "<", "less than": "<", "less_than": "<", "below": "<",
        "大于": ">", "greater than": ">", "greater_than": ">", "above": ">",
        "不大于": "≤", "不小于": "≥", "at most": "≤", "at least": "≥", "up to": "≤",
        "以下": "≤", "或以下": "≤", "or less": "≤", "以上": "≥", "或以上": "≥", "or more": "≥",
    }.get(key, key)


def _unit_key(text: str | None) -> str:
    """统一单位的排版差异，保留大小写与数量级。"""
    if text is None:
        return ""
    text = _number_text(text).strip().replace(r"\%", "%").replace(r"\cdot", "·")
    text = re.sub(r"\s*(?:[·⋅*]\s*|\s+)([A-Za-zµμÅ]+)\s*\^?\s*\{?\s*-1\s*\}?\s*(?=\)?$)", r"/\1", text)
    text = re.sub(r"[\s$^{}·⋅]", "", text)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return "" if text == "1" else text


def _visible(text: str) -> str:
    """还原可见文字并保留原表符号。"""
    return html.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text)).strip()


def _name(text: str, *, case_sensitive: bool = False) -> str:
    """忽略标签排版空白、数学下标与括号样式。"""
    normal = _number_text(text)
    return re.sub(r"[\s_$(){}]", "", normal if case_sensitive else normal.casefold())


def _compact(text: str) -> str:
    """忽略 PDF 排版空白以定位引用字面量。"""
    return re.sub(r"\s", "", _number_text(text).casefold())


def mentions_reported_subject(text: str, name: str) -> bool:
    """按原文对象名边界匹配，避免编号前缀混淆。"""
    return bool(reported_subject_pattern(name).search(_number_text(text).casefold()))


def reported_subject_pattern(name: str) -> re.Pattern:
    """在规范化原文中定位完整对象名，保留字间空白与编号边界。"""
    name = r"\s*".join(re.escape(part) for part in _number_text(name).casefold().split())
    return re.compile(rf"(?<![a-z0-9_-]){name}(?![a-z0-9_-])" if name else r"(?!)")
