"""汇合论文批次中的对象身份，避免局部编号相撞。"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from copy import deepcopy

from yuxi.knowledge.adsorption_contract import REGISTRIES, remap_record_ids

_NAMED_IDENTITIES = {
    "chemical_entities": ("reported_name",),
    "material_identities": ("reported_family_name",),
    "sample_batches": ("reported_name", "material_id"),
    "sample_states": ("reported_name", "sample_batch_id"),
    "synthesis_routes": ("route_name", "target_sample_state_ids"),
}
_IDENTITIES = (
    *_NAMED_IDENTITIES, "experiment_runs", "series_sets", "observations", "mechanism_claims", "missing_information",
)


def reconcile_paper_registry(record, plans, links, ownership, notices):
    """合并有两侧原文的同类身份，再将统一编号用于后续填值。"""
    catalogs = {REGISTRIES[name]: {item[REGISTRIES[name]]: item for item in record[name]}
                for name in _NAMED_IDENTITIES if name != "synthesis_routes"}
    catalogs["run_id"] = {plan["run_id"]: plan for plan in plans}
    aliases = defaultdict(dict)
    proposed = defaultdict(set)
    for link in links:
        proposed[link["alias_id"]].add(link["canonical_id"])
    for kind, items in catalogs.items():
        for link in links:
            old, keep = link["alias_id"], link["canonical_id"]
            if old not in items:
                continue
            if old != keep and keep in items and keep not in proposed and proposed[old] == {keep}:
                origin, canonical = items[old], items[keep]
                refs = set(link["evidence_ids"])
                if (refs.intersection(origin["evidence_ids"]) and refs.intersection(canonical["evidence_ids"])
                        and _same_identity_scope(kind, origin, canonical, aliases)):
                    for name, value in origin.items():
                        if name.endswith("_ids") or name in {"subjects", "parameter_names"}:
                            canonical[name] = list(dict.fromkeys([*canonical.get(name, ()), *value]))
                        elif name in {"factor_assignments", "state_factors", "design_conditions"}:
                            canonical[name] = {**value, **canonical.get(name, {})}
                        else:
                            canonical.setdefault(name, value)
                    aliases[kind][old] = keep
                    continue
            notices.append(("unverified_catalog_identity", f"全篇目录的 {old} 与 {keep} 未能确认是同一身份。"))

    aliases = {kind: mapping for kind, mapping in aliases.items() if mapping}
    for name in _NAMED_IDENTITIES:
        key = REGISTRIES[name]
        record[name] = [item for item in record[name] if item[key] not in aliases.get(key, {})]
    plans = [plan for plan in plans if plan["run_id"] not in aliases.get("run_id", {})]
    remap_record_ids(record, aliases)
    remap_record_ids(ownership, aliases)
    plan_by_id = {plan["run_id"]: plan for plan in plans}
    for link in ownership:
        plan = plan_by_id.get(link["run_id"])
        if plan is None or not set(link["evidence_ids"]).intersection(plan["evidence_ids"]):
            notices.append(("unverified_catalog_source", f'全篇目录的 {link["run_id"]} 缺少明确的实验出处。'))
            continue
        plan["evidence_ids"] = list(dict.fromkeys([*plan["evidence_ids"], *link["evidence_ids"]]))
        for field, kind in (("sample_state_ids", "sample_state_id"), ("species_entity_ids", "entity_id")):
            linked = [
                key for key in link.get(field, ())
                if key in catalogs[kind] and set(catalogs[kind][key]["evidence_ids"]).intersection(plan["evidence_ids"])
            ]
            if linked:
                plan[field] = list(dict.fromkeys([*plan.get(field, ()), *linked]))
    return plans, aliases


def assign_batch_ids(record: dict, answer: dict, batch: str, planned_runs=()) -> None:
    """按已登记身份或确切名称归并批次对象，并替换其局部引用。"""
    overrides = defaultdict(dict)
    for collection in _IDENTITIES:
        key = REGISTRIES[collection]
        current = {item[key]: item for item in record[collection]}
        known = set(current)
        if key == "run_id":
            known.update(planned_runs)
        fields = _NAMED_IDENTITIES.get(collection, ())
        by_identity = defaultdict(set)
        by_name = defaultdict(set)
        for ref, item in current.items():
            if fields and (signature := _identity(item, fields)) is not None:
                by_identity[signature].add(ref)
                by_name[_identity_text(item[fields[0]])].add(ref)
        for index, item in enumerate(answer.get(collection, ()), 1):
            local = item[key]
            if local in known or local in overrides[key]:
                continue
            matched = set()
            if fields:
                identified = deepcopy(item)
                remap_record_ids(identified, overrides)
                if (signature := _identity(identified, fields)) is not None:
                    matched = by_identity[signature]
            prefix = "obs" if key == "observation_id" else key.removesuffix("_id")
            overrides[key][local] = next(iter(matched)) if len(matched) == 1 else f"{prefix}:{batch}:{index}"
        # 模型提交原文名称时，仅在当前论文中能唯一定位到已登记对象才允许连接。
        if collection in {"chemical_entities", "sample_batches", "sample_states", "material_identities"}:
            for name, refs in by_name.items():
                if len(refs) == 1 and name not in known:
                    overrides[key].setdefault(name, next(iter(refs)))

    operations = [step for route in record["synthesis_routes"] for step in route["operations"]]
    known_steps = {step["operation_id"] for step in operations}
    known_reagents = {item["reagent_use_id"] for step in operations for item in step.get("reagent_uses", ())}
    known_intermediates = {step["output_intermediate_id"] for step in operations if step.get("output_intermediate_id")}
    known_states = {state["sample_state_id"] for state in record["sample_states"]}
    for route in answer.get("synthesis_routes", ()):
        for step in route["operations"]:
            _assign_child(overrides["operation_id"], known_steps, step["operation_id"], f"operation:{batch}")
            if intermediate := step.get("output_intermediate_id"):
                if intermediate in overrides["sample_state_id"]:
                    overrides["intermediate_id"][intermediate] = overrides["sample_state_id"][intermediate]
                elif intermediate not in known_states:
                    _assign_child(overrides["intermediate_id"], known_intermediates, intermediate, f"intermediate:{batch}")
            for item in step.get("reagent_uses", ()):
                _assign_child(overrides["reagent_use_id"], known_reagents, item["reagent_use_id"], f"reagent:{batch}")
    by_reference = defaultdict(set)
    for identifiers in overrides.values():
        for local, canonical in identifiers.items():
            by_reference[local].add(canonical)
    overrides["record_id"] = {
        local: next(iter(matches)) for local, matches in by_reference.items() if len(matches) == 1
    }
    remap_record_ids(answer, overrides)


def _same_identity_scope(kind, left, right, aliases):
    """保留冲突的物质组成、批次上游、状态条件和来源口径。"""
    for name in ("material_id", "sample_batch_id"):
        if name in left and name in right:
            ids = aliases[name]
            if ids.get(left[name], left[name]) != ids.get(right[name], right[name]):
                return False
    for name in ("formula_ascii", "provenance_scope"):
        a, b = left.get(name), right.get(name)
        if a and b and "unknown" not in {a, b} and _identity_text(a) != _identity_text(b):
            return False
    for name in ("factor_assignments", "state_factors", "design_conditions"):
        a, b = left.get(name, {}), right.get(name, {})
        a, b = ({_identity_text(label): value for label, value in items.items()} for items in (a, b))
        for label in a.keys() & b.keys():
            if _parameter_identity(a[label]) != _parameter_identity(b[label]):
                return False
    if kind == "sample_state_id":
        parent = aliases[kind]
        states = {left["sample_state_id"], right["sample_state_id"]}
        a, b = ({parent.get(ref, ref) for ref in item.get("parent_state_ids", ())} for item in (left, right))
        if states & (a | b) or (a and b and a != b):
            return False
    return True


def _parameter_identity(value):
    """比较条件的实质取值、单位和限定。"""
    return (
        value.get("value", (value.get("minimum"), value.get("maximum"))),
        value.get("unit", value.get("unit_raw")), value.get("operator"),
    )


def _assign_child(assigned: dict, known: set, reference: str, prefix: str) -> None:
    """为新制备节点分配批次内唯一编号。"""
    if reference not in known:
        assigned.setdefault(reference, f"{prefix}:{len(assigned) + 1}")


def _identity(item: dict, fields: tuple[str, ...]) -> tuple | None:
    """只有原文名称和上游身份都具备时才用作合并依据。"""
    parts = []
    for key in fields:
        value = item.get(key)
        if not value:
            return None
        parts.append(tuple(sorted(value)) if isinstance(value, list) else _identity_text(value))
    return tuple(parts)


def _identity_text(text: str) -> str:
    """折叠排版空白，保留化学式和样品标签的大小写。"""
    return " ".join(unicodedata.normalize("NFKC", text).split())
