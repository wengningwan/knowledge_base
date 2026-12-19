"""按成员定位原文证据并提供条件比较键。"""

from __future__ import annotations

import re
import unicodedata

from yuxi.knowledge.adsorption_review import Measurement

type GroundedMember = tuple[dict, list[Measurement]]


def grounded_observation_members(observation: dict, proof: list[Measurement]) -> list[GroundedMember]:
    """保留逐成员的核对记录，数值和描述可各占一项。"""
    members = []
    offset = 0
    for member in observation.get("results", [observation]):
        count = 2 if "value" in member and "result" in member else 1
        members.append((member, proof[offset:offset + count]))
        offset += count
    return members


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
