"""持久化参数编辑与论文规范投影。"""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yuxi.knowledge.adsorption_contract import REGISTRIES, field_pointer, paper_reference_field

_COLLECTIONS = {
    **{name: field for name, field in REGISTRIES.items() if name not in {
        "evidence", "missing_information", "validation_issues",
    }},
    "document": "document_id",
    "operations": "operation_id",
}
_INTERNAL = {
    "field_evidence", "field_sources", "evidence_ids", "assignment_evidence_ids", "source_cell", "source_text",
    "data_points", "custom_parameters", "pdf_page_to_printed_page", "sequence", "review_status",
    "normalized_value", "normalized_unit", "unit_canonical", "operations", "reagent_use_id", "record_id",
    "output_intermediate_id",
}
_QUANTITY_FIELDS = {
    "value", "reported_value", "raw_text", "unit", "unit_raw", "reported_unit", "normalized_value", "normalized_unit",
    "unit_canonical", "minimum", "maximum",
}
_PathPart = Annotated[str, Field(min_length=1, max_length=500)]
_Name = Annotated[str, Field(min_length=1, max_length=180)]


class ParameterFieldChange(BaseModel):
    """一个现有参数的名称、内容或删除操作。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    path: list[_PathPart] = Field(min_length=1, max_length=16)
    label: _Name | None = None
    value: JsonValue = None
    remove: bool = False


class CustomParameter(BaseModel):
    """保存在记录的指定分组内的自定义参数。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    group: list[_PathPart] = Field(max_length=15)
    name: _Name
    value: str = Field(min_length=1, max_length=16000)


class PaperParameterRequest(BaseModel):
    """将一条记录的参数修改绑定当前论文及校对版本。"""

    model_config = ConfigDict(extra="forbid")
    revision_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: int = Field(ge=0)
    review_version: int = Field(ge=0)
    collection: str
    record_id: str = Field(min_length=1, max_length=500)
    fields: list[ParameterFieldChange] = Field(max_length=300)
    custom: list[CustomParameter] = Field(max_length=300)


def project_parameters(paper: dict, edits: dict, *, export: bool = False) -> dict:
    """应用仍对应当前原值的参数修改，并按用途呈现名称或自定义参数。"""
    entries = edits.get("records", {})
    if not entries:
        return paper if export else {"paper": paper, "records": {}, "version": edits.get("version", 0)}
    projected = deepcopy(paper)
    records = {}
    for key, entry in entries.items():
        collection, record_id = key.split("/", 1)
        original = _record(paper, collection, record_id)
        if original is None:
            continue
        target = _record(projected, collection, record_id)
        labels = {}
        original_values = {}
        original_evidence = {}
        quantities = set()
        for pointer, field in entry["fields"].items():
            path = field["path"]
            if not _matches(original, field):
                continue
            parent = _at(target, path[:-1])
            if field.get("remove"):
                del parent[path[-1]]
            elif "value" in field:
                parent[path[-1]] = field["value"]
                original_values[pointer] = field["expected"]
            if field.get("label"):
                labels[pointer] = field["label"]
            if field.get("remove") or "value" in field:
                if "raw_text" in parent and path[-1] in _QUANTITY_FIELDS | {"operator"}:
                    quantities.add(tuple(path[:-1]))
                proof = _unlink(target, path, document=collection == "document")
                if proof and pointer in original_values:
                    original_evidence[pointer] = proof
        for path in quantities:
            _refresh_quantity(_at(target, path))
        custom = [
            {key: value for key, value in item.items() if key != "anchors"}
            for item in entry["custom"]
            if _same_anchors(original, item) and isinstance(_at(target, item["group"]), dict)
        ]
        if export:
            if custom:
                target.setdefault("custom_parameters", []).extend(custom)
        else:
            records[key] = {
                "labels": labels, "custom": custom,
                "original_values": original_values, "original_evidence": original_evidence,
            }
    if any(key.startswith("sample_batches/") for key in entries):
        _project_factor_copies(paper, projected, records, export=export)
    return projected if export else {"paper": projected, "records": records, "version": edits["version"]}


def save_parameter_changes(paper: dict, edits: dict, change: PaperParameterRequest) -> dict:
    """将本次修改合并到原值绑定，随后由用例校验完整导出。"""
    original = _record(paper, change.collection, change.record_id)
    if original is None:
        raise ValueError("这条记录不属于当前结构化结果")
    key = f"{change.collection}/{change.record_id}"
    entries = deepcopy(edits.get("records", {}))
    entry = entries.setdefault(key, {"fields": {}, "custom": []})
    factor_links = _factor_links(paper) if change.collection == "operations" else ()
    for item in change.fields:
        link = next(((batch, name, path) for operation, path, batch, name in factor_links
                     if operation == change.record_id and item.path[:len(path)] == path), None)
        if link and (item.remove or "value" in item.model_fields_set):
            batch, name, copy_path = link
            factor_path = ["factor_assignments", name, *item.path[len(copy_path):]]
            batch_entry = entries.setdefault(f'sample_batches/{batch["sample_batch_id"]}', {"fields": {}, "custom": []})
            _save_field(batch, batch_entry["fields"], "sample_batches", item, factor_path, copy_label=False)
            if not item.label or item.remove:
                continue
            item = ParameterFieldChange(path=item.path, label=item.label)
        _save_field(original, entry["fields"], change.collection, item, item.path)
    custom = [item.model_dump() for item in change.custom]
    if any(
        any(part in _INTERNAL for part in item["group"])
        or not isinstance(_at(original, item["group"]), dict) for item in custom
    ):
        raise ValueError("新增参数的分组不属于这条记录")
    for item in custom:
        item["anchors"] = _array_members(original, item["group"])
    entry["custom"] = custom
    return {"version": change.version + 1, "records": entries}


def retain_current_edits(paper: dict, edits: dict) -> dict:
    """校对改变原值时收回旧绑定，避免旧修改匹配到之后出现的值。"""
    records = {}
    known_ids = {item[field] for collection, field in REGISTRIES.items() for item in paper.get(collection, [])}
    known_ids.update(step["output_intermediate_id"] for route in paper.get("synthesis_routes", [])
                     for step in route["operations"] if "output_intermediate_id" in step)
    for key, entry in edits.get("records", {}).items():
        collection, record_id = key.split("/", 1)
        item = _record(paper, collection, record_id)
        if item is not None:
            records[key] = {
                "fields": {pointer: field for pointer, field in entry["fields"].items()
                           if _matches(item, field) and _references_exist(field, known_ids)},
                "custom": [value for value in entry["custom"] if _same_anchors(item, value)
                           and isinstance(_at(item, value["group"]), dict)],
            }
    return {**edits, "records": records}


def _record(paper, collection, record_id):
    if collection not in _COLLECTIONS:
        return None
    if collection == "document":
        item = paper["document"]
        return item if item.get("document_id") == record_id else None
    items = (step for route in paper.get("synthesis_routes", []) for step in route["operations"]) if (
        collection == "operations"
    ) else paper.get(collection, [])
    return next((item for item in items if item[_COLLECTIONS[collection]] == record_id), None)


def _save_field(original, fields, collection, item, path, *, copy_label=True):
    """保存字段内容或名称，并防止祖先路径与子项同时被替换。"""
    parent = _at(original, path[:-1])
    if (
        any(part in _INTERNAL for part in path) or path == [_COLLECTIONS[collection]]
        or not isinstance(parent, dict) or path[-1] not in parent
    ):
        raise ValueError("该参数不能编辑")
    value = parent[path[-1]]
    pointer = field_pointer(*path)
    if any(other.startswith(pointer + "/") or pointer.startswith(other + "/") for other in fields):
        raise ValueError("请分别编辑分组和其中的参数")
    field = {**fields.get(pointer, {}), "path": path, "expected": value, "anchors": _array_members(original, path)}
    if item.remove:
        field.update(remove=True, label=None)
        field.pop("value", None)
    else:
        field.pop("remove", None)
        if item.label is not None and copy_label:
            field["label"] = item.label.strip()
        if "value" in item.model_fields_set:
            _check_value(value, item.value)
            if item.value != value:
                field["value"] = item.value
            else:
                field.pop("value", None)
    fields[pointer] = field


def _factor_links(paper):
    """只使用原来已经按样品复制、且可唯一定位的配方量值。"""
    batches = {batch["sample_batch_id"]: batch for batch in paper.get("sample_batches", [])}
    links = []
    for route in paper.get("synthesis_routes", []):
        for operation in route["operations"]:
            groups = [(["conditions", "temperature_by_sample"], operation["conditions"].get("temperature_by_sample", {}))]
            groups.extend(
                (["reagent_uses", str(index), "ratio", "per_sample_values"], use.get("ratio", {}).get("per_sample_values", {}))
                for index, use in enumerate(operation.get("reagent_uses", []))
            )
            for path, values in groups:
                for batch_id, value in values.items():
                    batch = batches[batch_id]
                    names = [name for name, factor in batch["factor_assignments"].items() if factor == value]
                    if len(names) == 1:
                        links.append((operation["operation_id"], [*path, batch_id], batch, names[0]))
    return links


def _project_factor_copies(paper, projected, records, *, export):
    """给制备中的同一份配方数据使用统一的编辑值。"""
    for operation_id, path, original_batch, name in _factor_links(paper):
        batch = _record(projected, "sample_batches", original_batch["sample_batch_id"])
        value = batch.get("factor_assignments", {}).get(name)
        original = original_batch["factor_assignments"][name]
        if value == original:
            continue
        operation = _record(projected, "operations", operation_id)
        parent = _at(operation, path[:-1])
        if not isinstance(parent, dict):
            continue
        if value is None:
            parent.pop(path[-1], None)
        else:
            parent[path[-1]] = value
        proof = _unlink(operation, path, document=False)
        if not export and value is not None:
            metadata = records.setdefault(f"operations/{operation_id}", {
                "labels": {}, "custom": [], "original_values": {}, "original_evidence": {},
            })
            pointer = field_pointer(*path)
            metadata["original_values"][pointer] = original
            if proof:
                metadata["original_evidence"][pointer] = proof


def _at(value, path):
    for part in path:
        if isinstance(value, dict):
            value = value.get(part)
        elif (
            isinstance(value, list) and part.isascii() and part.isdecimal() and len(part) < 8
            and str(int(part)) == part and int(part) < len(value)
        ):
            value = value[int(part)]
        else:
            return None
    return value


def _matches(item, field):
    path = field["path"]
    parent = _at(item, path[:-1])
    return (isinstance(parent, dict) and path[-1] in parent and parent[path[-1]] == field["expected"]
            and _same_anchors(item, field))


def _array_members(item, path):
    """为没有独立编号的列表成员保留定位依据。"""
    return [{"path": path[:index + 1], "value": _at(item, path[:index + 1])}
            for index in range(len(path)) if isinstance(_at(item, path[:index]), list)]


def _same_anchors(item, change):
    return all(_at(item, anchor["path"]) == anchor["value"] for anchor in change.get("anchors", ()))


def _references_exist(field, known_ids):
    key, value = field["path"][-1], field.get("value")
    if value is None or not paper_reference_field(key):
        return True
    return all(isinstance(ref, str) and ref in known_ids for ref in (value if isinstance(value, list) else [value]))


def _refresh_quantity(quantity):
    parts = [str(quantity[key]) for key in ("reported_value", "value", "minimum", "maximum") if quantity.get(key) is not None]
    if not parts:
        return
    unit = quantity.get("unit_raw") or quantity.get("reported_unit") or quantity.get("unit") or ""
    operator = str(quantity.get("operator") or "")
    operator = {"approx": "≈", "gt": ">", "ge": "≥", "lt": "<", "le": "≤", "eq": ""}.get(operator, operator)
    quantity["raw_text"] = " ".join(filter(None, (operator + "–".join(parts), str(unit))))
    for key in ("normalized_value", "normalized_unit", "unit_canonical"):
        quantity.pop(key, None)


def _check_value(previous, value):
    if isinstance(previous, dict):
        if not isinstance(value, dict) or not previous.keys() & {"value", "reported_value", "minimum", "maximum", "raw_text"}:
            raise ValueError("请逐项修改这组参数")
        controlled = (previous.keys() | value.keys()) - _QUANTITY_FIELDS
        if any(key not in previous or key not in value or previous[key] != value[key] for key in controlled):
            raise ValueError("量值的其他属性需要单独编辑")
    elif isinstance(previous, list):
        if not isinstance(value, list) or any(isinstance(item, (dict, list)) for item in (*previous, *value)):
            raise ValueError("请逐项修改列表中的参数")
    elif isinstance(value, (dict, list)):
        raise ValueError("请输入该参数的内容")


def _unlink(item, path, *, document):
    """移除改值后失效的字段证明，仅供工作台定位修改前的值。"""
    original = None
    for index in range(len(path)):
        owner = _at(item, path[:index])
        if not isinstance(owner, dict) or "field_evidence" not in owner:
            continue
        key = path[index] if document and index == 0 else field_pointer(*path[index:])
        if key in owner["field_evidence"]:
            original = owner["field_evidence"][key]
        owner["field_evidence"] = {
            pointer: proof for pointer, proof in owner["field_evidence"].items()
            if pointer != key and not pointer.startswith(key + "/") and not key.startswith(pointer + "/")
        }
    return original
