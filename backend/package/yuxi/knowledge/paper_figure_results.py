"""在批次内核对图组处置，按最终记录逐实验发布曲线与缺口。"""

import re
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import evidence_references, field_pointer
from yuxi.knowledge.paper_field_evidence import SERIES_AXES
from yuxi.knowledge.paper_figures import PANEL_MARKER, figure_group_refs
from yuxi.knowledge.paper_grounding import (
    mentions_reported_subject,
    reviewed_readings,
    same_observation_reading,
    same_reported_unit,
    source_value_spans,
)
from yuxi.knowledge.paper_sources import (
    compact_source,
    figure_label_matches,
    normalize_figure_label,
    reported_figure_ids,
    reported_sample_names,
)


def validate_figure_rows(experiments, submitted, rows):
    """只用下发的图组锚点和实验位置反馈处置错误，避免回显模型自造的编号。"""
    expected = {
        (group["anchor"], run["run_id"]): (group, f"catalog.experiments 第 {index} 项 anchor={group['anchor']}")
        for index, run in enumerate(experiments, 1) for group in run["figure_groups"]
    }
    accepted, problems = {}, []
    for index, row in enumerate(rows, 1):
        pair = row["anchor"], row["run_id"]
        if pair not in expected:
            problems.append(f"第 {index} 项的 (anchor, run_id) 不在本批分配范围。")
            continue
        group, location = expected[pair]
        if pair in accepted:
            problems.append(f"{location} 重复申报。")
        if "no_series" in row and (not group.get("optional") or row["series_set_ids"]):
            problems.append(f"{location} 仅可选图组空报时可填写 no_series。")
        elif row.get("no_series") and row.get("panel_results"):
            problems.append(f"{location} 确认无系列时不能同时申报 panel_results。")
        elif group.get("optional") and not row["series_set_ids"] and row.get("reason") and "no_series" not in row:
            problems.append(f"{location} 请明确 no_series，确认无系列填 true，无法提取填 false。")
        elif not row["series_set_ids"] and not row.get("reason") and (
            not group.get("optional") or row.get("no_series") is False
        ):
            problems.append(f"{location} 的 series_set_ids 为空，须在 reason 说明具体原因。")
        accepted[pair] = row

    for pair, (group, location) in expected.items():
        if pair not in accepted and not group.get("optional"):
            problems.append(f"{location} 缺少有效处置。")
    raw = submitted.get("figure_results", [])
    if not isinstance(raw, list) or len(raw) != len(rows):
        problems.append("须按 Schema 提交数组，处置和 panel_results 的 series_set_ids 不得重复，reason 如填写则不能为空。")
    if problems:
        raise ValueError("figure_results 校验失败。" + "".join(problems[:6]))
    return {pair: (group, location, accepted.get(pair)) for pair, (group, location) in expected.items()}


def prepare_figure_results(catalog, figure_rows, submitted, result, sources, notices, *, source_ids, joint):
    """先检查本批原始编号，避免无效引用碰巧命中重编后的正式编号。"""
    original = defaultdict(list)
    for item in submitted["series_sets"]:
        if isinstance(item, dict) and isinstance(item.get("series_set_id"), str):
            original[item["series_set_id"]].append(item)
    scopes, axis_scopes = {}, {}
    for run in catalog["experiments"]:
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
    series = {item["series_set_id"]: item for item in kept if len(original[item["series_set_id"]]) == 1}
    claims = Counter(sid for row in result["figure_results"] for sid in row["series_set_ids"])
    result["figure_results"] = []
    problems = []
    group_refs = {anchor: _with_segments(group["evidence_ids"], sources)
                  for (anchor, _), (group, _, _) in figure_rows.items()}
    figure_refs = set().union(*group_refs.values())
    names = _sample_names(catalog["materials"])
    for sid, item in series.items():
        if not item["series_members"]:
            continue
        # 共有正文不能要求同一系列同时归入多图，也不能代替显式申报。
        matches = [(location, row) for (anchor, run_id), (group, location, row) in figure_rows.items()
                   if run_id == item["run_id"] and _matches_group(item, group, group_refs[anchor], figure_refs, sources)]
        if len(matches) == 1:
            location, row = matches[0]
            if not row or sid not in row["series_set_ids"]:
                problems.append(f"{location} 的 series_set_ids 漏列直接引用本图的系列。")

    for (anchor, run_id), (group, location, row) in figure_rows.items():
        ids = row["series_set_ids"] if row else []
        if not row or row.get("no_series"):
            continue

        reasons = [(None, row["reason"])] if row.get("reason") else []
        panels = {panel["panel_id"]: panel for panel in group.get("panels", ())}
        links = _panel_links(row, panels, location, reasons, problems)
        if group.get("optional") and not ids and not reasons:
            continue
        candidates = []
        for index, sid in enumerate(ids, 1):
            panel = links.get(sid)
            label = f"{panel['label']} · " if panel else ""
            if sid not in original:
                problems.append(f"{location} 的 series_set_ids 第 {index} 项未在 series_sets 提交。")
            elif sid not in series:
                reasons.append((panel, f"{label}第 {index} 条曲线编号重复或未通过格式和出处校验。"))
            elif claims[sid] > 1 or series[sid]["run_id"] != run_id:
                problems.append(f"{location} 的 series_set_ids 第 {index} 项被多组认领或不属于该实验。")
            elif panels and _panel_conflict(series[sid], panel, panels, names):
                problems.append(f"{location} 的第 {index} 条系列与分图标记、样品或条件冲突，须按绘图区分别提交。")
            else:
                candidates.append({"series_set_id": sid, "index": index,
                                   "panel_id": panel["panel_id"] if panel else None,
                                   "members": len(original[sid][0]["series_members"])})
        _report_gaps(notices, anchor, run_id, reasons)
        result["figure_results"].append({
            "anchor": anchor, "run_id": run_id, "candidates": candidates, "reasons": [text for _, text in reasons],
            "scope": scopes[run_id], "axis_scope": axis_scopes[run_id],
        })
    if problems:
        raise ValueError("figure_results 校验失败。" + "".join(problems[:6]))
    return scopes


def check_figure_results(groups, results, final, sources, notices):
    """逐项核对复核后保留的曲线，只有确认的关联才补上原文锚点。"""
    by_pair = {(item["anchor"], item["run_id"]): item for item in results}
    runs = {run["run_id"]: run for run in final["experiment_runs"]}
    curves = {item["series_set_id"]: item for item in final["series_sets"]}
    linked = set()
    names = _sample_names(final)
    figure_refs = _with_segments([ref for group in groups for ref in figure_group_refs(group)], sources)
    for group in groups:
        anchor = group["anchor"]
        group["series_set_ids"], group["results"] = [], []
        panels = {panel["panel_id"]: panel for panel in group.get("panels", ())}
        for panel in panels.values():
            panel["series_set_ids"] = []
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
                reasons.append((None, "没有收到本实验的图组结果。"))
                row = {"candidates": [], "reasons": []}
            run = runs.get(run_id)
            for candidate in row["candidates"]:
                sid, index = candidate["series_set_id"], candidate["index"]
                panel = panels.get(candidate["panel_id"])
                label = (f"{panel['label']} · " if panel else "") + f"第 {index} 条曲线"
                series = curves.get(sid)
                if not run or not series:
                    reasons.append((panel, f"{label}或所属实验在复核后未保留。"))
                    continue
                if sid in linked or sid not in run["series_set_ids"] or series["run_id"] != run_id:
                    reasons.append((panel, f"{label}无法确认唯一归属。"))
                    continue
                if not series["series_members"]:
                    reasons.append((panel, f"{label}没有可核实的成员。"))
                    continue
                if (_invalid_series_refs(series, row["scope"], row["axis_scope"])
                        or not _matches_group(series, group, refs, figure_refs, sources)):
                    reasons.append((panel, f"{label}的图号或证据与该图组不符。"))
                    continue
                if len(series["series_members"]) < candidate["members"]:
                    reasons.append((panel, f"{label}有部分成员未通过校验。"))
                if panel:
                    if _panel_conflict(series, panel, panels, names):
                        reasons.append((panel, f"{label}复核后与分图条件不符，仅保留整图归属。"))
                    else:
                        panel["series_set_ids"].append(sid)
                if anchor not in series["evidence_ids"]:
                    series["evidence_ids"].append(anchor)
                ids.append(sid)
                linked.add(sid)

            _report_gaps(notices, anchor, run_id, reasons)
            messages = row["reasons"] + [text for _, text in reasons]
            group["series_set_ids"].extend(ids)
            group["results"].append({
                "run_id": run_id, "series_set_ids": ids, "reason": " ".join(messages),
                "status": "unresolved" if not ids else "partial" if messages else "extracted",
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


def _report_gaps(notices, anchor, run_id, reasons):
    """校对缺口只定位本图明确申报的分图，不需要保留已剔除的系列。"""
    for panel, reason in reasons:
        details = {"record": {"run_id": run_id, "evidence_ids": [anchor]}}
        if panel:
            details["figure_panel"] = {"anchor": anchor, "panel_id": panel["panel_id"]}
        notices.append(("unresolved_figure_result", reason, details))


def _panel_links(row, panels, location, reasons, problems):
    """按本实验实见的分图范围核对分图编号、明确缺口及系列的唯一归属。"""
    links, seen = {}, set()
    run_id = row["run_id"]
    for part in row.get("panel_results", ()):
        key = part["panel_id"]
        panel = panels.get(key)
        ids = part["series_set_ids"]
        if not panels or key in seen or (key is not None and not panel) or (
            panel and panel["run_ids"] and run_id not in panel["run_ids"]
        ):
            problems.append(f"{location} 的 panel_id 重复或超出本实验分图范围。")
            continue
        seen.add(key)
        if reason := part.get("reason"):
            label = panel["label"] if panel else "分图未定位"
            reasons.append((panel, f"{label} · {reason}"))
        elif not ids or not panel:
            problems.append(f"{location} 缺少未提取或未定位分图的具体 reason。")
        if links.keys() & set(ids) or (not panel and not ids):
            problems.append(f"{location} 的 panel_results 须唯一指向已申报的系列。")
        links.update(dict.fromkeys(ids, panel))
    if panels and links.keys() != set(row["series_set_ids"]):
        problems.append(f"{location} 的 panel_results 须覆盖且仅覆盖本处置全部系列。")
    if row["series_set_ids"]:
        for key, panel in panels.items():
            if run_id in panel["run_ids"] and key not in seen:
                problems.append(f"{location} 漏报 {key}，未提取也须列出并说明原因。")
    return links


def _sample_names(materials):
    """保留样品状态、别名和所属实物批次的原名。"""
    batches = {item["sample_batch_id"]: item["reported_name"] for item in materials["sample_batches"]}
    return {
        state["sample_state_id"]: {compact_source(name) for name in (
            *reported_sample_names(state), batches.get(state["sample_batch_id"]),
        ) if name}
        for state in materials["sample_states"]
    }


def _panel_conflict(series, panel, panels, names):
    """整图核对原编号，仅在本实验适用的同类分图间判断条件冲突。"""
    applicable = {key for key, item in panels.items() if not item["run_ids"] or series["run_id"] in item["run_ids"]}
    possible = applicable.copy()
    if panel:
        possible.intersection_update([panel["panel_id"]])
    figure = normalize_figure_label(series.get("source", {}).get("figure", ""))
    markers = set(PANEL_MARKER.findall(compact_source(figure)))
    for number in reported_figure_ids(figure):
        if suffix := re.search(r"(?<=\d)([a-z])$", number):
            markers.add(f"({suffix[1]})")
    # 同一原标记下可有上下或左右多格，原标记只限定候选集合。
    for marker in markers:
        matching = {key for key, item in panels.items() if compact_source(item["locator"]).startswith(marker)}
        if matching:
            possible.intersection_update(matching)
        elif panel and PANEL_MARKER.match(compact_source(panel["locator"])):
            return True
    if not applicable:
        return panel is not None or any(
            compact_source(item["locator"]).startswith(tuple(markers)) for item in panels.values()
        )
    if not possible:
        return True

    samples, descriptions, quantities = _panel_conditions(panels, applicable, names)
    members = series["series_members"]
    labels = [member.get("label", "") for member in members]
    values = [v["raw_text"] for member in members for v in member.get("conditions", {}).values()]
    if "temperature" in series:
        values.append(series["temperature"]["raw_text"])
    # 样品、阶段和不同量纲可同时成立。只有同类条件能排除候选格。
    for choices in (samples, descriptions):
        candidates = possible.intersection(choices)
        if not candidates or len(choices) < 2:
            continue
        if choices is samples:
            for member in members:
                aliases = names.get(member["sample_state_id"], set())
                hits = {key for key, value in samples.items() if compact_source(value) in aliases}
                if hits:
                    candidates.intersection_update(hits)
        for label in labels:
            hits = {key for key, value in choices.items() if mentions_reported_subject(label, value)}
            if hits:
                candidates.intersection_update(hits)
        # 全过程说明可同时提及多个阶段，只有完整条件值才指向具体阶段。
        for raw in values:
            hits = {key for key, value in choices.items() if compact_source(raw) == compact_source(value)}
            if hits:
                candidates.intersection_update(hits)
        if not candidates:
            return True
    for choices in quantities:
        candidates = possible.intersection(choices)
        if not candidates or len(choices) < 2:
            continue
        for text in [*values, *labels]:
            for reading in reviewed_readings(text):
                hits = {key for key, value in choices.items() if same_observation_reading(reading, value)}
                if hits:
                    candidates.intersection_update(hits)
        if not candidates:
            return True
    return False


def _panel_conditions(panels, applicable, names):
    """按登记样品、文字条件和报告单位划分可比较的分图。"""
    samples, descriptions = {}, {}
    quantities = defaultdict(dict)
    for key in applicable:
        if not (condition := panels[key].get("condition")):
            continue
        normalized = compact_source(condition)
        if any(normalized in aliases for aliases in names.values()):
            samples[key] = condition
            continue
        readings = reviewed_readings(condition)
        if (len(readings) == 1 and (unit := readings[0]["unit_raw"])
                and compact_source(readings[0]["raw_text"]) == normalized):
            group = next((u for u in quantities if same_reported_unit(u, unit)), unit)
            quantities[group][key] = readings[0]
        else:
            descriptions[key] = condition
    return samples, descriptions, quantities.values()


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


def _matches_group(series, group, refs, figure_refs, sources):
    """必须有本组直接出处，其他图的证据和矛盾图号不能用锚点覆盖。"""
    cited = set(series["evidence_ids"]) & refs
    if not any(ref in group["caption_ids"] or ref in group["text_ids"] or sources[ref].get("figure_analysis")
               or sources[ref].get("figure_text") for ref in cited):
        return False
    if any(ref in figure_refs or sources[ref]["origin"] == "figure" for ref in evidence_references(series) - refs):
        return False
    return figure_label_matches(series.get("source", {}).get("figure"), group["location"])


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
