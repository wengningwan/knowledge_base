"""从冻结原文登记预期实验结果，并与逐条核对的正式观测对账。"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable

from yuxi.knowledge.adsorption_contract import Notice
from yuxi.knowledge.adsorption_review import Measurement
from yuxi.knowledge.paper_grounding import (
    is_loss_temperature,
    mentions_reported_subject,
    same_reported_unit,
    source_value_spans,
)
from yuxi.knowledge.paper_observation_merge import grounded_observation_members, reported_conditions_key
from yuxi.knowledge.paper_sources import reported_sample_names

type Position = tuple[str, int, int]
type Candidate = tuple[dict, dict, str | None, str | None]


def prose_inventory_entries(items: list[dict], sources: dict, *, rejected: list[dict] | None = None) -> list[dict]:
    """仅登记程序定位的原值，指标、对象和条件等候选归属留待正式核对。"""
    spans, entries = {}, {}
    for item in items:
        ref = item["evidence_ids"][0]
        span = _value_span(ref, item["value_span_id"], sources, spans)
        if not span:
            if rejected is not None:
                rejected.append(item)
            continue
        if is_loss_temperature(item["metric"], span["raw_text"], span["sentence"], item.get("conditions", {})):
            continue
        scope_fields = ("subject", "sample_state_id", "entity_id", "conditions")
        entry = {
            "run_id": item["run_id"], "evidence_id": ref, "metric": item["metric"],
            "value_span_id": item["value_span_id"], "raw_text": span["raw_text"],
            **{field: item[field] for field in scope_fields if field in item},
        }
        start = sources[ref]["start_char"]
        scope = json.dumps({key: entry.get(key) for key in scope_fields}, sort_keys=True)
        position = (item["run_id"], start + span["start"], start + span["end"], _label(item["metric"]), scope)
        entries.setdefault(position, entry)
    return list(entries.values())


def reconcile_result_inventory(
    entries: list[dict], raw: dict, final: dict, measurements: dict[str, list[Measurement]], notices: list[Notice],
    sources: dict, *, table_gaps: Iterable[dict], table_candidates: list[dict], table_restatements: dict,
) -> list[dict]:
    """用单元格或正文原值位置回读组装结果，记录已找到与已接纳的区别。"""
    spans = {}
    accepted: defaultdict[Position, list[Candidate]] = defaultdict(list)
    submitted: defaultdict[Position, list[Candidate]] = defaultdict(list)
    for observation in final["observations"]:
        proof = measurements.get(observation["observation_id"], ())
        for member, checks in grounded_observation_members(observation, proof):
            if "value" not in member or not checks:
                continue
            _, raw_text, cells, refs = checks[0]
            for ref, (row, column) in cells.items():
                if ref in refs:
                    accepted[ref, row, column].append((observation, member, raw_text, None))
            anchor = member.get("source_text") or {}
            if anchor.get("evidence_id") in refs and (position := _anchor_position(anchor, sources, spans)):
                accepted[position].append((observation, member, raw_text, None))
            for original, restated, original_text in table_restatements.get(id(member), ()):
                if position := _anchor_position(restated["source_text"], sources, spans):
                    accepted[position].append((original, restated, original_text, None))

    rejected = [
        (details.get("record"), message) for kind, message, *rest in notices
        if rest and (details := rest[0]).get("collection") == "observations"
        and kind not in {"discarded_observation_context", "unverified_result_detail", "unverified_fit_parameter"}
    ]
    for observation, reason in [*rejected, *((item, None) for item in raw["observations"])]:
        if not isinstance(observation, dict):
            continue
        members = observation.get("results", [observation])
        for member in members if isinstance(members, list) else ():
            if not isinstance(member, dict):
                continue
            if position := _anchor_position(member.get("source_cell") or member.get("source_text"), sources, spans):
                value = member.get("value")
                raw_text = value.get("raw_text") if isinstance(value, dict) else None
                submitted[position].append((observation, member, raw_text, reason))

    gaps = {}
    for gap in table_gaps:
        if gap.get("role") in {"result", "unclassified"} and "row" in gap:
            gaps[gap.get("run_id"), gap["evidence_id"], gap["row"], gap["column"]] = gap
    projected = defaultdict(list)
    for item in table_candidates:
        projected[item["run_id"], item["evidence_id"], item["row"], item["column"]].append(item)
    alternate_fields = defaultdict(list)
    for run in final["experiment_runs"]:
        alternate_fields[run["run_id"]].extend(
            (run["evidence_ids"], value["raw_text"], "实验条件栏") for value in run["conditions"].values()
        )
    for observation in final["observations"]:
        for member in observation.get("results", [observation]):
            if "value" not in member and member.get("result"):
                alternate_fields[observation["run_id"]].append(
                    (member["evidence_ids"], member["result"], "文字结果栏"),
                )
    sample_names = {item["sample_state_id"]: reported_sample_names(item) for item in final["sample_states"]}
    entity_names = {
        item["entity_id"]: {item[key] for key in ("reported_name", "canonical_name", "formula_ascii") if item.get(key)}
        for item in final["chemical_entities"]
    }

    corrected = _reviewed_expectations(accepted)
    outcomes = []
    for initial in entries:
        entry = initial
        if "value_span_id" in initial:
            key = initial["run_id"], initial["evidence_id"], initial["value_span_id"], initial["metric"]
            options = [anchor for anchor in corrected.get(key, ())
                       if all(initial.get(k) == v for k, v in anchor["_correction"]["previous"].items())]
            if len(options) == 1:
                anchor = options[0]
                entry = {**initial, **anchor["_correction"]["changes"]}
                entry["raw_text"] = _value_span(entry["evidence_id"], entry["value_span_id"], sources, spans)["raw_text"]
        current = initial
        position = _anchor_position(entry, sources, spans)
        status, reason = "missing", "结果提取未返回可定位到该原值的候选。"
        is_cell = "row" in entry
        span = None if is_cell else _value_span(entry["evidence_id"], entry["value_span_id"], sources, spans)
        found = bool(accepted.get(position) or submitted.get(position))
        for verified, candidates in ((True, accepted.get(position)), (False, submitted.get(position))):
            if not candidates:
                continue
            for observation, member, raw_text, rejection in candidates:
                expected = entry
                table_metric = None
                if verified and is_cell and position is not None and observation["observation_id"].startswith("obs:table:"):
                    options = [item for item in projected.get((entry["run_id"], *position), ())
                               if item["metric"] == entry["metric"] and item["raw_text"] == entry["raw_text"]]
                    if len(options) == 1:
                        # 同一格的复核映射已实际生成结果，沿用该版条件，仍须逐项核对正式观测。
                        table_metric = options[0]["metric"]
                        conditions = options[0].get("conditions", {})
                        if entry.get("conditions", {}).keys() <= conditions.keys():
                            expected = {**entry, "conditions": conditions}
                disagreement = _disagreement(
                    expected, observation, member, raw_text, sample_names, entity_names, table_metric,
                    record=final, sentence=span["sentence"] if verified and span else "", rejected=bool(rejection),
                )
                if not disagreement:
                    if verified:
                        current = expected
                    status = "accepted" if verified else "rejected"
                    reason = None if verified else rejection or "已提交候选，但未进入核对后的正式结果。"
                    break
                if status == "missing":
                    status, reason = "mismatched", disagreement
            if status in {"accepted", "rejected"}:
                break
        if is_cell and position is not None and status == "missing":
            coordinate = (entry["run_id"], *position)
            gap = gaps.get(coordinate) or gaps.get((None, *position))
            found = found or coordinate in projected or bool(gap and gap["role"] == "result")
            if gap:
                status, reason = ("rejected" if gap["role"] == "result" else "missing"), gap["reason"]
            elif found:
                status, reason = "rejected", "原表结果格已定位，未通过正式结果核对。"
        elif not is_cell and status != "accepted":
            ref = entry["evidence_id"]
            for refs, text, label in alternate_fields[entry["run_id"]]:
                if ref not in refs or not span or not text:
                    continue
                original = sources[ref]["quote"]
                offset = original.find(text)
                if original.count(text) == 1 and offset <= span["start"] < span["end"] <= offset + len(text):
                    found, status = True, "misplaced"
                    reason = f"原文数值保留在{label}，正式定量结果中缺少该项。"
                    break
        outcomes.append({**current, "found": found, "status": status, **({"reason": reason} if reason else {})})
    return outcomes


def index_published_facts(record, measurements, restatements):
    """从实际存活的值反查原格、原句和合并前的重复出处，保留同格多个事实。"""
    facts = []
    for obs in record["observations"]:
        oid = obs["observation_id"]
        for member, checks in grounded_observation_members(obs, measurements.get(oid, ())):
            if "value" not in member or not checks:
                continue
            _, raw, cells, _ = checks[0]
            anchors = [{"evidence_id": ref, "row": row, "column": col} for ref, (row, col) in cells.items()]
            seen = set()
            for item in [member, *(repeat for _, repeat, _ in restatements.get(id(member), ()))]:
                if (anchor := item.get("source_text")) and "value_span_id" in anchor:
                    position = anchor["evidence_id"], anchor["value_span_id"]
                    if position in seen:
                        continue
                    seen.add(position)
                    anchors.append({key: anchor[key] for key in ("evidence_id", "value_span_id")})
                elif anchor and anchor.get("_adjudicated") and anchor.get("quote"):
                    anchors.append({"evidence_id": anchor["evidence_id"], "quote": anchor["quote"]})
            facts.append({
                "observation_id": oid, "run_id": obs["run_id"], "metric": member["metric_id"], "raw_text": raw,
                "sample_state_id": obs.get("sample_state_id"),
                "entity_id": member.get("entity_id") or obs.get("entity_id"),
                "conditions": obs["conditions"], "anchors": anchors,
            })
    return facts


def result_coverage(runs, entries: list[dict], *, incomplete_runs=()) -> dict:
    """对照首次提交的候选与当前已核实结果。"""
    by_run = defaultdict(list)
    for entry in entries:
        by_run[entry["run_id"]].append(entry)
    incomplete_runs = set(incomplete_runs)
    summaries = []
    for run in runs:
        run_id = run["run_id"]
        items = by_run[run_id]
        gaps = [entry for entry in items if entry.get("status") != "accepted"]
        summaries.append({
            "run_id": run_id, "name": run["name"], "inventory_complete": run_id not in incomplete_runs,
            "basis": "first_pass", "expected": len(items), "found": sum(entry["found"] for entry in items),
            "accepted": len(items) - len(gaps), "entries": items, "gaps": gaps,
        })
    return {
        "inventory_complete": all(run["inventory_complete"] for run in summaries),
        "basis": "first_pass", "expected": sum(run["expected"] for run in summaries),
        "found": sum(run["found"] for run in summaries),
        "accepted": sum(run["accepted"] for run in summaries),
        "runs": summaries,
    }


def _value_span(ref, span_id, sources, spans):
    """缓存每个原文块的数字位置，跳过不可定位的引用。"""
    if not isinstance(ref, str) or not isinstance(span_id, str) or ref not in sources:
        return None
    if ref not in spans:
        spans[ref] = {item["value_span_id"]: item for item in source_value_spans(sources[ref])}
    return spans[ref].get(span_id)


def _anchor_position(anchor, sources, spans) -> Position | None:
    """将原表格和跨重叠块的正文位置转换为同一个对账键。"""
    if not isinstance(anchor, dict) or not isinstance(ref := anchor.get("evidence_id"), str) or ref not in sources:
        return None
    row, column = anchor.get("row"), anchor.get("column")
    if type(row) is int and type(column) is int and sources[ref]["origin"] == "table":
        return ref, row, column
    if span := _value_span(ref, anchor.get("value_span_id"), sources, spans):
        start = sources[ref]["start_char"]
        return "", start + span["start"], start + span["end"]
    return None


def _reviewed_expectations(accepted):
    """从存活的正文及合并证据逆查原候选，允许纠正实验归属和同段数值位置。"""
    corrected = defaultdict(list)
    for results in accepted.values():
        for observation, member, _, _ in results:
            anchor = member.get("source_text") or {}
            correction = anchor.get("_correction")
            if (not correction or not anchor.get("_reviewed")
                    or correction["series"] != observation.get("series_set_id")):
                continue
            old = correction["previous"]
            key = old["run_id"], anchor["evidence_id"], old["value_span_id"], old["metric"]
            corrected[key].append(anchor)
    return corrected


def _disagreement(
    entry, observation, member, raw_text, sample_names, entity_names, table_metric, *, record, sentence, rejected,
) -> str | None:
    """在同一原值位置比较实验、量名、对象及作者报告的取值限定。"""
    if observation.get("run_id") != entry["run_id"]:
        return "候选属于不同子实验。"
    anchor = member.get("source_text")
    anchor = anchor if isinstance(anchor, dict) else {}
    reported_metric = anchor.get("metric")
    corrected_label = (
        sentence and reported_metric and mentions_reported_subject(sentence, reported_metric)
        and not mentions_reported_subject(sentence, entry["metric"])
    )
    if not rejected and not corrected_label and _label(entry["metric"]) not in {
        _label(member.get("metric_id")), _label(reported_metric), _label(table_metric),
    }:
        return "候选量名与清单量名不一致。"
    sample = observation.get("sample_state_id")
    entity = member.get("entity_id") or observation.get("entity_id")
    conditions = entry.get("conditions") or {}
    same_conditions = (
        not rejected and conditions and all(isinstance(v, dict) for v in conditions.values())
        and reported_conditions_key(conditions) == reported_conditions_key(observation.get("conditions", {}))
    )
    process_result = (
        sample is None and entry.get("sample_state_id") == anchor.get("_submitted_state")
        and anchor.get("_submitted_state") and same_conditions
    )
    if entry.get("sample_state_id") is not None and entry["sample_state_id"] != sample and not process_result:
        return "候选样品状态与清单不一致。"
    if entry.get("entity_id") is not None and entry["entity_id"] != entity:
        return "候选物质与清单不一致。"
    if subject := entry.get("subject") or entry.get("sample_label"):
        labels = set()
        if isinstance(sample, str):
            labels.update(sample_names.get(sample, ()))
        if isinstance(entity, str):
            labels.update(entity_names.get(entity, ()))
        if _label(subject) not in {_label(name) for name in (*labels, anchor.get("subject"))} and not (
            sentence and same_conditions and not anchor.get("subject") and entry.get("sample_state_id") == sample
            and entry.get("entity_id") == entity and sample_subject_in_label(subject, sample, record)
        ):
            return "候选对象无法与清单中的原文名称配对。"
    if not _conditions_match(entry.get("conditions") or {}, observation) or any(
        isinstance(observation.get("conditions"), dict) and name in observation["conditions"]
        for name in entry.get("excluded_conditions", ())
    ):
        return "候选条件与清单不一致。"
    if not rejected and raw_text is not None and _literal(raw_text) != _literal(entry["raw_text"]):
        return "候选原值、精度或限定词与清单不一致。"
    return None


def sample_subject_in_label(subject, sample_id, record):
    """仅在同一原值、状态和条件已核实后，辨认登记名称中出现的材料通称。"""
    key = _label(subject)
    if not sample_id or len(key) < 2:
        return False
    found = False
    for state in record["sample_states"]:
        if state["sample_state_id"] == sample_id:
            found = mentions_reported_subject(state["reported_name"], subject)
        elif any(key == _label(name) for name in reported_sample_names(state)):
            return False
    return found and not any(
        key == _label(entity.get(field)) for entity in record["chemical_entities"]
        for field in ("reported_name", "canonical_name", "formula_ascii")
    )


def _conditions_match(expected, observation) -> bool:
    """按明示的条件名、原值、单位及限定比较条件。"""
    if not expected:
        return True
    reported = observation.get("conditions")
    terms = {_label(name): value for name, value in reported.items()} if isinstance(reported, dict) else {}
    for name in ("temperature", "pressure", "loading"):
        if name in observation:
            terms[name] = observation[name]
    for name, requested in expected.items():
        actual = terms.get(_label(name))
        if not isinstance(actual, dict):
            return False
        if isinstance(requested, str):
            if _literal(requested) != _literal(actual.get("raw_text")):
                return False
            continue
        if (requested.get("value") is None and "minimum" not in requested
                and _literal(requested.get("raw_text")) != _literal(actual.get("raw_text"))):
            return False
        left, right = (item.get("unit_raw", item.get("unit")) for item in (requested, actual))
        if (right is not None and not isinstance(right, str)) or not same_reported_unit(left, right):
            return False
        fields = ("value", "minimum", "maximum", "operator", "uncertainty", "basis", "range_semantics")
        if any(requested.get(key) != actual.get(key) for key in fields):
            return False
    return True


def _label(text) -> str:
    """统一原文标签的数学排版和空白，保留符号大小写。"""
    return re.sub(r"[_$(){}]", "", _literal(text))


def _literal(text) -> str:
    """消除原值排版差异，保留报告精度、符号和单位大小写。"""
    if not isinstance(text, str):
        return ""
    visible = html.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text))
    return "".join(unicodedata.normalize("NFKC", visible).replace("−", "-").split())
