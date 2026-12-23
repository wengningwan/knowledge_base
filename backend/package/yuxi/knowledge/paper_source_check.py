"""独立于实验计划检查原文位置，保留需要定向复核的范围。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import evidence_references, field_pointer
from yuxi.knowledge.paper_grounding import same_reported_unit, source_value_spans
from yuxi.knowledge.paper_sample_tables import sample_axis
from yuxi.knowledge.paper_sources import compact_source
from yuxi.knowledge.structure_tables import table_grid
from yuxi.knowledge.table_observations import read_reported_quantity, table_rows


def scan_paper_sources(refs, sources):
    """在模型分组前登记原文量值位置、表格网格和所有可识别的样品列。"""
    quantities, axes, index = {}, {}, {}
    origins = Counter()
    grids = defaultdict(list)
    rows = cells = measured = 0
    unreadable = []
    primary = set(refs)
    fragments = {key for ref in refs for key in sources[ref].get("attribution_refs", ())}
    for ref in [*refs, *sorted(fragments - primary)]:
        source = sources[ref]
        origin, text = source["origin"], source["quote"]
        if ref in primary:
            origins[origin] += 1
        page = index[ref] = {
            "origin": origin, "start": source["start_char"], "end": source["end_char"],
            "location": source["location"], "page": source["page"],
        }
        if origin == "text":
            spans = source_value_spans(source, include_units=True)
            page["spans"] = {s["value_span_id"]: [s["start"], s["end"]] for s in spans}
            if ref in primary:
                measured += sum(bool(s["unit"]) for s in spans)
            else:
                page["fragment"] = True
            if spans:
                quantities[ref] = spans
                page["candidates"] = list(page["spans"])
        elif origin == "table":
            grid = table_grid(text, 0, len(text))
            if grid is None:
                continue
            if not grid.rows:
                unreadable.append(ref)
                continue
            grids[compact_source(source["location"])].append(ref)
            page["header_rows"] = grid.header_rows
            page["cells"] = [
                [row, col, *grid.rows[row][col]] for row in range(grid.header_rows, len(grid.rows))
                for col, pos in enumerate(grid.origins[row]) if (row, col) == pos
            ]
            rows += len(grid.rows) - grid.header_rows
            cells += len(page["cells"])
            if axis := sample_axis(text, grid):
                axes[ref] = axis
    report = {
        "sources": dict(origins), "table_grids": sum(map(len, grids.values())),
        "table_rows": rows, "table_cells": cells,
        "unreadable_tables": unreadable, "measured_spans": measured,
        "unitless_candidates": sum(len(quantities.get(ref, ())) for ref in refs) - measured,
        "sample_labels": sum(len(axis["labels"]) for axis in axes.values()),
    }
    return quantities, axes, grids, report, index


def unchecked_table_cells(index, refs, sources, mappings, checked, gaps):
    """从原表位置反查首轮未覆盖的数字格，不依赖模型是否提交过该结果列。"""
    accounted = {(ref, *position) for ref, facts in checked.items() for _, position, *_ in facts}
    accounted.update((gap["evidence_id"], gap["row"], gap["column"]) for gap in gaps if "row" in gap)
    for mapping in mappings:
        ref = mapping["evidence_ids"][0]
        labels = {mapping.get("sample_column"), mapping.get("metric_column")}
        labels.update(mapping.get("ignored_columns", ()))
        labels.update(set(mapping["condition_columns"]) - set(mapping["result_columns"]))
        for row, col, *_ in index.get(ref, {}).get("cells", ()):
            if col in labels and ("result_rows" not in mapping or row in mapping["result_rows"]):
                accounted.add((ref, row, col))
    for ref in refs:
        for row, col, left, right in index[ref].get("cells", ()):
            if (ref, row, col) in accounted:
                continue
            if _numeric_cell(sources[ref]["quote"][left:right]):
                yield {"evidence_id": ref, "row": row, "column": col, "reason": "原格尚未关联到结果或条件。"}


def _numeric_cell(raw):
    """统一前后两轮表格原值的识别范围。"""
    return re.match(r"^[<>≤≥≈+−~.-]?\s*\d", re.sub(r"<[A-Za-z/][^>]*>", "", raw).strip(" \t\n$*"))


def reconcile_source_positions(index, groups, facts, comparisons, report, table_gaps, record, sources, mappings):
    """记录来源用途及未决位置，同一格或同一句可支持多项结果。"""
    for group in groups:
        for run in group["runs"]:
            for role in ("methods", "results"):
                for ref in run[role]["evidence_ids"]:
                    if ref in index:
                        index[ref].setdefault(role, []).append(run["run_id"])
    for ref, reason in report["excluded_sources"].items():
        index[ref]["excluded"] = reason
    for ref in report["unresolved_sources"]:
        index[ref]["unresolved"] = True
    for ref, keys in report["unclassified_values"].items():
        index[ref]["pending_spans"] = keys
    for item in report["excluded_values"]:
        index[item["evidence_id"]].setdefault("excluded_spans", {})[item["value_span_id"]] = item["reason"]
    for gap in table_gaps:
        if "row" in gap and gap["evidence_id"] in index:
            index[gap["evidence_id"]].setdefault("pending_cells", []).append(
                [gap["row"], gap["column"], gap["reason"]],
            )
    locations = set()
    for number, fact in enumerate(facts):
        for anchor in fact["anchors"]:
            ref = anchor["evidence_id"]
            if ref not in index:
                continue
            source = index[ref]
            if "row" in anchor:
                locations.add((ref, anchor["row"], anchor["column"]))
            elif "quote" in anchor:
                locations.add((ref, anchor["quote"]))
            elif offsets := source.get("spans", {}).get(anchor["value_span_id"]):
                locations.add(("", *(source["start"] + offset for offset in offsets)))
            source.setdefault("facts", []).append(number)
    for number, entry in enumerate(comparisons):
        if entry["evidence_id"] in index:
            index[entry["evidence_id"]].setdefault("inventory", []).append(number)
    report["published_positions"] = len(locations)
    report["unanchored_numeric_results"] = sum(not fact["anchors"] for fact in facts)
    roles = _field_positions(record, sources)
    for mapping in mappings:
        ref = mapping["evidence_ids"][0]
        for row, column, *_ in index.get(ref, {}).get("cells", ()):
            if "result_rows" in mapping and row not in mapping["result_rows"]:
                continue
            if column in mapping.get("ignored_columns", ()):
                roles.setdefault((ref, row, column), "excluded")
            elif column == mapping.get("sample_column"):
                roles.setdefault((ref, row, column), "sample_label")
            elif column == mapping.get("metric_column"):
                roles.setdefault((ref, row, column), "metric_label")
            elif column in mapping["condition_columns"] and column not in mapping["result_columns"]:
                roles.setdefault((ref, row, column), "condition_column")
    pending = set()
    for ref, page in index.items():
        for key in page.get("pending_spans", ()):
            if offsets := page.get("spans", {}).get(key):
                pending.add(("", *(page["start"] + n for n in offsets)))
        for row, col, _ in page.get("pending_cells", ()):
            pending.add((ref, row, col))
    for item in comparisons:
        if item["status"] in {"accepted", "excluded"}:
            continue
        ref = item["evidence_id"]
        if "row" in item:
            pending.add((ref, item["row"], item["column"]))
        elif offsets := index.get(ref, {}).get("spans", {}).get(item["value_span_id"]):
            pending.add(("", *(index[ref]["start"] + n for n in offsets)))
    counts = Counter()
    for ref, page in index.items():
        if page.get("fragment"):
            continue
        default = "unassigned" if page.get("results") else "other_number"
        positions = [(key, ("", page["start"] + left, page["start"] + right), default)
                     for key, (left, right) in page.get("spans", {}).items()]
        for row, col, left, right in page.get("cells", ()):
            raw = sources[ref]["quote"][left:right].strip()
            status = "unassigned" if _numeric_cell(raw) else "other_cell"
            positions.append((f"{row},{col}", (ref, row, col), status))
        for key, position, default in positions:
            status = roles.get(position, default)
            if page.get("excluded") or key in page.get("excluded_spans", {}):
                status = "excluded"
            if position in locations:
                status = "published"
            if position in pending:
                status = "partial" if position in locations else "pending"
            page.setdefault("status", {})[key] = status
            counts[status] += 1
    report["position_status"] = dict(counts)


def _field_positions(record, sources):
    """仅由字段的已核对单元格或唯一字面值确定非结果用途，禁止用整个段落代替。"""
    positions = {}
    for collection, role in (("chemical_entities", "condition"), ("sample_batches", "preparation"),
                             ("sample_states", "sample"),
                             ("synthesis_routes", "preparation"), ("experiment_runs", "condition"),
                             ("observations", "condition"), ("series_sets", "series")):
        for parent in record[collection]:
            for item in (parent, *parent.get("operations", ())):
                for path, proof in item.get("field_evidence", {}).items():
                    if collection == "chemical_entities" and not path.startswith("/custom_parameters/"):
                        continue
                    if collection == "observations" and not path.startswith("/conditions/"):
                        continue
                    for ref, cell in proof.get("table_cells", {}).items():
                        positions[ref, *cell] = role
                    value = item
                    for token in path[1:].split("/"):
                        token = token.replace("~1", "/").replace("~0", "~")
                        if isinstance(value, dict):
                            value = value.get(token)
                        elif isinstance(value, list) and token.isdecimal() and int(token) < len(value):
                            value = value[int(token)]
                        else:
                            value = None
                            break
                    if not isinstance(value, dict) or not isinstance(literal := value.get("raw_text"), str) or not literal:
                        continue
                    for ref in proof["evidence_ids"]:
                        source = sources[ref]
                        if source["origin"] != "text" or source["quote"].count(literal) != 1:
                            continue
                        start = source["start_char"] + source["quote"].index(literal)
                        positions["", start, start + len(literal)] = role
                        if role == "condition" and path.startswith("/conditions/"):
                            if point := _condition_position(start, token, value):
                                positions["", *point] = role
    return positions


def _condition_position(start, name, value):
    """只核销由条件名和完整标量组成的唯一短语，保留单位和比较限定。"""
    raw = value["raw_text"]
    unit = value.get("unit_raw", value.get("unit"))
    if not name.strip() or not unit or type(value.get("value")) not in (int, float):
        return None
    match = re.match(rf"\s*{re.escape(name.strip())}\s*(?:为|是|=|[:：]|of|was|is)?\s*", raw, re.I)
    if not match:
        return None
    number = raw[match.end():].rstrip()
    quantity = read_reported_quantity(number)
    if (not quantity or quantity.get("value") != value["value"]
            or quantity.get("operator") != value.get("operator") or not same_reported_unit(quantity["unit_raw"], unit)):
        return None
    offset = start + match.end()
    return offset, offset + len(number)


def unplanned_sources(plan, refs, sources):
    """按模型的分配和排除清单查漏，不用章节名或结果谓词判定段落用途。"""
    assigned = evidence_references(plan)
    for ref in refs:
        if ref in assigned:
            continue
        source = sources[ref]
        if source["origin"] != "text" or not source["quote"].lstrip().startswith("#"):
            yield ref


def extend_plan(plan, supplement, known_ids, reserved, notices):
    """补读只能追加本组出处，不得覆盖已有分组或复用另一批次的新编号。"""
    shared = plan["shared_sources"]["evidence_ids"]
    shared.extend(ref for ref in supplement["shared_sources"]["evidence_ids"] if ref not in shared)
    groups = plan["experiment_inventory"]
    runs = {run["run_id"]: (group["name"], run) for group in groups for run in group["runs"]}
    identities = {(compact_source(name), compact_source(run["name"])) for name, run in runs.values()}
    for group in supplement["experiment_inventory"]:
        added = []
        for run in group["runs"]:
            key = run["run_id"]
            identity = compact_source(group["name"]), compact_source(run["name"])
            if key in known_ids:
                owner, current = runs[key]
                if identity != (compact_source(owner), compact_source(current["name"])):
                    notices.append(("ambiguous_experiment_scope", "补读的实验名称与原编号不符，未合并。", {"record": run}))
                    continue
                # design 在字段契约中可选，模型可能不返回；缺键时补空列表再合并，与全仓 .get 惯例一致。
                current_design = current.setdefault("design", [])
                current_design.extend(term for term in run.get("design", ()) if term not in current_design)
                for side in ("methods", "results"):
                    refs = current[side]["evidence_ids"]
                    refs.extend(ref for ref in run[side]["evidence_ids"] if ref not in refs)
            elif key in runs or key in reserved or identity in identities:
                notices.append(("duplicate_experiment_scope", "补读的子实验编号或名称冲突，未新增。", {"record": run}))
            else:
                added.append(run)
                identities.add(identity)
        if added:
            matches = [item for item in groups if item["name"] == group["name"]]
            if len(matches) == 1:
                matches[0]["runs"].extend(added)
            else:
                groups.append({"name": group["name"], "runs": added})


def unchecked_result_values(groups, quantities, entries, record, sources, restatements):
    """按绝对位置找出尚未解释的量值及无量纲结果候选。"""
    targets = {ref for group in groups for run in group["runs"] for ref in run["results"]["evidence_ids"]}
    targets.difference_update({fragment for ref in targets for fragment in sources[ref].get("attribution_refs", ())})
    candidates = {ref: quantities[ref] for ref in quantities if ref in targets}
    if not candidates:
        return {}
    positions, covered = {}, set()

    def mark(anchor):
        """同一数值可在父段或引用切片内定位。"""
        ref = anchor.get("evidence_id")
        if not ref or not anchor.get("value_span_id"):
            return
        if ref not in positions:
            start = sources[ref]["start_char"]
            spans = quantities.get(ref) or source_value_spans(sources[ref], measured_only=True)
            positions[ref] = {span["value_span_id"]: (start + span["start"], start + span["end"]) for span in spans}
        if position := positions[ref].get(anchor["value_span_id"]):
            covered.add(position)

    for item in entries:
        if item.get("status") == "accepted":
            mark(item)
    for observation in record["observations"]:
        for member in observation.get("results", [observation]):
            mark(member.get("source_text", {}))
            for _, restated, _ in restatements.get(id(member), ()):
                mark(restated["source_text"])
    for item in [*record["experiment_runs"], *record["observations"]]:
        for ref in item["evidence_ids"]:
            if ref not in candidates:
                continue
            source = sources[ref]
            for name, value in item.get("conditions", {}).items():
                literal = value["raw_text"]
                if source["quote"].count(literal) != 1:
                    continue
                offset = source["quote"].index(literal)
                start = source["start_char"] + offset
                proof = item.get("field_evidence", {}).get(field_pointer("conditions", name), {})
                if point := _condition_position(start, name, value):
                    covered.add(point)
                if ref in proof.get("evidence_ids", []):
                    covered.add((start, start + len(literal)))
                    continue
                if not name.strip() or not re.search(
                    rf"{re.escape(name.strip())}\s*(?:为|是|=|[:：]|of|was|is)?\s*$", source["quote"][:offset], re.I,
                ):
                    continue
                covered.add((start, start + len(literal)))
    covered.update((left, right) for ref, left, right in _field_positions(record, sources) if not ref)
    pending = {}
    for ref, spans in candidates.items():
        start = sources[ref]["start_char"]
        unseen = [span["value_span_id"] for span in spans
                  if (start + span["start"], start + span["end"]) not in covered]
        if unseen:
            pending[ref] = unseen
    return pending
