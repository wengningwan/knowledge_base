"""把独立查漏和数表覆盖与已核实栏目比较。"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
from itertools import chain

from yuxi.knowledge.adsorption_contract import REGISTRIES, UNRESOLVED_TABLE_METRIC, Notice, field_pointer
from yuxi.knowledge.paper_grounding import (
    audit_prose_value,
    mentions_reported_subject,
    same_reported_unit,
    source_value_spans,
)
from yuxi.knowledge.paper_observation_merge import reported_conditions_key
from yuxi.knowledge.paper_sources import compact_source, reported_figure_ids, reported_sample_names
from yuxi.knowledge.structure_tables import table_grid
from yuxi.knowledge.table_observations import (
    read_reported_quantity,
    table_named_in_sources,
    table_named_in_text,
    table_rows,
)

_FIT_TARGETS = {"model_parameters", "fit_quality_summary"}
_RESULT_TARGETS = {*_FIT_TARGETS, "observations", "conditions", "result_details"}


def retain_reported_missing(record: dict, sources: dict) -> None:
    """发布明确来自作者的缺失说明，工作组缺少输入留给整篇核对。"""
    absence = re.compile(
        r"未(?:公开|提供|报告|测定|列出|给出|获得)|不可用|无可用数据|"
        r"\b(?:not (?:available|reported|provided|measured|determined|recorded)|data unavailable)\b", re.I,
    )
    record["missing_information"] = [
        item for item in record["missing_information"]
        if item["status"] not in {"not_reported", "unavailable"} or any(
            absence.search(sources[ref]["quote"]) for ref in item.get("evidence_ids", ())
        )
    ]
    runs = {run["run_id"]: run["evidence_ids"] for run in record["experiment_runs"]}
    own_tables = [
        sources[entry["evidence_id"]] for entry in record["evidence"]
        if entry["extraction_origin"] == "table" and entry["provenance_scope"] == "this_work"
        and entry["evidence_id"] in sources
    ]
    unavailable = re.compile(r"未(?:提供|给出|列出)的(?=\s*(?:表|table)\s*[a-z]?\d)", re.I)
    for item in record["missing_information"]:
        refs = runs.get(item["record_id"])
        if (not refs or item["status"] != "needs_review" or not unavailable.search(item["reason"])
                or any(absence.search(sources[ref]["quote"]) for ref in item.get("evidence_ids", ()))):
            continue
        # 仅撤去批次可见性推断，保留取值冲突和原始引用。
        matches = [table for table in own_tables if table_named_in_text(table, item["reason"])]
        if len(matches) == 1 and table_named_in_sources(matches[0], refs, sources):
            text = matches[0]["quote"]
            if (grid := table_grid(text, 0, len(text))) and grid.rows:
                item["reason"] = unavailable.sub("", item["reason"])


def reuse_candidate_reviews(audit_facts, pending, candidates, decisions, entries, comparisons, facts):
    """只对同次复核的重复提示使用结论，独立清单缺口和原文冲突不参与消除。"""
    if not candidates or not decisions:
        return audit_facts, pending

    def position(item):
        """同一段可有多个相同读数，按原文编号和数值位置区分。"""
        return item["run_id"], item["evidence_id"], item["value_span_id"]

    opinions = defaultdict(list)
    for decision in decisions:
        if cid := decision.get("candidate_id"):
            opinions[cid].append(decision)
    by_position = defaultdict(list)
    for candidate in candidates.values():
        if candidate.get("value_span_id"):
            by_position[position(candidate)].append(candidate)
    inventory = defaultdict(list)
    for original, current in zip(entries, comparisons, strict=True):
        if "value_span_id" in original:
            inventory[position(original)].append((original, current))
    published = defaultdict(list)
    for fact in facts:
        for anchor in fact["anchors"]:
            if "value_span_id" in anchor:
                published[fact["run_id"], anchor["evidence_id"], anchor["value_span_id"]].append(fact)

    resolved, notes = set(), {}
    for key, group in by_position.items():
        if len(group) != 1:
            continue
        candidate = group[0]
        reviews = opinions[candidate["candidate_id"]]
        if len(reviews) != 1 or reviews[0]["outcome"] == "invalid":
            continue
        review = reviews[0]
        if review["outcome"] != "verified":
            status = {
                "manual": "AI 建议人工判断", "reject": "AI 建议不采用",
                "conflict": "AI 标记原文冲突，需人工判断",
                "unverified": "AI 的建议未通过最终核验",
            }[review["outcome"]]
            notes[key] = f"{status}。{review['reason'].strip()}"
            continue
        if len(inventory[key]) != 1:
            continue
        original, current = inventory[key][0]
        destination = current["run_id"], current["evidence_id"], current["value_span_id"]
        if len(published[destination]) != 1:
            continue
        fact = published[destination][0]
        corrected = {**candidate, **{k: review[k] for k in ("sample_state_id", "entity_id", "conditions") if k in review}}
        if (current["status"] != "accepted" or not _same_review_scope(corrected, fact)
                or _raw_key(fact["raw_text"]) != _raw_key(current["raw_text"])):
            continue
        # 只有同一候选实际发布后才能结清旧称谓对应的重复事项。
        previous = (original["metric"], original.get("subject"))
        accepted = (current["metric"], current.get("subject"))
        expected = tuple(review[field].strip() if field in review else candidate.get(field)
                         for field in ("metric", "subject"))
        if previous != (candidate["metric"], candidate.get("subject")) or accepted != expected:
            continue
        resolved.add((destination, accepted, current["raw_text"]))
        if destination == key:
            resolved.add((key, previous, current["raw_text"]))

    def duplicate(item):
        """仅核销同名同对象同原值的观测，字段缺失或其他栏目继续核对。"""
        if (item["target"] != "observations" or not item.get("value_span_id") or not item.get("raw_text")
                or item.get("subject_evidence_id") or len(item["evidence_ids"]) != 1):
            return False
        key = (item.get("run_id"), item["evidence_ids"][0], item["value_span_id"])
        return (key, (item["name"], item.get("subject")), item["raw_text"]) in resolved

    remaining = []
    for item in pending:
        key = (item.get("run_id"), item["evidence_ids"][0], item.get("value_span_id"))
        group = by_position.get(key, ())
        if len(group) != 1:
            remaining.append(item)
            continue
        candidate = group[0]
        if (item.get("series_set_id") == candidate.get("series_set_id")
                and item.get("source_observation_id") == candidate["observation_id"]
                and item.get("fit_result") == candidate.get("fit_result")
                and _same_review_scope(candidate, item)):
            if duplicate(item) and item.get("submitted_raw") in (None, item["raw_text"]):
                continue
            if (key in notes and item["name"] == candidate["metric"]
                    and item.get("subject") == candidate.get("subject")):
                item = {**item, "reason": f"{item['reason']} {notes[key]}"}
        remaining.append(item)
    return [item for item in audit_facts if not duplicate(item)], remaining


def _same_review_scope(candidate, item):
    """样品、物质和全部条件一致时才共享复核判断。"""
    return (
        not item.get("sample_state_ids")
        and candidate.get("sample_state_id") == item.get("sample_state_id")
        and candidate.get("entity_id") == item.get("entity_id")
        and reported_conditions_key(candidate["conditions"]) == reported_conditions_key(item["conditions"])
    )


def paper_validation_issues(
    record: dict, notices: list[Notice], sources: dict, audit_facts: list[dict], table_gaps: list[dict],
    *, source_index: dict, decisions: list[dict], review_context: dict,
    review_candidates: list[dict] | None = None, reported_conflicts=(),
) -> tuple[list[dict], list[dict]]:
    """将原文待办写入规范栏目，以同一编号关联缺失说明。"""
    notices = _review_position_notices(record, notices, sources, source_index)
    facts, diagnostics = _review_findings(record, notices, sources, audit_facts, table_gaps, review_candidates)
    group_table_sample_questions(facts, table_gaps, decisions, record["sample_states"])
    valid_ids = {record["record_id"], *(item[key] for name, key in REGISTRIES.items() for item in record[name])}
    runs = {run["run_id"]: run for run in record["experiment_runs"]}
    add_reported_conflicts(facts, runs, sources, reported_conflicts)
    add_result_disagreements(facts, record)
    add_figure_sign_questions(facts, record, sources)
    add_table_label_questions(facts, record, sources, runs)
    missing = {item["missing_id"]: item for item in record["missing_information"]}
    issues, tasks = [], []
    for index, (identity, finding) in enumerate(chain(facts.items(), ((None, item) for item in diagnostics)), 1):
        refs, message = finding["evidence_ids"], finding["message"]
        run_id, candidate_id = finding.get("run_id"), finding.get("record_id")
        token = sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:32] if identity else None
        issue_id = f"issue:review:{token}" if token else f"issue:filtered:{index}"
        issue = {
            "issue_id": issue_id, "issue_type": finding["issue_type"], "severity": "warning", "message": message,
            "record_ids": [next((key for key in (candidate_id, run_id) if key in valid_ids), record["record_id"])],
            **({"evidence_ids": refs} if refs else {}),
        }
        issues.append(issue)
        if identity is None:
            continue
        if "comparison" in finding:
            review_context[issue_id] = {"comparison": finding["comparison"]}
        field = finding["field"]
        run = runs.get(run_id, {})
        target = field["target"]
        review_kind = "candidate" if finding["kind"] == "conflict" or field.get("raw_text") else "missing"
        if target not in {"observations", "synthesis_routes"}:
            review_kind = "source"
        issue["review_kind"] = review_kind
        issue["candidate"] = {
            "target": target, "name": field["name"],
            **({"sample": field["subject"]} if field.get("subject") else {}),
            **({"test": method} if (method := run.get("technique") or run.get("method")) else {}),
            **({"run_id": run_id} if run else {}),
            **({"raw_text": field["raw_text"]} if "raw_text" in field else {}),
            **{key: finding[key] for key in ("row", "column", "table_values", "sample_state_ids") if key in finding},
        }
        tasks.append(issue)
        missing_ids = finding.get("missing_ids", [])
        if review_kind == "missing" and not missing_ids:
            record["missing_information"].append({
                "missing_id": f"missing:review:{token}", "record_id": issue["record_ids"][0],
                "fields": [f'{target}.{field["name"]}'], "reason": message, "status": "needs_review",
                "evidence_ids": refs, "review_task_ids": [issue_id],
            })
        for missing_id in missing_ids:
            missing[missing_id].setdefault("review_task_ids", []).append(issue_id)
    return issues, tasks


def add_reported_conflicts(facts, runs, sources, conflicts):
    """核对原文明示的两种说法，给同一冲突合并出处与校对入口。"""
    for item in conflicts:
        run_id = item.get("run_id")
        run = runs.get(run_id)
        if run_id is not None and run is None:
            continue
        anchors = {}
        ranges = []
        first_cell = None
        for claim in item["claims"]:
            ref = claim["evidence_ids"][0]
            if ref not in sources:
                break
            if run and ref not in run["evidence_ids"] and not any(
                ref in sources[parent].get("attribution_refs", ()) for parent in run["evidence_ids"]
            ):
                break
            source = sources[ref]
            text = source["quote"]
            if "row" in claim:
                grid = table_grid(text, 0, len(text)) if source["origin"] == "table" else None
                row, column = claim["row"], claim["column"]
                if (
                    grid is None or row < grid.header_rows or (position := grid.cell_span(row, column)) is None
                    or grid.origins[row][column] != (row, column)
                ):
                    break
                cells = next(item["cells"] for item in table_rows(text, grid) if item["id"] == row)
                quote = cells[column]
                first_cell = first_cell or (ref, row, column)
            else:
                if source["origin"] == "table":
                    break
                quote = claim["quote"]
                positions = _literal_occurrences(quote, text)
                if len(positions) != 1:
                    break
                position = positions[0]
            if not re.search(r"\d", quote):
                break
            left, right = (source["start_char"] + offset for offset in position)
            if any(left < end and start < right for start, end in ranges):
                break
            ranges.append((left, right))
            anchors[ref, *position] = quote
        else:
            if len({_raw_key(quote) for quote in anchors.values()}) < 2:
                continue
            name = item["name"]
            identity = ("reported_conflict", run_id, tuple(sorted(ranges)))
            refs = list(dict.fromkeys(ref for ref, _, _ in anchors))
            cell = {}
            if first_cell:
                ref, row, column = first_cell
                refs = [ref, *(other for other in refs if other != ref)]
                cell = {"row": row, "column": column}
            for key, field in list(facts.items()):
                raw = _raw_key(field["field"].get("raw_text", ""))
                if (
                    field.get("run_id") == run_id and _metric_key(field["field"]["name"]) == _metric_key(name)
                    and raw and set(field["evidence_ids"]) & set(refs)
                    and any(raw in _raw_key(quote) for quote in anchors.values())
                ):
                    del facts[key]
            facts.setdefault(identity, {
                "kind": "conflict", "issue_type": "reported_source_conflict", "run_id": run_id,
                "evidence_ids": refs, "message": item["reason"],
                "field": {"target": "reported_conflict", "name": name,
                          "raw_text": " / ".join(anchors.values())},
                **cell,
            })


def add_result_disagreements(facts, record):
    """把同一实验对象、条件和指标下来自不同位置的矛盾标量归为一次来源复核。"""
    groups = defaultdict(list)
    batches = {s["sample_state_id"]: s["sample_batch_id"] for s in record["sample_states"]}
    single_batch = {run["run_id"] for run in record["experiment_runs"]
                    if len({batches[key] for key in run["sample_state_ids"]}) == 1}
    aliases = {s["sample_state_id"]: {_raw_key(label) for label in reported_sample_names(s)}
               for s in record["sample_states"]}
    aliases.update({
        item["entity_id"]: {_raw_key(item[k]) for k in ("canonical_name", "reported_name", "formula_ascii")
                            if item.get(k)} for item in record["chemical_entities"]
    })
    for obs in record["observations"]:
        scope = {k: obs[k] for k in (
            "sample_state_id", "sample_state_ids", "ordered_species_pair", "condition_context", "series_set_id",
            "data_origin", "composition_basis", "loading_domain", "selectivity",
        ) if k in obs}
        direct = {key: obs[key] for key in ("temperature", "pressure", "loading") if key in obs}
        scope["conditions"] = reported_conditions_key({**obs["conditions"], **direct})
        if re.fullmatch(r"(?:本文)?(?:测量|测定|实测)(?:值|结果)?|measured|experimental", scope.get("data_origin") or "", re.I):
            scope.pop("data_origin")
        for member in obs.get("results", [obs]):
            value = member.get("value", {})
            metric = (member.get("source_text") or {}).get("metric") or member.get("metric_id")
            if (not metric or not metric.strip() or value.get("kind") != "scalar"
                    or "operator" in value or "uncertainty" in value):
                continue
            subject = (member.get("source_text") or {}).get("subject")
            entity = member.get("entity_id") or obs.get("entity_id")
            if subject and any(_raw_key(subject) in aliases.get(key, ())
                               for key in (scope.get("sample_state_id"), entity)):
                subject = None
            if not (entity or subject or scope.get("sample_state_id") or scope.get("sample_state_ids")
                    or obs["run_id"] in single_batch and scope["conditions"]):
                continue
            if not _raw_key(metric):
                continue
            key = (obs["run_id"], json.dumps(scope, sort_keys=True), entity, subject, _raw_key(metric), value.get("basis"))
            groups[key].append((member, value))
    for key, values in groups.items():
        if len(values) < 2:
            continue
        anchors = [member.get("source_text") or {} for member, _ in values]
        if (len(anchors) == 2 and all(anchor.get("_unpaired") for anchor in anchors)
                and len({(a["evidence_id"], a["quote"]) for a in anchors}) == 1
                and anchors[0]["value_span_id"] != anchors[1]["value_span_id"]):
            continue
        _, base = values[0]
        if all(q["value"] == base["value"] and same_reported_unit(q["unit_raw"], base["unit_raw"])
               for _, q in values[1:]):
            continue
        refs = list(dict.fromkeys(ref for member, _ in values for ref in member["evidence_ids"]))
        if not refs or any(
            issue["field"]["target"] == "reported_conflict" and issue.get("run_id") == key[0]
            and _metric_key(issue["field"]["name"]) == _metric_key(key[4])
            and set(issue["evidence_ids"]).issubset(refs) for issue in facts.values()
        ):
            continue
        raw = " / ".join(dict.fromkeys(f"{q['value']} {q['unit_raw'] or ''}".strip() for _, q in values))
        facts["result_disagreement", *key] = {
            "kind": "conflict", "issue_type": "possible_result_disagreement", "run_id": key[0],
            "evidence_ids": refs, "message": f"同一登记范围的 {key[4]} 有不同报告值或单位（{raw}），请核对重复测量或条件。",
            "field": {"target": "reported_conflict", "name": key[4], "raw_text": raw},
        }


def add_table_label_questions(facts, record, sources, runs):
    """用同一实验的样品和压力定位图中直接标注，仅提示超出显示精度的差异。"""
    states = {state["sample_state_id"]: state["reported_name"] for state in record["sample_states"]}
    for obs in record["observations"]:
        if not obs["observation_id"].startswith("obs:table:"):
            continue
        run_id = obs["run_id"]
        run = runs[run_id]
        pressures = [q for k, q in obs["conditions"].items() if _metric_key(k) in {"pressure", "压力"}]
        if (len(pressures) != 1 or pressures[0].get("kind") != "scalar" or not pressures[0].get("unit_raw")
                or "operator" in pressures[0] or "uncertainty" in pressures[0]):
            continue
        pressure = pressures[0]
        state = obs.get("sample_state_id")
        if not state and len(run["sample_state_ids"]) == 1:
            state = run["sample_state_ids"][0]
        sample = states.get(state)
        if not sample:
            continue
        for member in obs["results"]:
            metric, quantity = member["metric_id"], member["value"]
            symbol = re.search(r"[（(]([A-Za-zμ])[\)）]$", metric)
            if not symbol or quantity["kind"] != "scalar" or quantity.get("unit_raw") or "operator" in quantity:
                continue
            cells = member.get("field_evidence", {}).get("/value", {}).get("table_cells", {})
            if len(cells) != 1:
                continue
            table, (row, col) = next(iter(cells.items()))
            for ref in run["evidence_ids"]:
                source = sources[ref]
                if source["origin"] != "figure" or not source.get("figure_analysis"):
                    continue
                labels = source["quote"] + "\n" + source["figure_analysis"]
                if {key for key, name in states.items() if mentions_reported_subject(labels, name)} != {state}:
                    continue
                if not _figure_temperature_matches(labels, obs, run):
                    continue
                for line in source.get("figure_analysis", "").splitlines():
                    if "直接标注" not in line:
                        continue
                    statement = unicodedata.normalize("NFKC", line)
                    values = re.findall(rf"(?<![\w.]){symbol[1]}\s*[:=]\s*([+-]?\d+(?:\.\d+)?)(?![\w.])", statement)
                    points = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*((?:[kMGm]?Pa|bar|atm))\b", statement, re.ASCII)
                    if (len(points) != 1 or len(values) != 1 or points[0][1] != pressure["unit_raw"]
                            or re.search(r"[<>≤≥≈~]\s*\d", statement)
                            or Decimal(points[0][0]) != Decimal(str(pressure["value"]))):
                        continue
                    direct = Decimal(values[0])
                    if abs(direct - Decimal(str(quantity["value"]))) <= Decimal("0.5").scaleb(direct.as_tuple().exponent):
                        continue
                    pair = f'{quantity["raw_text"]} / {values[0]}'
                    facts.setdefault(("figure_table", run_id, ref, table, row, col), {
                        "kind": "conflict", "issue_type": "possible_figure_table_conflict",
                        "run_id": run_id, "evidence_ids": [table, ref], "row": row, "column": col,
                        "field": {"target": "reported_conflict", "name": metric, "subject": sample, "raw_text": pair},
                        "message": f'{sample} 在 {pressure["value"]} {pressure["unit_raw"]} 下表值与图中直接标注可能不一致'
                                   f'（{pair}），请核对原图。已保留原表值。',
                    })


def _figure_temperature_matches(labels, obs, run):
    """明确分温度报告时，图表两端必须能辨认同一温度。"""
    shown = {(Decimal(value), unit) for value, unit in re.findall(
        r"(?<![\d.])([+-]?\d+(?:\.\d+)?)\s*(°C|K)(?![a-zA-Z])",
        unicodedata.normalize("NFKC", labels).replace("−", "-"),
    )}
    for item in (obs, run):
        temperatures = [q for k, q in item["conditions"].items() if _metric_key(k) in {"temperature", "温度", "t"}]
        if not temperatures:
            continue
        if not shown:
            return item is run
        if len(temperatures) != 1 or len(shown) != 1:
            return False
        q = temperatures[0]
        value, unit = next(iter(shown))
        return (isinstance(q.get("value"), (float, int)) and "operator" not in q
                and value == Decimal(str(q["value"])) and same_reported_unit(unit, q.get("unit_raw", q.get("unit"))))
    return not shown


def add_figure_sign_questions(facts, record, sources):
    """只对同实验图中直接标注和正文同量纲同绝对值的异号读数提出核对。"""
    series = {item["series_set_id"]: item for item in record["series_sets"]}
    entities = {item["entity_id"]: item for item in record["chemical_entities"]}
    run_refs = {item["run_id"]: item["evidence_ids"] for item in record["experiment_runs"]}
    for observation in record["observations"]:
        run_id = observation["run_id"]
        curve = series.get(observation.get("series_set_id"))
        if curve and curve["run_id"] != run_id:
            continue
        for member in observation.get("results", [observation]):
            value = member.get("value", {})
            anchor = member.get("source_text")
            if not anchor or not value.get("value") or not value.get("unit_raw"):
                continue
            figures = reported_figure_ids(curve["source"].get("figure") or "") if curve else set()
            if not figures:
                figures = reported_figure_ids(anchor["quote"])
            if len(figures) != 1:
                continue
            figure = figures.pop()
            entity = entities.get(member.get("entity_id") or observation.get("entity_id"), {})
            names = [anchor.get("subject"), entity.get("reported_name"), entity.get("canonical_name"),
                     entity.get("formula_ascii")]
            refs = curve["evidence_ids"] if curve else run_refs[run_id]
            for ref in refs:
                source = sources[ref]
                if source["origin"] != "figure" or not source.get("figure_analysis"):
                    continue
                if raw := _opposite_figure_value(source, figure, names, value):
                    evidence = [anchor["evidence_id"], ref]
                    pair = f'{value["raw_text"]} / {raw}'
                    facts.setdefault(("figure_sign", observation["observation_id"], member["metric_id"], *evidence, pair), {
                        "kind": "conflict", "issue_type": "possible_figure_sign_conflict",
                        "run_id": run_id, "evidence_ids": evidence,
                        "field": {"target": "reported_conflict", "name": member["metric_id"], "raw_text": pair},
                        "message": f'正文与{source["location"]}图像识别值符号相反（{pair}），请核对对象与符号约定。',
                    })


def group_table_sample_questions(facts, table_gaps, decisions, states):
    """把由同一列样品归属决定的已核实表值合为一次确认。"""
    reviews = defaultdict(list)
    for decision in decisions:
        if decision["action"] == "column":
            reviews[decision["evidence_ids"][0], decision["run_id"], decision["column"]].append(decision)
    names = {state["sample_state_id"]: state["reported_name"] for state in states}
    columns = defaultdict(dict)
    for gap in table_gaps:
        if "table_value" in gap:
            ref, row, column = gap["evidence_id"], gap["row"], gap["column"]
            if ("table", ref, row, column) in facts:
                columns[ref, gap["run_id"], column][row] = gap
    for (ref, run_id, column), cells in columns.items():
        if len(cells) < 2:
            continue
        eligible = set.intersection(*(set(item["sample_state_ids"]) for item in cells.values()))
        if not eligible:
            continue
        for row in cells:
            del facts["table", ref, row, column]
        heading = next(iter(cells.values()))["column_label"].strip() or f"原表第 {column + 1} 列"
        message = f"请确认「{heading}」对应的样品状态，确认后保存下列 {len(cells)} 个已核对的原表值。"
        opinions = reviews[ref, run_id, column]
        if len(opinions) == 1 and opinions[0]["outcome"] == "verified":
            state = opinions[0]["sample_state_id"]
            if state in eligible and state in names:
                message += f" 同列已有结果核实为「{names[state]}」，请核对剩余行是否适用。"
        facts["table_sample", ref, run_id, column] = {
            "kind": "conflict", "issue_type": "unresolved_table_sample", "run_id": run_id,
            "evidence_ids": [ref], "column": column, "sample_state_ids": sorted(eligible),
            "field": {"target": "observations", "name": heading},
            "table_values": [cells[row]["table_value"] for row in sorted(cells)],
            "message": message,
        }


def _opposite_figure_value(source, figure, names, value):
    """限定同图和同一标注中的对象，分图编号必须显式出现。"""
    ids = reported_figure_ids(source["location"])
    panel = None
    if figure not in ids:
        match = re.fullmatch(r"(\d+(?:[.-]\d+)*)\(?([a-z])\)?", figure)
        if not match or match[1] not in ids:
            return None
        panel = f"({match[2]})"
    for line in source["figure_analysis"].splitlines():
        for label in re.split("[;；]", line.partition("直接标注")[2]):
            if not label or panel and panel not in label.casefold():
                continue
            if not any(name and mentions_reported_subject(label, name) for name in names):
                continue
            spans = source_value_spans({"origin": "text", "quote": label}, measured_only=True)
            if len(spans) != 1:
                continue
            raw = spans[0]["raw_text"]
            other = re.fullmatch(r"([+−-]?\d+(?:\.\d+)?)\s*(.+)", raw)
            if (other and same_reported_unit(other[2], value["unit_raw"])
                    and Decimal(other[1].replace("−", "-")) == -Decimal(str(value["value"]))):
                return raw
    return None


def _review_position_notices(record, notices, sources, source_index):
    """从正文量值提示中逐项扣除已解释的位置，保留原始扫描和独立的冲突、候选。"""
    runs = {item["run_id"]: item for item in record["experiment_runs"]}
    figures = defaultdict(set)
    for series in record["series_sets"]:
        figures[series["run_id"]].update(reported_figure_ids(series["source"].get("figure") or ""))

    remaining = []
    for notice in notices:
        kind = notice[0]
        if kind not in {"unclassified_source_values", "unassigned_source_positions"}:
            remaining.append(notice)
            continue
        details = notice[2]
        (ref,) = details["record"]["evidence_ids"]
        page = source_index[ref]
        owners = set(page.get("methods", ())) | set(page.get("results", ()))
        run = runs.get(next(iter(owners))) if len(owners) == 1 else None
        if page["origin"] != "text" or not run or ref not in run["evidence_ids"]:
            remaining.append(notice)
            continue
        if kind == "unclassified_source_values":
            keys = page.get("pending_spans", ())
        else:
            keys = [key for key, status in page["status"].items() if status == "unassigned"]
        if not keys or any(key not in page["spans"] for key in keys):
            remaining.append(notice)
            continue
        text = sources[ref]["quote"]
        known_figures = reported_figure_ids(text) & figures[run["run_id"]]
        pending = []
        for key in keys:
            left, right = page["spans"][key]
            raw = text[left:right]
            if page.get("status", {}).get(key) == "partial":
                pending.append(raw)
                continue
            if compact_source(raw) in known_figures and re.search(r"(?:图|\bfig(?:ure)?\.?)\s*$", text[:left], re.I):
                continue
            if _registered_condition(run, ref, sources, left, right):
                continue
            pending.append(raw)
        if len(pending) == len(keys):
            remaining.append(notice)
        elif pending:
            message = f"原文中仍有 {len(pending)} 处量值用途待核对，包括{'、'.join(pending[:6])}。"
            remaining.append((kind, message, details))
    return remaining


def _registered_condition(run, ref, sources, left, right):
    """仅认同一子实验内能从原位回查的单个条件，不以相同数字推定用途。"""
    source = sources[ref]
    text = source["quote"]
    raw = text[left:right]
    value = read_reported_quantity(raw)
    if not value or value["kind"] != "scalar" or not value["unit_raw"] or text.count(raw) != 1:
        return False
    start = source["start_char"] + left
    for name, condition in run["conditions"].items():
        literal = condition["raw_text"]
        if (condition.get("value") != value["value"] or condition.get("operator") != value.get("operator")
                or condition.get("uncertainty") is not None or condition.get("basis")
                or not same_reported_unit(condition.get("unit_raw", condition.get("unit")), value["unit_raw"])
                or not literal or text.count(literal) != 1 or literal.count(raw) != 1
                or text.index(literal) + literal.index(raw) != left):
            continue
        proof = run.get("field_evidence", {}).get(field_pointer("conditions", name))
        if proof:
            if any(sources[key]["start_char"] <= start and start + len(raw) <= sources[key]["end_char"]
                   for key in proof["evidence_ids"]):
                return True
            continue
        # 未绑定摘录时只接受明确的投料短语，完整对象必须与条件名对应。
        if literal != raw or len(run["sample_state_ids"]) != 1:
            continue
        label = re.fullmatch(r"(.{2,}?)(?:用量|投加量|添加量|体积|质量| dosage| volume| mass)", name, re.I)
        if not label or not re.match(rf"\s*(?:of\s+)?{re.escape(label[1])}(?=$|[\s,，。；;、]|对|进行)", text[right:]):
            continue
        if re.search(r"(?:采用|取|加入|投加|使用|\busing|\bwith|(?:采用|使用)[^，。；,;\n]+对)\s*$", text[:left], re.I):
            return True
    return False


def _review_findings(record, notices, sources, audit_facts, table_gaps, review_candidates=None):
    """以数据格坐标或正文原文位置归并待办和证据。"""
    runs = {run["run_id"] for run in record["experiment_runs"]}
    source_spans = {}
    entries = _published_fields(record, sources, source_spans)
    facts, diagnostics = {}, {}
    audit_owners = defaultdict(dict)
    subjects_by_ref = defaultdict(set)
    sources_by_page = defaultdict(list)
    for ref, source in sources.items():
        sources_by_page[source["page"]].append((ref, source))
    for item in audit_facts:
        if subject := item.get("subject"):
            subjects_by_ref[item["evidence_ids"][0]].add(subject)

    def diagnostic(finding):
        """相同位置和原因只记一条技术说明。"""
        key = (
            tuple(finding["evidence_ids"]), finding.get("row"), finding.get("column"), finding.get("record_id"),
            finding["message"],
        )
        diagnostics.setdefault(key, finding)

    fit_conflicts = []
    for kind, message, *details in notices:
        if kind in {"unverified_printed_pages", "printed_page_conflict"}:
            continue
        candidate = details[0].get("record") if details else None
        candidate = candidate if isinstance(candidate, dict) else {}
        refs = list(dict.fromkeys(ref for ref in _candidate_refs(candidate) if isinstance(ref, str) and ref in sources))
        key = REGISTRIES.get(details[0].get("collection")) if details else None
        run_id, candidate_id = candidate.get("run_id"), candidate.get(key)
        finding = {
            "kind": "diagnostic", "issue_type": kind, "message": message, "evidence_ids": refs,
            **({"run_id": run_id} if isinstance(run_id, str) and run_id in runs else {}),
            **({"record_id": candidate_id} if isinstance(candidate_id, str) else {}),
        }
        if kind in {"unmatched_sample_labels", "ambiguous_recipe_row", "conflicting_sample_factor",
                    "unverified_sample_matrix", "ambiguous_sample_alias"} and refs:
            issue = facts.setdefault(("sample_labels", refs[0]), {
                "kind": "gap", "issue_type": kind, "message": message, "evidence_ids": [refs[0]],
                "field": {"target": "sample_batches", "name": "样品标签与配方、状态的对应关系"},
            })
            if message not in issue["message"]:
                issue["message"] += " " + message
        elif kind == "unmatched_cycle_states" and refs:
            facts.setdefault((kind, run_id, refs[0]), {
                **finding, "kind": "gap", "field": {"target": "sample_states", "name": "实测轮次与样品状态"},
            })
        elif kind == "unverified_shared_quantity" and refs:
            facts.setdefault((kind, candidate_id, message), {
                **finding, "kind": "gap", "field": {"target": "evidence", "name": "配方与实验参数的原值"},
            })
        elif kind == "ambiguous_result_scope" and refs and details[0].get("comparison"):
            comparison = details[0]["comparison"]
            key = (kind, run_id, comparison["field"], comparison["name"],
                   json.dumps(comparison["proposed"], ensure_ascii=False, sort_keys=True))
            facts.setdefault(key, {
                **finding, "kind": "gap", "comparison": comparison,
                "field": {"target": "evidence", "name": comparison["name"]},
            })
        elif kind == "unresolved_candidate_review" and refs:
            facts.setdefault((kind, run_id, tuple(refs), message), {
                **finding, "kind": "gap", "field": {"target": "evidence", "name": "候选与原文的对应关系"},
            })
        elif kind in {"unassigned_source_positions", "unclassified_source_values", "unassigned_experimental_sources",
                      "unresolved_experiment_results", "unread_figure_image", "incomplete_local_review",
                      "unverified_table_axis", "ambiguous_result_scope", "discarded_audit_regression"} and refs:
            facts.setdefault((kind, run_id, tuple(refs)), {
                **finding, "kind": "gap", "field": {"target": "evidence", "name": "原文归属与覆盖"},
            })
        elif kind == "unverified_method_species" and refs:
            facts.setdefault(("method_species", run_id), {
                **finding, "kind": "conflict", "field": {"target": "experiment_runs", "name": "测试气体"},
            })
        elif (
            kind == "ambiguous_fit_parameter" and refs and candidate.get("fit_target")
            and (name := candidate.get("metric"))
        ):
            field = {
                "target": candidate["fit_target"], "name": name,
                **({"subject": candidate["subject"]} if candidate.get("subject") else {}),
                "raw_text": " / ".join(candidate.get("values", [])),
            }
            fit_conflicts.append({**finding, "kind": "conflict", "field": field})
        else:
            diagnostic(finding)

    for item in audit_facts:
        ref = item["evidence_ids"][0]
        source = sources[ref]
        if source["origin"] == "table":
            continue
        located = _audit_location(item, source, sources, source_spans, subjects_by_ref[ref])
        if located is None:
            diagnostic({
                "kind": "diagnostic", "issue_type": "unverified_audit_reference", "evidence_ids": [ref],
                "message": "独立查漏提交的原文短句、量名、主体或取值无法一同定位。",
            })
            continue
        left, right, raw = located
        start, end = source["start_char"] + left, source["start_char"] + right
        run_id, target = item.get("run_id"), item["target"]
        field = {key: item[key] for key in ("target", "name", "subject") if key in item}
        if raw:
            field["raw_text"] = raw
        visual = end > source["end_char"]
        matching_refs = [ref] if visual else [
            other for other, entry in sources_by_page[source["page"]]
            if entry["start_char"] <= start < end <= entry["end_char"]
        ]
        if _published(field, run_id, matching_refs, entries, None if visual else (start, end)):
            continue
        if any(
            (run_id is None or conflict.get("run_id") == run_id) and conflict["field"]["target"] == target
            and _metric_key(conflict["field"]["name"]) == _metric_key(item["name"])
            and _metric_key(conflict["field"].get("subject", "")) == _metric_key(item.get("subject", ""))
            and set(matching_refs).intersection(conflict["evidence_ids"])
            for conflict in fit_conflicts
        ):
            continue
        identity = (
            ref if visual else "text", source["page"], start, end, target,
            _metric_key(item["name"]), _metric_key(item.get("subject", "")),
        )
        subject = f'「{item["subject"]}」的' if item.get("subject") else ""
        value = f"（原文 {raw}）" if raw else ""
        refs = [ref]
        if item.get("subject") and (subject_ref := item.get("subject_evidence_id")) and subject_ref != ref:
            refs.append(subject_ref)
        finding = audit_owners[identity].setdefault(run_id, {
            "kind": "gap", "issue_type": "unresolved_paper_fact",
            "location": None if visual else (start, end),
            "message": f'{subject}「{item["name"]}」{value}尚未核实到对应栏目。',
            "field": field, "evidence_ids": [], **({"run_id": run_id} if run_id else {}),
        })
        finding["evidence_ids"] = list(dict.fromkeys([*finding["evidence_ids"], *refs]))

    for identity, owners in audit_owners.items():
        common = owners.pop(None, None) if len(owners) > 1 else None
        for run_id, finding in owners.items():
            if common:
                finding["evidence_ids"] = list(dict.fromkeys([*finding["evidence_ids"], *common["evidence_ids"]]))
            facts[(*identity, run_id)] = finding

    for finding in fit_conflicts:
        field = finding["field"]
        identity = (
            "fit", finding.get("run_id"), field["target"], _metric_key(field["name"]),
            _metric_key(field.get("subject", "")), tuple(sorted(finding["evidence_ids"])),
        )
        facts.setdefault(identity, finding)

    # 保留覆盖索引中的逐格坐标，校对时只解决一次共同的整表归属问题。
    unmapped = {gap["evidence_id"]: gap for gap in table_gaps if gap.get("unmapped")}
    for ref, gap in unmapped.items():
        facts["mapping", ref] = {
            "kind": "gap", "issue_type": "unresolved_table_evidence", "message": gap["reason"],
            "field": {"target": "evidence", "name": "数表的实验归属与行列用途"},
            "run_id": gap.get("run_id"), "evidence_ids": [ref],
        }
    for gap in table_gaps:
        ref, row, column = gap["evidence_id"], gap.get("row"), gap.get("column")
        if ref in unmapped and gap["reason"] == unmapped[ref]["reason"] and not gap.get("manual"):
            continue
        metric, raw = gap.get("metric", "").strip(), gap.get("raw_value", "")
        point = row is not None and column is not None
        message = gap["reason"]
        if point:
            location = f"原表第 {row + 1} 行第 {column + 1} 列"
            label = f"「{metric}」" if metric else ""
            value = f"{label}原值 {raw}。" if raw else ""
            message = f"{location}。{value}{message}"
        finding = {
            "kind": "table", "issue_type": "unresolved_table_evidence", "message": message, "evidence_ids": [ref],
            **({key: gap[key] for key in ("row", "column", "run_id", "role") if key in gap}),
        }
        if point and raw and (gap.get("manual") or gap.get("role") == "unclassified"):
            identity = ("table", ref, row, column)
            if not metric:
                finding["issue_type"] = UNRESOLVED_TABLE_METRIC
                finding["message"] += " 请核对并填写指标名。"
            finding.update(
                kind="conflict",
                field={"target": "observations", "name": metric or location, "raw_text": raw},
            )
            existing = facts.setdefault(identity, finding)
            if existing is not finding and message not in existing["message"]:
                existing["message"] += f" {gap['reason']}"
        else:
            diagnostic(finding)

    for series in record["series_sets"]:
        if series["source"]["data_availability"] != "needs_review":
            continue
        refs = list(dict.fromkeys([
            *series["evidence_ids"], *series["x"].get("evidence_ids", []), *series["y"].get("evidence_ids", []),
        ]))
        if not refs:
            continue
        table_refs = [ref for ref in refs if sources[ref]["origin"] == "table"]
        if not table_refs and series.get("axis_consistency_status") != "needs_review":
            continue
        figure = series["source"].get("figure") or series["series_kind"]
        identity = ("curve", series["series_set_id"])
        facts[identity] = {
            "kind": "conflict", "issue_type": "unresolved_curve_binding", "run_id": series["run_id"],
            "record_id": series["series_set_id"], "evidence_ids": list(dict.fromkeys([*table_refs, *refs])),
            "field": {"target": "series_sets", "name": figure},
            "message": f"「{figure}」仍缺少可核实的图轴与原文对应关系。",
        }
    for item in review_candidates or ():
        if "row" in item and item["evidence_ids"][0] in unmapped:
            continue
        _add_review_candidate(item, facts, sources, entries, source_spans)
    _link_missing_fields(record, sources, entries, facts, diagnostic)
    return facts, list(diagnostics.values())


def _add_review_candidate(item, facts, sources, entries, source_spans):
    """保留已定位原值，并按实际原文范围及字段身份归并候选。"""
    refs = list(dict.fromkeys(ref for ref in item["evidence_ids"] if ref in sources))
    if not refs or not item["name"].strip():
        return
    target, name = item["target"], item["name"]
    raw, subject, run_id = item.get("raw_text", ""), item.get("subject") or "", item.get("run_id")
    row, column = item.get("row"), item.get("column")
    primary_ref = refs[0]
    table = row is not None and column is not None
    found = []
    if table:
        cells = next((item["cells"] for item in table_rows(sources[primary_ref]["quote"]) if item["id"] == row), [])
        if not raw or not 0 <= column < len(cells):
            return
        identity = ("table", primary_ref, row, column)
        if _raw_key(raw) != _raw_key(cells[column]):
            parts = re.split(r"[/;；、|]", cells[column])
            if _raw_key(raw) not in {_raw_key(part) for part in parts}:
                return
            finding = facts.setdefault(identity, {
                "kind": "gap", "issue_type": "unresolved_table_component", "run_id": run_id,
                "evidence_ids": refs, "row": row, "column": column,
                "message": f"原表第 {row + 1} 行第 {column + 1} 列，原格 {cells[column]}。",
                "field": {"target": "evidence", "name": "同格分量与条件的对应关系"},
            })
            message = f"{name} 分量 {raw}。{item['reason']}"
            if message not in finding["message"]:
                finding["message"] += message
            return
        if identity in facts:
            found.append(facts[identity])
    else:
        positions = {
            (sources[ref]["start_char"] + left, sources[ref]["start_char"] + right) for ref in refs
            for left, right in _literal_occurrences(raw, sources[ref]["quote"], value=True)
        } if raw else set()
        if raw and not positions:
            return
        if not raw and not any(_metric_key(name) in _metric_key(sources[ref]["quote"]) for ref in refs):
            return
        location = next(iter(positions)) if len(positions) == 1 else None
        if span_id := item.get("value_span_id"):
            span = _value_spans(primary_ref, sources[primary_ref], source_spans).get(span_id)
            if span and _raw_key(span["raw_text"]) == _raw_key(raw):
                offset = sources[primary_ref]["start_char"]
                location = offset + span["start"], offset + span["end"]
        scope = (item.get("sample_state_id"), tuple(sorted(item.get("sample_state_ids", ()))),
                 item.get("entity_id"), json.dumps(reported_conditions_key(item.get("conditions", {})), sort_keys=True))
        identity = ("candidate", target, _metric_key(name), _metric_key(subject), _raw_key(raw), run_id,
                    location or tuple(refs), scope)
        if location and not any(scope[:3]) and not item.get("conditions"):
            related = [ref for ref, source in sources.items() if source["start_char"] <= location[0]
                       and location[1] <= source["end_char"]]
            if _published(item, run_id, related, entries, location):
                return
        compatible = []
        for entry in facts.values():
            field = entry["field"]
            if (field["target"] == target and _metric_key(field["name"]) == _metric_key(name)
                    and _metric_key(field.get("subject", "")) == _metric_key(subject)
                    and _raw_key(field.get("raw_text", "")) == _raw_key(raw)
                    and entry.get("run_id") == run_id):
                other = entry.get("scope", (None, (), None, "{}"))
                if other == scope and entry.get("location") == location and (
                    location or set(refs).intersection(entry["evidence_ids"])
                ):
                    found.append(entry)
                elif (location and location == entry.get("location") and run_id and raw
                      and ("scope" in entry or entry["issue_type"] == "unresolved_paper_fact")
                      and all(not a or not b or a == b for a, b in zip(scope[:3], other[:3], strict=True))
                      and (scope[3] == other[3] or "{}" in (scope[3], other[3]))):
                    compatible.append(entry)
        if not found and len(compatible) == 1:
            found = compatible
            old = found[0].get("scope", (None, (), None, "{}"))
            subjects = tuple(a or b for a, b in zip(scope[:3], old[:3], strict=True))
            found[0]["scope"] = (*subjects, old[3] if scope[3] == "{}" else scope[3])
    if found:
        for entry in found:
            entry["evidence_ids"] = list(dict.fromkeys([*entry["evidence_ids"], *refs]))
            if item["reason"] not in entry["message"]:
                entry["message"] += f' {item["reason"]}'
        return
    facts[identity] = {
        "kind": "conflict" if raw else "gap", "issue_type": "unresolved_paper_candidate", "message": item["reason"],
        "run_id": run_id, "record_id": item.get("record_id"), "evidence_ids": refs,
        "field": {"target": target, "name": name, **({"subject": subject} if subject else {}),
                  **({"raw_text": raw} if raw else {})},
        **({"row": row, "column": column} if table else {"scope": scope, "location": location}),
    }


def _link_missing_fields(record, sources, entries, facts, diagnostic):
    """缺失说明与校验疑点复用同一原文任务身份。"""
    runs = {run["run_id"] for run in record["experiment_runs"]}
    run_by_record = {item[key]: item.get("run_id") for collection, key in REGISTRIES.items()
                     for item in record[collection]}
    for missing in record["missing_information"]:
        if missing["status"] != "needs_review" or not (refs := missing.get("evidence_ids")):
            continue
        record_id = missing["record_id"]
        run_id = record_id if record_id in runs else run_by_record.get(record_id)
        for name in missing["fields"]:
            target = "observations"
            lead, separator, label = name.partition(".")
            if separator and lead in {*_RESULT_TARGETS, "parameter_definitions", "series_sets", "synthesis_routes"}:
                target, name = lead, label
            if not (metric := _metric_key(name)):
                continue
            field = {"target": target, "name": name}
            matching = [
                entry for entry in facts.values() if entry["field"]["target"] == target
                and _metric_key(entry["field"]["name"]) == metric
                and (not run_id or not entry.get("run_id") or run_id == entry["run_id"])
                and set(refs).intersection(entry["evidence_ids"])
            ]
            if not matching and not _published(field, run_id, refs, entries, None):
                finding = {
                    "kind": "gap", "issue_type": "unresolved_reported_field", "run_id": run_id, "record_id": record_id,
                    "evidence_ids": refs, "field": field, "message": f'「{name}」仍需核对。{missing["reason"]}',
                }
                if any(metric in _metric_key(sources[ref]["quote"]) for ref in refs):
                    matching.append(facts.setdefault(("missing", record_id, target, metric), finding))
                else:
                    diagnostic({**finding, "kind": "diagnostic"})
            for entry in matching:
                ids = entry.setdefault("missing_ids", [])
                if missing["missing_id"] not in ids:
                    ids.append(missing["missing_id"])


def _audit_location(item, source, sources, source_spans, subjects):
    """定位独立读出的实际字面陈述，拒绝仅有出处编号的猜测。"""
    ref = item["evidence_ids"][0]
    quote = item["quote"]
    text = source["quote"] + (f'\n{source["figure_text"]}' if source.get("figure_text") else "")
    quoted = _literal_occurrences(quote, text)
    name = _metric_key(item["name"])
    if not quoted or not name or name not in _metric_key(quote):
        return None
    raw = item.get("raw_text", "")
    if value_span_id := item.get("value_span_id"):
        value = _value_spans(ref, source, source_spans).get(value_span_id)
        if value is None or (raw and _raw_key(raw) != _raw_key(value["raw_text"])):
            return None
        left, right = value["start"], value["end"]
        raw = value["raw_text"]
        quoted = [match for match in quoted if match[0] <= left < right <= match[1]]
    elif not raw and item["target"] in _FIT_TARGETS:
        return None
    if len(quoted) != 1:
        return None
    start, end = quoted[0]
    if raw and not value_span_id:
        values = _literal_occurrences(raw, text, value=True)
        selected = [(left, right) for left, right in values if start <= left < right <= end]
        if len(selected) != 1:
            return None
        left, right = selected[0]
    if subject := item.get("subject"):
        if subject_ref := item.get("subject_evidence_id"):
            context = sources.get(subject_ref)
            if context is None or context["page"] != source["page"] or (
                subject_ref != ref and not 0 <= source["start_char"] - context["end_char"] <= 4
            ):
                return None
            subject_text = context["quote"]
        else:
            subject_text = text[:end]
        if not (name := _metric_key(subject)) or name not in _metric_key(subject_text):
            return None
    if raw:
        start, end = left, right
        if source["origin"] == "text" and item["target"] in {"observations", *_FIT_TARGETS} and re.search(r"\d", raw):
            if not value_span_id:
                value_span_id = next((
                    key for key, span in _value_spans(ref, source, source_spans).items()
                    if (span["start"], span["end"]) == (start, end)
                ), None)
            subject_ref = item.get("subject_evidence_id")
            if value_span_id is None or not audit_prose_value(
                source, metric=item["name"], quote=quote, value_span_id=value_span_id,
                subject=item.get("subject"), subjects=subjects,
                subject_source=sources[subject_ref] if subject_ref and subject_ref != ref else None,
            ):
                return None
    return start, end, raw


def _published_fields(record, sources, source_spans):
    """按出处登记已进入正式栏目的量名、主体及原值。"""
    entries = defaultdict(list)
    runs = {run["run_id"]: run for run in record["experiment_runs"]}
    names = {item["sample_state_id"]: item["reported_name"] for item in record["sample_states"]}
    entities = {item["entity_id"]: item["reported_name"] for item in record["chemical_entities"]}
    observation_runs = {item["observation_id"]: item["run_id"] for item in record["observations"]}

    def add(target, refs, labels, run_id=None, subjects=(), raw="", proof=None):
        """登记已发布的原文对照键。"""
        entry = (
            run_id, {_metric_key(label) for label in labels if label},
            {_metric_key(subject) for subject in subjects if subject}, _raw_key(raw),
        )
        for ref in refs:
            if proof and ref != proof["evidence_id"] and ref == proof.get("subject_evidence_id"):
                continue
            locations = None
            if raw and sources[ref]["origin"] == "text" and re.search(r"\d", raw):
                source = sources[ref]
                start = source["start_char"]
                if proof and proof.get("evidence_id") == ref and "value_span_id" in proof:
                    value = _value_spans(ref, source, source_spans).get(proof["value_span_id"])
                    if value:
                        locations = {(start + value["start"], start + value["end"])}
                if locations is None:
                    spans = _literal_occurrences(raw, source["quote"], value=True)
                    if len(spans) == 1:
                        left, right = spans[0]
                        locations = {(start + left, start + right)}
            entries[(target, ref)].append((*entry, locations))

    def conditions(run_id, refs, values, subjects=()):
        """条件必须在对应出处中同时出现名称与值。"""
        for name, value in values.items():
            raw = value.get("raw_text", "") if isinstance(value, dict) else str(value)
            selected = [ref for ref in refs if _metric_key(name) in _metric_key(sources[ref]["quote"]) and (
                not raw or _literal_occurrences(raw, sources[ref]["quote"], value=True)
            )]
            add("conditions", selected, [name], run_id, subjects, raw)

    for target, key in (
        ("chemical_entities", "reported_name"), ("material_identities", "reported_family_name"),
        ("sample_batches", "reported_name"), ("sample_states", "reported_name"),
    ):
        for item in record[target]:
            add(target, item["evidence_ids"], [item[key], item.get("abbreviation")], subjects=[item[key]])
    for route in record["synthesis_routes"]:
        samples = [names[ref] for ref in route["target_sample_state_ids"]]
        add("synthesis_routes", route["evidence_ids"], [route["route_name"]], subjects=samples)
        for operation in route["operations"]:
            add("synthesis_routes", operation["evidence_ids"], [operation["operation_type"]], subjects=samples)
            conditions(None, operation["evidence_ids"], operation["conditions"], samples)
    for run_id, run in runs.items():
        refs = run["evidence_ids"]
        subjects = [
            *(names[ref] for ref in run["sample_state_ids"]),
            *(entities[ref] for ref in run["species_entity_ids"]),
        ]
        add("experiment_runs", refs, [run["run_type"], run["method"], run.get("technique")], run_id, subjects)
        conditions(run_id, refs, run["conditions"], subjects)
        conditions(run_id, refs, {
            name: value for name, value in run.items() if isinstance(value, dict) and "raw_text" in value
        }, subjects)
        for name, definition in run.get("parameter_definitions", {}).items():
            add("parameter_definitions", refs, [name], run_id, subjects, definition)
    for series in record["series_sets"]:
        subjects = [
            name for member in series["series_members"]
            for name in (member.get("label"), names.get(member["sample_state_id"]), entities.get(member["entity_id"]))
        ]
        add("series_sets", series["evidence_ids"], [series["source"].get("figure"), series["series_kind"]],
            series["run_id"], subjects)
        for axis in (series["x"], series["y"]):
            add("series_sets", axis.get("evidence_ids", series["evidence_ids"]), [axis["quantity"], axis.get("symbol")],
                series["run_id"], subjects, axis.get("unit_raw") or axis["unit"] or "")
    for claim in record["mechanism_claims"]:
        destinations = {
            observation_runs[ref] for ref in claim["supported_by_observation_ids"] if ref in observation_runs
        }
        for run_id in destinations or {None}:
            add("mechanism_claims", claim["evidence_ids"], [claim["claim"], claim["claim_type"]],
                run_id, raw=claim["claim"])
    for observation in record["observations"]:
        run_id = observation["run_id"]
        state = names.get(observation.get("sample_state_id"))
        conditions(run_id, observation["evidence_ids"], observation["conditions"], [state])
        for result in observation.get("results", [observation]):
            proof, value = result.get("source_text", {}), result.get("value", {})
            metric, basis = result["metric_id"], value.get("basis", "")
            entity = entities.get(result.get("entity_id") or observation.get("entity_id"))
            subjects = [proof.get("subject"), entity, state]
            raw = value.get("raw_text", result.get("result", ""))
            refs = result["evidence_ids"]
            labels = [metric, proof.get("metric"), basis, metric + basis]
            labels.extend(
                subject + label for subject in subjects if subject for label in (metric, proof.get("metric")) if label
            )
            add("observations", refs, labels,
                run_id, subjects, raw, proof)
            for name, detail in result.get("result_details", {}).items():
                literal = detail["raw_text"]
                selected = [ref for ref in refs if _metric_key(name) in _metric_key(sources[ref]["quote"])
                            and _literal_occurrences(literal, sources[ref]["quote"], value=True)]
                add("result_details", selected, [name], run_id, subjects, literal)
            if fit := result.get("fit_result"):
                column, name = fit["target"], fit["name"]
                reported = runs[run_id].get(column) or {}
                keys = {_metric_key(name), *(_metric_key(f"{subject} · {name}") for subject in subjects if subject)}
                if any(_metric_key(key) in keys and published == value for key, published in reported.items()):
                    add(column, refs, [name, metric, proof.get("metric")], run_id, subjects, raw, proof)
    return entries


def _published(field, run_id, refs, entries, location):
    """在同一可定位原文上检查目标栏目和实际报告值。"""
    target = field["target"]
    name = _metric_key(field["name"])
    subject = _metric_key(field.get("subject") or "")
    raw = _raw_key(field.get("raw_text", ""))
    targets = (target, "observations") if target == "result_details" and raw else (target,)
    return any(
        (run_id is None or run_id == owner or owner is None and target not in _RESULT_TARGETS)
        and (name in labels or target not in _RESULT_TARGETS and any(name in label for label in labels))
        and (not subject or subject in subjects or any(label.startswith(subject + name) for label in labels))
        and (not raw or raw == actual and (locations is None or location in locations)
             or target == "mechanism_claims" and raw in actual)
        for destination in targets for ref in refs
        for owner, labels, subjects, actual, locations in entries[(destination, ref)]
    )


def _value_spans(ref, source, cache):
    """同一原文只需建立一次数值位置索引。"""
    if ref not in cache:
        cache[ref] = {entry["value_span_id"]: entry for entry in source_value_spans(source)}
    return cache[ref]


def _literal_occurrences(literal, text, *, value=False):
    """定位照录片段，并为数值拒绝小数和计量单位的局部匹配。"""
    pattern = r"\s+".join(map(re.escape, literal.split()))
    if not pattern:
        return []
    if value and re.search(r"\d", literal):
        pattern = rf"(?<![\d.])(?<![<>≤≥≈~+−-]){pattern}(?![\dA-Za-zµμ%‰°℃℉]|[.,]\d|\s*[/·⋅^×])"
    return [match.span() for match in re.finditer(pattern, text)]


def _candidate_refs(candidate):
    """候选只剔除部分成员时采用该部分的出处。"""
    refs = []
    for key in ("results", "operations"):
        if isinstance(members := candidate.get(key), list):
            for member in members:
                if isinstance(member, dict) and isinstance(evidence := member.get("evidence_ids"), list):
                    refs.extend(evidence)
    evidence = candidate.get("evidence_ids")
    return refs or (evidence if isinstance(evidence, list) else [])


def _metric_key(metric):
    """统一原文量名的排版。"""
    return re.sub(r"[\s_$(){}]", "", unicodedata.normalize("NFKC", metric).casefold())


def _raw_key(text):
    """统一报告原值排版，保留计量单位和数量限定。"""
    return re.sub(r"[\s$]", "", unicodedata.normalize("NFKC", text)).replace("−", "-")
