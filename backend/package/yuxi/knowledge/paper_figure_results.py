"""在批次内核对图组处置，按最终记录逐实验发布曲线与缺口。"""

from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import evidence_references, field_pointer
from yuxi.knowledge.paper_field_evidence import SERIES_AXES
from yuxi.knowledge.paper_figures import figure_group_refs
from yuxi.knowledge.paper_grounding import same_reported_unit, source_value_spans
from yuxi.knowledge.paper_sources import figure_label_matches


def prepare_figure_results(experiments, submitted, result, sources, notices, *, source_ids, joint):
    """先检查本批原始编号，避免无效引用碰巧命中重编后的正式编号。"""
    expected = {(group["anchor"], run["run_id"]): group for run in experiments for group in run["figure_groups"]}
    anchors = {anchor for anchor, _ in expected}
    replies = Counter()
    for row in submitted.get("figure_results", ()):
        if not isinstance(row, dict) or not isinstance(row.get("anchor"), str) or not isinstance(row.get("run_id"), str):
            continue
        pair = row["anchor"], row["run_id"]
        if pair not in expected:
            refs = [row["anchor"]] if row["anchor"] in anchors else []
            notices.append(("invalid_figure_result", "结果引用了本批未分配的图组或实验。",
                            {"record": {"evidence_ids": refs}}))
            continue
        replies[pair] += 1

    original = defaultdict(list)
    for item in submitted["series_sets"]:
        if isinstance(item, dict) and isinstance(item.get("series_set_id"), str):
            original[item["series_set_id"]].append(item)
    scopes, axis_scopes = {}, {}
    for run in experiments:
        run_id = run["run_id"]
        scopes[run_id] = _with_segments(run["evidence_ids"], sources) & source_ids
        methods = _with_segments(run["method_evidence_ids"], sources) if joint else set()
        axis_scopes[run_id] = scopes[run_id] | (methods & source_ids)
    kept, readings = [], {}
    for item in result["series_sets"]:
        run_id = item["run_id"]
        if run_id not in scopes:
            notices.append(("invalid_experiment_scope", "曲线引用了本批以外的实验。",
                            {"collection": "series_sets", "record": item}))
            continue
        _check_reported_points(item, scopes[run_id], readings, sources, notices)
        if invalid := _invalid_series_refs(item, scopes[run_id], axis_scopes[run_id]):
            notices.append(("invalid_experiment_scope", "曲线引用超出本子实验范围，做法出处仅可用于联合批的实际轴字段。",
                            {"collection": "series_sets", "record": {**item, "evidence_ids": sorted(invalid)}}))
            continue
        kept.append(item)
    result["series_sets"] = kept
    series = {item["series_set_id"] for item in kept}
    valid, claims = {}, Counter()
    for row in result["figure_results"]:
        pair = row["anchor"], row["run_id"]
        if pair in expected:
            claims.update(row["series_set_ids"])
            if replies[pair] == 1:
                valid[pair] = row
    result["figure_results"] = []
    for pair, group in expected.items():
        anchor, run_id = pair
        reasons, candidates = [], []
        row = valid.get(pair)
        # 只用直接图证检查漏报，不能以相同图号或实验代替明确申报。
        direct = {ref for ref in group["evidence_ids"] if sources[ref]["origin"] == "figure"}
        for index, item in enumerate(submitted["series_sets"], 1):
            if not isinstance(item, dict) or item.get("run_id") != run_id:
                continue
            refs = item.get("evidence_ids")
            if (isinstance(refs, list) and any(isinstance(ref, str) and ref in direct for ref in refs)
                    and (not row or item.get("series_set_id") not in row["series_set_ids"])):
                reasons.append(f"本批第 {index} 条曲线引用了这组图，但未列入图组结果。")
        if group.get("optional") and not reasons and (not replies[pair] or row and not row["series_set_ids"]):
            continue
        if not replies[pair]:
            reasons.append("结果批未说明这组图的曲线提取情况。")
        elif replies[pair] > 1:
            reasons.append("本实验重复提交了这组图的曲线关联，无法确认唯一结果。")
        elif not row:
            reasons.append("图组处置格式有误或曲线编号重复。")
        else:
            if row.get("reason"):
                reasons.append(row["reason"])
            elif not row["series_set_ids"]:
                reasons.append("未提交曲线，也未说明原因。")
            for index, sid in enumerate(row["series_set_ids"], 1):
                if len(original[sid]) > 1 or claims[sid] > 1:
                    reasons.append(f"第 {index} 条曲线编号重复或关联了多个图组。")
                elif sid not in series:
                    reasons.append(f"第 {index} 条曲线未提交或未通过格式和出处校验。")
                else:
                    candidates.append({"series_set_id": sid, "index": index,
                                       "members": len(original[sid][0]["series_members"])})
        for reason in reasons:
            notices.append(("unresolved_figure_result", reason,
                            {"record": {"run_id": run_id, "evidence_ids": [anchor]}}))
        result["figure_results"].append({
            "anchor": anchor, "run_id": run_id, "candidates": candidates, "reasons": reasons,
            "scope": scopes[run_id], "axis_scope": axis_scopes[run_id],
        })
    return scopes


def check_figure_results(groups, results, final, sources, notices):
    """逐项核对复核后保留的曲线，只有确认的关联才补上原文锚点。"""
    by_pair = {(item["anchor"], item["run_id"]): item for item in results}
    runs = {run["run_id"]: run for run in final["experiment_runs"]}
    curves = {item["series_set_id"]: item for item in final["series_sets"]}
    linked = set()
    figure_refs = _with_segments([ref for group in groups for ref in figure_group_refs(group)], sources)
    for group in groups:
        anchor = group["anchor"]
        group["series_set_ids"], group["results"] = [], []
        assignment = group["assignment"]
        if assignment["status"] == "unassigned":
            continue
        refs = _with_segments(figure_group_refs(group), sources)
        for run_id in assignment["run_ids"]:
            row = by_pair.get((anchor, run_id))
            if row is None and assignment["status"] == "non_curve":
                continue
            reasons, ids = [], []
            if row is None:
                reasons.append("没有收到本实验的图组结果。")
                row = {"candidates": [], "reasons": []}
            run = runs.get(run_id)
            for candidate in row["candidates"]:
                sid, index = candidate["series_set_id"], candidate["index"]
                series = curves.get(sid)
                if not run or not series:
                    reasons.append(f"第 {index} 条曲线或所属实验在复核后未保留。")
                    continue
                if sid not in run["series_set_ids"] or series["run_id"] != run_id:
                    reasons.append(f"第 {index} 条曲线不属于该实验。")
                    continue
                if not series["series_members"]:
                    reasons.append(f"第 {index} 条曲线没有可核实的成员。")
                    continue
                if (_invalid_series_refs(series, row["scope"], row["axis_scope"])
                        or evidence_references(series) & (figure_refs - refs)
                        or not _matches_group(series, group, refs, sources)):
                    reasons.append(f"第 {index} 条曲线的图号或证据与该图组不符。")
                    continue
                if len(series["series_members"]) < candidate["members"]:
                    reasons.append(f"第 {index} 条曲线有部分成员未通过校验。")
                if anchor not in series["evidence_ids"]:
                    series["evidence_ids"].append(anchor)
                ids.append(sid)
                linked.add(sid)

            for reason in reasons:
                notices.append(("unresolved_figure_result", reason,
                                {"record": {"run_id": run_id, "evidence_ids": [anchor]}}))
            reasons = [*row["reasons"], *reasons]
            group["series_set_ids"].extend(ids)
            group["results"].append({
                "run_id": run_id, "series_set_ids": ids, "reason": " ".join(reasons),
                "status": "unresolved" if not ids else "partial" if reasons else "extracted",
            })
        if assignment["status"] == "non_curve" and group["series_set_ids"]:
            assignment.update(
                status="assigned", reason="结果批已按本图直接出处核实数据系列。",
                run_ids=[row["run_id"] for row in group["results"]],
            )

    for sid, series in curves.items():
        has_figure = bool(figure_refs.intersection(series["evidence_ids"]))
        if any(member["data_points"] for member in series["series_members"]):
            series["source"]["data_availability"] = "reported_points"
        else:
            series["source"]["data_availability"] = "figure_only_not_digitized" if has_figure else "not_reported"
        if sid not in linked and (has_figure or series["source"].get("figure")):
            notices.append(("unresolved_figure_result", "这条曲线未能核实对应图组，保留曲线及已有出处。",
                            {"collection": "series_sets", "record": series}))


def _with_segments(refs, sources):
    """仅展开所列原文自己的归属片段。"""
    return set(refs) | {child for ref in refs for child in sources[ref].get("attribution_refs", ())}


def _invalid_series_refs(series, scope, axis_scope):
    """分位置核对出处，同一编号用在轴外时仍须属于结果。"""
    other = {key: value for key, value in series.items() if key not in SERIES_AXES and key != "field_sources"}
    invalid = evidence_references(other) - scope
    paths = set()
    for key in SERIES_AXES:
        if axis := series.get(key):
            fields = [field_pointer(key, name) for name, value in axis.items()
                      if name != "evidence_ids" and value is not None and str(value).strip()]
            invalid.update(evidence_references(axis) - (axis_scope if fields else scope))
            paths.update(fields)
    for hint in series.get("field_sources", ()):
        if hint["evidence_id"] not in (axis_scope if hint["path"] in paths else scope):
            invalid.add(hint["evidence_id"])
    return invalid


def _matches_group(series, group, refs, sources):
    """必须有本组直接出处，其他图的证据和矛盾图号不能用锚点覆盖。"""
    cited = set(series["evidence_ids"]) & refs
    if not any(ref in group["caption_ids"] or ref in group["text_ids"] or sources[ref].get("figure_analysis")
               or sources[ref].get("figure_text") for ref in cited):
        return False
    if any(sources[ref]["origin"] == "figure" for ref in evidence_references(series) - refs):
        return False
    return figure_label_matches(series["source"].get("figure"), group["location"])


def _check_reported_points(series, scope, readings, sources, notices):
    """模型直填的坐标只取原句明报的数值对，表中坐标由原格映射另行生成。"""
    for member in series["series_members"]:
        if not (points := member.get("data_points")):
            continue
        kept = []
        for point in points:
            refs = point["evidence_ids"]
            if set(refs) - scope:
                notices.append(("invalid_curve_point", "坐标引用了本子实验结果范围以外的出处，已移除该点。",
                                {"collection": "series_sets", "record": {**series, "evidence_ids": refs}}))
                continue
            for ref in refs:
                if sources[ref]["origin"] != "text":
                    continue
                if ref not in readings:
                    readings[ref] = source_value_spans(sources[ref], measured_only=True, include_units=True)
                if _reported_pair(readings[ref], point, series):
                    kept.append({**point, "evidence_ids": [ref]})
                    break
            else:
                notices.append(("invalid_curve_point", "坐标无法按原报单位在同一句正文中唯一配对，已移除。表格坐标另按原格核对。",
                                {"collection": "series_sets", "record": {**series, "evidence_ids": refs}}))
        member["data_points"] = kept or None


def _reported_pair(spans, point, series):
    """按轴原单位先找唯一数值对，再比对候选，避免跨点拼接。"""
    units = {axis: series[axis].get("unit_raw") or series[axis]["unit"] for axis in ("x", "y")}
    if not all(units.values()) or same_reported_unit(units["x"], units["y"]):
        return False
    pairs = defaultdict(lambda: {"x": [], "y": []})
    for span in spans:
        value = span["quantity"]
        for axis, unit in units.items():
            if same_reported_unit(unit, value["unit_raw"]):
                pairs[span["sentence"]][axis].append(value)
    return any(
        all(len(values) == 1 and values[0]["kind"] == "scalar" and "operator" not in values[0]
            and values[0]["value"] == point[axis] for axis, values in pair.items())
        for pair in pairs.values()
    )
