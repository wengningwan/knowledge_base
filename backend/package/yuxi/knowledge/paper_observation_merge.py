"""合并同一原文所支持的重复论文观测。"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict

from yuxi.knowledge.adsorption_contract import output_schema
from yuxi.knowledge.adsorption_review import Measurement
from yuxi.knowledge.paper_grounding import same_reported_unit, source_value_spans
from yuxi.knowledge.structure_tables import CellPosition

_ESTIMATE = re.compile(r"推算|估算|估计|可求出|\bestimat(?:e|ed|ion)\b|\bderived\b", re.I)
_MEASURED = re.compile(r"测量|测定|实测|测得|\bmeasur(?:ed|ement)\b", re.I)
_FIT = re.compile(r"拟合|\bfit(?:ted)?\b", re.I)
_CITED = re.compile(r"文献|引用|\bcited\b|\bliterature\b|\breference\b", re.I)

type MemberPosition = tuple[str, int]
type GroundedMember = tuple[dict, list[Measurement]]
type TableScope = tuple[str | None, str | None, dict, str]


def discard_wrong_table_scopes(
    record: dict, measurements: dict[str, list[Measurement]],
    resolved_cells: dict[tuple[str, str, CellPosition], TableScope | None],
    notices: list,
) -> None:
    """让逐行投影拥有映射位置，保留一致的拟合用途和独立文字结果。"""
    compiled = {}
    for item in record["observations"]:
        if item["observation_id"].startswith("obs:table:"):
            for member, proof in grounded_observation_members(item, measurements[item["observation_id"]]):
                for ref, position in proof[0][2].items():
                    compiled[item["run_id"], ref, position] = (item["observation_id"], member)

    fit_roles, details, aliases = defaultdict(list), defaultdict(list), {}
    kept = []
    for item in record["observations"]:
        observation_id = item["observation_id"]
        if observation_id.startswith("obs:table:"):
            kept.append(item)
            continue
        members = grounded_observation_members(item, measurements[observation_id])
        remaining, destinations = [], []
        for member, proof in members:
            positions = [(item["run_id"], ref, position) for ref, position in proof[0][2].items()]
            if "value" not in member or not any(position in resolved_cells for position in positions):
                remaining.append((member, proof))
                continue
            matched = False
            for position in positions:
                scope = resolved_cells.get(position)
                if not scope or position not in compiled:
                    continue
                sample_id, entity_id, conditions, metric = scope
                destination, primary = compiled[position]
                if (
                    item.get("sample_state_id") != sample_id
                    or (member.get("entity_id") or item.get("entity_id")) != entity_id
                    or (not member.get("_review", {}).get("_reviewed")
                        and _parameter_name(member["metric_id"]) != _parameter_name(metric))
                    or reported_conditions_key(item["conditions"]) != reported_conditions_key(conditions)
                    or _parameter_key(member["value"]) != _parameter_key(primary["value"])
                ):
                    continue
                matched = True
                destinations.append(destination)
                details[position].append((item, member))
                if "fit_result" in member:
                    fit_roles[position].append((member["fit_result"], member["source_cell"]))
            if not matched:
                if member.get("_review", {}).get("_reviewed") and not any(key in compiled for key in positions):
                    remaining.append((member, proof))
                    continue
                candidate = {**item, "results": [member]} if "results" in item else member
                notices.append(("unverified_observation", "原格的归属与映射未能共同确认。",
                                {"collection": "observations", "record": candidate}))
            if len(proof) == 2:
                text = {key: value for key, value in member.items()
                        if key not in {"value", "sign_convention", "source_cell", "fit_result"}}
                text["evidence_ids"] = proof[1][3]
                remaining.append((text, proof[1:]))
        if not remaining:
            del measurements[observation_id]
            aliases[observation_id] = destinations
            continue
        if remaining != members:
            prior_refs = {ref for member, _ in members for ref in member["evidence_ids"]}
            context = [ref for ref in item["evidence_ids"] if ref not in prior_refs]
            item["results"] = [member for member, _ in remaining]
            refs = [ref for member, _ in remaining for ref in member["evidence_ids"]]
            item["evidence_ids"] = list(dict.fromkeys([*context, *refs]))
            measurements[observation_id] = [check for _, proof in remaining for check in proof]
            aliases[observation_id] = [observation_id, *destinations]
        kept.append(item)
    for position, roles in fit_roles.items():
        if all(role == roles[0] for role in roles):
            _, primary = compiled[position]
            primary["fit_result"], primary["source_cell"] = roles[0]
    for position, candidates in details.items():
        _, primary = compiled[position]
        _carry_cell_details(primary, candidates, notices)
    record["observations"] = kept
    _redirect_observation_refs(record, lambda ref: aliases.get(ref, [ref]))


def _carry_cell_details(primary, candidates, notices):
    """保留同格同义候选中的实际明细，分歧交给原文复核。"""
    allowed = output_schema()["$defs"]["paper_observation_member"]["properties"].keys() - {
        "metric_id", "entity_id", "value", "result", "evidence_ids", "field_evidence", "result_details",
    }
    extras, attributes = defaultdict(list), defaultdict(list)
    for observation, member in candidates:
        # 投影后原观测编号不再存活，保留同格同义提交供最终回查。
        primary.setdefault("_cell_submissions", []).append((observation["observation_id"], member))
        refs = member["evidence_ids"]
        primary["evidence_ids"] = list(dict.fromkeys([*primary["evidence_ids"], *refs]))
        if hints := member.get("field_sources"):
            primary.setdefault("field_sources", []).extend(hints)
        for key in sorted(allowed & member.keys()):
            extras[key].append((member[key], observation, refs))
        for key, value in {**observation.get("result_details", {}), **member.get("result_details", {})}.items():
            attributes[key].append((value, observation, refs))
    for values, nested in ((extras, False), (attributes, True)):
        for key, proposals in values.items():
            initial = proposals[0][0]
            if all(value == initial for value, _, _ in proposals):
                group = primary.setdefault("result_details", {}) if nested else primary
                group[key] = initial
                continue
            for value, observation, refs in proposals:
                raw = value.get("raw_text") if isinstance(value, dict) else str(value)
                if not raw:
                    continue
                notices.append(("unverified_result_detail", f"同一原格的结果明细 {key} 有互相冲突的值。", {
                    "collection": "observations", "record": {**observation, "evidence_ids": refs, "result_details": {
                        key: {"raw_text": raw, "value": raw, "unit": None},
                    }},
                }))


def deduplicate_paper_observations(
    record: dict, measurements: dict[str, list[Measurement]], sources: dict, *, table_restatements: dict,
) -> None:
    """合并完全重复、直接引用同一陈述及同一原文推算的观测。"""
    seen, exact_aliases, observations = {}, {}, {}
    for item in record["observations"]:
        observation_id = item["observation_id"]
        signature = json.dumps(
            ({key: value for key, value in item.items() if key != "observation_id"}, measurements[observation_id]),
            ensure_ascii=False, sort_keys=True,
        )
        if signature in seen:
            exact_aliases[observation_id] = seen[signature]
            primary = observations[seen[signature]]
            for target, (member, proof) in zip(
                primary.get("results", [primary]), grounded_observation_members(item, measurements[observation_id]),
                strict=True,
            ):
                _retain_prose_evidence(table_restatements, target, item, member, proof)
            del measurements[observation_id]
        else:
            seen[signature] = observation_id
            observations[observation_id] = item

    table_aliases = _merge_table_restatements(observations, measurements, sources, record, table_restatements)
    prose_aliases = _merge_anchored_prose(observations, measurements, sources, table_restatements)
    estimate_aliases = _merge_prose_estimates(record, observations, measurements, sources, table_restatements)
    reviewed_aliases = _merge_reviewed_results(observations, measurements, table_restatements)
    record["observations"] = list(observations.values())

    def aliases(ref):
        """沿去重顺序保留有效观测及其剩余成员。"""
        ref = exact_aliases.get(ref, ref)
        return [
            alias for table_match in table_aliases.get(ref, [ref])
            for proved in prose_aliases.get(table_match, [table_match])
            for estimate in estimate_aliases.get(proved, [proved])
            for alias in reviewed_aliases.get(estimate, [estimate])
        ]

    _redirect_observation_refs(record, aliases)


def reported_estimate_key(observation, member, sources):
    """识别直接出自原文、具有明确对象的同一推算量。"""
    value = member.get("value") or {}
    anchor = member.get("source_text") or {}
    subject = _estimate_subject(anchor.get("subject") or "").casefold()
    if not subject or value.get("kind") != "scalar" or _CITED.search(observation.get("data_origin") or ""):
        return None
    source = sources.get(anchor.get("evidence_id"))
    if source is None or not _estimate_citation(source, _compact(anchor["quote"]), ""):
        return None
    reported = _compact(value["raw_text"])
    if reported.removeprefix("约") not in _compact(anchor["quote"]):
        return None
    return (
        observation.get("run_id"), subject, _parameter_name(anchor["metric"]).casefold().removeprefix(subject),
        value["value"], _compact(value["unit_raw"] or ""),
        None if value.get("operator") in {"≈", "~", "approx"} else value.get("operator"),
        value.get("basis"), value.get("uncertainty"),
    )


def compatible_reported_scope(left, right):
    """同一原文值的补充条件可并存，冲突的样品或条件仍需分别核对。"""
    if all(item.get("sample_state_id") for item in (left, right)) and left["sample_state_id"] != right["sample_state_id"]:
        return False
    a, b = (reported_conditions_key(item["conditions"]) for item in (left, right))
    return all(a[key] == b[key] for key in a.keys() & b.keys())


def _redirect_observation_refs(record, aliases):
    """把系列和机制主张的支持定位到归并后的正式观测。"""
    for series in record["series_sets"]:
        series["observation_ids"] = list(dict.fromkeys(
            target for ref in series["observation_ids"] for target in aliases(ref)
        ))
    for claim in record["mechanism_claims"]:
        claim["supported_by_observation_ids"] = list(dict.fromkeys(
            target for ref in claim["supported_by_observation_ids"] for target in aliases(ref)
        ))


def _retain_prose_evidence(restatements, primary, observation, member, proof):
    """将被合并的原句及其已关联的出处一并指向最终成员。"""
    if not member.get("source_text"):
        return
    aliases = restatements.setdefault(id(primary), [])
    aliases.append((observation, member, proof[0][1]))
    aliases.extend(restatements.pop(id(member), ()))


def _merge_table_restatements(observations, measurements, sources, record, restatements):
    """核对正文复述的唯一原格，无表号时须有完整一致的对象、条件和量名。"""
    table_label = re.compile(r"(?:表|\btable)\s*([a-z]?\d+[a-z]?)(?!\w)", re.I | re.ASCII)
    runs = {run["run_id"]: run for run in record["experiment_runs"]}
    states = {state["sample_state_id"]: _parameter_name(state["reported_name"]) for state in record["sample_states"]}
    local = {item["evidence_id"] for item in record["evidence"] if item["provenance_scope"] == "this_work"}
    axis_names = {series["series_set_id"]: _parameter_name(series["y"]["quantity"] or "").casefold()
                  for series in record["series_sets"] if series["source"]["data_availability"] == "reported_points"}
    grounded, tables = {}, defaultdict(list)
    for key, observation in observations.items():
        members = grounded[key] = grounded_observation_members(observation, measurements[key])
        if not key.startswith("obs:table:"):
            continue
        for member, proof in members:
            if member.get("value", {}).get("kind") == "scalar" and len(proof[0][2]) == 1 and proof[0][2].keys() <= local:
                tables[observation["run_id"], None, member["value"]["value"]].append((key, member, proof))
            for ref in proof[0][2]:
                label = table_label.search(sources[ref]["location"])
                if label and "value" in member:
                    tables[observation["run_id"], label[1].casefold()].append((key, member, proof))

    removed = defaultdict(dict)
    for key, observation in observations.items():
        if key.startswith("obs:table:") or any(name in observation for name in (
            "series_set_id", "ordered_species_pair", "result_details", "composition_basis",
            "temperature", "pressure", "loading", "selectivity", "loading_domain",
        )) or _CITED.search(observation.get("data_origin") or ""):
            continue
        for index, (member, proof) in enumerate(grounded[key]):
            anchor = member.get("source_text")
            if not anchor or anchor.get("_merge_into") or "value" not in member or member.keys() & {
                "result", "fit_result", "result_details", "sign_convention", "reported_order",
                "author_interpretation", "reported_assignment",
            }:
                continue
            report = sources[anchor["evidence_id"]]["quote"]
            labels = {label.casefold() for label in table_label.findall(report)}
            if len(labels) > 1:
                continue
            metric = _parameter_name(anchor["metric"]).casefold()
            subject = _parameter_name(anchor.get("subject") or "").casefold()
            names = {metric, subject + metric}
            if metric == "相对分离时间":
                names.add("relativeseparationtime")
            conditions = reported_conditions_key(observation["conditions"])
            value = _parameter_key(member["value"])
            matches = []
            implicit = not labels or not conditions
            if implicit and (anchor["evidence_id"] not in local or not observation.get("sample_state_id")
                             or member["value"]["kind"] != "scalar"):
                continue
            lookup = ((observation["run_id"], next(iter(labels))) if labels
                      else (observation["run_id"], None, value["value"]))
            for destination, other, checks in tables.get(lookup, ()):
                table_row = observations[destination]
                if implicit and not _same_table_context(observation, member, table_row, other, states, local):
                    continue
                actual = _parameter_name(other["metric_id"]).casefold()
                axis = axis_names.get(table_row.get("series_set_id"))
                if (member.get("entity_id") or observation.get("entity_id")) != (
                    other.get("entity_id") or table_row.get("entity_id")
                ):
                    continue
                if observation.get("sample_state_id") != table_row.get("sample_state_id"):
                    continue
                table_value = _parameter_key(other["value"])
                if same_reported_unit(table_value.get("unit"), value.get("unit")) and value.get("unit"):
                    table_value["unit"] = value["unit"]
                scope = {**runs[observation["run_id"]]["conditions"], **table_row["conditions"]}
                actual_conditions = reported_conditions_key(scope)
                if (
                    value == table_value and (implicit or actual in names or axis in names)
                    and all(actual_conditions.get(k) == v for k, v in conditions.items())
                    and compatible_reported_scope(observation, table_row)
                ):
                    matches.append((destination, other, checks))
            if len(matches) != 1:
                continue
            destination, primary, checks = matches[0]
            _retain_prose_evidence(restatements, primary, observation, member, proof)
            label, raw, cells, refs = checks[0]
            combined = list(dict.fromkeys([*refs, *proof[0][3]]))
            primary["evidence_ids"] = combined
            checks[0] = (label, raw, cells, combined)
            row = observations[destination]
            row["evidence_ids"] = list(dict.fromkeys([*row["evidence_ids"], *combined]))
            measurements[destination] = [check for _, proofs in grounded[destination] for check in proofs]
            removed[key][index] = destination
    return _remove_merged_members(observations, measurements, grounded, removed)


def _same_table_context(observation, member, row, other, states, local):
    """无明确表号或条件时，禁止跨档、跨曲线、跨实测和推算来源合并。"""
    if (row.get("series_set_id") or other.get("fit_result") or not local.intersection(other["evidence_ids"])
            or row.get("condition_context") != observation.get("condition_context")
            or row.get("sample_state_ids") != observation.get("sample_state_ids")
            or any(row.get(key) for key in ("temperature", "pressure", "loading", "composition_basis",
                                             "ordered_species_pair", "selectivity", "loading_domain"))):
        return False
    for item in (row, observation):
        if item.get("data_origin") and not re.fullmatch(
            r"(?:本文)?(?:测量|测定|实测)(?:值|结果)?|measured|experimental", item["data_origin"], re.I,
        ):
            return False
    if reported_conditions_key(observation["conditions"]) != reported_conditions_key(row["conditions"]):
        return False
    anchor = member["source_text"]
    metric, actual = _parameter_name(anchor["metric"]), _parameter_name(other["metric_id"])
    subject = _parameter_name(anchor.get("subject") or "")
    sample = states[observation["sample_state_id"]]
    if subject and subject != sample and subject + metric != actual:
        return False
    return actual in (metric, subject + metric) or (
        metric.endswith(actual) and len(prefix := metric.removesuffix(actual)) >= 2 and sample.endswith(prefix)
    )


def _merge_anchored_prose(observations, measurements, sources, restatements):
    """合并相同归属和条件下被重复引用的已核对原文陈述。"""
    groups = defaultdict(list)
    grounded, locations = {}, {}
    for ref, observation in observations.items():
        members = grounded[ref] = grounded_observation_members(observation, measurements[ref])
        conditions = reported_conditions_key(observation["conditions"])
        scope = [observation.get(name) for name in (
            "run_id", "sample_state_id", "ordered_species_pair", "composition_basis", "series_set_id",
            "temperature", "pressure", "loading", "selectivity", "loading_domain",
        )]
        scope.append(sorted(observation.get("sample_state_ids", [])))
        for index, (member, proof) in enumerate(members):
            anchor = member.get("source_text")
            if not anchor or anchor.get("_merge_into") or proof[0][2] or any(
                name in member for name in ("result", "reported_order", "reported_assignment", "author_interpretation")
            ):
                continue
            evidence = sources[anchor["evidence_id"]]
            citations = re.split(r"[。！？\n]+|(?<=[.!?])\s+(?=[A-Z])", evidence["quote"])
            quote = _compact(anchor["quote"])
            sentences = [sentence for sentence in map(_compact, citations) if quote in sentence]
            if len(sentences) != 1 or sentences[0].count(quote) != 1:
                continue
            metric = _compact(anchor["metric"])
            within_quote = quote.find(metric)
            if within_quote < 0:
                continue
            value = {field: item for field, item in member["value"].items() if field != "raw_text"}
            subject = _parameter_name(anchor.get("subject", ""))
            ref_id = anchor["evidence_id"]
            if ref_id not in locations:
                locations[ref_id] = {
                    span["value_span_id"]: evidence["start_char"] + span["start"]
                    for span in source_value_spans(evidence)
                }
            statement = locations[ref_id].get(anchor.get("value_span_id"))
            shared_statement = statement is not None and subject
            if statement is None:
                statement = (ref_id, sentences[0], sentences[0].index(quote) + within_quote)
            origin = observation.get("data_origin", "")
            key = json.dumps((
                scope, {} if shared_statement else conditions,
                member.get("entity_id") or observation.get("entity_id"),
                member.get("sign_convention"), _compact(observation.get("condition_context", "")),
                tuple(bool(pattern.search(origin)) for pattern in (_ESTIMATE, _MEASURED, _FIT, _CITED)),
                evidence.get("attribution"), subject, metric, statement, value,
                {name: content for name, content in member.items() if name not in {
                    "observation_id", "observation_type", "run_id", "series_set_id", "sample_state_id", "sample_state_ids",
                    "entity_id", "ordered_species_pair", "data_origin", "metric_id", "conditions", "condition_context",
                    "sign_convention", "value", "evidence_ids", "source_text", "source_cell", "fit_result", "field_sources",
                    "_review", "_member_index",
                }},
                observation.get("result_details"),
            ), ensure_ascii=False, sort_keys=True)
            groups[key].append((ref, index))

    removed = defaultdict(dict)
    for group in groups.values():
        if len(group) < 2:
            continue
        contexts = [observations[ref] for ref, _ in group]
        if any(not compatible_reported_scope(left, right) for left in contexts for right in contexts):
            continue
        members = {position: grounded[position[0]][position[1]] for position in group}
        roles = [member["fit_result"] for member, _ in members.values() if "fit_result" in member]
        if roles and any(role != roles[0] for role in roles[1:]):
            continue
        keeper = max(group, key=lambda position: (
            "fit_result" in members[position][0], len(observations[position[0]]["conditions"]),
        ))
        primary, proof = members[keeper]
        refs = list(dict.fromkeys(source for _, checks in members.values() for source in checks[0][3]))
        primary["evidence_ids"] = refs
        hints = [hint for member, _ in members.values() for hint in member.get("field_sources", ())]
        if hints:
            primary["field_sources"] = hints
        proof[0] = (proof[0][0], proof[0][1], {}, refs)
        measurements[keeper[0]] = [check for _, proofs in grounded[keeper[0]] for check in proofs]
        parent = observations[keeper[0]]
        for context in contexts:
            for name, condition in context["conditions"].items():
                parent["conditions"].setdefault(name, condition)
        parent["evidence_ids"] = list(dict.fromkeys([
            *refs, *(ref for context in contexts for ref in context["evidence_ids"]),
        ]))
        for ref, index in group:
            if (ref, index) != keeper:
                _retain_prose_evidence(restatements, primary, observations[ref], *members[ref, index])
                removed[ref][index] = keeper[0]

    return _remove_merged_members(observations, measurements, grounded, removed)


def _merge_prose_estimates(record, observations, measurements, sources, restatements):
    """在同一推算原句中找重复项，并逐成员保留同组的其他结果。"""
    runs = {item["run_id"] for item in record["experiment_runs"] if _ESTIMATE.search(item["run_type"])}
    sample_names = {item["sample_state_id"]: item["reported_name"] for item in record["sample_states"]}
    groups = defaultdict(list)
    grounded = {}
    citations = {}
    author_estimates = set()
    for ref, observation in observations.items():
        if not (observation["run_id"] in runs or _ESTIMATE.search(observation.get("data_origin", ""))) or any(
            name in observation for name in (
                "series_set_id", "ordered_species_pair", "composition_basis", "result_details",
                "temperature", "pressure", "loading", "selectivity", "loading_domain",
            )
        ):
            continue
        members = grounded[ref] = grounded_observation_members(observation, measurements[ref])
        for index, (member, proof) in enumerate(members):
            value = member.get("value", {})
            excluded = {"result", "reported_order", "reported_assignment", "author_interpretation", "fit_result", "result_details"}
            if value.get("kind") != "scalar" or proof[0][2] or excluded.intersection(member):
                continue
            position = (ref, index)
            anchor = member.get("source_text")
            if anchor and anchor.get("_merge_into"):
                continue
            authored = anchor is not None
            raw = _compact(anchor["quote"] if authored else value["raw_text"])
            sample = sample_names.get(observation.get("sample_state_id"), "")
            refs = {
                evidence for evidence in proof[0][3]
                if _estimate_citation(sources[evidence], raw, "" if authored else sample)
            }
            if not refs:
                continue
            if authored:
                author_estimates.add(position)
                subject = _estimate_subject(anchor.get("subject", ""))
                label = _parameter_name(anchor["metric"]).removeprefix(subject)
            else:
                label = (member["metric_id"], raw)
            key = (
                observation["run_id"], bool(authored), label, member.get("entity_id") or observation.get("entity_id"),
                tuple(sorted(observation.get("sample_state_ids", []))), member.get("sign_convention"),
                value["value"], value["unit_raw"],
            )
            groups[key].append(position)
            citations[position] = refs

    removed = defaultdict(dict)
    for group in groups.values():
        unscoped = [position for position in group if observations[position[0]].get("sample_state_id") is None]
        authored = author_estimates.issuperset(group)
        if len(group) < 2 or (not authored and not set.intersection(*(citations[position] for position in group))):
            continue
        contexts = [observations[ref] for ref, _ in group]
        if len({item.get("sample_state_id") for item in contexts} - {None}) > 1 or _condition_conflicts(contexts):
            continue
        members = {position: grounded[position[0]][position[1]] for position in group}
        subjects = {
            _estimate_subject(subject)
            for member, _ in members.values() if (subject := member.get("source_text", {}).get("subject"))
        }
        if len(subjects) > 1:
            continue
        qualifiers = {"operator", "basis", "uncertainty"}
        specified = {
            field: {member["value"][field] for member, _ in members.values() if field in member["value"]}
            for field in qualifiers
        }
        if any(len(values) > 1 for values in specified.values()):
            continue
        keeper = (unscoped or group)[0]
        if authored:
            keeper = max(group, key=lambda position: (
                len(qualifiers.intersection(members[position][0]["value"])),
                bool(observations[position[0]].get("sample_state_id")),
                len(observations[position[0]]["conditions"]),
            ))
        primary, proof = members[keeper]
        if authored and any(field not in primary["value"] for field, values in specified.items() if values):
            continue
        if not authored:
            primary["value"].update({field: next(iter(values)) for field, values in specified.items() if values})
        refs = list(dict.fromkeys(ref for _, checks in members.values() for ref in checks[0][3]))
        primary["evidence_ids"] = refs
        label = next(
            (checks[0][0] for member, checks in members.values()
             if member is not primary and specified["basis"] and "basis" in member["value"]),
            proof[0][0],
        )
        proof[0] = (label, proof[0][1], {}, refs)
        measurements[keeper[0]] = [check for _, proofs in grounded[keeper[0]] for check in proofs]
        parent = observations[keeper[0]]
        if primary is not parent:
            parent["evidence_ids"] = list(dict.fromkeys([*parent["evidence_ids"], *refs]))
        for ref, index in group:
            if (ref, index) != keeper:
                _retain_prose_evidence(restatements, primary, observations[ref], *members[ref, index])
                removed[ref][index] = keeper[0]

    return _remove_merged_members(observations, measurements, grounded, removed)


def _merge_reviewed_results(observations, measurements, restatements):
    """仅合并模型指向的唯一同范围同量值成员，把两个位置都留给最终回查。"""
    if not any(member.get("source_text", {}).get("_merge_into")
               for obs in observations.values() for member in obs.get("results", [obs])):
        return {}
    grounded = {oid: grounded_observation_members(obs, measurements[oid]) for oid, obs in observations.items()}
    removed = defaultdict(dict)
    scope = ("run_id", "sample_state_id", "sample_state_ids", "series_set_id", "ordered_species_pair",
             "composition_basis", "temperature", "pressure", "loading", "loading_domain", "selectivity",
             "condition_context", "sign_convention")
    extra = {"fit_result", "result", "result_details", "reported_assignment", "peak_name", "position",
             "assignment", "reported_order", "author_interpretation", "binding_energy_eV", "uncertainty_eV"}
    for oid, obs in observations.items():
        for index, (member, proof) in enumerate(grounded[oid]):
            target = member.get("source_text", {}).get("_merge_into")
            if not target or target == oid or target not in observations or "value" not in member:
                continue
            other = observations[target]
            if (any(obs.get(k) != other.get(k) for k in scope)
                    or reported_conditions_key(obs["conditions"]) != reported_conditions_key(other["conditions"])
                    or any(extra.intersection(item) for item in (member, obs, other))
                    or obs.get("data_origin") and other.get("data_origin") and obs["data_origin"] != other["data_origin"]):
                continue
            entity = member.get("entity_id") or obs.get("entity_id")
            matches = [(item, checks) for item, checks in grounded[target]
                       if "value" in item and not extra.intersection(item)
                       and not item.get("source_text", {}).get("_merge_into")
                       and item.get("sign_convention") == member.get("sign_convention")
                       and (item.get("entity_id") or other.get("entity_id")) == entity
                       and same_reported_unit(item["value"]["unit_raw"], member["value"]["unit_raw"])
                       and _parameter_key(item["value"]) == _parameter_key(member["value"])]
            if len(matches) != 1:
                continue
            primary, checks = matches[0]
            _retain_prose_evidence(restatements, primary, obs, member, proof)
            label, raw, cells, refs = checks[0]
            combined = list(dict.fromkeys([*refs, *proof[0][3]]))
            checks[0] = (label, raw, cells, combined)
            primary["evidence_ids"] = combined
            other["evidence_ids"] = list(dict.fromkeys([*other["evidence_ids"], *combined]))
            measurements[target] = [check for _, proofs in grounded[target] for check in proofs]
            removed[oid][index] = target
    return _remove_merged_members(observations, measurements, grounded, removed)


def _remove_merged_members(observations, measurements, grounded, removed):
    """移除重复成员、整理余下的出处并保留机制主张的已核对支持。"""
    aliases = {}
    for ref, replaced in removed.items():
        item = observations[ref]
        members = grounded[ref]
        remaining = [entry for index, entry in enumerate(members) if index not in replaced]
        destinations = list(dict.fromkeys(replaced.values()))
        if not remaining:
            aliases[ref] = destinations
            del observations[ref]
            del measurements[ref]
            continue
        all_refs = {source for member, _ in members for source in member["evidence_ids"]}
        context = [source for source in item["evidence_ids"] if source not in all_refs]
        item["results"] = [member for member, _ in remaining]
        refs = [source for member, _ in remaining for source in member["evidence_ids"]]
        item["evidence_ids"] = list(dict.fromkeys([*context, *refs]))
        measurements[ref] = [check for _, proof in remaining for check in proof]
        aliases[ref] = [ref, *destinations]
    return aliases


def grounded_observation_members(observation: dict, proof: list[Measurement]) -> list[GroundedMember]:
    """保留逐成员的核对记录，数值和描述可各占一项。"""
    members = []
    offset = 0
    for member in observation.get("results", [observation]):
        count = 2 if "value" in member and "result" in member else 1
        members.append((member, proof[offset:offset + count]))
        offset += count
    return members


def _estimate_citation(source: dict, raw: str, sample: str) -> bool:
    """仅使用正文中唯一出现且未绑定指定样品的明确推算。"""
    if source["origin"] != "text":
        return False
    quote = _compact(source["quote"])
    matches = list(re.finditer(rf"(?<![0-9.+-]){re.escape(raw)}(?![0-9A-Za-z]|\.\d)", quote))
    if len(matches) != 1:
        return False
    clause = re.split(r"[,;。！？!?]", quote[:matches[0].end()])[-1]
    return bool(_ESTIMATE.search(clause) and (not sample or _compact(sample) not in clause))


def _estimate_subject(subject: str) -> str:
    """统一原文指代中明示的对象名称。"""
    return _parameter_name(re.sub(r"^(?:该|上述|所述|the\b)\s*", "", subject, flags=re.I))


def _condition_conflicts(observations: list[dict]) -> bool:
    """保留同名条件的不同取值。"""
    seen = {}
    scopes = [reported_conditions_key(observation["conditions"]).keys() for observation in observations]
    if any(not (left <= right or right <= left) for left in scopes for right in scopes):
        return True
    for observation in observations:
        for name, condition in observation["conditions"].items():
            key = _compact(name).casefold()
            reported = condition.get("value", (condition.get("minimum"), condition.get("maximum")))
            if isinstance(reported, str):
                reported = _compact(reported).replace("超过", ">")
            value = (
                reported,
                condition.get("unit", condition.get("unit_raw")), condition.get("operator"),
            )
            if seen.setdefault(key, value) != value:
                return True
    return False


def reported_conditions_key(conditions: dict) -> dict:
    """比较条件真实取值及限定，忽略原值的排版与引用方式。"""
    return {_parameter_name(name).casefold(): _parameter_key(condition) for name, condition in conditions.items()}


def _parameter_key(parameter: dict) -> dict:
    """保存数量的值、单位和语义限定以比较原文归属。"""
    fields = ("value", "minimum", "maximum", "uncertainty", "operator", "basis", "range_semantics", "pressure_type")
    values = {name: parameter[name] for name in fields if name in parameter}
    if values.get("value") is None and "minimum" not in values:
        values["value"] = _compact(parameter["raw_text"])
    if isinstance(values.get("value"), str):
        values["value"] = _compact(values["value"])
    unit = parameter.get("unit_raw", parameter.get("unit"))
    if unit:
        values["unit"] = _compact(unit)
    return values


def _parameter_name(text: str) -> str:
    """忽略同一报告标签的空白和数学排版。"""
    return re.sub(r"[_$(){}]", "", _compact(text))


def _compact(text: str) -> str:
    """收拢排版空白，保留量值单位的大小写。"""
    return "".join(unicodedata.normalize("NFKC", text).split())
