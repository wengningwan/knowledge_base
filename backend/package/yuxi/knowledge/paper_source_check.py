"""独立于实验计划检查原文位置，保留需要定向复核的范围。"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import evidence_references, field_pointer
from yuxi.knowledge.paper_grounding import is_loss_temperature, mentions_reported_subject, source_value_spans
from yuxi.knowledge.paper_sample_tables import sample_axis
from yuxi.knowledge.paper_sources import compact_source, reported_figure_ids
from yuxi.knowledge.structure_tables import table_grid
from yuxi.knowledge.table_observations import table_columns, table_rows


def scan_paper_sources(refs, sources):
    """在模型分组前登记原文量值位置、表格网格和所有可识别的样品列。"""
    quantities, axes = {}, {}
    origins = Counter()
    grids = defaultdict(list)
    rows = cells = 0
    unreadable = []
    for ref in refs:
        source = sources[ref]
        origin, text = source["origin"], source["quote"]
        origins[origin] += 1
        if origin == "text":
            if values := source_value_spans(source, measured_only=True):
                quantities[ref] = values
        elif origin == "table":
            grid = table_grid(text, 0, len(text))
            if grid is None:
                continue
            if not grid.rows:
                unreadable.append(ref)
                continue
            grids[compact_source(source["location"])].append(ref)
            rows += len(grid.rows) - grid.header_rows
            cells += sum((row, col) == pos for row in range(grid.header_rows, len(grid.rows))
                         for col, pos in enumerate(grid.origins[row]))
            if axis := sample_axis(text, grid):
                axes[ref] = axis
    report = {
        "sources": dict(origins), "table_grids": sum(map(len, grids.values())),
        "table_rows": rows, "table_cells": cells,
        "unreadable_tables": unreadable, "measured_spans": sum(map(len, quantities.values())),
        "sample_labels": sum(len(axis["labels"]) for axis in axes.values()),
    }
    return quantities, axes, grids, report


def unplanned_sources(plan, refs, sources, quantities):
    """检查未分配的出处，也复查只分给做法或材料的疑似结果段。"""
    assigned = evidence_references(plan)
    results = evidence_references([run["results"] for group in plan["experiment_inventory"] for run in group["runs"]])
    reported = re.compile(
        r"结果|讨论|达到|提高至|下降至|降低至|增加至|率为|分别为|"
        r"\b(?:results?|discussion|reached|achieved|increased to|decreased to|respectively)\b", re.I,
    )
    experimental = re.compile(
        r"实验|试验|制备|合成|表征|结果|讨论|方法|材料|测定|测试|性能|分析|计算|模拟|"
        r"\b(?:experimental|experiments?|synthesis|preparation|characterization|results?|discussion|"
        r"methods?|materials?|measurements?|analysis|testing|simulations?)\b", re.I,
    )
    for ref in refs:
        source = sources[ref]
        if ref in assigned:
            if ref in quantities and ref not in results and (
                reported.search(source["section"]) or reported.search(source["quote"])
            ):
                yield ref
        elif source["origin"] != "text":
            yield ref
        elif not source["quote"].lstrip().startswith("#") and not re.fullmatch(
            r"\s*\([a-zA-Z]\)\s*", source["quote"],
        ) and (
            ref in quantities or experimental.search(source["section"])
        ):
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


def link_split_figure_sentences(runs, refs, sources):
    """跨段化学式以斜线断开时，仅将末句分片补给唯一同图子项。"""
    owners = defaultdict(list)
    for run in runs:
        scope = run["results"]["evidence_ids"]
        for ref in scope:
            if sources[ref]["origin"] == "figure":
                for figure in reported_figure_ids(sources[ref]["quote"]):
                    owners[figure].append(scope)
    for left, right in zip(refs, refs[1:]):
        before, after = sources[left], sources[right]
        if (before["origin"] != "text" or after["origin"] != "text" or not before.get("attribution_refs")
                or not 0 <= after["start_char"] - before["end_char"] <= 4
                or not before["quote"].rstrip().endswith("/") or not re.match(r"[A-Za-z0-9]", after["quote"])):
            continue
        tail = before["attribution_refs"][-1]
        figures = reported_figure_ids(sources[tail]["quote"])
        if len(figures) != 1:
            continue
        targets = owners[figures.pop()]
        if len(targets) == 1 and right in targets[0] and tail not in targets[0]:
            targets[0].append(tail)


def comparison_column_owners(runs, sources, batches):
    """按原表和图注共有的计算方法、指标、配比及组分定位独立预测列。"""
    figures = defaultdict(set)
    tables = defaultdict(list)
    mixture = re.compile(r"\b(equimolar|\d+:\d+)\s+([A-Za-z0-9]+/[A-Za-z0-9]+)\b", re.I)
    for run in runs:
        for ref in run["results"]["evidence_ids"]:
            source = sources[ref]
            if source["origin"] == "table":
                tables[source["page"], source["location"]].append(ref)
            elif source["origin"] == "figure":
                caption = unicodedata.normalize("NFKC", source["quote"])
                model = re.search(r"\b([A-Z]{2,})[- ]predicted\s+selectivit(?:y|ies)\b", caption)
                ratios = mixture.findall(caption)
                if model and len(ratios) == 1:
                    figures[model[1], ratios[0]].add((run["run_id"], ref))
    owners, mixture_conditions = {}, {}
    for refs in tables.values():
        columns = {ref: table_columns(sources[ref]["quote"]) for ref in dict.fromkeys(refs)}
        grids = [ref for ref, items in columns.items() if items]
        captions = [ref for ref, items in columns.items() if not items]
        if len(grids) != 1 or len(captions) != 1:
            continue
        caption = unicodedata.normalize("NFKC", sources[captions[0]]["quote"])
        ratios = mixture.findall(caption)
        if len(ratios) != 1:
            continue
        grid = grids[0]
        components = [item["id"] for item in columns[grid]
                      if " ".join(item["header"]).casefold() in {"gas", "component", "气体", "组分"}]
        if len(components) > 1:
            continue
        rows = table_rows(sources[grid]["quote"])
        if components:
            gases = [unicodedata.normalize("NFKC", row["cells"][components[0]]) for row in rows]
            expected = set(ratios[0][1].split("/"))
            if len(expected) != 2 or len(gases) % 2 or any(
                set(gases[index:index + 2]) != expected for index in range(0, len(gases), 2)
            ):
                continue
        conditions = " ".join(
            f'{row["cells"][column["id"]]} {column["unit"] or ""}'
            for row in rows for column in columns[grid]
        )
        table_description = caption + " " + unicodedata.normalize("NFKC", conditions)
        for column in columns[grid]:
            header = " ".join(column["header"])
            if not re.fullmatch(r"(?:[A-Z]+[- ])?[Ss]electivity(?:\^[a-z])?", header):
                continue
            if model := re.fullmatch(r"([A-Z]{2,})[- ][Ss]electivity", header):
                targets = figures[model[1], ratios[0]]
                if len(targets) != 1:
                    continue
                run_id, figure = next(iter(targets))
                description = unicodedata.normalize("NFKC", sources[figure]["quote"])
                if not _same_comparison_scope(table_description, description, batches):
                    continue
                owners[grid, column["id"]] = run_id, captions[0]
            if components:
                mixture_conditions[grid, column["id"]] = components[0]
    return owners, mixture_conditions


def _same_comparison_scope(caption, description, batches):
    """图题限定了样品时逐一核对，拒绝图表温度压力不符的迁移。"""
    table, figure = [
        {name for batch in batches if mentions_reported_subject(text, name := batch["reported_name"])}
        for text in (caption, description)
    ]
    if figure and (not table or not table <= figure):
        return False
    for units in (r"°[CF]|K", r"[kM]?Pa|bar|atm"):
        pattern = re.compile(rf"(?<!\w)([+-]?\d+(?:\.\d+)?)\s*({units})\b")
        left, right = (set(pattern.findall(text)) for text in (caption, description))
        if left and right and left != right:
            return False
    return True


def unchecked_result_values(groups, quantities, entries, record, sources, restatements):
    """按正文绝对位置找出清单和正式结果都没解释的带单位原值，只作补读线索。"""
    targets = {ref for group in groups for run in group["runs"] for ref in run["results"]["evidence_ids"]}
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
                proof = item.get("field_evidence", {}).get(field_pointer("conditions", name), {})
                if (ref in proof.get("evidence_ids", []) or is_loss_temperature(
                    item.get("metric_id", ""), literal, item.get("result", ""), item["conditions"],
                )):
                    start = source["start_char"] + offset
                    covered.add((start, start + len(literal)))
                    continue
                if not name.strip() or not re.search(
                    rf"{re.escape(name.strip())}\s*(?:为|是|=|[:：]|of|was|is)?\s*$", source["quote"][:offset], re.I,
                ):
                    continue
                start = source["start_char"] + offset
                covered.add((start, start + len(literal)))
    pending = {}
    for ref, spans in candidates.items():
        start = sources[ref]["start_char"]
        unseen = [span["value_span_id"] for span in spans
                  if (start + span["start"], start + span["end"]) not in covered]
        if unseen:
            pending[ref] = unseen
    return pending
