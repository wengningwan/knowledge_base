"""从样品表的原格核对批次、状态及制备变量。"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import REGISTRIES, field_pointer
from yuxi.knowledge.paper_grounding import reported_field_quantity_matches, same_reported_unit
from yuxi.knowledge.paper_sources import reported_sample_names
from yuxi.knowledge.structure_tables import TableGrid
from yuxi.knowledge.table_observations import read_reported_quantity, table_columns, table_rows


def sample_axis(text: str, grid: TableGrid) -> dict | None:
    """按明确的样品列头收集全部行标签，不把普通条件列当成配方。"""
    columns = table_columns(text, grid)
    indices = [col["id"] for col in columns if col["header"] and re.fullmatch(
        r"(?:样品|样本|试样|试件|配方|批次|材料)(?:编号|名称|代号|号|名)?|"
        r"(?:samples?|specimens?|formulations?|batches|batch|materials?)(?:id|no\.?|name|code|number)?",
        _label(col["header"][-1]), re.I,
    )]
    if len(indices) != 1:
        return None
    column = indices[0]
    rows = table_rows(text, grid)
    labels = {row["id"]: row["cells"][column] for row in rows
              if grid.origins[row["id"]][column] == (row["id"], column)
              and row["cells"][column] not in {"", "-", "—", "–", "−"}}
    if not labels:
        return None
    positions = defaultdict(list)
    for number, label in labels.items():
        positions[_label(label)].append(number)
    return {"column": column, "labels": labels, "positions": positions, "rows": rows, "columns": columns, "grid": grid}


def apply_sample_tables(shared, axes, notices, reserved):
    """仅按模型确认的单一材料独立配方表补登记，已知身份不重复创建。"""
    mappings = shared["sample_tables"]
    recipes = {}
    refs = Counter(item["evidence_ids"][0] for item in mappings)
    materials = {item["material_id"] for item in shared["material_identities"]}
    routes = {item["route_id"]: item for item in shared["synthesis_routes"]}
    used = reserved | {item[REGISTRIES[name]] for name in shared.keys() & REGISTRIES.keys() for item in shared[name]}
    for mapping in mappings:
        ref = mapping["evidence_ids"][0]
        axis = axes.get(ref)
        route = routes.get(mapping.get("route_id"))
        material = mapping["material_id"]
        if (not axis or refs[ref] != 1 or material not in materials or "route_id" in mapping and not route
                or mapping["sample_column"] != axis["column"]
                or {item["provenance_scope"] for item in shared["evidence_attributions"]
                    if item["evidence_id"] == ref} != {"this_work"}):
            notices.append(("unverified_sample_table", "样品表的来源、材料或列归属无法确认，未自动展开。",
                            {"record": mapping}))
            continue
        known = _sample_index(shared)
        rows = [] if _horizontal(axis, known) else _recipe_rows(axis, mapping["factor_columns"])
        if not rows:
            notices.append(("unverified_sample_table", "配方表有重复标签、合并格或无法确认的变量，未自动展开。",
                            {"record": mapping}))
            continue
        recipes[ref] = mapping
        batches = {item["sample_batch_id"]: item for item in shared["sample_batches"]}
        with_state = {item["sample_batch_id"] for item in shared["sample_states"]}
        for row, label, factors in rows:
            batch_id, state_id = f"batch:recipe:{ref}:{row}", f"state:recipe:{ref}:{row}"
            if existing := known.get(_label(label)):
                matches = [batches[key] for key in existing
                           if key in batches and batches[key]["material_id"] == material]
                if len(matches) != 1 or _label(matches[0]["reported_name"]) != _label(label):
                    notices.append(("ambiguous_recipe_row", f"原表样品「{label}」与已登记批次或状态同名，需确认配方归属。",
                                    {"record": mapping}))
                    continue
                batch = matches[0]
                batch_id = batch["sample_batch_id"]
                if ref not in batch["evidence_ids"]:
                    batch["evidence_ids"].append(ref)
                present = {_label(name) for name in batch["factor_assignments"]}
                for name, value in factors.items():
                    if _label(name) not in present:
                        batch["factor_assignments"][name] = value
                if batch_id in with_state:
                    continue
            if (not existing and batch_id in used) or state_id in used:
                notices.append(("duplicate_sample_identifier", "原表样品编号冲突，未补登记。", {"record": mapping}))
                continue
            used.update((batch_id, state_id))
            if not existing:
                shared["sample_batches"].append({
                    "sample_batch_id": batch_id, "reported_name": label, "material_id": material,
                    "factor_assignments": factors, "evidence_ids": [ref],
                })
            state = {"sample_state_id": state_id, "sample_batch_id": batch_id,
                     "reported_name": label, "evidence_ids": [ref]}
            if route:
                state["preparation_route_id"] = route["route_id"]
                route["target_sample_state_ids"].append(state_id)
            shared["sample_states"].append(state)
    return recipes


def check_batch_factors(shared, axes, recipes, notices):
    """在制备投影前剔除与明确样品行相矛盾的配方量值。"""
    for batch in shared["sample_batches"]:
        tables = [ref for ref in batch["evidence_ids"] if ref in axes]
        mapped = [ref for ref in tables if ref in recipes and recipes[ref]["material_id"] == batch["material_id"]]
        for ref in tables:
            axis = axes[ref]
            positions = axis["positions"].get(_label(batch["reported_name"]), ())
            if len(positions) != 1:
                continue
            row = positions[0]
            links = batch.setdefault("field_evidence", {})
            proof = links.setdefault("/reported_name", {"evidence_ids": [], "table_cells": {}})
            proof["evidence_ids"].append(ref)
            proof["table_cells"][ref] = [row, axis["column"]]
            if ref not in mapped and (mapped or ref in recipes or len(tables) > 1):
                continue
            for name, value in list(batch["factor_assignments"].items()):
                matches = [col for col in axis["columns"] if col["id"] != axis["column"]
                           and (ref not in recipes or col["id"] in recipes[ref]["factor_columns"])
                           and col["header"] and _label(_factor_name(col)) == _label(name)]
                if len(matches) != 1:
                    continue
                column = matches[0]
                index = column["id"]
                if axis["grid"].origins[row][index] != (row, index):
                    continue
                raw = axis["rows"][row - axis["grid"].header_rows]["cells"][index]
                quantity = read_reported_quantity(raw, column["unit"])
                if not quantity or quantity["kind"] != "scalar" or "operator" in quantity:
                    continue
                path = field_pointer("factor_assignments", name)
                declared = value if type(value["value"]) in (float, int) else read_reported_quantity(
                    str(value["value"]), value["unit"],
                )
                if not declared or "operator" in declared or declared.get("kind", "scalar") != "scalar":
                    continue
                if reported_field_quantity_matches(declared, raw, headings=column["header"], name=name):
                    links[path] = {
                        "evidence_ids": [ref], "table_cells": {ref: [row, index]},
                    }
                    continue
                unit = declared.get("unit_raw", declared.get("unit"))
                if quantity["value"] == declared["value"] and (
                    not unit or not quantity["unit_raw"] or same_reported_unit(quantity["unit_raw"], unit)
                ):
                    continue
                links.pop(path, None)
                del batch["factor_assignments"][name]
                notices.append(("conflicting_sample_factor",
                                f"样品「{batch['reported_name']}」的 {name} 报为 {value['raw_text']}，"
                                f"与原表第 {row + 1} 行的 {raw} 不一致，已隔离。",
                                {"collection": "sample_batches", "record": {
                                    "sample_batch_id": batch["sample_batch_id"], "evidence_ids": [ref],
                                }}))


def missing_sample_labels(record, axes):
    """只对本文已确认的样品表按最终批次和状态核对剩余标签。"""
    known = _sample_index(record)
    resolved = {
        (ref, row)
        for observation in record["observations"]
        if observation.get("sample_state_id") and observation["observation_id"].startswith("obs:table:")
        for member in observation.get("results", ())
        for ref, (row, _) in member.get("field_evidence", {}).get("/value", {}).get("table_cells", {}).items()
    }
    own = {item["evidence_id"] for item in record["evidence"] if item["provenance_scope"] == "this_work"}
    for ref, axis in axes.items():
        if ref not in own or _horizontal(axis, known):
            continue
        missing = list(dict.fromkeys(
            label for row, label in axis["labels"].items()
            if _label(label) not in known and not _summary_label(label)
            and not ((ref, row) in resolved and re.fullmatch(r".+\^[a-z]", label)
                     and _label(label[:-2]) in known)
        ))
        if missing:
            yield {"evidence_ids": [ref], "labels": missing}


def _sample_index(record):
    """保留标签的大小写及连字符，合并同一名称的排版差异。"""
    names = defaultdict(set)
    for batch in record["sample_batches"]:
        names[_label(batch["reported_name"])].add(batch["sample_batch_id"])
    for state in record["sample_states"]:
        for name in reported_sample_names(state):
            names[_label(name)].add(state["sample_batch_id"])
    return names


def _horizontal(axis, known):
    """样品名称已在表头横排时，首列是量名，不能用作样品标签。"""
    return any(col["id"] != axis["column"] and col["header"] and _label(col["header"][-1]) in known
               for col in axis["columns"])


def _recipe_rows(axis, indices):
    """先逐行证实整表布局及标量，再允许展开同一套配方变量。"""
    labels = axis["labels"]
    if (len(labels) != len(axis["rows"]) or len({_label(label) for label in labels.values()}) != len(labels)
            or axis["column"] in indices or max(indices) >= len(axis["columns"])):
        return []
    if len(labels) > 30 and len(indices) + 1 != len(axis["columns"]):
        return []
    if any(re.search(r"文献|来源|引用|^(?:ref\.?|references?|sources?|citations?)$", name, re.I)
           for col in axis["columns"] for name in col["header"]):
        return []
    columns = [axis["columns"][int(index)] for index in indices]
    if any(len(col["header"]) != 1 for col in columns):
        return []
    names = [_factor_name(col) for col in columns]
    if not all(names) or len({_label(name) for name in names}) != len(names):
        return []
    rows = []
    for row in axis["rows"]:
        number = row["id"]
        if (_summary_label(labels[number]) or re.search(r"\[\s*\d+", labels[number])
                or any(origin != (number, col) for col, origin in enumerate(axis["grid"].origins[number]))):
            return []
        factors = {}
        for name, col in zip(names, columns, strict=True):
            index = col["id"]
            raw = row["cells"][index]
            quantity = read_reported_quantity(raw, col["unit"])
            if not quantity or quantity["kind"] != "scalar" or "operator" in quantity:
                return []
            if not reported_field_quantity_matches(quantity, raw, headings=col["header"], name=name):
                return []
            factors[name] = {"value": quantity["value"], "unit": quantity["unit_raw"], "raw_text": raw}
        rows.append((number, labels[number], factors))
    return rows


def _summary_label(label):
    """排除统计汇总行。"""
    return re.fullmatch(r"合计|总计|平均值?|mean|average|total|sum", label, re.I)


def _factor_name(column):
    """沿用表头量名，剥离单独标出的列单位。"""
    name = " | ".join(column["header"])
    if unit := column["unit"]:
        name = re.sub(rf"\s*(?:/|[（(])\s*{re.escape(unit)}\s*[）)]?\s*$", "", name)
    return name.strip()


def _label(value):
    """仅折叠样品或表头的排版空白。"""
    return "".join(unicodedata.normalize("NFKC", value).split())
