"""独立于实验计划检查原文位置，保留需要定向复核的范围。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import evidence_references
from yuxi.knowledge.paper_grounding import source_value_spans
from yuxi.knowledge.paper_sample_tables import sample_axis
from yuxi.knowledge.paper_sources import compact_source
from yuxi.knowledge.structure_tables import table_grid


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
        elif not source["quote"].lstrip().startswith("#") and (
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
