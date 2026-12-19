"""从已保存的人工校对回读正式论文数据和问题处理状态。"""

from __future__ import annotations

import re
from collections import defaultdict
from copy import deepcopy

from yuxi.knowledge.adsorption_contract import evidence_references, field_pointer
from yuxi.knowledge.experiment_corrections import experiment_correction_tasks
from yuxi.knowledge.experiment_review import experiment_review_records, review_literal_is_present
from yuxi.knowledge.table_observations import read_reported_quantity

_ACCEPTED = {"edited", "confirmed"}
_MEMBER_PATH = re.compile(r"^/results/(\d+)(?=/|$)")
_CALENDAR_DATE = re.compile(r"^\d{4}(?:(?:[-/]\d{1,2}){1,2}|\.\d{1,2}\.\d{1,2})$")
_COMPOSITION_FIELDS = {"C_percent", "O_percent", "N_percent", "O_over_C_percent", "N_over_C_percent"}
_COMPOSITION_HEADERS = {
    "c": "C_percent", "carbon": "C_percent", "碳": "C_percent",
    "o": "O_percent", "oxygen": "O_percent", "氧": "O_percent",
    "n": "N_percent", "nitrogen": "N_percent", "氮": "N_percent",
    "o/c": "O_over_C_percent", "n/c": "N_over_C_percent",
}
_COMPOSITION_CONTEXT = re.compile(r"元素(?:组成|含量|分析)|原子百分比|elemental composition|\b(?:XPS|EDS|EDX)\b", re.I)
_ISOTHERM_FIELDS = {
    "isotherm_shape_class_reported", "hysteresis_class_reported",
    "hysteresis_size_qualifier", "pore_structure_interpretation",
}


def reviewed_paper(coverage: dict, cards: list[dict], evidence: list[dict]) -> dict:
    """以冻结抽取结果和已提交的审核回执重建下载。"""
    canonical = deepcopy(coverage["canonical"])
    manual = coverage.get("manual_review", {})
    if not (manual.get("items") or manual.get("resolutions")):
        return canonical
    original = experiment_review_records(cards, {**coverage, "manual_review": {}})
    records = experiment_review_records(cards, coverage)
    tasks = experiment_correction_tasks(coverage, evidence, records)
    known_evidence = {(source["quote_raw"], source.get("pdf_page")): source["evidence_id"]
                      for source in canonical["evidence"]}
    sources = {item["evidence_id"]: item for item in evidence}
    refs = {
        key: source.get("canonical_evidence_id") or known_evidence.get((source["quote"], source.get("page"))) or key
        for key, source in sources.items()
    }
    changes = {key: records[key] for key in manual.get("items", {})
               if records[key]["status"] in {*_ACCEPTED, "excluded"}}
    changes_by_record = defaultdict(list)
    for key, record in changes.items():
        changes_by_record[record.get("canonical_id")].append((original.get(key, {}), record))
    states = {item["sample_state_id"]: item["reported_name"] for item in canonical["sample_states"]}
    runs = {item["run_id"]: item for item in canonical["experiment_runs"]}
    formal_ids = {}
    observations, removed = [], set()
    for observation in canonical["observations"]:
        key = observation["observation_id"]
        replacements = _replace_observation(observation, changes_by_record.get(key, ()), states, runs, refs, sources)
        observations.extend(part for _, part in replacements)
        formal_ids.update((review_id, part["observation_id"]) for review_id, part in replacements if review_id)
        if not any(part["observation_id"] == key for _, part in replacements):
            removed.add(key)
    observations.extend(reviewed_table_observations(coverage))
    canonical["observations"] = observations
    _apply_preparation(canonical, changes_by_record, states, refs, sources, formal_ids, removed)

    review_runs = {task["record_id"]: task.get("candidate", {}).get("run_id") for task in tasks if task.get("record_id")}
    for record in changes.values():
        key = record["record_id"]
        if key in formal_ids or record["status"] not in _ACCEPTED or not _canonical_refs(record["evidence_ids"], refs):
            continue
        if record["kind"] == "preparation":
            operation_id = f"review:{key}"
            operation = _edited_operation({}, {}, record, states, refs, sources, operation_id)
            canonical["synthesis_routes"].append({
                "route_id": f"route:review:{key}", "route_name": record["metric"],
                "target_sample_state_ids": operation.get("output_sample_state_ids", []),
                "operations": [operation], "evidence_ids": operation["evidence_ids"],
            })
            formal_ids[key] = operation_id
        else:
            observation_id = f"review:{key}"
            observations.append(_edited_observation(
                {}, {}, None, {}, record, states, runs, refs, sources, observation_id, review_runs.get(key),
            ))
            formal_ids[key] = observation_id
    _read_review_outcomes(canonical, tasks, formal_ids, refs, removed)
    published = {item["evidence_id"] for item in canonical["evidence"]}
    needed = evidence_references(canonical) - published
    for key, ref in refs.items():
        if ref not in needed:
            continue
        source = sources[key]
        canonical["evidence"].append({
            "evidence_id": ref, "document_id": canonical["document"]["document_id"],
            "provenance_scope": "unknown", "pdf_page": source.get("page"), "printed_page": source.get("printed_page"),
            "section": source.get("section", ""),
            "location": source.get("location") or f'Markdown lines {source.get("line_start", "")}-{source.get("line_end", "")}',
            "quote_raw": source["quote"], "extraction_origin": source.get("origin", "text"),
        })
        needed.remove(ref)
    _refresh_reviewed_totals(canonical)
    return canonical


def reviewed_table_observations(coverage: dict) -> list[dict]:
    """将已确认的列归属应用到所有已核对原表值和同行条件。"""
    resolutions = coverage.get("manual_review", {}).get("resolutions", {})
    observations = []
    for issue in coverage["canonical"]["validation_issues"]:
        receipt = resolutions.get(issue["issue_id"], {})
        if receipt.get("outcome") != "saved" or not (sample_state_id := receipt.get("sample_state_id")):
            continue
        candidate, ref = issue["candidate"], issue["evidence_ids"][0]
        for item in candidate["table_values"]:
            proof = {"evidence_ids": [ref], "table_cells": {ref: [item["row"], candidate["column"]]}}
            observations.append({
                "observation_id": f'review:{issue["issue_id"]}:{item["row"]}',
                "observation_type": "quantitative_measurement", "review_status": "confirmed",
                "run_id": candidate["run_id"], "sample_state_id": sample_state_id, "entity_id": None,
                "conditions": item["conditions"], "metric_id": item["name"], "value": item["value"],
                "evidence_ids": [ref],
                "field_evidence": {**item["field_evidence"], "/metric_id": proof, "/value": proof},
            })
    return observations


def customer_paper(canonical: dict, *, original: dict | None = None, export_paths: dict | None = None) -> dict:
    """把已核实的适用结果组放回客户约定的具名字段。"""
    observations = []
    runs = {run["run_id"]: run for run in canonical["experiment_runs"]}
    original_groups = {item["observation_id"]: item for item in (original or {}).get("observations", [])}
    original_runs = {run["run_id"]: run for run in (original or {}).get("experiment_runs", [])}
    for item in canonical["observations"]:
        members = item.get("results")
        if item["observation_type"] != "result_group" or not isinstance(members, list) or not members:
            observations.append(item)
            continue
        prior = original_groups.get(item["observation_id"], {})
        methods = (runs[item["run_id"]], original_runs.get(prior.get("run_id"), {}))
        context = " ".join(run.get(name) or "" for run in methods for name in ("method", "run_type", "technique"))
        composition = bool(item.get("composition_basis") or _COMPOSITION_CONTEXT.search(context))
        paths = {} if export_paths is not None else None
        converted = _customer_group(members, item, composition, prior.get("results"), paths)
        if converted and paths:
            base = f"/observations/{len(observations)}"
            export_paths.update({base + source: base + destination for source, destination in paths.items()})
        observations.append(converted or item)
    return {**canonical, "observations": observations}


def _customer_group(members, item, composition, original_members, paths):
    """原证据决定具名字段的归属，改过的取值沿用相同字段。"""
    fields, proofs, extra = {}, {}, dict(item.get("result_details", {}))
    links = {path: proof for path, proof in item.get("field_evidence", {}).items()
             if not path.startswith("/results/")}
    composition = composition or any(member["metric_id"] in _COMPOSITION_FIELDS for member in members)
    group_names = {}
    for index, member in enumerate(members):
        evidence = member.get("field_evidence", {})
        prior = original_members[index] if isinstance(original_members, list) and len(original_members) == len(members) else {}
        located = evidence.keys() | (prior.get("field_evidence", {}).keys() if prior.get("metric_id") == member["metric_id"] else set())
        core = {"metric_id", "evidence_ids", "field_evidence"}
        if composition:
            original, value = member["metric_id"], member.get("value", {})
            unit = value.get("unit_raw")
            unit = unit and unit.strip().casefold().replace("％", "%").replace(r"\%", "%")
            name = original if original in _COMPOSITION_FIELDS else _COMPOSITION_HEADERS.get(
                original.casefold().replace(" ", "").replace("／", "/"),
            )
            accepted_units = {"%", "at.%", "wt.%", "atom%", "mass%"} if item.get("composition_basis") else {"%"}
            if (name not in _COMPOSITION_FIELDS or member.keys() - core - {"value"}
                    or value.get("kind") != "scalar" or (unit not in accepted_units and not (
                        unit is None and original in _COMPOSITION_FIELDS
                    ))
                    or value.get("operator") not in {None, "eq", "="} or "uncertainty" in value
                    or "normalized_value" in value or "basis" in value or "/value" not in located):
                return None
            additions = {name: (value["value"], evidence.get("/value"))}
        else:
            named = member.keys() & _ISOTHERM_FIELDS
            if (not named or member.keys() - core - _ISOTHERM_FIELDS - {"result"}
                    or any(field_pointer(name) not in located for name in named)):
                return None
            additions = {name: (member[name], evidence.get(field_pointer(name))) for name in named}
            if narrative := member.get("result"):
                name = member["metric_id"]
                if name in extra or "/result" not in located:
                    return None
                extra[name] = {"raw_text": narrative, "value": narrative, "unit": None}
                if paths is not None:
                    paths[f"/results/{index}/result"] = field_pointer("result_details", name, "value")
                if "/result" in evidence:
                    links[field_pointer("result_details", name)] = evidence["/result"]
        for name, (value, proof) in additions.items():
            if name in fields:
                return None
            wrapped = name == "pore_structure_interpretation" and isinstance(value, str)
            fields[name] = [value] if wrapped else value
            if paths is not None:
                source = "/value/value" if composition else field_pointer(name)
                paths[f"/results/{index}{source}"] = field_pointer("results", name) + ("/0" if wrapped else "")
            if proof:
                proofs[field_pointer("results", name)] = proof
        group_names[str(index)] = next(iter(additions))
    record = {**item, "results": fields, "field_evidence": {**links, **proofs}}
    if "custom_parameters" in item:
        record["custom_parameters"] = [
            {**entry, "group": ["results", group_names[entry["group"][1]], *entry["group"][2:]]}
            if len(entry["group"]) > 1 and entry["group"][0] == "results" and entry["group"][1] in group_names
            else entry
            for entry in item["custom_parameters"]
        ]
    if extra:
        record["result_details"] = extra
    return record


def _replace_observation(observation, changes, states, runs, refs, sources):
    """按样品及组内结果位置替换，仅移除实际处理的值。"""
    if not changes:
        return [(None, observation)]
    grouped = "results" in observation
    original_members = observation.get("results", [observation])
    sample_ids = observation.get("sample_state_ids", [observation.get("sample_state_id")])
    by_sample = defaultdict(dict)
    for original, record in changes:
        sample = _sample_id(original, states)
        if sample not in sample_ids:
            continue
        slot = original.get("canonical_result_slot") or _historical_slot(original_members, original)
        if slot:
            by_sample[sample][tuple(slot)] = (original, record)
    if not by_sample:
        return [(None, observation)]
    remaining_samples = [sample for sample in sample_ids if sample not in by_sample]
    remaining, reviewed = [], []
    if remaining_samples:
        remaining.append((None, _observation_samples(observation, remaining_samples)))
    for sample, edits in by_sample.items():
        part = _observation_samples(observation, [sample])
        members = []
        member_positions = {}
        for index, original_member in enumerate(original_members):
            member = dict(original_member)
            field_evidence = dict(member.get("field_evidence", {}))
            for field in ("value", "result"):
                if (index, field) not in edits:
                    continue
                original, record = edits[(index, field)]
                if record["status"] in _ACCEPTED and record["kind"] == "measurement":
                    review_id = record["record_id"]
                    reviewed.append((review_id, _edited_observation(
                        observation, original_member, field, original, record, states, runs, refs, sources,
                        f"review:{review_id}", observation.get("run_id"),
                    )))
                member.pop(field, None)
                field_evidence = {path: proof for path, proof in field_evidence.items() if not _under(path, field)}
            if "value" in member or "result" in member:
                if "field_evidence" in member:
                    member["field_evidence"] = field_evidence
                member_positions[index] = len(members)
                members.append(member)
        if grouped and members:
            part["results"] = members
            if "field_evidence" in part:
                updated = {}
                for path, proof in part["field_evidence"].items():
                    match = _MEMBER_PATH.match(path)
                    if not match:
                        updated[path] = proof
                        continue
                    index = int(match[1])
                    suffix = path[match.end():]
                    if index in member_positions and not any(
                        (index, field) in edits and _under(suffix, field) for field in ("value", "result")
                    ):
                        updated[f"/results/{member_positions[index]}{suffix}"] = proof
                part["field_evidence"] = updated
            remaining.append((None, part))
    if remaining:
        key = observation["observation_id"]
        for index, (_, part) in enumerate(remaining[1:], 1):
            part["observation_id"] = f"{key[:108]}:retained:{index}"
    elif reviewed:
        _, first = reviewed[0]
        first_samples = first.get("sample_state_ids", [first.get("sample_state_id")])
        if (first.get("run_id") == observation.get("run_id") and first_samples == sample_ids
                and first.get("series_set_id") == observation.get("series_set_id")):
            first["observation_id"] = observation["observation_id"]
    return [*remaining, *reviewed]


def _edited_observation(observation, member, field, original, record, states, runs, refs, sources, key, run_id):
    """将人工结果写入观测，未核实的新关联保持未填写。"""
    unchanged_result = bool(field and record["result"] == original.get("result"))
    unchanged_metric = record["metric"] == original.get("metric")
    quantity = member["value"] if field == "value" and unchanged_result else None
    if not quantity and not (field == "result" and unchanged_result) and not _CALENDAR_DATE.fullmatch(record["result"]):
        quantity = read_reported_quantity(record["result"])
    unchanged_sample = record["sample"] == original.get("sample")
    sample_id = _sample_id(record, states, use_original=unchanged_sample)
    run = runs.get(run_id)
    methods = {run.get(name) for name in ("method", "technique", "run_type")} if run else set()
    same_context = (record["conditions"] == original.get("conditions") and unchanged_sample
                    and record["test"] == original.get("test"))
    selected = _canonical_refs(record["evidence_ids"] or original.get("evidence_ids", []), refs)
    result = {
        "observation_id": key, "observation_type": "quantitative_measurement" if quantity else "reported_result",
        "metric_id": member.get("metric_id", record["metric"]) if unchanged_metric else record["metric"],
        "conditions": observation.get("conditions", {}) if same_context else {}, "evidence_ids": selected,
        "review_status": record["status"], "sample_reported": record["sample"],
    }
    original_run = same_context and run_id == observation.get("run_id")
    compatible_run = run and (not record["test"] or record["test"] in methods)
    if compatible_run and (sample_id in run["sample_state_ids"] or sample_id is None and original_run):
        result["run_id"] = run_id
    if record["test"]:
        result["method_reported"] = record["test"]
    if quantity:
        result.update(value=quantity, sample_state_id=sample_id, entity_id=None)
        if unchanged_metric and "sign_convention" in member:
            result["sign_convention"] = member["sign_convention"]
    else:
        result.update(result=record["result"], sample_state_ids=[sample_id] if sample_id else [])
    if same_context and "condition_context" in observation:
        result["condition_context"] = observation["condition_context"]
    elif not same_context and record["conditions"]:
        result["condition_context"] = record["conditions"]
    if same_context and unchanged_metric:
        for name in ("entity_id", "ordered_species_pair", "data_origin", "series_set_id", "result_details"):
            value = member.get(name) or observation.get(name)
            if value is not None and ("run_id" in result or name == "result_details"):
                result[name] = value
        for name in ("reported_order", "author_interpretation"):
            if name in member and unchanged_result and not quantity:
                result[name] = member[name]
    bindings = _review_bindings(record, refs, sources, {
        "metric": "metric_id", "sample": "sample_reported", "test": "method_reported", "conditions": "condition_context",
        "result": "value" if quantity else "result",
    }, result)
    original_bindings = {**observation.get("field_evidence", {}), **member.get("field_evidence", {})}
    retained_fields = {name for name in ("conditions", "condition_context", "run_id", "series_set_id", "entity_id",
                                        "ordered_species_pair", "data_origin", "result_details", "sign_convention",
                                        "reported_order", "author_interpretation") if name in result and same_context}
    if unchanged_result and unchanged_metric and same_context and field in result:
        retained_fields.update((field, "metric_id"))
    for path, proof in original_bindings.items():
        if any(_under(path, name) for name in retained_fields):
            bindings[path] = proof
    if bindings:
        result["field_evidence"] = bindings
    if (observation.get("observation_type") == "result_group" and same_context and unchanged_metric
            and result.get("run_id") == observation.get("run_id")):
        return _edited_group_member(observation, member, result, key)
    return result


def _edited_group_member(observation, member, result, key):
    """修改成组观测的一项时保留同项的已核对明细及证据。"""
    field = "value" if "value" in result else "result"
    updated = {name: value for name, value in member.items() if name not in {"value", "result", "field_evidence"}}
    updated.update({
        field: result[field], "review_status": result["review_status"],
        "evidence_ids": list(dict.fromkeys([*member["evidence_ids"], *result["evidence_ids"]])),
    })
    proofs = {path: proof for path, proof in member.get("field_evidence", {}).items()
              if not _under(path, "value") and not _under(path, "result")}
    proof = result.get("field_evidence", {}).get(field_pointer(field))
    if proof:
        proofs[field_pointer(field)] = proof
    old_value, new_value = member.get("value", {}), result.get("value", {})
    if old_value and old_value != new_value:
        position = updated.get("position", {})
        unit = old_value.get("unit_raw")
        coupled = set()
        if unit and position.get("unit_raw", position.get("unit")) == unit and position.get("value") == old_value.get("value"):
            coupled.add("position")
        if unit == "eV" and updated.get("binding_energy_eV") == old_value.get("value"):
            coupled.add("binding_energy_eV")
        for name in coupled:
            if new_value.get("kind") == "scalar" and new_value.get("unit_raw") == unit and proof:
                updated[name] = new_value if name == "position" else new_value["value"]
                proofs[field_pointer(name)] = proof
            else:
                updated.pop(name)
                proofs.pop(field_pointer(name), None)
    if proofs:
        updated["field_evidence"] = proofs
    wrapper = {**observation, "observation_id": key, "results": [updated],
               "evidence_ids": list(dict.fromkeys([*observation["evidence_ids"], *updated["evidence_ids"]]))}
    wrapper["field_evidence"] = {path: value for path, value in wrapper.get("field_evidence", {}).items()
                                 if not path.startswith("/results/")}
    return wrapper


def _apply_preparation(canonical, changes_by_record, states, refs, sources, formal_ids, removed):
    """将审核保存到对应制备步骤，其他样品沿用原步骤。"""
    for route in canonical["synthesis_routes"]:
        operations = []
        for step in route["operations"]:
            key = step["operation_id"]
            sample_ids = step.get("output_sample_state_ids")
            if sample_ids is None:
                intermediate = step.get("output_intermediate_id")
                sample_ids = [intermediate] if intermediate in states else route["target_sample_state_ids"]
            edits = [(original, record, _sample_id(original, states))
                     for original, record in changes_by_record.get(key, ()) if original]
            if not edits:
                operations.append(step)
                continue
            remaining = [sample for sample in sample_ids if all(sample != edited for _, _, edited in edits)]
            if remaining:
                retained = {**step, "output_sample_state_ids": remaining}
                if "field_evidence" in retained:
                    retained["field_evidence"] = {path: proof for path, proof in retained["field_evidence"].items()
                                                  if not _under(path, "output_sample_state_ids")}
                operations.append(retained)
            inserted = bool(remaining)
            for original, record, _ in edits:
                if record["status"] not in _ACCEPTED or record["kind"] != "preparation":
                    continue
                review_id = record["record_id"]
                formal_id = f"review:{review_id}" if inserted else key
                item = _edited_operation(step, original, record, states, refs, sources, formal_id)
                if inserted:
                    item.pop("output_intermediate_id", None)
                    item.pop("reagent_uses", None)
                    item["field_evidence"] = {path: proof for path, proof in item["field_evidence"].items()
                                              if not _under(path, "reagent_uses")}
                operations.append(item)
                formal_ids[review_id] = formal_id
                inserted = True
            if not inserted:
                removed.add(key)
                removed.update(reagent["reagent_use_id"] for reagent in step.get("reagent_uses", []))
                if (intermediate := step.get("output_intermediate_id")) and intermediate not in states:
                    removed.add(intermediate)
        route["operations"] = operations
    available = set(states) | {step["output_intermediate_id"] for route in canonical["synthesis_routes"]
                               for step in route["operations"] if "output_intermediate_id" in step}
    for route in canonical["synthesis_routes"]:
        for step in route["operations"]:
            if "input_intermediate_ids" in step:
                step["input_intermediate_ids"] = [ref for ref in step["input_intermediate_ids"] if ref in available]


def _edited_operation(step, original, record, states, refs, sources, key):
    """保留未修改的结构化制备细节，并写入选定样品的人工值。"""
    same_sample = record["sample"] == original.get("sample")
    same_conditions = same_sample and record["conditions"] == original.get("conditions")
    sample_id = _sample_id(record, states, use_original=same_sample)
    conditions = step.get("conditions", {}) if same_conditions else {}
    if not same_conditions and record["conditions"]:
        raw = record["conditions"]
        conditions = {"reviewed_conditions": {"raw_text": raw, "value": raw, "unit": None}}
    result = {**step, "operation_id": key, "sequence": step.get("sequence", 1),
              "operation_type": record["metric"], "output_sample_state_ids": [sample_id] if sample_id else [],
              "conditions": conditions, "review_status": record["status"], "sample_reported": record["sample"],
              "evidence_ids": _canonical_refs(record["evidence_ids"] or original.get("evidence_ids", []), refs)}
    if record["metric"] != original.get("metric"):
        result.pop("operation_labels", None)
    if record["test"]:
        result["method_reported"] = record["test"]
    bindings = {path: proof for path, proof in step.get("field_evidence", {}).items()
                if _under(path, "reagent_uses") or (same_conditions and _under(path, "conditions"))}
    bindings.update(_review_bindings(record, refs, sources, {
        "metric": "operation_type", "sample": "sample_reported", "test": "method_reported",
    }, result))
    result["field_evidence"] = bindings
    return result


def _read_review_outcomes(canonical, tasks, formal_ids, refs, removed):
    """在两个规范栏目中回读同一任务的处理结果。"""
    by_id = {}
    for task in tasks:
        resolution = task["resolution"]
        if not resolution:
            continue
        token = task["task_id"]
        receipt = {"task_id": token, "outcome": resolution["outcome"]}
        if sample_state_id := resolution.get("sample_state_id"):
            receipt["sample_state_id"] = sample_state_id
        if key := formal_ids.get(resolution.get("record_id")):
            receipt["reviewed_record_id"] = key
        reviewed_sources = resolution.get("evidence_ids")
        if reviewed_sources is None:
            reviewed_sources = task["fields"]["evidence_ids"]
        if source_ids := _canonical_refs(reviewed_sources, refs):
            receipt["evidence_ids"] = source_ids
        if resolution.get("updated_at"):
            receipt["updated_at"] = resolution["updated_at"]
        by_id[token] = receipt
    for issue in canonical["validation_issues"]:
        key = issue["issue_id"]
        if key in by_id:
            issue["review_resolution"] = by_id[key]
        if "record_ids" in issue:
            issue["record_ids"] = [ref for ref in issue["record_ids"] if ref not in removed] or [canonical["record_id"]]
    for missing in canonical["missing_information"]:
        tokens = missing.get("review_task_ids") or [f'{missing["missing_id"]}:{index}' for index in range(len(missing["fields"]))]
        if resolutions := [by_id[token] for token in tokens if token in by_id]:
            missing["review_resolutions"] = resolutions
            if len(resolutions) == len(tokens) and all(item["outcome"] == "unreported" for item in resolutions):
                if missing.get("evidence_ids"):
                    missing["status"] = "not_reported"
        if missing["record_id"] in removed:
            missing["record_id"] = canonical["record_id"]
    for series in canonical["series_sets"]:
        series["observation_ids"] = list(dict.fromkeys([
            *(ref for ref in series.get("observation_ids", []) if ref not in removed),
            *(item["observation_id"] for item in canonical["observations"] if item.get("series_set_id") == series["series_set_id"]),
        ]))
    for claim in canonical["mechanism_claims"]:
        claim["supported_by_observation_ids"] = [ref for ref in claim["supported_by_observation_ids"] if ref not in removed]


def _refresh_reviewed_totals(canonical):
    """按当前正式结果回读已有质量计数。"""
    summary = canonical.get("quality_summary", {})
    if "quantitative_observation_count" in summary:
        summary["quantitative_observation_count"] = sum(
            any("value" in member for member in item.get("results", [item])) for item in canonical["observations"]
        )
    if "experiments" in summary:
        counts = defaultdict(int)
        for item in canonical["observations"]:
            for run_id in item.get("run_ids", [item.get("run_id")]):
                counts[run_id] += 1
        for item in summary["experiments"]:
            count = counts[item["run_id"]]
            item.update(observation_count=count, status="extracted_pending_review" if count else "not_extracted")


def _observation_samples(item, sample_ids):
    """保留观测真实样品关系并清除受重排影响的字段证明。"""
    result = dict(item)
    if "sample_state_ids" in item and item["sample_state_ids"] != sample_ids:
        result["sample_state_ids"] = sample_ids
        if "field_evidence" in result:
            result["field_evidence"] = {path: proof for path, proof in result["field_evidence"].items()
                                        if not _under(path, "sample_state_ids")}
    return result


def _sample_id(record, states, *, use_original=True):
    """仅复用原样品编号或唯一匹配的登记名称。"""
    if use_original and record.get("canonical_sample_id") in states:
        return record["canonical_sample_id"]
    matched = [key for key, name in states.items() if name == record.get("sample")]
    return matched[0] if len(matched) == 1 else None


def _historical_slot(members, original):
    """旧修订仅在显示值与指标唯一对应时定位已有数值。"""
    metric = original.get("metric", "")
    result = original.get("result")
    matched = [(index, field) for index, item in enumerate(members)
               if metric == item.get("metric_id") or metric.startswith(f'{item.get("metric_id")} (')
               for field, value in (("value", item.get("value", {}).get("raw_text")), ("result", item.get("result")))
               if value is not None and value == result]
    return matched[0] if len(matched) == 1 else None


def _review_bindings(record, refs, sources, fields, target):
    """只绑定直接包含人工值的摘录，保留已核对的原表位置。"""
    bindings = {}
    for field, key in fields.items():
        if key not in target or not (value := record[field]):
            continue
        cells = record.get("table_cells", {}) if field == "result" else {}
        found = []
        for ref in record["evidence_ids"]:
            if ref not in refs:
                continue
            source = sources[ref]
            quote = [source["quote"]]
            if ref in cells or (source.get("origin") != "table"
                                and review_literal_is_present(value, quote, result=field == "result")
                                and (field != "result" or review_literal_is_present(record["metric"], quote))):
                found.append(ref)
        if found:
            bindings[f"/{key}"] = {"evidence_ids": _canonical_refs(found, refs)}
            if table_cells := {refs[ref]: cells[ref] for ref in found if ref in cells}:
                bindings[f"/{key}"]["table_cells"] = table_cells
    return bindings


def _canonical_refs(evidence_ids, refs):
    """将同一修订的审核编号映射为导出编号。"""
    return list(dict.fromkeys(refs[ref] for ref in evidence_ids if ref in refs))


def _under(path, field):
    """区分字段及所属子项与名称相似的相邻字段。"""
    return path == f"/{field}" or path.startswith(f"/{field}/")
