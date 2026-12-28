"""将逐字段的原文核对结果写入规范论文记录。"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from html import unescape

from yuxi.knowledge.adsorption_contract import REGISTRIES, Notice, field_pointer
from yuxi.knowledge.adsorption_review import Measurement
from yuxi.knowledge.paper_grounding import (
    is_reported_unit,
    reported_field_quantity_matches,
    same_reported_unit,
    source_value_spans,
)
from yuxi.knowledge.paper_observation_merge import grounded_observation_members
from yuxi.knowledge.structure_tables import table_grid
from yuxi.knowledge.table_observations import read_reported_quantity

SERIES_AXES = ("x", "y", "x_axis_reported_in_figure", "x_axis_described_in_text_and_model")

_INTERNAL = {
    "evidence_ids", "field_evidence", "field_sources", "source_cell", "source_text", "source_aliases",
    "fit_result", "data_points", "_review", "_member_index", "_cell_submissions", "_submission_key",
}
_QUANTITY_KEYS = {"raw_text", "kind", "value", "unit_raw", "unit", "minimum", "maximum", "operator", "normalized_value",
                  "unit_canonical"}
_CONTEXT_FIELDS = {"conditions", "factor_assignments", "result_details", "parameter_definitions",
                   "model_parameters", "fit_quality_summary", "calculation_settings"}
_SCOPED_MEMBERS = {"operations", "results"}
_OBSERVATION_LABELS = {
    "temperature": ("temperature", "温度"), "pressure": ("pressure", "压力"),
    "loading": ("loading", "uptake", "吸附量", "负载量"), "selectivity": ("selectivity", "选择性"),
    "loading_domain": ("loading", "uptake", "吸附量"),
    "position": ("position", "binding energy", "结合能", "峰位"),
    "binding_energy_eV": ("binding energy", "结合能"), "uncertainty_eV": ("uncertainty", "±", "不确定度"),
    "signed_value_from_figure": ("binding energy", "结合能"),
    "magnitude_reported_in_prose": ("binding energy", "结合能"),
    "interaction_distance_from_figure": ("interaction distance", "相互作用距离"),
    "isotherm_shape_class_reported": ("isotherm", "isotherms", "等温线"),
    "hysteresis_class_reported": ("hysteresis", "滞后"), "hysteresis_size_qualifier": ("hysteresis", "滞后"),
    "pore_structure_interpretation": ("pore", "pores", "micropores", "mesopores", "macropores", "孔"),
    "peak_name": (), "assignment": (),
}


def bind_paper_field_evidence(record: dict, sources: dict, measurements: dict[str, list[Measurement]]) -> list[Notice]:
    """按已核实的原格、引文和记录成员生成独立的字段出处。"""
    evidence = {item["evidence_id"]: item for item in record["evidence"]}
    names = {item[field]: item.get("reported_name") or item.get("reported_family_name") or item.get("route_name")
             for collection, field in REGISTRIES.items() for item in record[collection]}
    excerpts, tables, derived, notices = {}, {}, {}, []

    def excerpt(ref, start, end):
        """从本次 Markdown 来源裁剪字面摘录并复用同一范围。"""
        original = sources[ref]
        if (start, end) == (0, len(original["quote"])) or original["origin"] == "formula":
            return ref
        key = ref, start, end
        if key not in excerpts:
            excerpt_id = f"ev:field-{len(excerpts) + 1}"
            quote = original["quote"][start:end]
            first = original.get("line_start", 1) + original["quote"].count("\n", 0, start)
            last = first + quote.count("\n")
            location = f"Markdown lines {first}-{last}"
            sources[excerpt_id] = {**original, "quote": quote, "location": location,
                                   "line_start": first, "line_end": last,
                                   "start_char": original.get("start_char", 0) + start,
                                   "end_char": original.get("start_char", 0) + end}
            record["evidence"].append({**evidence[ref], "evidence_id": excerpt_id, "quote_raw": quote, "location": location})
            excerpts[key] = excerpt_id
        return excerpts[key]

    def bind(item, collection, owner, proofs=()):
        """在一个独立成员的路径内校验出处，并保留可回查的未确认明细。"""
        links = item.pop("field_evidence", {})
        refs = item.get("evidence_ids", [])
        hints = defaultdict(list)
        for hint in item.pop("field_sources", []):
            hints[hint["path"]].append(hint)
        exact_rows = defaultdict(set)
        for ref, position in links.get("/reported_name", {}).get("table_cells", {}).items():
            exact_rows[ref].add(position[0])
        for field, (_, raw, cells, checked_refs) in zip((name for name in ("value", "result") if name in item), proofs):
            qualified = []
            anchor = item.get("source_text") or item.get("_review", {})
            if field == "result" and "value" in item:
                anchor = {}
            for ref, position in cells.items():
                exact_rows[ref].add(position[0])
            if field_pointer(field) in links:
                continue
            if cells:
                qualified = list(cells)
            elif anchor and (field == "result" or anchor.get("_excerpt")) and len(checked_refs) > 1:
                qualified = list(checked_refs)
            elif anchor:
                ref = anchor["evidence_id"]
                text = sources[ref]["quote"]
                quote = raw.strip() if field == "result" and raw.strip() in text else anchor["quote"].strip()
                if quote and text.count(quote) == 1:
                    start = text.index(quote)
                    qualified = [excerpt(ref, start, start + len(quote))]
                else:
                    qualified = [ref]
            else:
                for ref in checked_refs:
                    text = sources[ref]["quote"]
                    span = _statement_span(text, [raw], "")
                    qualified.append(excerpt(ref, *span) if span else ref)
            if qualified:
                binding = {"evidence_ids": qualified}
                if cells:
                    binding["table_cells"] = {ref: list(position) for ref, position in cells.items()}
                elif anchor.get("_direct_label") and sources[anchor["evidence_id"]]["origin"] == "figure":
                    binding["source_type"] = "figure_analysis"
                links[field_pointer(field)] = binding
                links.setdefault("/metric_id", binding)
                if anchor and field == "value" and item["value"]["kind"] == "scalar":
                    verified = item["value"]
                    position = item.get("position")
                    if (position and position.get("value") == verified["value"]
                            and position["raw_text"] == verified["raw_text"] and same_reported_unit(
                                position.get("unit", position.get("unit_raw")), verified["unit_raw"],
                            )):
                        links.setdefault("/position", binding)
                    if verified["unit_raw"] == "eV" and "binding energy" in anchor.get("metric", item["metric_id"]).casefold():
                        for key, part in (("binding_energy_eV", "value"), ("uncertainty_eV", "uncertainty")):
                            if key in item and item[key] == verified.get(part):
                                links[field_pointer(key)] = binding

        for parts, value, scoped_refs in _rows(item, (), refs):
            path = field_pointer(*parts)
            if path in links:
                continue
            if isinstance(value, dict) and id(value) in derived:
                links[path] = derived[id(value)]
                continue
            name = parts[-1]
            axis = item[parts[0]] if collection == "series_sets" and parts[0] in SERIES_AXES else None
            specialized = len(parts) == 1 and collection == "observations" and name in _OBSERVATION_LABELS
            quantity = _field_quantity(name, value)
            literals = _literals(name, quantity, names)
            if not literals:
                continue
            contextual = any(part in _CONTEXT_FIELDS for part in parts[:-1])
            labels = _OBSERVATION_LABELS[name] if specialized else (
                (name,) if contextual or isinstance(value, (int, float, dict)) else ()
            )
            if specialized and (peak := item.get("peak_name")) and name in {"position", "binding_energy_eV", "assignment"}:
                labels = (*labels, peak)
            origin = "figure" if name.endswith("_from_figure") else "text" if name.endswith("_in_prose") else None
            if origin:
                scoped_refs = [ref for ref in scoped_refs if sources[ref]["origin"] == origin]
            located = []
            for hint in hints[path]:
                ref = hint["evidence_id"]
                # 曲线的字段路径及引用范围已按子实验核过，轴提示可单独给出做法引文。
                if not axis and ref not in scoped_refs:
                    continue
                text, quote = sources[ref]["quote"], hint["quote"].strip()
                if "row" in hint:
                    if ref not in tables:
                        tables[ref] = table_grid(text, 0, len(text))
                    grid = tables[ref]
                    pos = hint["row"], hint["column"]
                    if not grid or not 0 <= pos[0] < len(grid.rows) or not 0 <= pos[1] < len(grid.rows[pos[0]]):
                        continue
                    cell = text[slice(*grid.rows[pos[0]][pos[1]])]
                    if quote and _contains(cell, quote) and (not axis or
                            _axis_support(cell, axis, name) and _axis_support(quote, axis, name)):
                        located.append((ref, pos))
                elif quote and text.count(quote) == 1:
                    start = text.index(quote)
                    if table_grid(text, 0, len(text)) is not None:
                        continue
                    if axis:
                        span = _statement_span(text, literals, (), axis=axis, field=name, quote=quote)
                        if span:
                            located.append((excerpt(ref, *span), None))
                    else:
                        located.append((excerpt(ref, start, start + len(quote)), None))
            if not located and not (axis and hints[path]):
                for ref in scoped_refs:
                    text = sources[ref]["quote"]
                    if sources[ref]["origin"] == "table":
                        if ref not in tables:
                            tables[ref] = table_grid(text, 0, len(text))
                        if grid := tables[ref]:
                            matching = _table_matches(text, grid, quantity, literals, labels, exact_rows[ref],
                                                      axis=axis, field=name)
                            if len(matching) == 1:
                                located.append((ref, matching[0]))
                            continue
                    if span := _statement_span(text, literals, labels, quantity, axis=axis, field=name):
                        located.append((excerpt(ref, *span), None))
            if located:
                cells = {ref: list(pos) for ref, pos in located if pos is not None}
                links[path] = {"evidence_ids": list(dict.fromkeys(ref for ref, _ in located))}
                if cells:
                    links[path]["table_cells"] = cells
            elif collection == "series_sets" and not (axis and hints[path]):
                figure_refs = [
                    ref for ref in scoped_refs if _figure_field_support(sources[ref], parts, literals, item)
                ]
                if figure_refs:
                    links[path] = {"evidence_ids": figure_refs, "source_type": "figure_analysis"}

        if collection == "series_sets":
            _check_figure_units(item, links, sources, notices, hints)
        if links:
            item["field_evidence"] = links
        if collection in {"sample_batches", "sample_states", "experiment_runs"}:
            fields = {
                "sample_batches": ("factor_assignments",),
                "sample_states": ("baseline_measurements",),
                "experiment_runs": ("conditions", "calculation_settings", "model_parameters", "fit_quality_summary"),
            }[collection]
            for field in fields:
                for name, value in (item.get(field) or {}).items():
                    if not isinstance(value, dict) or field_pointer(field, name) in links:
                        continue
                    number = value.get("value")
                    if not isinstance(number, (float, int)):
                        continue
                    literal = value.get("raw_text", str(number))
                    if any(_contains(sources[ref]["quote"], literal) or _contains(sources[ref]["quote"], str(number))
                           for ref in refs):
                        continue
                    notices.append((
                        "unverified_shared_quantity", f"请核对「{name}」的取值 {literal}，登记的出处未定位到该数值。",
                        {"collection": collection, "record": item},
                    ))
        unmatched = {name: value for name, value in item.get("result_details", {}).items()
                     if field_pointer("result_details", name) not in links}
        if collection == "observations":
            for name in _OBSERVATION_LABELS.keys() & item.keys():
                if field_pointer(name) in links:
                    continue
                quantity = _field_quantity(name, item[name])
                raw = quantity["raw_text"] if isinstance(quantity, dict) else str(quantity)
                unmatched[name] = {"raw_text": raw, "value": raw, "unit": None}
        for name, value in unmatched.items():
            notices.append(("unverified_result_detail", f"结果明细 {name} 缺少可逐项定位的原文。", {
                "collection": collection, "record": {**owner, "result_details": {name: value}},
            }))
        if collection == "sample_batches":
            for name, value in item["factor_assignments"].items():
                if proof := links.get(field_pointer("factor_assignments", name)):
                    derived[id(value)] = proof
        if collection == "observations" and "value" in item and (proof := links.get("/value")):
            derived[id(item["value"])] = proof

    for collection in ("chemical_entities", "material_identities", "sample_batches", "sample_states", "synthesis_routes",
                       "observations", "experiment_runs", "series_sets", "mechanism_claims"):
        for item in record[collection]:
            if collection == "observations":
                grounded = grounded_observation_members(item, measurements[item["observation_id"]])
                if "results" not in item:
                    bind(item, collection, item, grounded[0][1])
                    continue
                for member, proofs in grounded:
                    bind(member, collection, {**item, "results": [member]}, proofs)
            bind(item, collection, item)
            for operation in item.get("operations", []):
                bind(operation, collection, {**item, "operations": [operation]})
    return notices


def locate_reviewed_table_value(quote: str, metric: str, raw: str, row: int | None = None):
    """从人工选中的表中定位唯一的量名、单位及原值交点。"""
    grid = table_grid(quote, 0, len(quote))
    quantity = read_reported_quantity(raw)
    literals = () if quantity else (raw,)
    positions = _table_matches(quote, grid, quantity, literals, (metric,), {row} if row is not None else set())
    return list(positions[0]) if len(positions) == 1 else None


def _rows(value, parts, refs):
    """遍历实际字段，给独立步骤和观测成员保留自己的出处范围。"""
    if isinstance(value, dict):
        refs = value.get("evidence_ids", refs)
        if "raw_text" in value or {"value", "unit"} <= value.keys() or {"minimum", "maximum", "unit"} <= value.keys():
            yield parts, value, refs
        for key, child in value.items():
            if (key in _INTERNAL or key in _SCOPED_MEMBERS or key == "metric_id" and not child
                or ("raw_text" in value or "unit" in value and ("value" in value or "minimum" in value))
                and key in _QUANTITY_KEYS):
                continue
            yield from _rows(child, (*parts, key), refs)
    elif isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        for index, child in enumerate(value):
            yield from _rows(child, (*parts, str(index)), refs)
    elif parts:
        yield parts, value, refs


def _literals(field, value, names):
    """取得页面所显示字段的报告文字或可直接验证的关联名称。"""
    if isinstance(value, dict):
        return [value["raw_text"]]
    values = value if isinstance(value, list) else [value]
    if field != "metric_id" and (field.endswith("_id") or field.endswith("_ids")):
        return [name for ref in values if isinstance(ref, str) and (name := names.get(ref))]
    return [str(item) for item in values if isinstance(item, (int, float, str)) and not isinstance(item, bool) and str(item).strip()]


def _field_quantity(name, value):
    """核对客户样例中的简式数量，同时保留其原输出形状。"""
    if isinstance(value, dict) and "raw_text" not in value:
        if "minimum" in value:
            return {**value, "kind": "range", "raw_text": f"{value['minimum']} to {value['maximum']}"}
        return {**value, "raw_text": str(value["value"])}
    if name.endswith("_eV") and isinstance(value, (int, float)):
        return {"raw_text": str(value), "value": value, "unit": "eV"}
    return value


def _check_figure_units(series, links, sources, notices, hints):
    """核对轴单位与读图线索，未能定位的字段单独待核。"""
    for direction, title in (("x", "横轴"), ("y", "纵轴")):
        axis = series[direction]
        reported = []
        quantity = axis.get("quantity") or axis.get("symbol")
        for ref in dict.fromkeys([*axis.get("evidence_ids", ()), *series["evidence_ids"]]):
            source = sources[ref]
            if not quantity or source["origin"] != "figure" or not (analysis := source.get("figure_analysis")):
                continue
            panels = set(re.findall(r"^(?:子图 (\d+) )?(?:横轴|纵轴|图例|直接标注) ", analysis, re.M))
            units = []
            for panel, text in re.findall(rf"^(?:子图 (\d+) )?{title} (.+)$", analysis, re.M):
                unit = re.search(r"[（(]([^()（）]+)[）)]\s*$", text)
                if unit and is_reported_unit(unit[1].strip()) and _axis_label(text[:unit.start()], quantity):
                    units.append((panel, unit[1].strip()))
            if units and {panel for panel, _ in units} == panels:
                reported.extend((ref, unit) for _, unit in units)
        current = axis.get("unit_raw") or axis["unit"]
        if reported and all(same_reported_unit(unit, reported[0][1]) for _, unit in reported):
            if not current:
                continue
            if same_reported_unit(current, reported[0][1]):
                allowed = axis.get("evidence_ids", series["evidence_ids"])
                figures = list(dict.fromkeys(ref for ref, _ in reported if ref in allowed))
                for field in ("unit", "unit_raw"):
                    key = field_pointer(direction, field)
                    if figures and not hints[key] and axis.get(field) and same_reported_unit(axis[field], current):
                        links.setdefault(key, {"evidence_ids": figures, "source_type": "figure_analysis"})
            else:
                notices.append(("figure_unit_conflict", f"{title}单位与图像识别结果不一致，请核对原图。",
                                {"collection": "series_sets", "record": series}))
    for direction in SERIES_AXES:
        axis = series.get(direction, {})
        for field, value in axis.items():
            path = field_pointer(direction, field)
            if field == "evidence_ids" or value is None or path in links:
                continue
            refs = [hint["evidence_id"] for hint in hints[path]] or axis.get("evidence_ids", series["evidence_ids"])
            kind = "unverified_figure_unit" if field in {"unit", "unit_raw"} else "unverified_axis_field"
            notices.append((kind, f"轴字段 {path} 未能按原文字面、物理量和单位核实，请核对出处。",
                            {"collection": "series_sets", "record": {**series, "evidence_ids": refs}}))


def _figure_field_support(source, parts, literals, series):
    """只复用同图解释中能识别的轴、图例和子图字段。"""
    analysis = source.get("figure_analysis")
    if source["origin"] != "figure" or not analysis:
        return False
    label = {
        "x": r"横轴|横坐标|x\s*轴|x[-\s]?axis",
        "y": r"纵轴|纵坐标|y\s*轴|y[-\s]?axis",
        "x_axis_reported_in_figure": r"横轴|横坐标|x\s*轴|x[-\s]?axis",
        "series_members": r"图例|legend|子图|panel|曲线",
    }.get(parts[0])
    if not label or parts[-1] not in {"quantity", "unit", "unit_raw", "symbol", "label"}:
        return False
    if parts[-1] in {"unit", "unit_raw"} and parts[0] != "series_members":
        if parts[0] in {"x", "y"} and re.search(r"^(?:子图 \d+ )?(?:横轴|纵轴) ", analysis, re.M):
            return False
        return any(re.search(label, line, re.I) and _axis_support(line, series[parts[0]], parts[-1])
                   for line in analysis.splitlines())
    return any(re.search(label, line, re.I) and all(_contains(line, literal, label=True) for literal in literals)
               for line in analysis.splitlines())


def _statement_span(text, literals, names, value=None, *, axis=None, field=None, quote=""):
    """只在同一原文分句中匹配指标和字面值，同值歧义留待核对。"""
    start, spans = 0, []
    boundaries = [*re.finditer(r"[。！？；;\n]+|(?<=[.!?])\s+(?=[A-Z])", text), re.search(r"$", text)]
    for boundary in boundaries:
        end = boundary.start()
        statement = text[start:end]
        if axis:
            if _axis_support(statement, axis, field) and (
                not quote or quote.rstrip("。！？；;") in statement and _axis_support(quote, axis, field)
            ):
                spans.append((start, end))
        elif ((not names or any(_contains(statement, name, label=True) for name in names))
              and all(_contains(statement, val) for val in literals)
              and (not isinstance(value, dict) or reported_field_quantity_matches(value, statement))):
            spans.append((start, end))
        start = boundary.end()
    return spans[0] if len(spans) == 1 else None


def _table_matches(text, grid, value, literals, names, rows, *, axis=None, field=None):
    """仅接受同行限制内、名称和原值共同指向的单个逻辑格。"""
    if grid is None or not grid.rows or not (names or axis):
        return []
    matches = []
    for row in rows or range(grid.header_rows, len(grid.rows)):
        for col, (start, end) in enumerate(grid.rows[row]):
            header_positions = [grid.rows[header][col] for header in range(grid.header_rows)]
            if col:
                header_positions.append(grid.rows[row][0])
            headers = [text[left:right] for left, right in header_positions]
            cell = text[start:end]
            if axis:
                if grid.origins[row][col] == (row, col) and _axis_support(cell, axis, field):
                    matches.append((row, col))
                continue
            labels = [name for name in names if any(_contains(header, name, label=True) for header in headers)]
            if (grid.origins[row][col] != (row, col) or not all(_contains(cell, literal) for literal in literals)
                or not labels or isinstance(value, dict) and not any(
                    reported_field_quantity_matches(value, cell, headings=headers, name=name) for name in labels
                )):
                continue
            matches.append((row, col))
    return matches


def _axis_support(text, axis, field):
    """在同一分句核对物理量、原报范围或上限及其单位。"""
    value = axis[field]
    if field in {"quantity", "symbol", "loading_definition"}:
        return _contains(text, value, label=True)
    quantity = axis.get("quantity") or axis.get("symbol")
    unit = axis.get("unit_raw") or axis["unit"]
    if not quantity or (field == "unit" and not same_reported_unit(value, unit)):
        return False
    for clause in re.split(r"[，,]", text):
        if not _contains(clause, quantity, label=True):
            continue
        if field in {"unit", "unit_raw"}:
            for token in re.finditer(r"[（(]([^()（）]+)[）)]", clause):
                if same_reported_unit(unit, token[1]) and _axis_label(clause[:token.start()], quantity):
                    return True
        previous = 0
        for span in source_value_spans({"origin": "text", "quote": clause}, include_units=True):
            reading = span["quantity"]
            context = clause[previous:span["start"]]
            previous = span["end"]
            label = _axis_label(context, quantity)
            if not label or not same_reported_unit(reading["unit_raw"], unit):
                continue
            if field == "range":
                if (reading["kind"] == "range" and not reading.get("operator")
                        and [reading["minimum"], reading["maximum"]] == value):
                    return True
            elif field == "maximum":
                operator = reading.get("operator")
                if reading.get("maximum") == value and not operator:
                    return True
                if (reading.get("value") == value and "uncertainty" not in reading
                        and (operator in {"<", "≤"} or not operator and (label[1] or label[2]))):
                    return True
            elif field == "expression":
                if _contains(span["raw_text"], value):
                    return True
            else:
                return True
    return False


def _axis_label(prefix, quantity):
    """仅接受紧邻原值或括注单位的量名，保留明示上限的修饰词。"""
    name = re.escape(quantity.replace("_", " ").strip())
    return re.search(
        rf"(?<![A-Za-z0-9_])(最大|maximum\s+)?{name}(?![A-Za-z0-9_])\s*"
        r"(上限|最大值|maximum)?\s*(?:范围|range)?\s*(?:为|是|从|is|of|from|[:：=])?\s*$",
        prefix, re.I,
    )


def _contains(text, term, *, label=False):
    """忽略排版字符并保留量名与数字边界。"""
    def folded(value):
        value = unicodedata.normalize("NFKC", unescape(value)).replace("−", "-")
        value = re.sub(r"</?(?:sup|sub|em|strong|i|b)\b[^>]*>|\\(?:mathrm|mathit|text)\b|[$\u00ad{}]", "", value)
        return re.sub(r"\s+", " ", value).strip()

    needle = folded(term.replace("_", " ") if label else term)
    if not needle:
        return False
    haystack = folded(text)
    if label:
        haystack, needle = haystack.casefold(), needle.casefold()
    numeric = re.match(r"[+-]?(?:\d|\.\d)", needle)
    start = r"(?<![A-Za-z0-9_.+-])" if numeric else r"(?<![A-Za-z0-9_])" if label else ""
    end = r"(?!\d|\.\d|[eE][+-]?\d)" if needle[-1].isdigit() else r"(?![A-Za-z0-9_])" if label or numeric else ""
    return any(not numeric or not re.search(r"[+-]\s*$", haystack[:match.start()])
               for match in re.finditer(start + re.escape(needle) + end, haystack))
