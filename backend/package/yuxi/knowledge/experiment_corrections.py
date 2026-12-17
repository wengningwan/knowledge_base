"""将未通过提取校验的内容投影为有出处的人工待办。"""

from __future__ import annotations

from copy import deepcopy

from yuxi.knowledge.adsorption_contract import UNRESOLVED_TABLE_METRIC
from yuxi.knowledge.experiment_review import ExperimentReviewValidationError


def experiment_correction_tasks(coverage: dict, evidence: list[dict], records: dict[str, dict]) -> list[dict]:
    """读取同版本事实待办，并合并用户的处理回执。"""
    if coverage.get("review_source") == "canonical":
        tasks = _canonical_tasks(coverage["canonical"], evidence)
    else:
        tasks = deepcopy(coverage.get("correction_tasks", []))
        if coverage.get("review_source") == "source_grounded":
            refs = {item["canonical_evidence_id"]: item["evidence_id"] for item in evidence}
            for task in tasks:
                task["fields"]["evidence_ids"] = [refs[ref] for ref in task["fields"]["evidence_ids"]]
        else:
            _append_legacy_tasks(coverage, evidence, records, tasks)
    _apply_resolutions(coverage, records, tasks)
    if coverage.get("review_source") == "canonical":
        review = coverage.get("manual_review", {})
        for task in tasks:
            key = task["task_id"]
            task.update(coverage.get("review_context", {}).get(key, {}))
            history = review.get("history", {}).get(key, [])
            task["history"] = [
                {field: event[field] for field in ("outcome", "updated_at")}
                for event in history
            ]
            resolution = task["resolution"] or {}
            saved = review.get("items", {}).get(resolution.get("record_id"))
            task["can_undo"] = bool(
                history and history[-1].get("before") and history[-1]["updated_at"] == resolution.get("updated_at")
                and (not resolution.get("record_id") or saved and saved["updated_at"] == resolution["updated_at"])
            )
    return tasks


def record_review_action(review, task, resolutions, uid, updated_at):
    """只保存本任务上一版回执和关联的人工记录，独立编辑后禁止覆盖。"""
    key = task["task_id"]
    history = dict(review.get("history", {}))
    previous = list(history.get(key, ()))
    if previous:
        previous[-1] = {k: v for k, v in previous[-1].items() if k != "before"}
    resolution = resolutions[key]
    record_id = resolution.get("record_id")
    event = {
        "outcome": resolution["outcome"], "updated_at": updated_at, "operator_id": uid,
        "before": {
            "resolution": review.get("resolutions", {}).get(key),
            "item": review.get("items", {}).get(record_id),
        },
    }
    history[key] = [*previous, event]
    return history


def undo_review_action(review, task, items, resolutions, uid, updated_at):
    """恢复最近一次任务提交，保留历史并拒绝删除提交后又被编辑的记录。"""
    key = task["task_id"]
    if not task.get("can_undo") or key not in resolutions:
        raise ExperimentReviewValidationError("这条校对没有可撤销的提交")
    history = dict(review["history"])
    previous = list(history[key])
    event = dict(previous.pop())
    before = event.pop("before")
    current = resolutions.pop(key)
    if record_id := current.get("record_id"):
        item = items.get(record_id)
        if (not item or item["updated_at"] != current["updated_at"] or not record_id.startswith("manual-")
                or any(entry.get("record_id") == record_id for entry in resolutions.values())):
            raise ExperimentReviewValidationError("关联记录已被另行修改或引用，无法直接撤销")
        if before["item"] is None:
            del items[record_id]
        else:
            items[record_id] = before["item"]
    if before["resolution"] is not None:
        resolutions[key] = before["resolution"]
    history[key] = [*previous, event, {"outcome": "undo", "operator_id": uid, "updated_at": updated_at}]
    return history


def _canonical_tasks(canonical, evidence):
    """按问题编号投影编辑字段，缺失栏目引用同一问题时只显示一次。"""
    refs = {item["canonical_evidence_id"]: item["evidence_id"] for item in evidence}
    tasks = []
    for issue in canonical["validation_issues"]:
        if not (kind := issue.get("review_kind")):
            continue
        candidate = issue["candidate"]
        preparation = candidate["target"] == "synthesis_routes"
        raw = candidate.get("raw_text", "")
        # 缺失指标时，候选名只标识原格，不能预填成可保存的实验指标。
        metric = "" if issue["issue_type"] == UNRESOLVED_TABLE_METRIC else candidate["name"]
        source_ids = [refs[ref] for ref in issue["evidence_ids"]]
        task = {
            "task_id": issue["issue_id"], "kind": kind, "reason": issue["message"], "detail": issue["issue_type"],
            "fields": {
                "kind": "preparation" if preparation else "measurement",
                "sample": candidate.get("sample", ""), "test": candidate.get("test", ""),
                "metric": metric, "result": "" if preparation else raw,
                "conditions": raw if preparation else "", "evidence_ids": source_ids,
            },
            "candidate": candidate,
        }
        if "row" in candidate:
            task["table_cells"] = {source_ids[0]: [candidate["row"], candidate["column"]]}
        tasks.append(task)
    return tasks


def _append_legacy_tasks(coverage, evidence, records, tasks):
    """按已发布修订的原契约重建历史待办。"""
    third_round = coverage.get("review_source") == "third_round"
    numeric_candidates = {task["candidate_id"]: task for task in tasks if "candidate_id" in task}
    resolutions = coverage.get("manual_review", {}).get("resolutions", {})
    canonical = coverage.get("canonical") or {}
    refs = {
        source["canonical_evidence_id"]: source["evidence_id"]
        for source in evidence if "canonical_evidence_id" in source
    }
    if not refs:
        refs = {
            item["evidence_id"]: source["evidence_id"]
            for item in canonical.get("evidence", []) for source in evidence
            if item["quote_raw"] == source["quote"] and item["pdf_page"] == source.get("page")
        }
    linked_records = {
        item[key]: item
        for collection, key in (
            ("experiment_runs", "run_id"), ("observations", "observation_id"),
            ("sample_states", "sample_state_id"), ("series_sets", "series_set_id"),
            ("synthesis_routes", "route_id"), ("mechanism_claims", "claim_id"),
        ) for item in canonical.get(collection, [])
    }
    for item in canonical.get("missing_information", []):
        if third_round:
            continue
        linked = linked_records.get(item["record_id"], {})
        missing_sources = [refs[ref] for ref in item.get("evidence_ids", []) if ref in refs]
        for index, field in enumerate(item["fields"]):
            task_id = f'{item["missing_id"]}:{index}'
            if item.get("status") in {"not_reported", "unavailable"} and task_id not in resolutions:
                continue
            fields = _candidate_fields(linked, canonical, refs)
            fields["metric"] = _text(field)
            fields["evidence_ids"] = list(dict.fromkeys([
                *missing_sources, *fields["evidence_ids"],
            ]))[:32]
            tasks.append({
                "task_id": task_id, "kind": "missing", "fields": fields,
                "reason": "模型没有找到这项数据。原文未提供时，直接保持缺失即可。",
                "detail": item["reason"],
            })
    for item in canonical.get("validation_issues", []):
        if item["issue_id"].startswith(("issue:filtered:", "issue:pagination:")):
            continue
        if third_round and not item["issue_id"].startswith("issue:review:"):
            continue
        ids = item.get("record_ids") or ([item["record_id"]] if item.get("record_id") else [])
        covered = coverage.get("numeric_issue_candidates", {}).get(item["issue_id"], [])
        sources = {refs[ref] for ref in ids if ref in refs}
        issue_id = item["issue_id"]
        if (
            item["issue_type"] == "missing_numeric_observation" and covered
            and not any(key == issue_id or key.startswith(f"{issue_id}:") for key in resolutions)
            and all(
                (candidate := numeric_candidates.get(candidate_id)) is not None
                and candidate["run_id"] in ids and bool(sources.intersection(candidate["fields"]["evidence_ids"]))
                for candidate_id in covered
            )
        ):
            continue
        linked = [linked_records[ref] for ref in ids if ref in linked_records]
        fields = _candidate_fields(linked[0] if len(linked) == 1 else {}, canonical, refs)
        fields["evidence_ids"] = list(dict.fromkeys([
            *fields["evidence_ids"],
            *(refs[ref] for ref in item.get("evidence_ids", []) if ref in refs),
            *(refs[ref] for ref in ids if ref in refs),
            *(refs[ref] for parent in linked for ref in parent.get("evidence_ids", []) if ref in refs),
        ]))[:32]
        related = [] if third_round else [candidate for candidate in records.values() if candidate.get("canonical_id") in ids]
        for candidate in related or [None]:
            related_fields = {key: candidate[key] for key in fields} if candidate else fields
            related_fields["evidence_ids"] = list(dict.fromkeys([
                *related_fields["evidence_ids"], *fields["evidence_ids"],
            ]))[:32]
            tasks.append({
                "task_id": item["issue_id"] + (f':{candidate["record_id"]}' if candidate else ""),
                "kind": "source", "fields": related_fields,
                **({"record_id": candidate["record_id"]} if candidate else {}),
                "reason": item["message"], "detail": item["issue_type"],
            })
    carried_records = {task.get("record_id") for task in tasks} | {
        entry.get("record_id") for entry in resolutions.values()
    }
    for record_id, candidate in records.items():
        if (
            candidate["status"] == "pending" or f"record:{record_id}" in resolutions
            or (candidate["status"] == "excluded" and record_id not in carried_records)
        ):
            tasks.append({
                "task_id": f"record:{record_id}", "kind": "candidate", "record_id": record_id,
                "fields": {key: candidate.get(key, "") for key in (
                    "kind", "sample", "metric", "test", "conditions", "result", "evidence_ids",
                )}, "reason": "请确认这条记录的样品、条件和结果。", "detail": candidate.get("issue", ""),
            })
    for fact in coverage.get("unassigned_facts", []):
        if f'fragment:{fact["fact_id"]}' not in resolutions and any(
            candidate.get("fragment_id") == fact["fact_id"] for candidate in records.values()
        ):
            continue
        fields = _candidate_fields({}, canonical, {})
        fields["evidence_ids"] = fact.get("evidence_ids", [])
        fields["result" if fact.get("kind") == "result" else "conditions"] = fact["raw_text"]
        tasks.append({
            "task_id": f'fragment:{fact["fact_id"]}', "kind": "candidate", "fragment_id": fact["fact_id"],
            "fields": fields, "reason": "原文片段尚未确定归属样品。", "detail": "",
        })


def _apply_resolutions(coverage, records, tasks):
    """沿用按修订和任务身份保存的回执。"""
    resolutions = coverage.get("manual_review", {}).get("resolutions", {})
    for task in tasks:
        resolution = resolutions.get(task["task_id"])
        record_id = resolution.get("record_id") if resolution else task.get("record_id")
        saved = records.get(record_id)
        excluded = saved and saved["status"] == "excluded"
        overridden = saved and resolution and (
            (excluded and resolution["outcome"] in {"saved", "checked"})
            or (not excluded and resolution["outcome"] in {"ignored", "unreported"})
        )
        if saved and ((excluded and not resolution) or overridden):
            entry = coverage.get("manual_review", {}).get("items", {}).get(record_id, {})
            resolution = {
                "outcome": "ignored" if excluded else "saved", "record_id": record_id,
                "operator_id": entry.get("operator_id"), "updated_at": entry.get("updated_at"),
            }
        task["resolution"] = resolution
        if resolution and saved:
            task["record_id"] = saved["record_id"]
            task["fields"] = {key: saved[key] for key in task["fields"]}
            task["table_cells"] = saved.get("table_cells", {})
        if resolution and resolution.get("evidence_ids") is not None:
            task["fields"]["evidence_ids"] = resolution["evidence_ids"]


def _candidate_fields(candidate: dict, record: dict, refs: dict) -> dict:
    """只从显式登记的关联预填样品、方法和条件。"""
    ids = candidate.get("sample_state_ids", [])
    if candidate.get("sample_state_id"):
        ids = [candidate["sample_state_id"]]
    if not ids:
        ids = candidate.get("output_sample_state_ids") or candidate.get("target_sample_state_ids", [])
    ids = ids if isinstance(ids, list) else []
    names = [item["reported_name"] for item in record.get("sample_states", []) if item["sample_state_id"] in ids]
    run = next((item for item in record.get("experiment_runs", []) if item["run_id"] == candidate.get("run_id")), {})
    conditions = candidate.get("conditions")
    conditions = conditions if isinstance(conditions, dict) else {}
    conditions = {**conditions, **{key: candidate[key] for key in ("temperature", "pressure") if key in candidate}}
    evidence_ids = candidate.get("evidence_ids")
    evidence_ids = evidence_ids if isinstance(evidence_ids, list) else []
    return {
        "kind": "measurement", "sample": _text(names[0]) if len(names) == 1 else "",
        "metric": "", "test": _text(run.get("technique") or run.get("run_type") or candidate.get("technique")),
        "conditions": " · ".join(f"{key}: {_text(value)}" for key, value in conditions.items() if _text(value))[:16000],
        "result": "", "evidence_ids": list(dict.fromkeys(
            refs[ref] for ref in evidence_ids if isinstance(ref, str) and ref in refs
        ))[:32],
    }


def _text(value) -> str:
    """保留候选中的字面数值与单位，超长或未知结构留空供人工填写。"""
    if isinstance(value, dict):
        raw = value.get("raw_text")
        unit = value.get("unit_raw") or value.get("unit")
        if isinstance(raw, str):
            value = raw + (f" {unit}" if isinstance(unit, str) and unit and unit not in raw else "")
        else:
            value = value.get("value")
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and isinstance(unit, str) and unit:
                value = f"{value} {unit}"
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    text = str(value)
    return text if len(text) <= 1000 else ""
