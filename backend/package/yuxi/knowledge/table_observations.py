"""将数表列的用途映射为带原文单元格的实验观测。"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from yuxi.knowledge.adsorption_contract import field_pointer
from yuxi.knowledge.paper_grounding import (
    is_reported_unit,
    reviewed_readings,
    same_observation_reading,
    same_reported_unit,
)
from yuxi.knowledge.structure_tables import TableGrid, table_grid

_NUMBER = (
    r"[+−-]?(?:(?:\d{1,3}(?:[ \u00a0\u2009\u202f]\d{3})+|\d+)(?:\.\d+(?:[ \u00a0\u2009\u202f]\d+)*)?|\.\d+)"
    r"(?:[eE][+−-]?\d+)?"
)
_UNIT_TOKEN = r"[a-zA-ZµμΩÅÅ℃℉°%％‰]+(?:\^?[+−-]\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+)?"
_UNIT = rf"(?:次|{_UNIT_TOKEN}(?:(?:\s*[·⋅/×]\s*|\s+){_UNIT_TOKEN})*)"
_HEADING = re.compile(rf"(.+?)\s*/\s*(?:[（(]\s*({_UNIT})\s*[）)]|({_UNIT}))")
_QUANTITY = re.compile(rf"([<≤>≥≈~]?)[ ]*({_NUMBER})(?:\s*[~～–—至±-]\s*({_NUMBER}))?\s*({_UNIT})?")
_EMPTY = {"", "-", "−", "–", "—"}
_EXHIBITS = {
    "figure": re.compile(r"(?:图|\bfig(?:ure)?\.?)\s*([a-z]?\d+[a-z]?)(?!\w)", re.I | re.ASCII),
    "table": re.compile(r"(?:表|\btable)\s*([a-z]?\d+(?:[.-]\d+)*[a-z]?|[ivxlcdm]+)(?!\w|[.-]\d)", re.I | re.ASCII),
}


@dataclass(frozen=True)
class _Column:
    """保留表头原文路径、量名和可继承的报告单位。"""

    pieces: tuple[str, ...]
    names: tuple[str, ...]
    unit: str | None
    unit_conflict: bool

    @property
    def name(self) -> str:
        """用完整表头路径区分不同组的同名子列。"""
        return " | ".join(self.names)


def table_columns(text: str, grid: TableGrid | None = None) -> list[dict]:
    """返回零起始列号、原表头路径和继承单位。"""
    if grid is None:
        grid = table_grid(text, 0, len(text))
    return [
        {"id": index, "header": list(column.pieces), "unit": column.unit}
        for index, column in enumerate(_table_headers(text, grid))
    ] if grid and grid.rows else []


def table_rows(text: str, grid: TableGrid | None = None) -> list[dict]:
    """返回可见数据行及计入表头的原始行号。"""
    if grid is None:
        grid = table_grid(text, 0, len(text))
    return [
        {"id": index, "cells": [_cell(text[left:right]) for left, right in row]}
        for index, row in enumerate(grid.rows) if index >= grid.header_rows
    ] if grid else []


def table_mapping_cells(mapping, source):
    """按模型声明的原行与结果列枚举实际非空格。"""
    selected = set(mapping["result_rows"]) if "result_rows" in mapping else None
    return {(row["id"], col) for row in table_rows(source["quote"])
            if selected is None or row["id"] in selected
            for col in mapping["result_columns"] if 0 <= col < len(row["cells"])
            and row["cells"][col].strip() not in _EMPTY}


def table_named_in_sources(table: dict, refs, sources: dict) -> bool:
    """从实验已登记的正文引用确认补充数表的身份。"""
    return next(_table_mentions(table, refs, sources), None) is not None


def bind_sample_baselines(record, sources, notices):
    """以模型指定的状态为准，只按数值、单位和原格坐标定位表格基线。"""
    tables = {}
    for state in record["sample_states"]:
        values = state.get("baseline_measurements", {})
        hints = {h["path"]: h for h in state.get("field_sources", ())}
        for name, value in values.items():
            path = field_pointer("baseline_measurements", name)
            hint = hints.get(path, {})
            refs = state["evidence_ids"]
            if hint.get("evidence_id") in refs:
                refs = [hint["evidence_id"]]
            refs = [ref for ref in refs if sources[ref]["origin"] == "table"]
            if not refs or hint and "row" not in hint:
                continue
            hits = []
            for ref in refs:
                if ref not in tables:
                    text = sources[ref]["quote"]
                    headers = table_columns(text)
                    cells = tables[ref] = defaultdict(list)
                    for row in table_rows(text):
                        for col, raw in enumerate(row["cells"][:len(headers)]):
                            if reading := read_reported_quantity(raw, headers[col]["unit"]):
                                cells[reading.get("value", reading.get("minimum"))].append((row["id"], col, reading))
                for row, col, candidate in tables[ref].get(value.get("value", value.get("minimum")), ()):
                    if hint.get("column", col) == col and same_observation_reading(value, candidate):
                        hits.append((ref, row, col))
            exact = [hit for hit in hits if hit[1] == hint.get("row")]
            if len(exact) == 1:
                hits = exact
            if len(hits) != 1:
                notices.append(("unverified_shared_quantity", f"样品基线「{name}」原格待核对。",
                                {"collection": "sample_states", "record": state, "baseline_path": path}))
                continue
            ref, row, col = hits[0]
            state.setdefault("field_evidence", {})[path] = {
                "evidence_ids": [ref], "table_cells": {ref: [row, col]},
            }


def _table_mentions(table, refs, sources):
    """返回明确指向该表的实验正文。"""
    if table["origin"] != "table":
        return
    wanted = _table_number(table)
    if wanted is not None:
        for ref in refs:
            source = sources[ref]
            if (source["origin"] == "text" and not source["quote"].lstrip().startswith("#")
                    and _exhibit_id(source["quote"], "table") == wanted):
                yield source["quote"]


def cycle_table_levels(text, grid=None):
    """从单一轮次列独立清点原表中明确列出的递增整数，不补中间缺号。"""
    if grid is None:
        grid = table_grid(text, 0, len(text))
    if not grid or len(grid.rows) < grid.header_rows + 2:
        return None
    columns = [
        (index, column) for index, column in enumerate(_table_headers(text, grid))
        if not column.unit_conflict and column.unit in (None, "", "次")
        and (_cycle_axis(column, []) or re.fullmatch(r".+次数", column.name))
    ]
    if len(columns) != 1:
        return None
    index, column = columns[0]
    levels = []
    for number, row in enumerate(grid.rows[grid.header_rows:], grid.header_rows):
        if index >= len(row) or not _unmerged_cell(grid, number, index):
            return None
        left, right = row[index]
        match = re.fullmatch(r"([1-9]\d{0,8})\s*次?", _cell(text[left:right]))
        if not match or levels and int(match[1]) <= levels[-1]:
            return None
        levels.append(int(match[1]))
    return {"column": index, "name": column.name, "levels": levels}


def missing_cycle_states(record, axes, mappings):
    """用表格实列轮次回查实验目录，不从推荐次数推断样品。"""
    states = {item["sample_state_id"]: item for item in record["sample_states"]}
    owners = _mappings_by_source(mappings)
    for run in record["experiment_runs"]:
        for ref in sorted(axes.keys() & set(run["evidence_ids"])):
            axis = axes[ref]
            options = owners.get(ref, [])
            if len(options) > 1:
                continue
            mapping = options[0] if options else None
            if mapping and (mapping["run_id"] != run["run_id"] or "result_rows" in mapping
                            or not mapping["result_columns"]):
                continue
            declared = mapping and mapping.get("sample_state_by_condition_column") == axis["column"]
            known = {level for _, level, _ in _cycle_labels(axis, (states[k] for k in run["sample_state_ids"]))}
            if declared:
                linked = defaultdict(set)
                for obs in record["observations"]:
                    if (obs["run_id"] == run["run_id"] and obs["observation_id"].startswith("obs:table:")
                            and ref in obs["evidence_ids"] and obs.get("sample_state_id") in run["sample_state_ids"]
                            and (condition := obs["conditions"].get(axis["name"]))):
                        linked[obs["sample_state_id"]].add(condition.get("value"))
                known.update(next(iter(levels)) for levels in linked.values() if len(levels) == 1)
            missing = sorted(set(axis["levels"]) - known)
            if missing and (declared or known.intersection(axis["levels"])):
                yield {"run_id": run["run_id"], "evidence_ids": [ref], "name": axis["name"], "levels": missing}


def _mappings_by_source(mappings):
    """对每个原表保留去重后的映射。"""
    by_source = defaultdict(list)
    for mapping in mappings:
        proposals = by_source[mapping["evidence_ids"][0]]
        if mapping not in proposals:
            proposals.append(mapping)
    return by_source


def _cycle_axis(heading, passages):
    """只认明确循环表头，其他次数列还须有循环实验正文。"""
    return bool(re.search(r"循环次数|周期数|轮次|\bcycles?\b", heading.name, re.I)) or (
        heading.name.endswith("次数") and any("循环" in text for text in passages)
    )


def _cycle_labels(axis, states):
    """从登记名称读取与表头操作一致的轮次和保留原措辞的命名模板。"""
    operation = _key(axis["name"]).removesuffix("次数") if axis["name"].endswith("次数") else ""
    for state in states:
        label = state["reported_name"]
        if operation and operation != "循环":
            if operation not in _key(label):
                continue
        elif not re.search(r"循环|第\s*\d+\s*(?:轮|周期)|\bcycle\b", label, re.I):
            continue
        matches = list(re.finditer(r"第\s*([1-9]\d{0,8})\s*(?:次|轮|周期)|\bcycle\s*(?:no\.?\s*)?([1-9]\d{0,8})\b",
                                   label, re.I))
        if len(matches) == 1:
            match = matches[0]
            start, end = match.span(match.lastindex)
            yield state, int(label[start:end]), (label[:start], label[end:])


def _table_number(source):
    """使用原表位置，只有位置没有表号时才读取所属标题。"""
    labels = _EXHIBITS["table"].findall(unicodedata.normalize("NFKC", source["location"]))
    if not labels:
        return _exhibit_id(source["section"], "table")
    numbers = {label.casefold() for label in labels}
    return next(iter(numbers)) if len(numbers) == 1 else None


def _exhibit_id(text, kind):
    """提取唯一的原图或原表编号。"""
    matches = {item.casefold() for item in _EXHIBITS[kind].findall(unicodedata.normalize("NFKC", text))}
    return next(iter(matches)) if len(matches) == 1 else None


def _table_headers(text: str, grid: TableGrid) -> list[_Column]:
    """沿每列的表头路径读取量名和可继承的单位。"""
    headers = []
    for spans in zip(*grid.rows[:grid.header_rows], strict=True):
        pieces = tuple(raw for left, right in dict.fromkeys(spans) if (raw := _cell(text[left:right])))
        levels = [_heading(raw) for raw in pieces]
        units = {_unit_key(unit): unit for _, unit in levels if unit}
        unit = next(iter(units.values())) if len(units) == 1 else None
        headers.append(_Column(pieces, tuple(name for name, _ in levels) or ("",), unit, len(units) > 1))
    return headers


def _unmerged_cell(grid, row, column):
    """只有单独原格可以核对一个测量或比较值。"""
    origin = (row, column)
    return (
        grid.origins[row][column] == origin
        and (column + 1 == len(grid.origins[row]) or grid.origins[row][column + 1] != origin)
        and (row + 1 == len(grid.origins) or grid.origins[row + 1][column] != origin)
    )


def read_reported_quantity(raw, *declared_units):
    """从已核对原值读取完整标量或范围及其单位。"""
    if len(raw) > 128:
        return None
    match = _QUANTITY.fullmatch(raw)
    if match is None or re.search(r"\bor (?:more|less)\s*$", raw, re.I):
        readings = reviewed_readings(raw)
        if len(readings) != 1 or readings[0]["raw_text"].strip() != raw.strip("$ "):
            return None
        value = readings[0]
        units = [u for u in (value["unit_raw"], *declared_units) if u]
        if any(not same_reported_unit(units[0], u) for u in units[1:]):
            return None
        value["raw_text"] = raw
        value["unit_raw"] = units[0] if units else None
        return value
    operator, low, high, cell_unit = match.groups()
    units = [unit for unit in (cell_unit, *declared_units) if unit]
    if any(not same_reported_unit(units[0], u) for u in units[1:]):
        return None
    try:
        decimals = [Decimal("".join(value.replace("−", "-").split())) for value in (low, high) if value is not None]
    except (InvalidOperation, ValueError):
        return None
    approximations = [float(value) for value in decimals]
    if any(not math.isfinite(number) or number == 0 and original != 0
           for number, original in zip(approximations, decimals, strict=True)):
        return None
    uncertainty = "±" in raw
    if high is not None and (operator or (decimals[1] < 0 if uncertainty else decimals[0] > decimals[1])):
        return None
    numbers = [int(value) if value == value.to_integral_value() else number
               for value, number in zip(decimals, approximations, strict=True)]
    common = {"raw_text": raw, "unit_raw": units[0] if units else None}
    if uncertainty:
        return {"kind": "scalar", "value": numbers[0], "uncertainty": numbers[1], **common}
    if high is not None:
        return {"kind": "range", "minimum": numbers[0], "maximum": numbers[1], **common}
    if operator:
        common["operator"] = operator
    return {"kind": "scalar", "value": numbers[0], **common}


def _heading(text):
    """识别斜线、末尾括注及紧贴指标的百分号，保留物质名和价态。"""
    if match := re.fullmatch(r"(.+?)\s*/\s*([%％])\s*([（(][^()（）]+[）)])", text, re.I):
        return f"{match[1]} {match[3]}", match[2]
    if match := _HEADING.fullmatch(text):
        name, bracket, plain = match.groups()
        return name.strip(), bracket or plain
    if match := re.fullmatch(r"(.+?)\s*[（(]\s*([^()（）]+?)\s*[）)]", text):
        if is_reported_unit(match[2]) and not (
            match[2] == "V" and re.fullmatch(r"[A-Z][a-z]?\(V\)", text)
        ):
            return match[1].strip(), match[2]
    if match := re.fullmatch(r"(.+?)\s*([%％‰])", text):
        return match[1].strip(), match[2]
    return text, None


def _cell(text):
    """从原文单元格去掉布局标签，保留可见单位和数字。"""
    text = re.sub(r"<sup[^>]*>([^<]+)</sup>", r"^\1", text, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _key(text):
    """忽略排版空白和公式标记，保留原文大小写与符号。"""
    return re.sub(r"[\s$_{}^]+", "", unicodedata.normalize("NFKC", text)).replace("−", "-")


def _unit_key(text):
    """统一可等价的单位写法，保留单位大小写和数量级。"""
    if text is None:
        return ""
    key = _key(text).replace(r"\%", "%")
    if key.startswith("(") and key.endswith(")"):
        key = key[1:-1]
    key = re.sub(r"[·⋅]([a-zA-ZµμÅ]+)-1$", r"/\1", key)
    return "" if key == "1" else key
