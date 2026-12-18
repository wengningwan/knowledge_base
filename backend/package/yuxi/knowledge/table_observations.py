"""将数表列的用途映射为带原文单元格的实验观测。"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException, InvalidOperation
from itertools import takewhile
from uuid import uuid4

from yuxi.knowledge.adsorption_contract import field_pointer
from yuxi.knowledge.adsorption_review import Measurement
from yuxi.knowledge.paper_grounding import (
    audit_prose_value,
    is_reported_unit,
    mentions_reported_subject,
    reported_field_quantity_matches,
    source_value_spans,
)
from yuxi.knowledge.paper_observation_merge import discard_wrong_table_scopes
from yuxi.knowledge.paper_sources import reported_sample_names
from yuxi.knowledge.structure_tables import TableGrid, table_grid

_NUMBER = (
    r"[+−-]?(?:(?:\d{1,3}(?:[ \u00a0\u2009\u202f]\d{3})+|\d+)(?:\.\d+(?:[ \u00a0\u2009\u202f]\d+)*)?|\.\d+)"
    r"(?:[eE][+−-]?\d+)?"
)
_UNIT_TOKEN = r"[a-zA-ZµμΩÅÅ℃℉°%％‰]+(?:\^?[+−-]\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+)?"
_UNIT = rf"(?:次|{_UNIT_TOKEN}(?:(?:\s*[·⋅/×]\s*|\s+){_UNIT_TOKEN})*)"
_HEADING = re.compile(rf"(.+?)\s*/\s*(?:[（(]\s*({_UNIT})\s*[）)]|({_UNIT}))")
_QUANTITY = re.compile(rf"([<≤>≥≈~]?)[ ]*({_NUMBER})(?:\s*[~～–—至-]\s*({_NUMBER}))?\s*({_UNIT})?")
_NUMERIC_CELL = re.compile(r"\s*(?:[<≤>≥≈~]\s*)?[+−-]?(?:\d|\.\d)")
_POWER_OF_TEN = r"10(?:\s*\^\s*(?:\{\s*[+−-]?\d{1,2}\s*\}|[+−-]?\d{1,2})|[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,2})"
_RELATIVE_CHANGE_LABEL = re.compile(r"变化率|变动率|增减率|\b(?:percent(?:age)?\s+change|relative\s+change)\b", re.I)
_SAMPLE_AXIS_LABEL = re.compile(
    r"样品|样本|试样|标本|试件|材料|批次|组别|试验组|对照组|编号|"
    r"\b(?:samples?|specimens?|batches?|materials?|groups?|cohorts?|subjects?|replicates?|ids?)\b", re.I,
)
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


def bind_value_axes(mapping, sources, catalog, notices):
    """把模型描述的有序变量核对到原表，禁止按重复名称或缺项推算顺序。"""
    ref = mapping["evidence_ids"][0]
    text = sources[ref]["quote"]
    grid = table_grid(text, 0, len(text))
    headers = _table_headers(text, grid) if grid and grid.rows else []
    registry = catalog["materials"]
    identities = {"species": defaultdict(set), "sample": defaultdict(set)}
    for item in registry["chemical_entities"]:
        for field in ("reported_name", "canonical_name", "formula_ascii"):
            if label := item.get(field):
                identities["species"][_key(label)].add(item["entity_id"])
    for state in registry["sample_states"]:
        for label in reported_sample_names(state):
            identities["sample"][_key(label)].add(state["sample_state_id"])
    used = Counter(col for axis in mapping["value_axes"] for col in axis["columns"])
    design = next((run.get("design", ()) for run in catalog["experiments"]
                   if run["run_id"] == mapping["run_id"]), ())
    axes = mapping["_axes"] = {}
    for axis in mapping["value_axes"]:
        columns = axis["columns"]
        labels = [label.strip() for label in axis["labels"]]
        role, layout = axis["role"], axis["layout"]
        name = axis.get("name", "").strip()
        values = []
        if role == "condition" and name:
            values = _axis_quantities(labels, name)
            roles = {term["role"] for term in design if _key(term["label"]) == _key(name)}
            if not values and layout == "columns":
                values = _interval_axis(labels)
            if roles and roles != {"test_condition"}:
                values = []
            if values and not _condition_axis_supported(
                name, values[0].get("unit_raw") or values[0].get("unit"), text, roles,
            ):
                values = []
        elif role in identities:
            ids = [identities[role][_key(label)] for label in labels]
            if layout == "columns" and role == "species":
                for index, (column, label) in enumerate(zip(columns, labels)):
                    if (not ids[index] and 0 <= column < len(headers)
                            and _key(label) == _key(headers[column].pieces[-1] if headers[column].pieces else "")):
                        ids[index] = _heading_species(headers[column].name, identities[role])[0]
            if all(len(matches) == 1 for matches in ids):
                values = [next(iter(matches)) for matches in ids]
                if len(set(values)) != len(labels):
                    values = []
        if layout == "columns" and (len(labels) != len(columns) or columns != sorted(columns)):
            values = []
        if (mapping.get("metric_column") is not None and (role != "condition" or layout != "columns") or any(
            type(col) is not int or col not in mapping["result_columns"] or not 0 <= col < len(headers) or used[col] != 1
            for col in columns
        )):
            values = []
        region = {}
        if values:
            for index, column in enumerate(columns):
                h = headers[column]
                calibrated = False
                if layout == "columns":
                    if len(h.pieces) == 1 and role == "species":
                        matched, metric = _heading_species(h.name, identities[role])
                        if matched != {values[index]}:
                            break
                    elif len(h.pieces) >= 2 and _key(h.pieces[-1]) == _key(labels[index]):
                        metric = " | ".join(h.names[:-1]).strip()
                    else:
                        break
                    selected = [values[index]]
                else:
                    metric = _axis_metric(h, labels)
                    order = sources[ref].get("component_orders", {}).get(column)
                    if (not metric and role == "species" and axis.get("separator", "/") == "/" and order
                            and _key(name) in {_key(h.name), *(_key(part) for part in h.pieces)}
                            and order["run_id"] == mapping["run_id"] and order["entities"] == values):
                        metric, calibrated = h.name, True
                    selected = values
                if not metric or h.unit_conflict or re.search(r"\bratio\b|比值|比率", metric, re.I):
                    break
                if layout == "columns" and index and (
                    _key(metric) != _key(region[columns[0]]["metric"])
                    or _unit_key(h.unit) != _unit_key(headers[columns[0]].unit)
                ):
                    break
                region[column] = {
                    "role": role, "name": name, "metric": metric, "values": selected,
                    "separator": axis.get("separator", "/") if layout == "cell" else None,
                    "requires_order": calibrated,
                }
        if len(region) != len(columns):
            notices.append(("unverified_table_axis", "表头次序、标签、变量或列用途不唯一，相关列保留待核。",
                            {"record": {"run_id": mapping["run_id"], "evidence_ids": [ref]}}))
            axes.update(dict.fromkeys(columns))
        else:
            axes.update(region)


def _heading_species(heading, registry):
    """拆出单层列名里的独立物种词，避免短名称命中另一物种的子串。"""
    text = unicodedata.normalize("NFKC", heading)
    matches = []
    for label, ids in registry.items():
        if not label or not ids:
            continue
        pattern = rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])"
        for match in re.finditer(pattern, text):
            matches.append((match, ids))
    if len(matches) != 1:
        return set(), ""
    match, ids = matches[0]
    metric = (text[:match.start()] + text[match.end():]).strip(" _-()[]（）")
    return ids, metric


def confirm_component_orders(record, sources, grids, planned_runs):
    """表题只有组分名时，要求同实验正文逐项复述同样品、同行条件下的原值与次序。"""
    formulas = defaultdict(set)
    for entity in record["chemical_entities"]:
        for key in ("formula_ascii", "reported_name"):
            if value := entity.get(key):
                formulas[_key(value)].add(entity["entity_id"])
    for ref in grids:
        source = sources[ref]
        text = source["quote"]
        grid = table_grid(text, 0, len(text))
        owners = [run for run in planned_runs.values() if ref in run["results"]["evidence_ids"]]
        if not grid or not grid.rows or grid.header_rows != 1 or len(owners) != 1:
            continue
        owner = owners[0]
        captions = _component_captions(source, sources, owner)
        caption = " ".join(captions.values())
        orders = {tuple(re.split(r"\s*/\s*", match)) for match in re.findall(
            r"[A-Za-z][A-Za-z0-9]*(?:\s*/\s*[A-Za-z][A-Za-z0-9]*)+", unicodedata.normalize("NFKC", caption),
        )}
        orders = [seq for seq in orders if len(set(seq)) == len(seq) and all(len(formulas[k]) == 1 for k in seq)]
        states = [s for s in record["sample_states"] if any(
            mentions_reported_subject(caption, label)
            for label in (s["reported_name"], *s.get("source_aliases", ()))
        )]
        if len(orders) != 1 or len(states) != 1:
            continue
        names, state = orders[0], states[0]
        entities = [next(iter(formulas[k])) for k in names]
        if len(set(entities)) != len(names):
            continue
        headers = _table_headers(text, grid)
        conditions = [i for i, h in enumerate(headers) if h.unit and is_reported_unit(h.unit) and all(
            read_reported_quantity(row["cells"][i], h.unit) for row in table_rows(text, grid)
        )]
        if len(conditions) != 1:
            continue
        condition = conditions[0]
        for col, h in enumerate(headers):
            if (col == condition or not h.unit or h.unit_conflict or not is_reported_unit(h.unit)
                    or re.search(r"\bratio\b|比值|比率", h.name, re.I)
                    or any(mentions_reported_subject(h.name, label) for label in names)
                    or sum(_unit_key(other.unit) == _unit_key(h.unit) for other in headers) != 1):
                continue
            confirmed = _calibrate_order(owner, sources, names, state, table_rows(text, grid), headers, condition, col)
            if confirmed:
                source.setdefault("component_orders", {})[col] = {
                    "run_id": owner["run_id"], "state": state["sample_state_id"], "entities": entities,
                    "condition": headers[condition].name, "evidence_ids": [*captions, confirmed],
                }


def _component_captions(source, sources, owner):
    """按明确表号定位表题，兼容同一实验中紧邻网格的双语题注。"""
    captions = {}
    number = _table_number(source)
    edge = source["start_char"]
    refs = set(owner["results"]["evidence_ids"])
    if number:
        refs.update(key for key, item in sources.items() if item["origin"] == "table"
                    and item["location"] == source["location"])
    for key in sorted(refs, key=lambda k: (-sources[k]["end_char"], k)):
        item = sources[key]
        title = item["quote"].strip()
        if (item["origin"] not in {"text", "table"} or len(title) >= 500
                or not _EXHIBITS["table"].match(title)):
            continue
        same_table = number and item["origin"] == "table" and item["location"] == source["location"]
        adjacent = (item["section"] == source["section"] and item["page"] == source["page"]
                    and 0 <= edge - item["end_char"] <= 4)
        if not (same_table or adjacent):
            continue
        found = _exhibit_id(title, "table")
        if not found or number and number != found:
            return {}
        number = found
        captions[key] = _cell(title)
        if adjacent:
            edge = item["start_char"]
    return captions


def _calibrate_order(owner, sources, names, state, rows, headers, condition, column):
    """用分别陈述的实值校准整列，出现同一组数的次序冲突时放弃。"""
    match_ref = None
    evidence = [(key, _key(sources[key]["quote"])) for key in owner["results"]["evidence_ids"]
                if sources[key]["origin"] == "text" and not re.search(
                    r"文献|他人研究|\bet\s+al\b|\[\d+", sources[key]["quote"], re.I,
                )]
    separator = r"(?:和|、|与|,|及|and)"
    ordered = separator.join(re.escape(name) for name in names)
    sample = "(?:" + "|".join(re.escape(_key(s)) for s in (
        state["reported_name"], *state.get("source_aliases", ()),
    )) + ")"
    for row in rows:
        point = read_reported_quantity(row["cells"][condition], headers[condition].unit)
        values = [_key(s) for s in row["cells"][column].split("/")]
        if (not point or point["kind"] != "scalar" or "operator" in point or len(values) != len(names)
                or len(set(values)) != len(names) or any(not re.fullmatch(_NUMBER, s) for s in values)):
            continue
        condition_value = str(point["value"]).removesuffix(".0")
        prefix = (rf"(?<![\d.]){re.escape(condition_value)}(?:\.0+)?{re.escape(_key(headers[condition].unit))}"
                  rf"[^。;；\d]{{0,60}}?{sample}[^。;；\d]{{0,32}}?{ordered}[^。;；\d]{{0,40}}?")
        readings = separator.join([rf"(?:{_NUMBER})"] * len(values))
        unit = re.escape(_unit_key(headers[column].unit))
        pattern = re.compile(prefix + rf"(?:分别(?:为|达到|是)?({readings}){unit}(?![a-zA-Z])"
                                      rf"|({readings}){unit},?respectively)")
        for key, paragraph in evidence:
            if not any(mentions_reported_subject(sources[key]["quote"], label)
                       for label in (state["reported_name"], *state.get("source_aliases", ()))):
                continue
            paragraph = re.sub(r"[·⋅]([a-zA-ZµμÅ]+)-1(?!\d)", r"/\1", paragraph)
            for preceding, following in pattern.findall(paragraph):
                actual = re.split(separator, preceding or following)
                if sorted(actual) == sorted(values):
                    if actual != values:
                        return None
                    match_ref = key
    return match_ref


def _axis_metric(header, labels):
    """剥离原样完整有序的标签列表，保留模型、量名与层次。"""
    remaining, found = [], 0
    for part in header.names:
        match = re.fullmatch(r"(.*?)[（(]([^()（）]+)[）)]", part)
        body = match[2] if match else part
        if any([_key(s) for s in body.split(sep)] == [_key(s) for s in labels] for sep in ("/", ";", "；", "、", ",")):
            found += 1
            if match and match[1].strip():
                remaining.append(match[1].strip())
        else:
            remaining.append(part)
    return " | ".join(remaining) if found == 1 else ""


def _condition_axis_supported(name, unit, text, roles):
    """常用温度、压力及时间可由单位反查，其他变量必须有本篇量名依据。"""
    key = _unit_key(unit)
    if key in {"°C", "K", "°F"}:
        return bool(re.search(r"温度|\btemperature\b|^T$", name, re.I))
    if re.fullmatch(r"[kMGm]?Pa|bar|atm|psi", key):
        return bool(re.search(r"压力|压强|分压|\bpressure\b|^P$", name, re.I))
    if key in {"s", "min", "h", "d"}:
        return bool(re.search(r"时间|时长|\b(?:time|duration)\b|^t$", name, re.I))
    return roles == {"test_condition"} or mentions_reported_subject(text, name)


def _axis_quantities(labels, name):
    """只继承列表末尾的共用单位，拒绝不等价单位、重复取值和比较符。"""
    items = [read_reported_quantity(label) for label in labels]
    if any(not q or q["kind"] != "scalar" or "operator" in q for q in items):
        return []
    unit = items[-1]["unit_raw"]
    if not unit or not is_reported_unit(unit) or len({q["value"] for q in items}) != len(items):
        return []
    if any(q["unit_raw"] and _unit_key(q["unit_raw"]) != _unit_key(unit) for q in items):
        return []
    if any(q["unit_raw"] for q in items[:-1]) and not all(q["unit_raw"] for q in items):
        return []
    if re.search(r"温度|temperature", name, re.I) and _unit_key(unit) not in {"°C", "K", "°F"}:
        return []
    if re.search(r"压力|pressure", name, re.I) and not re.fullmatch(r"[kMGm]?Pa|bar|atm|psi", unit):
        return []
    if re.search(r"时间|时长|time|duration", name, re.I) and unit not in {"s", "min", "h", "d"}:
        return []
    return [{**q, "unit_raw": unit} for q in items]


def _interval_axis(labels):
    """保留分档表头的开闭边界，不能把区间端点当作测量值。"""
    values = []
    seen = set()
    for label in labels:
        if len(label) > 128:
            return []
        match = re.fullmatch(rf"([<>≤≥]?)\s*({_NUMBER})(?:\s*[~～–—至-]\s*([<≤]?)\s*({_NUMBER}))?\s*({_UNIT})", label)
        if not match:
            return []
        first, low, last, high, unit = match.groups()
        if (not high and not first or high and first in ("<", "≤")
                or not is_reported_unit(unit) or values and _unit_key(unit) != _unit_key(values[0]["unit"])):
            return []
        left = read_reported_quantity(low)
        right = read_reported_quantity(high) if high else None
        if not left or high and (not right or left["value"] >= right["value"]):
            return []
        identity = first, left["value"], last, right["value"] if right else None
        if identity in seen:
            return []
        seen.add(identity)
        values.append({"raw_text": label, "value": label[:match.start(5)].strip(), "unit": unit})
    return values


def _cell_parts(source, mapping, row, column, header, raw):
    """清点与装配共享坐标、分量数量、量纲和轴次序。"""
    if matrix := source.get("sample_matrix"):
        state = matrix["cells"].get((row, column))
        name, unit = _heading(header.pieces[0])
        quantity = read_reported_quantity(raw, unit)
        return [(name, quantity, state, None, {})] if state and name and quantity else []
    if header.unit_conflict or not header.names[-1]:
        return []
    order = source.get("component_orders", {}).get(column)
    axis = mapping.get("_axes", {}).get(column)
    if column in mapping.get("_axes", {}) and (not axis or axis.get("requires_order") and not order):
        return []
    if order:
        if (not axis or order["run_id"] != mapping["run_id"]
                or axis["role"] != "species" or axis["values"] != order["entities"]):
            return []
        axis = {"role": "species", "values": order["entities"], "metric": header.name, "separator": "/"}
    if not axis:
        if len(header.pieces) < 2 or raw.count("/") < 1 or re.search(r"\bratio\b|比值|比率", header.name, re.I):
            return []
        match = re.fullmatch(r".*?[（(]([^()（）]+)[）)]", header.pieces[0])
        if not match:
            return []
        labels = [s.strip() for s in match[1].split("/")]
        if len(labels) < 2 or not all(re.search(r"(℃|°C|K)$", s) for s in labels):
            return []
        axis = {"role": "condition", "name": "温度", "values": _axis_quantities(labels, "温度"),
                "metric": _axis_metric(header, labels), "separator": "/"}
    pieces = raw.split(axis["separator"]) if axis["separator"] else [raw]
    if not axis["metric"] or len(pieces) != len(axis["values"]):
        return []
    values = [read_reported_quantity(value.strip(), header.unit) for value in pieces]
    if (any(not q or q["kind"] != "scalar" or "operator" in q for q in values)
            or len({_unit_key(q["unit_raw"]) for q in values}) != 1):
        return []
    parts = []
    for q, label in zip(values, axis["values"], strict=True):
        state = order["state"] if order else label if axis["role"] == "sample" else None
        species = label if axis["role"] == "species" else None
        extra = {axis["name"]: label} if axis["role"] == "condition" else {}
        parts.append((axis["metric"], q, state, species, extra))
    return parts


def _write_cell_parts(record, measurements, run_id, ref, row, col, parts, state, entity, conditions, evidence):
    """每个有独立条件或物质的分量使用独立观测，并共用原格坐标。"""
    for index, (name, value, subject, species, extra) in enumerate(parts):
        oid = f"obs:table:{ref}:{row}:{col}:{index}"
        member = {"metric_id": name, "value": value, "evidence_ids": [ref]}
        item = {
            "observation_id": oid, "observation_type": "result_group", "run_id": run_id,
            "sample_state_id": subject or state, "entity_id": species or entity, "conditions": conditions | extra,
            "results": [member], "evidence_ids": [ref],
        }
        if evidence or extra:
            item["field_evidence"] = {**evidence, **{
                field_pointer("conditions", key): {"evidence_ids": [ref]} for key in extra
            }}
            item["evidence_ids"] = list(dict.fromkeys(
                [ref, *(link for proof in evidence.values() for link in proof["evidence_ids"])],
            ))
        record["observations"].append(item)
        label = f"{name} ({value['unit_raw']})" if value["unit_raw"] else name
        measurements[oid] = [(label, value["raw_text"], {ref: (row, col)}, [ref])]


def table_inventory_entries(mappings: list[dict], sources: dict) -> list[dict]:
    """从选定映射读取本文结果格及原文，排除条件、表头和引用数据。"""
    entries = []
    for ref, proposals in _mappings_by_source(mappings).items():
        source = sources.get(ref)
        if not source or source["origin"] != "table" or source.get("provenance_scope") == "cited_work":
            continue
        text = source["quote"]
        grid = table_grid(text, 0, len(text))
        if not grid or not grid.rows:
            continue
        headers = _table_headers(text, grid)
        rows = [[_cell(text[left:right]) for left, right in row] for row in grid.rows]
        selected_rows = [_table_result_rows(item, rows, grid, headers) for item in proposals]
        regions = [_result_positions(item, rows, grid, headers, selected)
                   for item, selected in zip(proposals, selected_rows, strict=True)]
        if len(proposals) > 1 and not _disjoint_result_regions(regions):
            continue
        rows_by_mapping = [{row for row, _ in region} for region in regions]
        for mapping, positions in zip(proposals, regions, strict=True):
            metric_column = mapping.get("metric_column")
            row_labels = {}
            row_condition = mapping.get("row_condition")
            if row_condition and row_condition["column"] == metric_column and 0 <= metric_column < len(headers):
                _add_composite_row_conditions(row_labels, rows, grid, metric_column, row_condition["name"])
            selected = {row for row, _ in positions}
            row_labels = {row: label for row, label in row_labels.items() if row in selected}
            changes = {row for row, context in row_labels.items() if _RELATIVE_CHANGE_LABEL.search(context[2])}
            comparisons = _row_comparisons(changes, row_labels, rows, grid, {col for _, col in positions}, headers)
            state_columns = {item["column"]: item["sample_state_id"] for item in mapping.get("column_states", ())}
            state_rows = {item["row"]: item.get("sample_state_id") for item in mapping.get("row_states", ())}
            condition_columns = set(mapping["condition_columns"]) - set(mapping["result_columns"])
            common = {key: value for key, (value, _) in _common_conditions(mapping, sources).items()}
            for row, column in sorted(positions):
                header, raw = headers[column], rows[row][column]
                metric = header.name
                if metric_column is not None and 0 <= metric_column < len(headers):
                    label, _, _ = _metric_heading(rows[row][metric_column])
                    metric = label or metric
                parts = _cell_parts(source, mapping, row, column, header, raw) if metric_column is None else []
                axis = mapping.get("_axes", {}).get(column)
                if not parts and column in mapping.get("_axes", {}) and not (axis and metric_column is not None):
                    continue
                if not parts and (not metric or read_reported_quantity(raw) is None):
                    continue
                state = state_columns.get(column) if column in state_columns else state_rows.get(row)
                conditions = dict(common)
                if row in row_labels:
                    _, _, label, (name, value) = row_labels[row]
                    if row in comparisons:
                        label = row_labels[comparisons[row][0]][2]
                    metric, _ = _result_identity(
                        header, _metric_heading(label)[0], None, len(mapping["result_columns"]), False, False, True,
                        row in comparisons,
                    )
                    conditions[name] = value
                if axis and metric_column is not None:
                    conditions[axis["name"]] = axis["values"][0]
                for index in sorted(condition_columns):
                    if not 0 <= index < len(headers) or index in {metric_column, mapping.get("sample_column")}:
                        continue
                    condition = rows[row][index]
                    if condition in _EMPTY:
                        continue
                    heading = headers[index]
                    if heading.name.strip() and (value := _read_row_condition(condition, heading.unit)):
                        conditions[heading.name] = value if "kind" in value else value["raw_text"]
                competing_conditions = {
                    headers[index].name for other, result_rows in zip(proposals, rows_by_mapping, strict=True)
                    if other is not mapping and row in result_rows
                    for index in set(other["condition_columns"]) - condition_columns - set(other["result_columns"])
                    if 0 <= index < len(headers)
                }
                if parts:
                    for name, value, sample, species, extra in parts:
                        entries.append({
                            "run_id": mapping["run_id"], "evidence_id": ref, "row": row, "column": column,
                            "metric": name, "raw_text": value["raw_text"],
                            **({"sample_state_id": sample or state} if sample or state else {}),
                            **({"entity_id": species} if species else {}),
                            "conditions": {} if "sample_matrix" in source else conditions | extra,
                        })
                    continue
                entries.append({
                    "run_id": mapping["run_id"], "evidence_id": ref, "row": row, "column": column,
                    "metric": metric, "raw_text": raw,
                    **({"sample_state_id": state} if state else {}),
                    **({"conditions": conditions} if conditions else {}),
                    **({"excluded_conditions": sorted(competing_conditions)} if competing_conditions else {}),
                })
    return entries


def table_mapping_cells(mapping, source):
    """读取映射实际拥有的原格，供提取和复核合并同表映射。"""
    text = source["quote"]
    grid = table_grid(text, 0, len(text))
    if not grid or not grid.rows:
        return set()
    headers = _table_headers(text, grid)
    rows = [[_cell(text[left:right]) for left, right in row] for row in grid.rows]
    return _result_positions(mapping, rows, grid, headers, _table_result_rows(mapping, rows, grid, headers))


def table_named_in_sources(table: dict, refs, sources: dict) -> bool:
    """从实验已登记的正文引用确认补充数表的身份。"""
    return next(_table_mentions(table, refs, sources), None) is not None


def table_named_in_text(table: dict, text: str) -> bool:
    """比较唯一表号，不把模型说明当作证据。"""
    number = _table_number(table)
    return number is not None and number == _exhibit_id(text, "table")


def matching_reported_materials(entity, materials):
    """用相同原文名称和共享出处确认物质登记对应的材料。"""
    if not entity or not (name := _key(entity["reported_name"])):
        return set()
    evidence = set(entity["evidence_ids"])
    return {
        key for key, item in materials.items()
        if name in {_key(item["reported_family_name"]), _key(item.get("abbreviation") or "")}
        and evidence.intersection(item["evidence_ids"])
    }


def project_sample_baselines(record: dict, sources: dict, shared_tables: set[str], notices: list) -> None:
    """按模型声明的样品基线核对正文原值，表格基线另按唯一原格绑定。"""
    excluded = {item["evidence_id"] for item in record["evidence"]
                if item["provenance_scope"] in {"mixed", "cited_work"}}
    eligible = shared_tables - excluded
    owners = Counter(ref for state in record["sample_states"] for ref in state["evidence_ids"] if ref in eligible)
    state_labels = Counter(label for state in record["sample_states"] for label in _state_labels(state))
    for state in record["sample_states"]:
        for name, value in state.pop("baseline_measurements", {}).items():
            refs = [ref for ref in state["evidence_ids"] if ref not in excluded and sources[ref]["origin"] == "text"
                    and mentions_reported_subject(sources[ref]["quote"], value["raw_text"])
                    and reported_field_quantity_matches(value, value["raw_text"])]
            if not refs:
                notices.append(("unverified_shared_quantity", f"样品基线「{name}」的报告值或单位未定位到本文原句。",
                                {"collection": "sample_states", "record": state}))
                continue
            state.setdefault("baseline_measurements", {})[name] = value
            path = field_pointer("baseline_measurements", name)
            state.setdefault("field_evidence", {})[path] = {"evidence_ids": refs}
        matches = defaultdict(list)
        factors = state.get("state_factors", {})
        if not factors:
            continue
        labels = {label for label in _state_labels(state) if state_labels[label] == 1}
        for ref in state["evidence_ids"]:
            if ref not in eligible:
                continue
            for name, value, row, column in _sample_baseline_cells(
                sources[ref]["quote"], factors, labels, vertical=owners[ref] == 1,
            ):
                matches[name].append((value, ref, row, column))
        for name, candidates in matches.items():
            if len(candidates) == 1:
                value, ref, row, column = candidates[0]
                previous = state.get("baseline_measurements", {}).get(name)
                if previous is not None and not _same_parameter(previous, value):
                    notices.append(("unverified_shared_quantity", f"样品基线「{name}」的正文与表格读数冲突，请核对。",
                                    {"collection": "sample_states", "record": state}))
                    continue
                state.setdefault("baseline_measurements", {})[name] = value
                path = field_pointer("baseline_measurements", name)
                state.setdefault("field_evidence", {})[path] = {
                    "evidence_ids": [ref], "table_cells": {ref: [row, column]},
                }
    entity_tables = defaultdict(list)
    for entity in record["chemical_entities"]:
        for ref in entity["evidence_ids"]:
            if ref in eligible and not owners[ref]:
                entity_tables[ref].append(entity)
    for ref, entities in entity_tables.items():
        if len(entities) == 1:
            _project_entity_baseline(entities[0], ref, sources, record["chemical_entities"])


def _project_entity_baseline(entity, ref, sources, entities):
    """只接收表题点名、单一物质独占且逐行列明指标和单位的属性表。"""
    source = sources[ref]
    number = _table_number(source)
    if not number:
        return
    captions = [
        key for key, item in sources.items()
        if key != ref and item["origin"] in {"text", "table"} and item["section"] == source["section"]
        and _EXHIBITS["table"].match(item["quote"].lstrip("# *_\n"))
        and _exhibit_id(item["quote"], "table") == number
        and mentions_reported_subject(item["quote"], entity["reported_name"])
    ]
    if not captions:
        return
    text = source["quote"]
    grid = table_grid(text, 0, len(text))
    if not grid or not grid.rows or grid.header_rows != 1:
        return
    headers = _table_headers(text, grid)
    if not re.fullmatch(r"项目|指标|参数|属性|item|parameter|property|indicator|metric", headers[0].name, re.I):
        return
    ownership = " ".join([*(sources[key]["quote"] for key in captions), *(h.name for h in headers[1:])])
    if any(other is not entity and mentions_reported_subject(ownership, other["reported_name"]) for other in entities):
        return
    rows = [[_cell(text[left:right]) for left, right in row] for row in grid.rows]
    labels = Counter(_key(row[0]) for row in rows[1:])
    headings = Counter(_key(header.name) for header in headers[1:])
    for row, cells in enumerate(rows[1:], 1):
        if not cells[0] or labels[_key(cells[0])] > 1 or not _unmerged_cell(grid, row, 0):
            continue
        name, unit = _heading(cells[0])
        for column, header in enumerate(headers[1:], 1):
            if (not header.name or headings[_key(header.name)] > 1 or not _unmerged_cell(grid, row, column)
                    or _note_heading(header.name) or _reference_heading(header.name)):
                continue
            value = read_reported_quantity(cells[column], header.unit, unit)
            if not value or not value["unit_raw"] or not is_reported_unit(value["unit_raw"]):
                continue
            rendered = cells[column]
            if not read_reported_quantity(rendered)["unit_raw"]:
                rendered = f"{rendered} {value['unit_raw']}"
            fields = entity.setdefault("custom_parameters", [])
            path = field_pointer("custom_parameters", str(len(fields)))
            fields.append({"group": [], "name": f"{name} · {header.name}", "value": rendered})
            entity["evidence_ids"] = list(dict.fromkeys([*entity["evidence_ids"], *captions]))
            entity.setdefault("field_evidence", {})[path] = {
                "evidence_ids": [ref, *captions], "table_cells": {ref: [row, column]},
            }


def normalize_sample_material_references(record, *, entries=None, mappings=()):
    """以同一材料登记核对清单、观测、曲线和表格，保留实际参与实验的物种。"""
    runs = {item["run_id"]: item for item in record["experiment_runs"]}
    batches = {item["sample_batch_id"]: item["material_id"] for item in record["sample_batches"]}
    states = {s["sample_state_id"]: batches.get(s["sample_batch_id"]) for s in record["sample_states"]}
    materials = {item["material_id"]: item for item in record["material_identities"]}
    aliases = {key: key for key in materials}
    for entity in record["chemical_entities"]:
        matches = matching_reported_materials(entity, materials)
        if len(matches) == 1:
            aliases[entity["entity_id"]] = next(iter(matches))

    def redundant(item, parent, samples=None):
        """显式样品优先，无样品时须由该实验全部状态一致证明。"""
        run = runs.get(parent.get("run_id"))
        entity = item.get("entity_id")
        if not run or entity not in aliases or entity in run["species_entity_ids"]:
            return False
        if samples is None:
            sample = parent.get("sample_state_id")
            samples = [sample] if sample else parent.get("sample_state_ids")
        subjects = samples or run["sample_state_ids"]
        return (bool(subjects) and set(subjects) <= set(run["sample_state_ids"])
                and all(states.get(subject) == aliases[entity] for subject in subjects))

    if entries is not None:
        for entry in entries:
            if redundant(entry, entry):
                entry.pop("entity_id")
        return
    for series in record["series_sets"]:
        for member in series["series_members"]:
            if redundant(member, {**member, "run_id": series["run_id"]}):
                member["entity_id"] = None
    for observation in record["observations"]:
        if (observation["observation_type"] in {"reported_result", "quantitative_measurement", "result_group"}
                and redundant(observation, observation)):
            if observation["observation_type"] == "reported_result":
                observation.pop("entity_id")
            else:
                observation["entity_id"] = None
        for member in observation.get("results", ()):
            if not observation.get("entity_id") and redundant(member, observation):
                member.pop("entity_id")

    normalized = []
    for mapping in mappings:
        bindings = mapping.get("column_states", ())
        samples = None
        if (bindings and len(bindings) == len(mapping["result_columns"]) and mapping.get("sample_scope") != "experiment"
                and {item["column"] for item in bindings} == set(mapping["result_columns"])):
            samples = {item["sample_state_id"] for item in bindings} - {None}
        if redundant(mapping, mapping, samples):
            mapping = {key: value for key, value in mapping.items() if key != "entity_id"}
        normalized.append(mapping)
    return normalized


def normalize_table_curve_materials(record: dict, sources: dict, mappings: list[dict]) -> None:
    """在引用清理前核对实验级同源曲线中重复填写的材料编号。"""
    runs = {run["run_id"]: run for run in record["experiment_runs"]}
    series_sets = {series["series_set_id"]: series for series in record["series_sets"]}
    batches = {batch["sample_batch_id"]: batch["material_id"] for batch in record["sample_batches"]}
    states = {state["sample_state_id"]: state for state in record["sample_states"]}
    materials = {item["material_id"]: item for item in record["material_identities"]}
    entities = {item["entity_id"]: item for item in record["chemical_entities"]}
    for mapping in mappings:
        run = runs.get(mapping["run_id"])
        ref = mapping["evidence_ids"][0]
        if (not run or ref not in run["evidence_ids"] or mapping.get("sample_scope") != "experiment"
                or not mapping.get("curve_bindings")):
            continue
        scope = defaultdict(set)
        for sample_id in run["sample_state_ids"]:
            state = states.get(sample_id)
            if state and (material_id := batches.get(state["sample_batch_id"])) in materials:
                scope[material_id].update(reported_sample_names(state))
        for binding in mapping["curve_bindings"]:
            series = series_sets.get(binding["series_set_id"])
            if not series or series["run_id"] != run["run_id"] or len(series["series_members"]) != 1:
                continue
            member = series["series_members"][0]
            material = member["entity_id"]
            if member["sample_state_id"] is not None or material in run["species_entity_ids"]:
                continue
            bridge, bridge_ref = _curve_prose_link(binding, series, sources, ref, set(run["evidence_ids"]))
            if not bridge_ref:
                continue
            figure = _exhibit_id(series["source"].get("figure", ""), "figure")
            figure_sources = _figure_sources(sources, series["evidence_ids"], figure)
            captions = [source["quote"] for source in figure_sources.values()
                        if not source["quote"].lstrip().startswith(("![", "<img"))]
            if material not in scope:
                matches = matching_reported_materials(entities.get(material), materials)
                if (
                    len(matches) != 1 or not matches <= scope.keys()
                    or mapping.get("entity_id") not in run["species_entity_ids"]
                ):
                    continue
                material = next(iter(matches))
                text = sources[ref]["quote"]
                grid = table_grid(text, 0, len(text))
                x, y = binding["x_column"], binding["y_column"]
                if (
                    not grid or not grid.rows or not 0 <= x < len(grid.rows[0]) or not 0 <= y < len(grid.rows[0])
                    or x not in mapping["condition_columns"] or y not in mapping["result_columns"]
                ):
                    continue
                headers = _table_headers(text, grid)
                if (not _table_axis_scale(series["x"], x, headers, bridge, figure_sources, "x")
                        or not _table_axis_scale(series["y"], y, headers, bridge, figure_sources, "y")):
                    continue
                captions.append(bridge)
            elif mapping.get("entity_id") not in (None, material):
                continue
            named = {item for item, names in scope.items() if _caption_names_material(captions, materials[item], names)}
            if len(scope) == 1 or named == {material}:
                member["entity_id"] = None


def _caption_names_material(captions, material, sample_names):
    """用图注和已登记的材料及样品名称核对同一实验中的材料。"""
    name = material["reported_family_name"]
    labels = {item for item in (name, material.get("abbreviation")) if item}
    if re.fullmatch(r"[\u3400-\u9fff]+", name):
        for sample in sample_names:
            suffix = "".join(a for a, _ in takewhile(lambda pair: pair[0] == pair[1], zip(reversed(name), reversed(sample))))
            if len(suffix) >= 3:
                labels.add(suffix[::-1])
    return any(mentions_reported_subject(caption, label) for caption in captions for label in labels)


def _sample_baseline_cells(text, factors, state_labels, *, vertical):
    """用样品行与指标列，或独占表的指标行与量值列，逐格核实基线。"""
    grid = table_grid(text, 0, len(text))
    if grid is None or not grid.rows:
        return
    headers = _table_headers(text, grid)
    ready = []
    for name, factor in factors.items():
        quantity = read_reported_quantity(factor["raw_text"], factor["unit"])
        declared = factor["value"]
        embedded = quantity is None
        if embedded:
            quantity = read_reported_quantity(str(declared), factor["unit"])
            if not quantity:
                continue
        if isinstance(declared, (float, int)) and declared != quantity.get("value"):
            continue
        if isinstance(declared, str):
            parsed = read_reported_quantity(declared, factor["unit"])
            if parsed is None or not _same_parameter(quantity, parsed):
                continue
        unit = _unit_key(quantity["unit_raw"])
        label, embedded_unit, basis = _baseline_heading(name, {unit})
        if embedded_unit and _unit_key(embedded_unit) != unit:
            continue
        if not basis:
            for gap in re.finditer(r"\s+(?=[<>≤≥\d.])", label):
                if _interval_axis([label[gap.end():]]):
                    label, basis = label[:gap.start()], label[gap.end():]
                    break
        key = _key(label)
        if basis:
            key = f"{key}({_key(basis)})"
        ready.append((name, key, quantity, _key(factor["raw_text"]) if embedded else None))
    units = {_unit_key(quantity["unit_raw"]) for _, _, quantity, _ in ready}
    leaves = [_baseline_heading(header.names[-1], units) for header in headers]

    carried = {}
    for row_index in range(grid.header_rows, len(grid.rows)):
        cells = [_cell(text[left:right]) for left, right in grid.rows[row_index]]
        if cells and _key(cells[0]) in state_labels and _unmerged_cell(grid, row_index, 0):
            for column, header in enumerate(headers[1:], 1):
                if header.unit_conflict or not _unmerged_cell(grid, row_index, column):
                    continue
                value = read_reported_quantity(cells[column], header.unit)
                if not value:
                    continue
                leaf = _key(header.names[-1]).rstrip("*")
                candidates = []
                # 表头分组、单位和基准可出现在复合键中。原格数量和指标词必须同时唯一。
                matching = [name for name, _, quantity, literal in ready
                            if not literal and _same_parameter(value, quantity)
                            and any(_key(token) == leaf for token in re.split(r"[_\s/()]+", name))]
                for name, key, quantity, literal in ready:
                    if literal or not leaf or not _same_parameter(value, quantity):
                        continue
                    short = key.rstrip("*")
                    qualified = re.fullmatch(r"(.+?)\(([^()]+)\)", short)
                    if qualified and qualified[1] == leaf:
                        basis = qualified[2]
                        if leaf.endswith(basis) or any(f"({basis})" in _key(h) for h in header.names[:-1]):
                            short = leaf
                    if short == leaf or short == _key(header.name):
                        candidates.append((name, value, row_index, column))
                if len(candidates) == 1:
                    yield candidates[0]
                elif not candidates and leaf and len(matching) == 1 and sum(
                    _key(other.names[-1]).rstrip("*") == leaf for other in headers[1:]
                ) == 1:
                    yield matching[0], value, row_index, column
            continue
        if not vertical:
            continue
        labels, next_carried = {}, {}
        for index, raw in enumerate(cells):
            if _note_heading(headers[index].names[-1]):
                continue
            metric, unit, basis = _baseline_heading(raw, units)
            interval = read_reported_quantity(basis or metric)
            dimension = interval and interval["unit_raw"]
            if not dimension and (bounds := _interval_axis([basis or metric])):
                dimension = bounds[0]["unit"]
            if not basis and dimension and index in carried:
                prior_metric, prior_unit, prior_dimension = carried[index]
                if _unit_key(dimension) == prior_dimension:
                    metric, unit, basis = prior_metric, prior_unit, raw
            if basis and dimension:
                next_carried[index] = metric, unit, _unit_key(dimension)
            labels[index] = _key(metric), unit, basis
        carried = next_carried
        matches = defaultdict(list)
        for label_column, (metric, unit, basis) in labels.items():
            if not metric:
                continue
            values = []
            for column in range(label_column + 1, len(headers)):
                header = headers[column]
                if header.unit_conflict or _note_heading(header.names[-1]) or not _unmerged_cell(grid, row_index, column):
                    continue
                if value := read_reported_quantity(cells[column], header.unit, leaves[column][1], unit):
                    values.append((column, header, value))
            for column, header, value in values:
                qualifier = _key(" | ".join((*header.names[:-1], leaves[column][0])))
                names = {metric + qualifier}
                if len(values) == 1 and len(header.names) == 1:
                    names.add(metric)
                if value["kind"] == "range":
                    names.update((metric + qualifier + "范围", metric + qualifier + "range"))
                if basis:
                    bound = re.sub(r"(?<=\d)[-–](?=\d)", "~", _key(basis))
                    names = {f"{name}({bound}{suffix})" for name in names for suffix in ("", "占比", "比例", "%")}
                for name, key, quantity, literal in ready:
                    if literal and literal != _key(cells[label_column] + cells[column]):
                        continue
                    candidate = re.sub(r"(?<=\d)[-–](?=\d)", "~", key) if basis else key
                    if candidate in names and _same_parameter(value, quantity):
                        matches[column].append((name, {**value, **({"basis": basis} if basis else {})}, row_index, column))
        for candidates in matches.values():
            if len(candidates) == 1:
                yield candidates[0]


def _baseline_heading(text, units):
    """识别候选量值支持的括号单位，保留普通名称中的括号。"""
    name, unit, basis = _metric_heading(text)
    if (unit is None and (match := re.fullmatch(rf"(.+?)\s+[(（]\s*({_UNIT})\s*[)）]", text))
            and _unit_key(match[2]) in units):
        return match[1].strip(), match[2], basis
    return name, unit, basis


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


def shared_condition_mappings(proposals):
    """只共享各实验声明一致、没有局部对象或行列绑定的条件表。"""
    allowed = {"run_id", "evidence_ids", "condition_columns", "result_columns", "ignored_columns", "sample_scope"}
    signatures = set()
    for item in proposals:
        if (item["result_columns"] or not item["condition_columns"] or item.get("sample_scope", "experiment") != "experiment"
                or any(value is not None and value != [] for key, value in item.items() if key not in allowed)):
            return False
        signatures.add((tuple(item["evidence_ids"]), tuple(sorted(item["condition_columns"])),
                        tuple(sorted(item.get("ignored_columns", ())))))
    return len(signatures) == 1


def project_table_observations(
    record: dict, sources: dict, mappings: list[dict], measurements: dict[str, list[Measurement]],
    notices: list, *, shared_tables: set[str],
) -> tuple[list[dict], set[tuple[str, str]], list[dict]]:
    """按原表位置取数，返回诊断、有效表格和局部补读位置。"""
    runs = {item["run_id"]: item for item in record["experiment_runs"]}
    series_sets = {item["series_set_id"]: item for item in record["series_sets"]}
    states = {item["sample_state_id"]: item for item in record["sample_states"]}
    batches = {item["sample_batch_id"]: item for item in record["sample_batches"]}
    by_source = _mappings_by_source(mappings)

    issues, gaps, resolved_cells = [], [], {}
    covered_tables = set()
    table_refs = dict.fromkeys([
        *by_source, *(ref for ref, source in sources.items() if source["origin"] == "table" and ref not in shared_tables),
    ])
    curve_sources = defaultdict(set)
    for ref, proposals in by_source.items():
        for mapping in proposals:
            for binding in mapping.get("curve_bindings", []):
                curve_sources[binding["series_set_id"]].add(ref)

    for ref in table_refs:
        proposals = by_source.get(ref, [])
        source = sources.get(ref)
        text = source["quote"] if source else ""
        grid = table_grid(text, 0, len(text))
        if not grid or not grid.rows:
            if proposals:
                gaps.append(_table_gap(ref, "数表缺少可核对的原文网格。"))
            continue
        headers = _table_headers(text, grid)
        if not proposals:
            linked_runs = [run_id for run_id, run in runs.items() if ref in run["evidence_ids"]]
            run_id = linked_runs[0] if len(linked_runs) == 1 else None
            gaps.extend(_unmapped_table(ref, run_id, text, grid, headers, "已有可读数表尚未登记实验和行列用途。"))
            continue
        mapping = proposals[0]
        missing_run = any(
            item["run_id"] not in runs or ref not in runs[item["run_id"]]["evidence_ids"]
            for item in proposals
        )
        if (len(proposals) > 1 and not missing_run and len(grid.rows) == grid.header_rows + 1
                and shared_condition_mappings(proposals)):
            for proposal in proposals:
                owner = runs[proposal["run_id"]]
                positions = _project_condition_table(proposal, text, grid, headers, owner)
                gaps.extend(gap for gap in _unmapped_table(
                    ref, owner["run_id"], text, grid, headers, "原表运行参数尚未核对到实验条件。",
                )[1:] if (gap["row"], gap["column"]) not in positions)
                if positions:
                    covered_tables.add((owner["run_id"], ref))
            continue
        rows = [[_cell(text[left:right]) for left, right in row] for row in grid.rows]
        selected_rows = [_table_result_rows(item, rows, grid, headers) for item in proposals]
        regions = [_result_positions(item, rows, grid, headers, selected)
                   for item, selected in zip(proposals, selected_rows, strict=True)]
        if missing_run or len(proposals) > 1 and not _disjoint_result_regions(regions):
            gaps.extend(_unmapped_table(ref, None, text, grid, headers, "数表归属的实验或物质无法唯一确认。"))
            continue

        all_result_cells = set().union(*regions)
        for mapping, selected, region in zip(proposals, selected_rows, regions, strict=True):
            run = runs[mapping["run_id"]]
            original_scope = {sample_id: states[sample_id] for sample_id in run["sample_state_ids"]}
            entity = mapping.get("entity_id")
            if entity == mapping["run_id"] and mapping.get("sample_scope") == "experiment" and not mapping["result_columns"]:
                entity = None
            if entity is not None and entity not in run["species_entity_ids"]:
                reason = "数表归属的实验或物质无法唯一确认。"
                if len(proposals) == 1:
                    gaps.extend(_unmapped_table(ref, run["run_id"], text, grid, headers, reason))
                else:
                    gaps.append(_table_gap(ref, reason, run["run_id"]))
                continue

            if not mapping["result_columns"] and len(grid.rows) == grid.header_rows + 1:
                positions = _project_condition_table(mapping, text, grid, headers, run)
                gaps.extend(gap for gap in _unmapped_table(
                    ref, run["run_id"], text, grid, headers, "原表运行参数尚未核对到实验条件。",
                )[1:] if (gap["row"], gap["column"]) not in positions)
                if positions:
                    covered_tables.add((run["run_id"], ref))
                continue

            previous_count = len(record["observations"])
            table_gaps, positions = _project_table(
                record, measurements, mapping, rows, grid, headers, run, original_scope, batches,
                mapping.get("curve_bindings", []), series_sets, sources, curve_sources,
                selected_rows=selected, other_result_cells=all_result_cells - region, split=len(proposals) > 1,
            )
            gaps.extend(table_gaps)
            states.update(original_scope)
            for position, context in positions.items():
                if context is not None or position not in resolved_cells:
                    resolved_cells[position] = context
            if len(record["observations"]) > previous_count or any(pos is not None for pos in positions.values()):
                covered_tables.add((run["run_id"], ref))

    if resolved_cells:
        discard_wrong_table_scopes(record, measurements, resolved_cells, notices)
    verified_conditions, verified_cells = defaultdict(set), defaultdict(set)
    for run in runs.values():
        for path, proof in run.get("field_evidence", {}).items():
            if path.startswith("/conditions/"):
                for ref, position in proof.get("table_cells", {}).items():
                    verified_conditions[ref, tuple(position)].add(run["run_id"])
    for observation in record["observations"]:
        for _, _, cells, _ in measurements[observation["observation_id"]]:
            for cell in cells.items():
                verified_cells[cell].add(observation["run_id"])
    remaining = []
    for gap in gaps:
        if gap.get("role") in {"unclassified", "result"}:
            cell = gap["evidence_id"], (gap["row"], gap["column"])
            owners = verified_cells[cell]
            if gap["role"] == "unclassified":
                owners = owners | verified_conditions[cell]
            if owners and ("run_id" not in gap or gap["run_id"] in owners):
                continue
        remaining.append(gap)
    gaps = remaining
    for gap in gaps:
        if "row" not in gap:
            issues.append(_issue(gap["evidence_id"], gap["reason"], gap.get("run_id")))
    return issues, covered_tables, gaps


def _mappings_by_source(mappings):
    """对每个原表保留去重后的映射。"""
    by_source = defaultdict(list)
    for mapping in mappings:
        proposals = by_source[mapping["evidence_ids"][0]]
        if mapping not in proposals:
            proposals.append(mapping)
    return by_source


def _table_result_rows(mapping, rows, grid, headers):
    """确认模型选择的行属于原表数据区，并排除可识别的分段条件和文献行。"""
    data_rows = set(range(grid.header_rows, len(rows)))
    selected = data_rows.intersection(mapping.get("result_rows", data_rows))
    metric = mapping.get("metric_column")
    results = [column for column in mapping["result_columns"] if 0 <= column < len(headers)]
    if metric is not None and 0 <= metric < len(headers):
        axis = _horizontal_axis_rows(rows, grid, headers, metric, results)
        selected.difference_update(row for row, (head, _) in axis.items() if row == head)

    headings = {tuple(_key(cell) for cell in row) for row in rows[:grid.header_rows]}
    references = [column for column, header in enumerate(headers) if _reference_heading(header.names[-1])]
    reported_here = re.compile(r"\b(?:this|present|current)\s+(?:work|study|paper|research)\b|本(?:文|研究|工作)", re.I)
    citation = re.compile(r"\b(?:19|20)\d{2}\b|\bet\s+al\b|\bliterature\b|文献|\[\s*\d|^\d+$", re.I)
    return {
        row for row in selected
        if tuple(_key(cell) for cell in rows[row]) not in headings
        and not any(citation.search(rows[row][column]) and not reported_here.search(rows[row][column])
                    for column in references)
    }


def _result_positions(mapping, rows, grid, headers, selected_rows):
    """定位映射实际占用的独立原格，避免空格或注释参与归属。"""
    results = Counter(mapping["result_columns"])
    nonresults = {*mapping.get("ignored_columns", ()), mapping.get("sample_column"), mapping.get("metric_column")}
    columns = [column for column, count in results.items()
               if count == 1 and 0 <= column < len(headers) and column not in nonresults
               and not _note_heading(headers[column].names[-1])]
    return {
        (row, column) for row in selected_rows for column in columns
        if rows[row][column] not in _EMPTY and _unmerged_cell(grid, row, column)
    }


def _disjoint_result_regions(regions):
    """同表多个结果映射各自至少拥有一个独立原格，且不能相互覆盖。"""
    return all(regions) and sum(map(len, regions)) == len(set().union(*regions))


def _common_conditions(mapping, sources):
    """按映射的原文短语绑定当前结果列共用的条件，保留原样表述。"""
    result = {}
    for item in mapping.get("common_conditions", ()):
        ref = item["evidence_ids"][0]
        quote = item["quote"].strip()
        if (quote and sources[ref]["origin"] == "text" and quote in sources[ref]["quote"]
                and mentions_reported_subject(sources[ref]["quote"], quote)):
            result[item["name"]] = (read_reported_quantity(quote) or {
                "raw_text": quote, "value": quote, "unit": None,
            }, ref)
    return result


def _project_condition_table(mapping, text, grid, headers, run):
    """把已归属的单行运行参数按原表字段和证据写入实验。"""
    row = grid.header_rows
    ref = mapping["evidence_ids"][0]
    selected = Counter([*mapping["condition_columns"], *mapping.get("ignored_columns", ())])
    positions = set()
    for column in mapping["condition_columns"]:
        if selected[column] != 1 or column >= len(headers) or not _unmerged_cell(grid, row, column):
            continue
        header = headers[column]
        left, right = grid.rows[row][column]
        raw = _cell(text[left:right])
        value = read_reported_quantity(raw, header.unit)
        if value is None and raw not in _EMPTY and header.unit is None and not _NUMERIC_CELL.match(raw):
            value = {"raw_text": raw, "value": raw, "unit": None}
        if not header.name.strip() or header.unit_conflict or value is None:
            continue
        existing = run["conditions"].get(header.name)
        if existing is not None and not _same_parameter(existing, value, header.name):
            continue
        run["conditions"][header.name] = value
        run.setdefault("field_evidence", {})[field_pointer("conditions", header.name)] = {
            "evidence_ids": [ref], "table_cells": {ref: [row, column]},
        }
        positions.add((row, column))
    return positions


def _unmapped_table(ref, run_id, text, grid, headers, reason):
    """为归属未确认的表保留各独立原数值格的处理位置。"""
    gaps = [{**_table_gap(ref, reason, run_id), "unmapped": True}]
    for row in range(grid.header_rows, len(grid.rows)):
        for column, header in enumerate(headers):
            if grid.origins[row][column] != (row, column) or _note_heading(header.names[-1]):
                continue
            left, right = grid.rows[row][column]
            raw = _cell(text[left:right])
            if _NUMERIC_CELL.match(raw):
                gaps.append(_cell_gap(ref, run_id, row, column, header.name, raw, reason, "unclassified"))
    return gaps


def _project_table(
    record, measurements, mapping, rows, grid, headers, run, states, batches,
    bindings, series_sets, sources, curve_sources, *, selected_rows, other_result_cells, split,
):
    """独立核对各列用途及各行归属，在原数据格登记失败位置。"""
    ref, run_id = mapping["evidence_ids"][0], run["run_id"]
    if matrix := sources[ref].get("sample_matrix"):
        positions = {}
        gaps = []
        for row, column in matrix["cells"]:
            raw = rows[row][column]
            parts = _cell_parts(sources[ref], mapping, row, column, headers[column], raw)
            if not parts or parts[0][2] not in states or run_id != matrix["run_id"]:
                gaps.append(_cell_gap(ref, run_id, row, column, headers[column].name, raw,
                                      "制备坐标与样品或原格单位无法核对。", "result"))
                positions[run_id, ref, (row, column)] = None
                continue
            _write_cell_parts(record, measurements, run_id, ref, row, column, parts, None, None, {}, {})
            positions[run_id, ref, (row, column)] = (parts[0][2], None, {}, parts[0][0])
        return gaps, positions
    common = _common_conditions(mapping, sources)
    common_invalid = len(common) != len(mapping.get("common_conditions", ()))
    entity_id = mapping.get("entity_id")
    condition_columns = mapping["condition_columns"]
    result_columns = mapping["result_columns"]
    ignored_columns = mapping.get("ignored_columns", [])
    metric, sample = mapping.get("metric_column"), mapping.get("sample_column")
    row_condition = mapping.get("row_condition")
    row_bindings = mapping.get("row_states", [])
    horizontal_rows = _recover_horizontal_rows(mapping, rows, grid, headers, states, batches)
    if horizontal_rows:
        condition_columns, row_bindings = [], []
    elif mapping.get("_axes"):
        # 表头提供分档，同行原格提供读数。只有核实过的独立子列可消除重复声明。
        counts = Counter(condition_columns)
        qualified = {
            column for column, axis in mapping["_axes"].items()
            if axis and axis["role"] == "condition" and axis["separator"] is None
            and column in result_columns and counts[column] == 1
            and column != mapping.get("sample_state_by_condition_column")
            and column != (row_condition or {}).get("column")
        }
        condition_columns = [column for column in condition_columns if column not in qualified]
    implicit_metric = False
    if metric is None and row_condition:
        column = row_condition["column"]
        if (
            0 <= column < len(headers)
            and column not in {*condition_columns, *result_columns, *ignored_columns, sample}
            and _key(row_condition["name"]).split("(", 1)[0] == _key(headers[column].name)
            and table_named_in_sources(sources[ref], run["evidence_ids"], sources)
        ):
            metric, implicit_metric = column, True
    selected = [*condition_columns, *result_columns, *ignored_columns]
    selected.extend(column for column in (metric, sample) if column is not None)
    counts = Counter(selected)
    invalid = {column for column, count in counts.items() if count != 1 or not 0 <= column < len(headers)}
    invalid.update(col for col, axis in mapping.get("_axes", {}).items() if not axis and col in result_columns)
    invalid.update(column for column in counts if 0 <= column < len(headers) and (
        headers[column].unit_conflict or column in result_columns and _note_heading(headers[column].names[-1])
    ))
    conditions = [column for column in condition_columns if column not in invalid]
    results = [column for column in result_columns if column not in invalid]
    metric = metric if metric not in invalid else None
    sample = sample if sample not in invalid else None

    gaps = []
    positions = {(run_id, ref, position): None for position in other_result_cells}
    if invalid:
        gaps.append(_table_gap(ref, "部分列的编号、用途或单位有冲突。", run_id))
    if any(not grid.header_rows <= row < len(rows) for row in mapping.get("result_rows", ())):
        gaps.append(_table_gap(ref, "结果映射引用了原表中不存在的数据行。", run_id))
    if not results:
        gaps.append(_table_gap(ref, "数表没有可核对的结果列。", run_id))
    unmapped = set(range(len(headers))) - counts.keys()
    ignored = [column for column in ignored_columns if column not in invalid]
    experiment_level = mapping.get("sample_scope") == "experiment"
    state_column = mapping.get("sample_state_by_condition_column")
    per_row = defaultdict(list)
    for binding in row_bindings:
        if grid.header_rows <= binding["row"] < len(rows):
            per_row[binding["row"]].append(binding)
        else:
            gaps.append(_table_gap(ref, "样品状态引用了原表中不存在的数据行。", run_id))
    per_column = defaultdict(list)
    for binding in mapping.get("column_states", []):
        if binding["column"] in results:
            per_column[binding["column"]].append(binding["sample_state_id"])
        else:
            gaps.append(_table_gap(ref, "样品状态引用了非结果列。", run_id))
    recovered_state, conflicting_columns = None, set()
    if not invalid and not unmapped and metric is not None and mapping.get("sample_scope") == "state":
        subjects = {
            column: values[0] for column, values in per_column.items() if len(values) == 1 and values[0] is not None
        }
        if len(states) == 1 and len(subjects) == 2 and set(subjects.values()) == states.keys():
            conflicting_columns = set(subjects)
        recovered_state = _recover_comparison_state(
            per_column, states, headers, record["sample_states"], sources[ref], run["evidence_ids"], sources,
        )
        if recovered_state is not None:
            states[recovered_state["sample_state_id"]] = recovered_state
    recovered_rows = {}
    if (sample is not None and per_row and not invalid and mapping.get("sample_scope") == "state"
            and any(item["evidence_id"] == ref and item["provenance_scope"] == "this_work"
                    for item in record["evidence"])):
        registry = defaultdict(set)
        by_id = {state["sample_state_id"]: state for state in record["sample_states"]}
        for key, state in by_id.items():
            for name in reported_sample_names(state):
                registry[_key(name)].add(key)
        for row, declarations in per_row.items():
            if row not in selected_rows or len(declarations) != 1 or not _unmerged_cell(grid, row, sample):
                continue
            target = declarations[0].get("sample_state_id")
            label = _key(rows[row][sample])
            if (target and target not in states and label and label == _key(declarations[0]["label"])
                    and registry[label] == {target}):
                recovered_rows[target] = by_id[target]
        states.update(recovered_rows)
    mentions = list(_table_mentions(sources[ref], run["evidence_ids"], sources))
    sample_names, unclear_ordinal = _sample_factors(
        states, batches, [headers[column] for column in conditions], ref, mentions,
    )
    cycle_template = None
    if (len(conditions) == 1 and results and sample is None and metric is None
            and state_column in (None, conditions[0])
            and not (invalid or unmapped or split or row_bindings or mapping.get("column_states")
                     or bindings or mapping.get("_axes") or row_condition or horizontal_rows)
            and selected_rows == set(range(grid.header_rows, len(rows)))
            and any(item["evidence_id"] == ref and item["provenance_scope"] == "this_work"
                    for item in record["evidence"])
            and (axis := cycle_table_levels(sources[ref]["quote"], grid)) and axis["column"] == conditions[0]):
        cycle_template = _cycle_factors(axis, states, sample_names)
        if cycle_template:
            state_column, experiment_level = axis["column"], False
    distinct_axis = _has_state_axis(sample_names)
    column_states, unresolved_columns = {}, set()
    for column in results:
        label = _key(headers[column].names[-1])
        declared = per_column[column]
        if axis := mapping.get("_axes", {}).get(column):
            if declared and (axis["role"] != "sample" or axis["values"] != declared or len(declared) != 1):
                invalid.add(column)
                gaps.append(_table_gap(ref, "分量轴与按列登记的样品状态不一致。", run_id))
            continue
        candidates = [sample_id for sample_id, state in states.items() if label in _state_labels(state)]
        if (len(declared) == 1 and declared[0] in states and (not candidates or declared[0] in candidates)
                and mapping.get("_reviewed_states", {}).get(column) == declared[0]):
            column_states[column] = declared[0]
        elif len(declared) == 1 and declared[0] in states and not candidates:
            unresolved_columns.add(column)
        elif len(declared) > 1 or declared and candidates != ([] if declared[0] is None else declared):
            invalid.add(column)
        elif declared or len(candidates) == 1:
            column_states[column] = declared[0] if declared else candidates[0]
        elif candidates:
            invalid.add(column)
    if conflicting_columns:
        verified = conflicting_columns & column_states.keys()
        if len(verified) == 1:
            conflicting_columns -= verified
        for column in conflicting_columns:
            column_states.pop(column, None)
        unresolved_columns -= conflicting_columns
        invalid.update(conflicting_columns)
    if len(unresolved_columns) == 1 and not invalid and not unmapped:
        column = next(iter(unresolved_columns))
        if _comparison_column_matches(
            column, per_column[column][0], column_states, states, headers,
            record["sample_states"], sources[ref], run["evidence_ids"], sources,
        ):
            column_states[column] = per_column[column][0]
            unresolved_columns.clear()
    if column_states or unresolved_columns:
        invalid.update(set(results) - column_states.keys() - unresolved_columns)
    results = [column for column in results if column not in invalid]

    row_labels = _row_contexts(
        per_row, rows, grid, headers, metric, sample, conditions, ignored, states, batches, sample_names,
    )
    row_notes = {}
    if sample is not None and state_column is None and not (column_states or unresolved_columns):
        row_notes = _named_sample_rows(
            rows, sample, sample_names, selected_rows, per_row, row_labels, sources, ref,
        )
    if row_condition and row_condition["column"] == metric:
        _add_composite_row_conditions(row_labels, rows, grid, metric, row_condition["name"])
    row_labels = {index: label for index, label in row_labels.items() if index in selected_rows}
    comparison_rows = {row for row, (_, _, label, _) in row_labels.items() if _RELATIVE_CHANGE_LABEL.search(label)}
    comparisons = _row_comparisons(comparison_rows, row_labels, rows, grid, results, headers)
    divided = len(states) > 1 and _divided_by_sample(mentions)
    # 单一登记状态也可能只对应序列中的一个测点。同行能证实的状态优先，其余点只保留实验和条件。
    point_state = (
        len(states) == 1 and len(conditions) == 1 and _cycle_axis(headers[conditions[0]], mentions)
        and sample is None and state_column is None and metric is None and "sample_scope" not in mapping
        and not (column_states or unresolved_columns or invalid or unmapped or row_bindings or bindings)
        and (unclear_ordinal or any(factors for _, factors in sample_names.values()))
        and _experiment_condition_table(
            headers, [rows[index] for index in sorted(selected_rows)], conditions, ignored, sample_names,
            mentions, single_batch=True,
        )
    )
    if (
        "sample_scope" not in mapping and len(states) > 1 and results and mentions and not divided
        and not (invalid or unmapped or metric is not None or sample is not None or state_column is not None
                 or row_bindings or mapping.get("column_states") or column_states or unresolved_columns
                 or mapping.get("row_condition"))
        and not any(factors for _, factors in sample_names.values())
        and not any(
            member["sample_state_id"] is not None for binding in bindings
            for member in series_sets.get(binding["series_set_id"], {}).get("series_members", [])
        )
    ):
        experiment_level = _experiment_condition_table(
            headers, [rows[index] for index in sorted(selected_rows)], conditions, ignored, sample_names,
            [source["quote"] for key in run["evidence_ids"] if (source := sources[key])["origin"] == "text"
             and source["section"] == sources[ref]["section"]],
            single_batch=len({state["sample_batch_id"] for state in states.values()}) == 1,
        )
    curves = _table_curves(
        bindings, series_sets, run, sources, ref, headers, grid, conditions, results if metric is None else [],
        experiment_level, entity_id, curve_sources,
    )
    if len(curves) != len(bindings):
        gaps.append(_table_gap(ref, "部分曲线的原图、样品或原表轴列无法核对。", run_id))
    if (
        not horizontal_rows and metric is not None and results and experiment_level
        and not (conditions or invalid or unmapped or row_condition or sample is not None
                 or state_column is not None or row_bindings or column_states or unresolved_columns or bindings)
        and all(_note_heading(headers[column].name) for column in ignored)
    ):
        horizontal_rows = _horizontal_axis_rows(rows, grid, headers, metric, results)
    previous_states = set(states)
    split_states = set()
    curve_rows = defaultdict(list)
    carried_metric = None
    carried_conditions, carried_cells = {}, {}
    for row_index in range(grid.header_rows, len(rows)):
        row, origins = rows[row_index], grid.origins[row_index]
        axis_row, axis_values = horizontal_rows.get(row_index, (None, {}))
        if axis_row == row_index:
            for column in results:
                positions[run_id, ref, (row_index, column)] = None
            uncertain_columns = results if axis_values else [metric, *results]
            for column in uncertain_columns:
                if column in axis_values or row[column] in _EMPTY or origins[column] != (row_index, column):
                    continue
                gaps.append(_cell_gap(
                    ref, run_id, row_index, column, headers[metric].name, row[column],
                    "原表分段表头的量名、单位或原格位置无法核对。", "condition", manual=True,
                ))
            continue
        if row_index not in selected_rows:
            for column in results:
                if _unmerged_cell(grid, row_index, column):
                    positions[run_id, ref, (row_index, column)] = None
            carried_metric = None
            continue
        for column in sorted((unmapped | invalid | set(ignored)) & set(range(len(headers)))):
            raw = row[column]
            position = row_index, column
            if position in other_result_cells or origins[column] != position or not _NUMERIC_CELL.match(raw):
                continue
            if column not in invalid and _note_heading(headers[column].names[-1]):
                continue
            role = "result" if column in result_columns else "unclassified"
            reason = "此列同时声明了不相容的用途或单位。" if column in invalid else "含数值的原格尚未确认用途。"
            if column in conflicting_columns:
                role, reason = "scope", "两个比较列声明了同一个样品状态，原格归属无法确认。"
            gaps.append(_cell_gap(
                ref, run_id, row_index, column, headers[column].name, raw, reason, role,
                manual=column in conflicting_columns,
            ))
            positions[run_id, ref, (row_index, column)] = None

        active = [column for column in results if row[column] not in _EMPTY and origins[column] == (row_index, column)]
        if not active:
            carried_metric = None
            continue
        context = row_labels.get(row_index)
        if implicit_metric and context is None and _NUMERIC_CELL.match(row[metric]):
            gaps.append(_cell_gap(
                ref, run_id, row_index, metric, headers[metric].name, row[metric],
                "原行的条件和指标无法分离。", "unclassified",
            ))
        label_column = context[1] if context and context[2] else None
        row_conditions, condition_cells = {}, {}
        for column in conditions:
            if column == label_column:
                continue
            name, unit, raw = headers[column].name, headers[column].unit, row[column]
            if origins[column][1] != column or raw in _EMPTY:
                continue
            if not name.strip():
                if origins[column] == (row_index, column):
                    gaps.append(_cell_gap(
                        ref, run_id, row_index, column, name, raw, "原表缺少可确认的条件名。", "condition",
                    ))
                continue
            if value := _read_row_condition(raw, unit):
                row_conditions[name] = value
                condition_cells[name] = origins[column]
            elif origins[column] == (row_index, column):
                gaps.append(_cell_gap(
                    ref, run_id, row_index, column, name, raw, "原格条件的数值或单位无法核对。", "condition",
                ))

        row_error = None
        sample_id = None
        raw_metric = row[metric] if metric is not None else ""
        if experiment_level and not distinct_axis and not context:
            if sample is not None or state_column is not None or row_index in per_row or column_states or unresolved_columns:
                row_error = "实验级归属与原表区分的样品状态冲突。"
        elif state_column is not None:
            sample_id = _condition_state(
                state_column, conditions, headers, sample_names, row_conditions, record, run, states, ref, row_index,
                suffix=f":{active[0]}" if split else "", cycle_template=cycle_template,
            )
            if sample_id is None or context is not None and context[0] is not None and context[0] != sample_id:
                row_error = "同行条件与声明的样品状态不一致。"
        elif context:
            sample_id, label_column, remainder, factor = context
            if remainder and (metric is None or metric == label_column):
                raw_metric = remainder
            if factor:
                name, quantity = factor
                if name in row_conditions and not _same_parameter(row_conditions[name], quantity, name):
                    row_error = "行标签与同行的样品条件冲突。"
                row_conditions[name] = quantity
                condition_cells.setdefault(name, origins[label_column])
            if sample_id is not None and not _row_matches_state(sample_names[sample_id][1], row_conditions):
                row_error = "同行条件与声明的样品状态不一致。"
        elif row_index in per_row:
            row_error = "样品状态缺少匹配的原行标签。"
        elif not (column_states or unresolved_columns) and not (
            sample is None and all((mapping.get("_axes", {}).get(col) or {}).get("role") == "sample" for col in results)
        ):
            sample_name = row[sample] if sample is not None else None
            if unclear_ordinal and sample_name is None:
                sample_id, resolved = None, False
            else:
                sample_id, resolved = _sample_for_row(sample_names, row_conditions, sample_name)
            if not resolved and not point_state:
                row_error = "同行条件或样品列无法对应唯一的样品状态。"

        if (not row_error and sample_id is None and not (column_states or unresolved_columns)
                and (mapping.get("sample_scope") == "state" or divided or distinct_axis)
                and not all((mapping.get("_axes", {}).get(col) or {}).get("role") == "sample" for col in active)):
            row_error = "原表区分样品，不能只按实验或行条件归属。"
        if metric is not None and (
            origins[metric][1] != metric or raw_metric in _EMPTY or implicit_metric and context is None
        ):
            row_error = "结果缺少明确的原行指标。"
        metric_name, metric_unit, metric_basis = _metric_heading(raw_metric)
        if metric is not None and (interval := read_reported_quantity(metric_name)) is not None:
            previous = read_reported_quantity(carried_metric[2]) if carried_metric is not None else None
            if (
                previous and interval["unit_raw"] and _unit_key(interval["unit_raw"]) == _unit_key(previous["unit_raw"])
                and ignored and all(row[column] in _EMPTY for column in ignored)
            ):
                metric_name, metric_unit, metric_basis = carried_metric[0], carried_metric[1], raw_metric
                for column in conditions:
                    name = headers[column].name
                    if row[column] in _EMPTY and name in carried_conditions and name not in row_conditions:
                        row_conditions[name] = carried_conditions[name]
                        condition_cells[name] = carried_cells[name]
            else:
                row_error = "结果行的分组区间无法归入原行指标。"
        if not row_error and any(headers[column].name not in row_conditions
                                 for column in conditions if column != label_column):
            row_error = "同行条件的原值或单位无法确认。"
        carried_metric = (metric_name, metric_unit, metric_basis) if metric_basis and not row_error else None
        carried_conditions, carried_cells = row_conditions, condition_cells

        baseline = comparisons.get(row_index)
        comparison_row = row_index in comparison_rows
        grouped, quantities, cell_contexts = defaultdict(list), {}, {}
        condition_evidence = {
            field_pointer("conditions", name): {"evidence_ids": [ref], "table_cells": {ref: list(position)}}
            for name, position in condition_cells.items()
        }
        if row_index in row_notes:
            note_ref, name, value = row_notes[row_index]
            if any(_key(existing) == _key(name) for existing in row_conditions):
                row_error = "样品脚注和同行条件重复，需核对适用范围。"
            else:
                row_conditions[name] = value
                condition_evidence[field_pointer("conditions", name)] = {"evidence_ids": [note_ref]}
        if common_invalid:
            row_error = "公共条件引文无法定位或条件名重复。"
        for key, (value, condition_ref) in common.items():
            if key in row_conditions and not _same_parameter(row_conditions[key], value):
                row_error = "公共条件与同行条件取值不同。"
            elif key not in row_conditions:
                row_conditions[key] = value
                condition_evidence[field_pointer("conditions", key)] = {"evidence_ids": [condition_ref]}
        for column in active:
            header = headers[column]
            state_id = column_states.get(column, sample_id)
            comparison_column = column in column_states and state_id is None
            name, basis = _result_identity(
                header, _metric_heading(row_labels[baseline[0]][2])[0] if comparison_row and baseline else metric_name,
                metric_basis, len(results), bool(column_states or unresolved_columns),
                comparison_column, bool(context and raw_metric), comparison_row,
            )
            quantity = read_reported_quantity(row[column], header.unit, None if comparison_column else metric_unit)
            reason = row_error
            cell_conditions, cell_evidence = row_conditions, condition_evidence
            if axis_row is not None:
                axis_name = headers[metric].name
                if column not in axis_values or _key(name) == _key(axis_name):
                    reason = "原表分段的结果格缺少同列且单位一致的条件。"
                elif axis_name in cell_conditions and not _same_parameter(cell_conditions[axis_name], axis_values[column]):
                    reason = "公共条件与分段表头条件冲突。"
                else:
                    cell_conditions = {**cell_conditions, axis_name: axis_values[column]}
                    cell_evidence = {
                        **cell_evidence,
                        field_pointer("conditions", axis_name): {"evidence_ids": [ref], "table_cells": {ref: [axis_row, column]}},
                    }
                    basis = None
            if (
                not reason and state_id in sample_names
                and not _row_matches_state(sample_names[state_id][1], cell_conditions)
            ):
                reason = "结果列的样品状态与同行条件冲突。"
            declared = column in mapping.get("_axes", {}) or column in sources[ref].get("component_orders", {})
            if not reason and (quantity is None or declared) and metric is None:
                parts = _cell_parts(sources[ref], mapping, row_index, column, header, row[column])
                if not parts and declared:
                    reason = "原格分量数量、单位或表头映射不一致。"
                elif parts:
                    order = sources[ref].get("component_orders", {}).get(column)
                    if (comparison_row or comparison_column or column in unresolved_columns or axis_row is not None
                            or not _unmerged_cell(grid, row_index, column)):
                        reason = "分量与其他表格映射的用途冲突。"
                    elif order and order["condition"] not in cell_conditions:
                        reason = "物质顺序的校准条件未绑定到同行。"
                    elif any(subject and (subject not in states or state_id not in (None, subject)
                                          or not _row_matches_state(sample_names[subject][1], cell_conditions | extra))
                             or species and (species not in run["species_entity_ids"] or entity_id not in (None, species))
                             for _, _, subject, species, extra in parts):
                        reason = "分量对应的样品或物质与实验归属冲突。"
                    elif (not state_id and not experiment_level and not all(part[2] for part in parts)
                          or any(_key(name).casefold() == _key(existing).casefold()
                                 for name in parts[0][4] for existing in cell_conditions)):
                        reason = "分量条件重复或缺少样品归属。"
                    if not reason:
                        if order:
                            binding = {"evidence_ids": order["evidence_ids"]}
                            cell_evidence = {**cell_evidence, "/entity_id": binding, "/sample_state_id": binding}
                        _write_cell_parts(record, measurements, run_id, ref, row_index, column, parts,
                                          state_id, entity_id, cell_conditions, cell_evidence)
                        split_states.update(subject or state_id for _, _, subject, _, _ in parts)
                        positions[run_id, ref, (row_index, column)] = None
                        continue
            axis = mapping.get("_axes", {}).get(column)
            if not reason and axis and metric is not None:
                condition = axis["name"]
                if (axis["role"] != "condition" or axis["separator"] or axis_row is not None
                        or any(_key(existing) == _key(condition) for existing in cell_conditions)):
                    reason = "表头分档与行条件或列用途冲突。"
                else:
                    cell_conditions = {**cell_conditions, condition: axis["values"][0]}
                    cell_evidence = {**cell_evidence, field_pointer("conditions", condition): {
                        "evidence_ids": [ref], "table_cells": {ref: list(grid.origins[grid.header_rows - 1][column])},
                    }}
                    basis = metric_basis
            if not reason and (not name.strip() or quantity is None or not _unmerged_cell(grid, row_index, column)):
                reason = "该结果格的数值、单位或合并位置无法唯一确认。"
            if not reason and comparison_row and (baseline is None or not _relative_change_matches(
                rows, grid, headers, row_labels, column, row_index, *baseline,
            )):
                reason = "变化率与原表测量行和比较基准无法核对。"
            if reason:
                gaps.append(_cell_gap(ref, run_id, row_index, column, name, row[column], reason, "result"))
                positions[run_id, ref, (row_index, column)] = None
                continue

            if basis:
                quantity["basis"] = basis
            if column in unresolved_columns:
                gap = _cell_gap(ref, run_id, row_index, column, name, row[column], "结果列的样品状态待确认。", "result")
                eligible = [key for key in states if _row_matches_state(sample_names[key][1], row_conditions)]
                if eligible and not comparison_row and entity_id is None:
                    gap["sample_state_ids"] = eligible
                    gap["column_label"] = header.name
                    gap["table_value"] = {
                        "row": row_index, "name": name, "value": quantity, "conditions": row_conditions,
                        "field_evidence": condition_evidence,
                    }
                gaps.append(gap)
                positions[run_id, ref, (row_index, column)] = None
                continue

            quantities[column] = quantity
            label = " ".join([name, *(f"({part})" for part in (basis, quantity["unit_raw"]) if part)])
            member = {"metric_id": name, "value": quantity, "evidence_ids": [ref]}
            proof = (label, row[column], {ref: (row_index, column)}, [ref])
            grouped[state_id, column if axis_row is not None or axis else None].append((column, member, proof))
            cell_contexts[column] = cell_conditions, cell_evidence
            positions[run_id, ref, (row_index, column)] = (state_id, entity_id, cell_conditions, name)

        row_series = []
        for series, member, x_column, y_column, x_scale, y_scale, points in curves:
            if member["sample_state_id"] != column_states.get(y_column, sample_id):
                continue
            if any(
                not _same_parameter(value, row_conditions[name], name)
                for name, value in member.get("conditions", {}).items() if name in row_conditions
            ):
                continue
            x, y = read_reported_quantity(row[x_column], headers[x_column].unit), quantities.get(y_column)
            if x and y and all(
                item["kind"] == "scalar" and "operator" not in item
                and _unit_key(item["unit_raw"]) == _unit_key(headers[column].unit)
                for item, column in ((x, x_column), (y, y_column))
            ) and _unmerged_cell(grid, row_index, x_column):
                x_value = x["value"] if x_scale[0] == 1 else x["value"] / x_scale[0]
                y_value = y["value"] if y_scale[0] == 1 else y["value"] / y_scale[0]
                if math.isfinite(x_value) and math.isfinite(y_value):
                    points.append({"x": x_value, "y": y_value, "evidence_ids": [ref]})
                    curve_rows[series["series_set_id"]].append(row_index)
                    row_series.append(series["series_set_id"])
                    continue
            if y is not None:
                gaps.append(_cell_gap(
                    ref, run_id, row_index, y_column, headers[y_column].name, row[y_column],
                    "曲线坐标缺少同一行且单位一致的横纵值。", "curve",
                ))

        for (state_id, separate_column), members in grouped.items():
            column = members[0][0]
            suffix = f":{column}" if split or column_states or unresolved_columns or separate_column is not None else ""
            cell_conditions, cell_evidence = cell_contexts[column]
            observation_id = f"obs:table:{ref}:{row_index}{suffix}"
            observation = {
                "observation_id": observation_id, "observation_type": "result_group", "run_id": run_id,
                "sample_state_id": state_id, "entity_id": entity_id, "conditions": cell_conditions,
                "results": [member for _, member, _ in members], "evidence_ids": [ref],
            }
            if cell_evidence:
                observation["field_evidence"] = cell_evidence
                observation["evidence_ids"] = list(dict.fromkeys([
                    ref, *(source for proof in cell_evidence.values() for source in proof["evidence_ids"]),
                ]))
            if comparison_row and baseline:
                baseline_label = rows[baseline[1]][row_labels[baseline[1]][1]]
                observation["condition_context"] = f"相对{baseline_label}"
            if len(row_series) == 1 and len(results) == 1:
                observation["series_set_id"] = row_series[0]
            record["observations"].append(observation)
            measurements[observation_id] = [proof for _, _, proof in members]

    for series, member, x_column, y_column, x_scale, y_scale, points in curves:
        if points:
            member["data_points"] = points + [
                point for point in member["data_points"] or [] if ref not in point["evidence_ids"]
            ]
            series["source"]["data_availability"] = "reported_points"
            if x_scale[1] and series.get("axis_consistency_status") == "needs_review":
                series["axis_consistency_status"] = "consistent"
            evidence = series.setdefault("field_evidence", {})
            for index, row in enumerate(curve_rows[series["series_set_id"]]):
                for axis, column, scale in (("x", x_column, x_scale), ("y", y_column, y_scale)):
                    path = field_pointer("series_members", "0", "data_points", str(index), axis)
                    refs = [ref, scale[1]] if scale[1] else [ref]
                    evidence[path] = {"evidence_ids": refs, "table_cells": {ref: [row, column]}}
        else:
            gaps.append(_table_gap(ref, "曲线未找到满足轴列、单位和样品归属的原表数据点。", run_id))
    used_states = split_states | {position[0] for position in positions.values() if position is not None}
    for sample_id in recovered_rows:
        if sample_id in used_states:
            run["sample_state_ids"].append(sample_id)
            proof = run.setdefault("field_evidence", {}).setdefault("/sample_state_ids", {"evidence_ids": []})
            proof["evidence_ids"] = list(dict.fromkeys([*proof["evidence_ids"], ref]))
        else:
            del states[sample_id]
    if cycle_template and used_states - previous_states - {None}:
        proof = run.setdefault("field_evidence", {}).setdefault("/sample_state_ids", {"evidence_ids": []})
        proof["evidence_ids"] = list(dict.fromkeys([*proof["evidence_ids"], ref]))
    if recovered_state is not None:
        sample_id = recovered_state["sample_state_id"]
        if sample_id in used_states:
            run["sample_state_ids"].append(sample_id)
            proof = run.setdefault("field_evidence", {}).setdefault("/sample_state_ids", {"evidence_ids": []})
            proof["evidence_ids"] = list(dict.fromkeys([*proof["evidence_ids"], ref]))
        else:
            del states[sample_id]
    unused_states = states.keys() - previous_states - used_states
    if unused_states:
        for sample_id in unused_states:
            del states[sample_id]
        run["sample_state_ids"] = [sample_id for sample_id in run["sample_state_ids"] if sample_id not in unused_states]
        record["sample_states"] = [
            item for item in record["sample_states"] if item["sample_state_id"] not in unused_states
        ]
    return gaps, positions


def _recover_horizontal_rows(mapping, rows, grid, headers, states, batches):
    """核对横向类别条件及重复分段表头的同列条件。"""
    metric = mapping.get("metric_column")
    results = mapping["result_columns"]
    conditions = mapping["condition_columns"]
    if (
        grid.header_rows != 1 or mapping.get("sample_scope") != "experiment"
        or metric not in range(len(headers)) or len(results) < 2
        or len(set(results)) != len(results) or set(results) != set(range(len(headers))) - {metric}
        or (conditions and (len(conditions) != len(results) or set(conditions) != set(results)))
        or (not conditions and not mapping.get("row_states"))
        or any(mapping.get(key) for key in ("ignored_columns", "column_states", "curve_bindings", "row_condition"))
        or any(key in mapping for key in ("sample_column", "sample_state_by_condition_column"))
    ):
        return {}

    axis = headers[metric]
    if (
        not axis.name or _NUMERIC_CELL.match(axis.name) or _note_heading(axis.name)
        or _SAMPLE_AXIS_LABEL.search(axis.name) or any(headers[column].unit for column in results)
        or any(not _unmerged_cell(grid, row, column) for row in range(len(rows)) for column in range(len(headers)))
    ):
        return {}

    horizontal = _horizontal_axis_rows(rows, grid, headers, metric, results)
    if not horizontal:
        categories = {column: rows[0][column] for column in results}
        labels = {_key(value) for value in categories.values()}
        sample_labels = {
            _key(name) for state in states.values() for name in (
                reported_sample_names(state) | _state_labels(state) | {batches[state["sample_batch_id"]]["reported_name"]}
            )
        }
        if (
            not conditions or len(rows) != 2 or axis.unit or len(labels) != len(results) or labels & sample_labels
            or any(value in _EMPTY or _NUMERIC_CELL.match(value) or _note_heading(value)
                   for value in categories.values())
        ):
            return {}
        values = {column: {"raw_text": value, "value": value, "unit": None} for column, value in categories.items()}
        horizontal = {0: (0, values), 1: (0, values)}

    anchors = {row for row, (head, _) in horizontal.items() if row == head}
    declared_anchors = set()
    for binding in mapping.get("row_states", []):
        row = binding["row"]
        if (
            row == 0 or row not in anchors or row in declared_anchors or "sample_state_id" in binding
            or _key(binding["label"]) != _key(rows[row][metric])
        ):
            return {}
        declared_anchors.add(row)

    measured_anchors = set()
    for row, (head, values) in horizontal.items():
        occupied = {column for column in results if rows[row][column] not in _EMPTY}
        if row == head:
            if (
                len(values) < 2 or occupied != values.keys()
                or len({item["value"] for item in values.values()}) != len(values)
            ):
                return {}
            continue
        label, unit, _ = _metric_heading(rows[row][metric])
        if (
            not unit or not label or _NUMERIC_CELL.match(label) or _key(label) == _key(axis.name) or _note_heading(label)
            or not occupied or not occupied <= values.keys()
            or any(read_reported_quantity(rows[row][column], unit) is None for column in occupied)
        ):
            return {}
        measured_anchors.add(head)
    return horizontal if anchors == measured_anchors else {}


def _horizontal_axis_rows(rows, grid, headers, metric, results):
    """只在量名明确重复时按分段表头定位同列条件。"""
    axis = headers[metric]
    if (
        grid.header_rows != 1 or not axis.name or _NUMERIC_CELL.match(axis.name)
        or not any(_NUMERIC_CELL.match(rows[0][column]) for column in results)
    ):
        return {}
    axis_name, axis_unit = _key(axis.name), _unit_key(axis.unit)
    heading = re.compile(rf"{re.escape(axis_name)}(?:$|[/(:\[])", re.I)
    restarts = {
        index for index in range(1, len(rows))
        if any(heading.match(_key(rows[index][column])) for column in [metric, *results])
    }
    if not restarts:
        return {}
    anchors, head, values = {}, 0, {}
    for index, row in enumerate(rows):
        if index == 0 or index in restarts:
            head, values = index, {}
            label, unit = _heading(row[metric])
            if (
                _key(label) == axis_name and _unit_key(unit) == axis_unit and _unmerged_cell(grid, index, metric)
                and not any(heading.match(_key(row[column])) for column in results)
            ):
                for column in results:
                    if not _unmerged_cell(grid, index, column):
                        continue
                    value = read_reported_quantity(row[column], axis.unit)
                    if (
                        value and value["kind"] == "scalar" and "operator" not in value
                        and _unit_key(value["unit_raw"]) == axis_unit
                    ):
                        values[column] = value
        anchors[index] = head, values
    return anchors


def _recover_comparison_state(declared, states, headers, registry, table, refs, sources):
    """补登记表头和正文共同确认的同批次比较对象。"""
    if len(states) != 1 or any(len(values) != 1 for values in declared.values()):
        return None
    subjects = {column: values[0] for column, values in declared.items() if values[0] is not None}
    subject_ids = set(subjects.values())
    if len(subjects) != 2 or len(subject_ids) != 2 or not subject_ids & states.keys():
        return None
    known_column, known_id = next((column, key) for column, key in subjects.items() if key in states)
    new_column, new_id = next((column, key) for column, key in subjects.items() if key not in states)
    label = _key(headers[new_column].names[-1])
    matched = [state for state in registry if label in _state_labels(state)]
    if len(matched) != 1 or matched[0]["sample_state_id"] != new_id:
        return None
    candidate = matched[0]
    if candidate["sample_batch_id"] != states[known_id]["sample_batch_id"]:
        return None
    direct = {column: values[0] for column, values in declared.items() if column != known_column}
    if _comparison_column_matches(
        known_column, known_id, direct, {**states, new_id: candidate}, headers, registry, table, refs, sources,
    ):
        return candidate
    return None


def _comparison_column_matches(column, target, matched, states, headers, registry, table, refs, sources):
    """在正文确认的两对象对比中核对唯一剩余的样品列。"""
    confirmed = [(index, state_id) for index, state_id in matched.items() if state_id is not None]
    if len(states) != 2 or len(confirmed) != 1 or target in matched.values():
        return False
    if any(state_id is None and not _RELATIVE_CHANGE_LABEL.search(headers[index].name)
           for index, state_id in matched.items()):
        return False
    candidate = _key(headers[column].names[-1])
    candidates = {state["sample_state_id"] for state in registry if candidate in _state_labels(state)}
    if candidates and candidates != {target}:
        return False

    direct_label = headers[confirmed[0][0]].names[-1]
    alternate_label = headers[column].names[-1]
    state_names = {state["sample_state_id"]: reported_sample_names(state) | _state_labels(state) for state in registry}
    owners = defaultdict(set)
    for state_id, names in state_names.items():
        for name in names:
            owners[_key(name)].add(state_id)
    comparison = re.compile(r"对比|比较|\b(?:compar(?:e|es|ed|ison)|versus|vs\.?)\b", re.I)
    table_id = _table_number(table)
    if table_id is None:
        return False
    caption_names_both = any(
        source["page"] == table["page"] and source["section"] == table["section"]
        and (source["origin"] == "table" or source["quote"].startswith("#"))
        and _EXHIBITS["table"].match(source["quote"].lstrip("# *\n"))
        and _exhibit_id(source["quote"], "table") == table_id
        and mentions_reported_subject(source["quote"], direct_label)
        and mentions_reported_subject(source["quote"], alternate_label)
        for source in (sources[ref] for ref in refs)
    )
    named_sentences = (
        sentence for passage in _table_mentions(table, refs, sources)
        for sentence in re.split(r"[。！？!?；;\n]+|(?<=\.)\s+(?=[A-Z])", passage)
        if comparison.search(sentence) and _exhibit_id(sentence, "table") == table_id
        and mentions_reported_subject(sentence, direct_label)
    )
    direct_state = confirmed[0][1]
    for sentence in named_sentences:
        named = {state_id for state_id, names in state_names.items() for name in names
                 if len(owners[_key(name)]) == 1 and mentions_reported_subject(sentence, name)}
        if named == states.keys() and (caption_names_both or mentions_reported_subject(sentence, alternate_label)):
            return True
        if named == {direct_state} and caption_names_both and _comparison_description_matches(
            sentence, alternate_label, states[target], {name for name, ids in owners.items() if ids != {target}},
        ):
            return True
    return False


def _comparison_description_matches(sentence, header, state, other_names):
    """核对对比句中同时含有列名修饰语及唯一状态名称的短语。"""
    header, sentence = _key(header), _key(sentence)
    if not re.fullmatch(r"[\u3400-\u9fff]+", header):
        return False
    for name in reported_sample_names(state):
        name = _key(name)
        if not re.fullmatch(r"[\u3400-\u9fff]+", name):
            continue
        shared = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], zip(reversed(header), reversed(name))))
        if not 2 <= shared <= len(header) - 2:
            continue
        for length in range(max(shared + 1, 4), len(name)):
            suffix = name[-length:]
            if f"{header[:-shared]}的{suffix}" in sentence and not any(suffix in other for other in other_names):
                return True
    return False


def _divided_by_sample(passages):
    """识别原表按独立样品分组的明示说明。"""
    divided_by_sample = re.compile(
        r"(?:不同|独立)(?:的)?(?:样品|样本|试样|试件)|按(?:样品|样本|试样|试件)(?:分组|分行)|"
        r"(?:每一?个|各个|逐个)(?:样品|样本|试样|试件)|每一?行[^。！？；]{0,20}(?:样品|样本|试样|试件)|"
        r"\b(?:different|distinct|separate|individual)\s+(?:samples?|specimens?|batches?)\b|"
        r"\b(?:each (?:sample|specimen|batch)|(?:sample|specimen) per row|each row[^.!?;]{0,30}(?:sample|specimen))\b",
        re.I,
    )
    return any(divided_by_sample.search(passage) for passage in passages)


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


def _cycle_factors(axis, states, samples):
    """仅以同一批次、同一命名规则且已有至少两个原表取值的状态补齐轮次轴。"""
    labels = list(_cycle_labels(axis, states.values()))
    levels = {level for _, level, _ in labels}
    if (len(levels) < 2 or len(levels) != len(states) or not levels.issubset(axis["levels"])
            or len({state["sample_batch_id"] for state, _, _ in labels}) != 1
            or len({template for _, _, template in labels}) != 1):
        return None
    key = _key(axis["name"])
    additions = {}
    for state, level, _ in labels:
        sample_id = state["sample_state_id"]
        value = {"value": level, "unit": None, "raw_text": state["reported_name"]}
        factors = samples[sample_id][1]
        if key in factors and not _same_parameter(factors[key], value, axis["name"]):
            return None
        additions[sample_id] = value
    for sample_id, value in additions.items():
        samples[sample_id][1][key] = value
    return labels[0][2]


def _experiment_condition_table(headers, rows, conditions, ignored, samples, passages, *, single_batch):
    """核对原表是由同一实验正文中的条件区分的观测序列。"""
    if len(rows) < 2 or not conditions or _divided_by_sample(passages):
        return False
    continuing = re.compile(
        r"连续(?:运行|测量|记录|观测|扫描)|继续(?:运行|测量|记录|观测)|逐(?:日|时|分钟)(?:测量|记录|观测)|"
        r"\b(?:continuously|repeatedly)\s+(?:run|operate|measure|record|monitor|sample)\w*|"
        r"\b(?:continuous operation|repeated measurements|continued operation)\b", re.I,
    )
    names = {name for labels, _ in samples.values() for name in labels if name}
    if any(
        _SAMPLE_AXIS_LABEL.search(name) or _key(name) in names
        for header in headers for name in header.names
    ) or any(not _note_heading(headers[column].names[-1]) for column in ignored):
        return False

    values = []
    for row in rows:
        levels = []
        for column in conditions:
            quantity = read_reported_quantity(row[column], headers[column].unit)
            if (_key(row[column]) in names or not quantity or quantity["kind"] != "scalar"
                    or "operator" in quantity):
                return False
            levels.append(quantity["value"])
        values.append(tuple(levels))
    # 连续观测可由原表的有序时间或循环轴证明，普通浓度、配比和样品编号不能代替它。
    if single_batch:
        for index, column in enumerate(conditions):
            heading = headers[column]
            levels = [row[index] for row in values]
            elapsed = re.search(r"(?:运行|累计|经过)(?:时间|天数|时长)|\b(?:elapsed time|time on stream)\b", heading.name, re.I)
            if (elapsed or _cycle_axis(heading, passages)) and all(a < b for a, b in zip(levels, levels[1:])):
                return True
    return any(continuing.search(passage) for passage in passages) and len(set(values)) == len(values) and any(
        len({row[index] for row in values}) > 1
        and any(mentions_reported_subject(passage, headers[column].names[-1]) for passage in passages)
        for index, column in enumerate(conditions)
    )


def _table_curves(
    bindings, series_sets, run, sources, ref, headers, grid, conditions, results,
    experiment_level, entity_id, curve_sources,
):
    """核对显式轴列绑定及曲线来源。"""
    curves = []
    target_ids = Counter(binding["series_set_id"] for binding in bindings)
    for binding in bindings:
        series_id = binding["series_set_id"]
        series = series_sets.get(series_id)
        x, y = binding["x_column"], binding["y_column"]
        if (
            target_ids[series_id] != 1 or curve_sources[series_id] != {ref}
            or series is None or series["run_id"] != run["run_id"]
            or x not in conditions or y not in results or len(series["series_members"]) != 1
        ):
            continue
        refs = set(series["evidence_ids"]) | set(series["x"].get("evidence_ids", [])) | set(
            series["y"].get("evidence_ids", [])
        )
        figure_label = series["source"].get("figure", "")
        figure = _exhibit_id(figure_label, "figure")
        if figure_label and figure is None or figure and not any(
            source_id in sources and sources[source_id]["origin"] == "figure"
            and _exhibit_id(sources[source_id]["location"], "figure") == figure
            for source_id in refs
        ):
            continue
        member = series["series_members"][0]
        bridge, bridge_ref = _curve_prose_link(binding, series, sources, ref, refs | set(run["evidence_ids"]))
        if bridge_ref:
            series["evidence_ids"] = list(dict.fromkeys([*series["evidence_ids"], ref, bridge_ref]))
            if series["source"]["data_availability"] != "reported_points":
                series["source"]["data_availability"] = "needs_review"
        elif ref not in refs or figure:
            continue
        if (
            entity_id is not None and member["entity_id"] not in (None, entity_id)
            or member["entity_id"] is not None and member["entity_id"] not in run["species_entity_ids"]
            or experiment_level and member["sample_state_id"] is not None
            or len(member.get("branches", [])) > 1
        ):
            continue
        figure_sources = _figure_sources(sources, refs, figure)
        figure_words = " ".join(_key(_cell(visible)) for source in figure_sources.values()
                                for visible in (source["quote"], source.get("figure_text", ""))
                                if not visible.lstrip().startswith(("![", "<img")))
        x_scale = _table_axis_scale(series["x"], x, headers, bridge, figure_sources, "x")
        y_scale = _table_axis_scale(series["y"], y, headers, bridge, figure_sources, "y")
        if x_scale and x_scale[1] and not _scaled_curve_result_matches(series["y"], y, headers):
            continue
        if series.get("axis_consistency_status") == "needs_review":
            figure_axis = series.get("x_axis_reported_in_figure")
            text_axis = series.get("x_axis_described_in_text_and_model")
            if (
                not x_scale or not x_scale[1] or not figure_axis or not text_axis
                or _table_axis_scale(figure_axis, x, headers, bridge, figure_sources, "x") != x_scale
                or not _raw_text_curve_axis(text_axis, x, headers, grid, sources, ref, run["evidence_ids"], figure)
            ):
                continue
        if (
            x_scale is not None and y_scale is not None
            and (not figure or all(
                sum(_unit_key(headers[candidate].unit) == _unit_key(headers[column].unit) for candidate in role) == 1
                or _key(axis["quantity"]).casefold() in (figure_words + " " + bridge).casefold()
                for axis, column, role in ((series["x"], x, conditions), (series["y"], y, results))
            ))
        ):
            curves.append((series, member, x, y, x_scale, y_scale, []))
    return curves


def _raw_text_curve_axis(axis, column, headers, grid, sources, table_ref, run_refs, figure):
    """正文括注的原值须与原表同轴格及所引正文中的量值一致。"""
    quantity = axis["quantity"] or ""
    if axis.get("unit") and _unit_key(axis["unit"]) != _unit_key(headers[column].unit):
        return False
    scaled = re.compile(rf"(?:[/×*]|\\times)\s*\(?\s*{_POWER_OF_TEN}(?!\d)")
    if any(scaled.search(axis.get(field) or "") for field in ("symbol", "expression", "loading_definition")):
        return False
    note = re.fullmatch(r"(.+?)\s*[(（]([^()（）]+)[)）]", quantity)
    if not note or _key(quantity) == _key(headers[column].name):
        return _table_axis_scale(axis, column, headers, "", {}, "x") == (1, None)

    label = note[1].strip()
    if _table_axis_scale({**axis, "quantity": label}, column, headers, "", {}, "x") != (1, None):
        return False
    parts = [part.strip() for part in re.split(r"[,，、;；]", note[2])]
    source_value = (
        r"(?:原(?:始|表)?(?:值|数值|读数|数据)|实测(?:值|数据)|未(?:经)?(?:缩放|换算|转换)|"
        r"(?:raw|original|unscaled|unconverted)(?:\s+(?:values?|readings?|data))?)"
    )
    if re.fullmatch(source_value, parts[0], re.I):
        parts = parts[1:]

    table = sources[table_ref]
    example = None
    if parts:
        citation, *aside = parts
        exhibit = _EXHIBITS["table"].search(citation)
        reference = r"(?:如|例如|见|参见|见于|见下|see|cf\.?|from|e\.g\.\s*(?:in)?|(?:as\s+)?in)?\s*"
        if (
            not exhibit or exhibit[1].casefold() != _table_number(table)
            or not re.fullmatch(reference, citation[:exhibit.start()], re.I)
        ):
            return False
        raw = re.sub(r"^\s*(?:[中内]的?|[:：]|\b(?:at|of)\b)?\s*", "", citation[exhibit.end():])
        example = read_reported_quantity(raw)
        if not example or example["kind"] != "scalar" or "operator" in example or example["unit_raw"]:
            return False
        for remark in aside:
            reported = re.sub(
                r"^(?:对应(?:于)?|见于|见|参见|如|(?:shown|plotted)\s+in\b|see\b)\s*", "", remark, flags=re.I,
            )
            if not _EXHIBITS["figure"].match(reported) or _exhibit_id(reported, "figure") != figure:
                return False

    values = set()
    for row in range(grid.header_rows, len(grid.rows)):
        if not _unmerged_cell(grid, row, column):
            continue
        left, right = grid.rows[row][column]
        cell = read_reported_quantity(_cell(table["quote"][left:right]))
        if cell and cell["kind"] == "scalar" and "operator" not in cell and not cell["unit_raw"]:
            if example is None or cell["value"] == example["value"]:
                values.add(cell["value"])
    if not values:
        return False
    for ref in axis.get("evidence_ids", []):
        if ref not in run_refs or not (source := sources.get(ref)) or source["origin"] != "text":
            continue
        for span in source_value_spans(source):
            value = read_reported_quantity(span["raw_text"])
            if (
                value and value["kind"] == "scalar" and "operator" not in value and not value["unit_raw"]
                and value["value"] in values and audit_prose_value(
                    source, metric=label, quote=span["sentence"], value_span_id=span["value_span_id"],
                )
            ):
                return True
    return False


def _curve_prose_link(binding, series, sources, table_ref, allowed):
    """找出实验原文中同时指向这一图和这一表的单一段落。"""
    figure = _exhibit_id(series["source"].get("figure", ""), "figure")
    table = _table_number(sources[table_ref])
    if not figure or not table:
        return "", None
    for ref in dict.fromkeys([*binding.get("evidence_ids", []), *sorted(allowed)]):
        source = sources.get(ref)
        if ref not in allowed or source is None or source["origin"] not in {"text", "figure"}:
            continue
        for paragraph in re.split(r"\n\s*\n", unicodedata.normalize("NFKC", source["quote"]).casefold()):
            if (
                _exhibit_id(paragraph, "figure") == figure and _exhibit_id(paragraph, "table") == table
            ):
                return _key(paragraph), ref
    return "", None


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


def _figure_sources(sources, refs, figure):
    """取得当前原图及其同编号的图注出处。"""
    return {
        ref: source for ref in sorted(refs) if (source := sources.get(ref)) and source["origin"] == "figure"
        and figure is not None and _exhibit_id(source["location"], "figure") == figure
    }


def _scaled_curve_result_matches(axis, column, headers):
    """倍率对齐时独立核对纵轴量名，接受同指标的去除率与降幅。"""
    name = _key(axis["quantity"] or "")
    if _axis_matches_column(name, _unit_key(headers[column].unit), column, headers, ""):
        return True
    spellings = (name, _key(headers[column].name))
    suffix = re.compile(r"(?:去除率|降幅|removalrate|reductionrate)$", re.I)
    if not all(suffix.search(label) for label in spellings):
        return False
    return suffix.sub("", spellings[0]) == suffix.sub("", spellings[1]) != ""


def _table_axis_scale(axis, column, headers, bridge, figure_sources, direction):
    """核对轴名与单位，缩放从同一图的轴标注取得。"""
    quantity = axis["quantity"] or ""
    raw = axis.get("unit_raw") or ""
    base, separator, power_unit = quantity.rpartition("/")
    if separator and re.fullmatch(_POWER_OF_TEN, power_unit.strip()):
        if raw and _key(raw) not in {_key(quantity), _key(power_unit)}:
            return None
        quantity, raw = base, quantity
    name = _key(quantity)
    label, separator, suffix = raw.partition("/")
    explicit_label = bool(separator and _key(label) == name)
    unit = suffix.strip() if explicit_label else axis["unit"] if not raw or _key(raw) == name else raw
    if not unit or not re.fullmatch(_POWER_OF_TEN, unit):
        if explicit_label and axis["unit"] and _unit_key(axis["unit"]) != _unit_key(unit):
            return None
        return (1, None) if _axis_matches_column(name, _unit_key(unit), column, headers, bridge) else None
    if not name or _unit_key(headers[column].unit) or not _axis_matches_column(name, "", column, headers, ""):
        return None

    power = _ten_exponent(unit)
    if axis["unit"] and (not re.fullmatch(_POWER_OF_TEN, axis["unit"]) or _ten_exponent(axis["unit"]) != power):
        return None
    heading = r"横坐标|横轴|\bx\s*轴|\bx[-\s]?axis\b" if direction == "x" else r"纵坐标|纵轴|\by\s*轴|\by[-\s]?axis\b"
    notation = re.compile(rf"/\s*({_POWER_OF_TEN})(?=\s*(?:$|[、。，,;；)\]」』”\"*`：:]))")
    reported = {}
    for ref, source in figure_sources.items():
        lines = [*source.get("figure_text", "").splitlines(), *source.get("figure_analysis", "").splitlines()]
        for line in lines:
            direction_label = re.search(heading, line, re.I)
            if not direction_label:
                continue
            axis_text = re.split(r"[:：]", line[direction_label.end():], maxsplit=1)[-1].lstrip(" *`：:")
            axis_text = re.sub(r"^(?:标注为|标为|labelled\s+as\b|labeled\s+as\b)\s*", "", axis_text, flags=re.I)
            for match in notation.finditer(axis_text):
                axis_name = axis_text[:match.start()].strip(" *`「『“\"'")
                if _key(axis_name) == name:
                    reported.setdefault(_ten_exponent(match[1]), ref)
    if reported.keys() == {power}:
        return 10 ** power, reported[power]
    return None


def _ten_exponent(unit):
    """读取已确认的十进制指数表示。"""
    exponent = _key(unit)[2:]
    return int(exponent)


def _axis_matches_column(name, unit, column, headers, bridge):
    """先核对原名或括注，再核对相连图表中可唯一对应的量。"""
    if not name or _unit_key(headers[column].unit) != unit:
        return False
    exact = [index for index, header in enumerate(headers) if _key(header.name) == name]
    if exact:
        return exact == [column]
    aliases = re.findall(r"\(([^()]+)\)", name)
    parentheticals = [
        index for index, header in enumerate(headers)
        if _key(header.name) in aliases or name in re.findall(r"\(([^()]+)\)", _key(header.name))
    ]
    if parentheticals:
        return parentheticals == [column]
    compatible = [index for index, header in enumerate(headers) if _unit_key(header.unit) == unit]
    heading = _key(headers[column].name)
    shared = "".join(left for left, _ in takewhile(lambda pair: pair[0] == pair[1], zip(name, heading)))
    return bool(
        len(shared) > 1 and compatible == [column] and shared.casefold() in bridge
        and not (name.casefold() in bridge and heading.casefold() in bridge)
    )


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


def _add_composite_row_conditions(labels, rows, grid, column, name):
    """从复合行名取出明示的量值，保留余下的原文指标。"""
    for index in range(grid.header_rows, len(rows)):
        if index in labels or not _unmerged_cell(grid, index, column):
            continue
        text = rows[index][column]
        for boundary in reversed(list(re.finditer(r"\s+(?=\S)", text))):
            value = read_reported_quantity(text[:boundary.start()])
            if (value and value["kind"] == "scalar" and value["unit_raw"] and "operator" not in value
                    and is_reported_unit(value["unit_raw"])):
                labels[index] = None, column, text[boundary.end():], (name, value)
                break


def _named_sample_rows(rows, column, samples, selected, bindings, labels, sources, ref):
    """用唯一原行名称核实状态，空白续行必须有模型明示的同一标签。"""
    table = sources[ref]
    notes = defaultdict(list)
    for key, source in sources.items():
        if (source["origin"] != "text" or source["page"] != table["page"]
                or not 0 <= source["start_char"] - table["end_char"] <= 4):
            continue
        for line in source["quote"].splitlines():
            if match := re.fullmatch(r"\s*\^([a-z])\s+(.+)", line):
                notes[match[1]].append((key, match[2]))

    conditions = {}
    previous, previous_name = None, ""
    for row, cells in enumerate(rows):
        raw = cells[column]
        if row not in selected or all(cell in _EMPTY for cell in cells):
            previous = None
            continue
        if not raw:
            labels.pop(row, None)
            declared = bindings.get(row, [])
            if previous is None or len(declared) != 1:
                previous = None
                continue
            state = labels[previous][0]
            label = _key(declared[0]["label"])
            if (declared[0].get("sample_state_id") not in {None, state}
                    or label not in {_key(previous_name), _key(rows[previous][column])}):
                previous = None
                continue
            labels[row] = labels[previous]
            if previous in conditions:
                conditions[row] = conditions[previous]
            continue
        previous = None
        name = raw
        note = None
        if marked := re.fullmatch(r"(.+?)\s*\^([a-z])", raw):
            if len(notes[marked[2]]) != 1:
                continue
            key, line = notes[marked[2]][0]
            clause = re.fullmatch(r"At (?:the )?(.+?) of (.+?)[.。]?", line, re.I)
            if (not clause or not (value := read_reported_quantity(clause[2]))
                    or not value["unit_raw"] or not is_reported_unit(value["unit_raw"])):
                continue
            name, note = marked[1], (key, clause[1], value)
        matches = [state for state, (names, _) in samples.items() if _key(name) in names]
        if len(matches) != 1:
            continue
        if row in bindings and (
            len(bindings[row]) != 1 or bindings[row][0].get("sample_state_id") not in {None, matches[0]}
            or _key(bindings[row][0]["label"]) not in {_key(name), _key(raw)}
        ):
            continue
        labels[row] = matches[0], column, "", None
        previous = row
        previous_name = name
        if note:
            conditions[row] = note
    return conditions


def _row_contexts(bindings, rows, grid, headers, metric, sample, conditions, ignored, states, batches, sample_names):
    """从原行标签分离经样品目录证实的状态和剩余量名。"""
    checked, explicit_conditions = {}, defaultdict(dict)
    label_columns = [metric] if metric is not None else [sample] if sample is not None else [*conditions, *ignored]
    for row, declared in bindings.items():
        if len(declared) != 1 or declared[0].get("sample_state_id") not in states:
            continue
        binding = declared[0]
        target = binding["sample_state_id"]
        label = _key(binding["label"])
        candidates = []
        for column in label_columns:
            span = grid.cell_span(row, column)
            raw = rows[row][column]
            if span is None or grid.origins[row][column][1] != column or not raw:
                continue
            for end in [len(raw), *(match.start() for match in re.finditer(r"\s+(?=\S)", raw))]:
                literal, remainder = raw[:end], raw[end:].strip()
                if label not in {_key(raw), _key(literal)} or not literal:
                    continue
                unit = headers[column].unit if column in conditions and not remainder else None
                quantity = read_reported_quantity(literal, unit)
                if quantity and remainder and quantity["kind"] == "scalar" and "operator" not in quantity:
                    explicit_conditions[row][column, _key(remainder)] = (remainder, quantity)
                matches = {}
                for sample_id, state in states.items():
                    batch = batches[state["sample_batch_id"]]
                    factors = {**batch["factor_assignments"], **state.get("state_factors", {})}
                    if column in conditions and not remainder:
                        name = headers[column].name
                        factor = sample_names[sample_id][1].get(_key(name))
                        if quantity and factor and _same_parameter(factor, quantity, name):
                            matches[sample_id] = None
                            continue
                    matching = [
                        name for name, value in factors.items() if quantity and _same_parameter(value, quantity, name)
                    ]
                    if len(matching) == 1:
                        matches[sample_id] = (matching[0], quantity)
                    elif not matching and _key(literal) in _state_labels(state):
                        matches[sample_id] = None
                if list(matches) == [target]:
                    candidates.append((target, column, remainder, matches[target]))
        if len(candidates) == 1:
            checked[row] = candidates[0]

    axes = defaultdict(set)
    for _, column, _, factor in checked.values():
        if factor:
            name, quantity = factor
            axes[column, _unit_key(quantity["unit_raw"])].add(name)
    for row in explicit_conditions.keys() - checked.keys():
        options = []
        for (column, _), (remainder, quantity) in explicit_conditions[row].items():
            names = axes[column, _unit_key(quantity["unit_raw"])]
            if len(names) == 1:
                options.append((None, column, remainder, (next(iter(names)), quantity)))
        if len(options) == 1:
            checked[row] = options[0]
    return checked


def _row_comparisons(comparison_rows, labels, rows, grid, results, headers):
    """定位唯一比较基准，逐列保留实际可核对的变化。"""
    compared = {}
    measured = {row: label for row, label in labels.items() if row not in comparison_rows}
    for row in sorted(comparison_rows):
        sample_id, _, _, factor = labels[row]
        subjects = [
            index for index, item in measured.items() if index < row and (
                sample_id is not None and item[0] == sample_id
                or factor is not None and item[3] is not None and _key(factor[0]) == _key(item[3][0])
                and _same_parameter(factor[1], item[3][1], factor[0])
            )
        ]
        if len(subjects) != 1:
            continue
        subject = subjects[0]
        scores = {
            index: sum(
                _relative_change_matches(rows, grid, headers, labels, column, row, subject, index) for column in results
            )
            for index, item in measured.items()
            if index < subject and item[2] == measured[subject][2]
        }
        strongest = max(scores.values(), default=0)
        matching = [index for index, score in scores.items() if score == strongest]
        if strongest and len(matching) == 1:
            compared[row] = subject, matching[0]
    return compared


def _relative_change_matches(rows, grid, headers, labels, column, change, subject, baseline):
    """用三行同列的报告精度核对原表变化率。"""
    positions = change, subject, baseline
    if not all(_unmerged_cell(grid, index, column) for index in positions):
        return False
    reported, current, prior = (_printed_interval(rows[index][column]) for index in positions)
    if reported is None or current is None or prior is None:
        return False
    lo, hi, _ = reported
    units = []
    for index in positions:
        row_unit = _metric_heading(labels[index][2])[1]
        quantity = read_reported_quantity(rows[index][column], headers[column].unit, row_unit)
        if not quantity:
            return False
        units.append(_unit_key(quantity["unit_raw"]))
    if units[0] != "%" or units[1] != units[2] or prior[0] <= 0 <= prior[1]:
        return False
    try:
        possible = [(amount / base - 1) * 100 for amount in current[:2] for base in prior[:2]]
    except DecimalException:
        return False
    return lo <= max(possible) and hi >= min(possible)


def _printed_interval(raw):
    """将明确标量的末位精度转成可核对的舍入范围。"""
    match = _QUANTITY.fullmatch(raw)
    if not match or match[1] or match[3]:
        return None
    try:
        value = Decimal("".join(match[2].replace("−", "-").split()))
        half = Decimal(5).scaleb(value.as_tuple().exponent - 1)
        return value - half, value + half, match[4]
    except DecimalException:
        return None


def _unmerged_cell(grid, row, column):
    """只有单独原格可以核对一个测量或比较值。"""
    origin = (row, column)
    return (
        grid.origins[row][column] == origin
        and (column + 1 == len(grid.origins[row]) or grid.origins[row][column + 1] != origin)
        and (row + 1 == len(grid.origins) or grid.origins[row + 1][column] != origin)
    )


def _result_identity(header, metric, basis, result_count, column_states, comparison_column, row_states, comparison_row):
    """保留原行指标、同组子列和比较结果各自的计量口径。"""
    if not metric:
        return header.name, None
    if comparison_column:
        return f"{metric} {header.name}", basis
    if row_states:
        if len(header.names) > 1:
            return (f"{metric} 变化率" if comparison_row else metric), " | ".join(header.names[1:])
        return (f"{header.name} 变化率" if comparison_row else header.name), basis
    if column_states or result_count == 1:
        return metric, basis
    return metric, f"{basis}（{header.name}）" if basis else header.name


def _row_matches_state(factors, conditions):
    """拒绝同行条件与已登记样品变量冲突的结果。"""
    return all(
        _same_parameter(factors[key], value, name)
        for name, value in conditions.items() if (key := _key(name)) in factors
    )


def reviewed_column_state(review, mapping, registry, source):
    """按原表列位置和登记状态核对复核关系，允许纠正首轮样品编号。"""
    column, state = review["column"], review["sample_state_id"]
    bindings = mapping.get("column_states", ())
    if (column not in mapping["result_columns"] or column in mapping.get("_axes", {})
            or column in mapping["condition_columns"] or mapping.get("sample_scope") == "experiment"
            or sum(item["column"] == column for item in bindings) != 1):
        return False
    text = source["quote"]
    grid = table_grid(text, 0, len(text))
    headers = _table_headers(text, grid) if grid and grid.rows else []
    if column >= len(headers) or not headers[column].names or headers[column].unit_conflict:
        return False
    heading = headers[column].names[-1]
    label = _key(heading)
    if (not label or not review["reason"].strip()
            or review["header"].strip() not in (heading.strip(), headers[column].pieces[-1].strip())):
        return False
    term = _key(review["state_label"])
    identified = {item["sample_state_id"] for item in registry if label in _state_labels(item)}
    registered = {item["sample_state_id"] for item in registry}
    if not term or state not in registered or identified and state not in identified:
        return False
    header_value = read_reported_quantity(heading)
    state_value = read_reported_quantity(review["state_label"])
    if header_value and state_value and not _same_parameter(header_value, state_value):
        return False
    return True


def _state_labels(state):
    """保留登记名称及其原文括注中的可辨别名称。"""
    return {
        _key(name) for label in (state["reported_name"], state.get("state"), *state.get("source_aliases", ())) if label
        for name in [
            label, *re.split(r"[()（）]", label),
            *(part for phrase in re.findall(r"[(（]([^()（）]+)[)）]", label) for part in re.split(r"[,，、]", phrase)),
        ] if name.strip()
    }


def _sample_factors(states, batches, columns, ref, mentions):
    """将目录因素对应到唯一原文表头，登记可核对的序次。"""
    samples = {}
    unclear_ordinal = False
    leaves = Counter(_key(column.names[-1]) for column in columns)
    for sample_id, state in states.items():
        batch = batches[state["sample_batch_id"]]
        labels = _state_labels(state) | {_key(batch["reported_name"])}
        known = {
            _key(name): value for factors in (batch["factor_assignments"], state.get("state_factors", {}))
            for name, value in factors.items()
        }
        factors = {}
        for column in columns:
            name, leaf = _key(column.name), _key(column.names[-1])
            if factor := known.get(name) or (known.get(leaf) if leaves[leaf] == 1 else None):
                factors[name] = factor
                continue
            if ref not in state["evidence_ids"] and len(states) != 1:
                continue
            label = " ".join(filter(None, (state["reported_name"], state.get("state"))))
            if _cycle_axis(column, mentions) or leaf.endswith("次数") and leaf[:-2] and leaf[:-2] in _key(label):
                ordinals = re.findall(r"第\s*([1-9]\d{0,8})\s*(?:次|轮|周期)", label)
                ordinals += re.findall(r"\bcycle\s*(?:no\.?\s*)?(\d{1,9})\b", label, re.I)
                ordinals += re.findall(r"\b(\d{1,9})(?:st|nd|rd|th)\s+cycle\b", label, re.I)
                if re.search(r"(?:第\s*一|首)(?:次|轮|周期)|\bfirst cycle\b", label, re.I):
                    ordinals.append("1")
                if len(set(ordinals)) == 1:
                    factors[name] = {"value": int(ordinals[0]), "unit": None, "raw_text": label}
                elif len(states) == 1 and re.search(r"第.+?(?:次|轮|周期)|首轮|末轮|\bcycles?\b", label, re.I):
                    unclear_ordinal = True
        samples[sample_id] = labels, factors
    return samples, unclear_ordinal


def _condition_state(column, conditions, headers, samples, values, record, run, states, ref, row, *,
                     suffix, cycle_template):
    """按已证实的状态轴解析原行取值，登记同批次的新取值。"""
    if column not in conditions:
        return None
    name = headers[column].name
    key = _key(name)
    if name not in values:
        return None
    value = values[name]
    matching = [
        sample_id for sample_id, (_, factors) in samples.items()
        if key in factors and _same_parameter(factors[key], value, name)
    ]
    if matching:
        return matching[0] if len(matching) == 1 else None
    batch_ids = {states[sample_id]["sample_batch_id"] for sample_id, (_, factors) in samples.items() if key in factors}
    if (
        len(batch_ids) != 1 or not _has_state_axis(samples, key)
        or value.get("kind") not in (None, "scalar") or "operator" in value
    ):
        return None
    sample_id = f"state:table:{ref}:{row}{suffix}"
    label = f'{name} {value["raw_text"]}'
    if cycle_template:
        prefix, suffix_text = cycle_template
        label = f'{prefix}{int(value["value"])}{suffix_text}'
        if any(_key(label) in _state_labels(item) for item in record["sample_states"]):
            return None
    elif _cycle_axis(headers[column], []) or name.endswith("次数"):
        return None
    if any(item["sample_state_id"] == sample_id for item in record["sample_states"]):
        return None
    state = {
        "sample_state_id": sample_id, "sample_batch_id": batch_ids.pop(),
        "reported_name": label, "evidence_ids": [ref],
        "state_factors": {name: {"raw_text": value["raw_text"], "value": value["value"],
                                 "unit": value.get("unit", value.get("unit_raw"))}},
    }
    record["sample_states"].append(state)
    run["sample_state_ids"].append(sample_id)
    states[sample_id] = state
    samples[sample_id] = {_key(label)}, {key: value}
    return sample_id


def _has_state_axis(samples, column=None):
    """识别同一列确实记录了多个状态的不同取值。"""
    by_column = defaultdict(list)
    for _, factors in samples.values():
        for name, value in factors.items():
            if column is not None and name != column:
                continue
            prior = by_column[name]
            if prior and not _same_parameter(prior[0], value, name):
                return True
            prior.append(value)
    return False


def _sample_for_row(samples, conditions, name):
    """依据原表样品列或登记因素找到唯一状态。"""
    if not samples:
        return None, name is None
    conditions = {_key(key): value for key, value in conditions.items()}
    matches = []
    for sample_id, (labels, factors) in samples.items():
        if name is not None and _key(name) not in labels:
            continue
        if (name is not None or factors or len(samples) == 1) and all(
            key in conditions and _same_parameter(value, conditions[key], key) for key, value in factors.items()
        ):
            matches.append(sample_id)
    if len(matches) != 1:
        return None, False
    selected = matches[0]
    if name is None and any(not factors for ref, (_, factors) in samples.items() if ref != selected):
        return None, False
    return selected, True


def _same_parameter(left, right, name=""):
    """比较登记因素和同行取值，严守单位及原文限制。"""
    left_unit = _unit_key(left.get("unit", left.get("unit_raw")))
    right_unit = _unit_key(right.get("unit", right.get("unit_raw")))
    units = {left_unit, right_unit}
    if len(units) > 1:
        ordinal = _key(name).endswith("次数") or re.search(r"轮次|周期数|\bcycles?\b", name, re.I)
        if not ordinal or units != {"次", ""}:
            return False
    if type(left.get("value")) in (int, float) and type(right.get("value")) in (int, float):
        return left["value"] == right["value"] and left.get("operator") == right.get("operator")
    if "minimum" in left and "minimum" in right:
        return all(left.get(field) == right.get(field) for field in ("minimum", "maximum", "operator"))
    return _key(left["raw_text"]) == _key(right["raw_text"])


def read_reported_quantity(raw, *declared_units):
    """从已核对原值读取完整标量或范围及其单位。"""
    if len(raw) > 128:
        return None
    match = _QUANTITY.fullmatch(raw)
    if match is None:
        return None
    operator, low, high, cell_unit = match.groups()
    units = [unit for unit in (cell_unit, *declared_units) if unit]
    if len({_unit_key(unit) for unit in units}) > 1:
        return None
    try:
        decimals = [Decimal("".join(value.replace("−", "-").split())) for value in (low, high) if value is not None]
    except (InvalidOperation, ValueError):
        return None
    approximations = [float(value) for value in decimals]
    if any(not math.isfinite(number) or number == 0 and original != 0
           for number, original in zip(approximations, decimals, strict=True)):
        return None
    if high is not None and (operator or decimals[0] > decimals[1]):
        return None
    numbers = [int(value) if value == value.to_integral_value() else number
               for value, number in zip(decimals, approximations, strict=True)]
    common = {"raw_text": raw, "unit_raw": units[0] if units else None}
    if high is not None:
        return {"kind": "range", "minimum": numbers[0], "maximum": numbers[1], **common}
    if operator:
        common["operator"] = operator
    return {"kind": "scalar", "value": numbers[0], **common}


def _read_row_condition(raw, unit):
    """保留同行条件原格，多个有单位量值以同一文字条件保存。"""
    if quantity := read_reported_quantity(raw, unit):
        return quantity
    if unit is not None:
        return None
    if _NUMERIC_CELL.match(raw):
        spans = source_value_spans({"origin": "text", "quote": raw})
        if (
            len(spans) < 2 or spans[0]["start"] != 0 or spans[-1]["end"] != len(raw)
            or not all((value := read_reported_quantity(item["raw_text"])) and value["unit_raw"] for item in spans)
            or not all(
                re.fullmatch(r"\s*(?:[,;、]\s*(?:and\b)?|and\b|和|及|与)\s*", raw[left["end"]:right["start"]], re.I)
                for left, right in zip(spans, spans[1:])
            )
        ):
            return None
    return {"raw_text": raw, "value": raw, "unit": None}


def _heading(text):
    """识别斜线、末尾括注及紧贴指标的百分号，保留物质名和价态。"""
    if match := re.fullmatch(r"(.+?)\s*/\s*([%％])\s*(\((?:daf|ad|d|dry basis)\))", text, re.I):
        return f"{match[1]} {match[3]}", match[2]
    if match := _HEADING.fullmatch(text):
        name, bracket, plain = match.groups()
        return name.strip(), bracket or plain
    if match := re.fullmatch(r"(.+?)\s*[（(]\s*([^()（）]+?)\s*[）)]", text):
        if re.search(r"\bseparation\b|分离", match[1], re.I) and match[2] in {"S", "μ"}:
            return text, None
        if is_reported_unit(match[2]) and not (
            match[2] == "V" and re.fullmatch(r"[A-Z][a-z]?\(V\)", text)
        ):
            return match[1].strip(), match[2]
    if match := re.fullmatch(r"(.+?)\s*([%％‰])", text):
        return match[1].strip(), match[2]
    return text, None


def _metric_heading(text):
    """保留与指标单位一起写在同一格的分组限定词。"""
    if match := re.fullmatch(r"(.+?)\s*/\s*([%％‰])\s+(\S.*)", text):
        name, unit, qualifier = match.groups()
        return name.strip(), unit, qualifier
    return (*_heading(text), None)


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


def _note_heading(name):
    """识别明确标记为注释或索引的原表列。"""
    return _reference_heading(name) or _key(name).casefold() in {
        "注", "注释", "备注", "说明", "序号", "编号", "注脚",
        "note", "notes", "remark", "remarks", "footnote", "index", "no.",
    }


def _reference_heading(name):
    """识别用于标记原结果出处的参考来源列。"""
    return _key(name).casefold().rstrip(".") in {
        "ref", "refs", "reference", "references", "citation", "citations", "datasource",
        "文献", "参考文献", "引用", "出处", "数据来源",
    }


def _table_gap(ref, reason, run_id=None):
    """登记需要重新登记或补读整表的技术诊断。"""
    gap = {"evidence_id": ref, "reason": reason, "manual": False}
    if run_id:
        gap["run_id"] = run_id
    return gap


def _cell_gap(ref, run_id, row, column, metric, raw, reason, role, *, manual=False):
    """保留待确认格的原值和稳定行列坐标。"""
    return {
        "evidence_id": ref, **({"run_id": run_id} if run_id else {}), "row": row, "column": column, "metric": metric,
        "raw_value": raw, "reason": reason, "role": role,
        "manual": manual or role in {"result", "curve"} and bool(_NUMERIC_CELL.match(raw)),
    }


def _issue(ref, message, run_id=None):
    """登记可直接回看整表的校对项。"""
    return {
        "issue_id": f"issue:table:{uuid4().hex}", "issue_type": "table_mapping_review", "severity": "warning",
        "message": message, "record_ids": [run_id or ref], "evidence_ids": [ref],
    }
