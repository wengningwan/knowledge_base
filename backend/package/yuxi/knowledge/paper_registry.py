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
