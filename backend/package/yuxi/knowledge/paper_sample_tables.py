"""从样品表的原格核对批次、状态及制备变量。"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import REGISTRIES, field_pointer
from yuxi.knowledge.paper_grounding import (
    mentions_reported_subject,
    reported_field_quantity_matches,
    reported_temperature_unit,
    same_reported_unit,
)
from yuxi.knowledge.paper_sources import reported_sample_names
from yuxi.knowledge.structure_tables import TableGrid, table_grid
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


def matrix_axes(text):
    """从两层表头识别列变量和首列行变量，暂不认定为制备条件。"""
    grid = table_grid(text, 0, len(text))
    if not grid or grid.header_rows != 2 or len(grid.rows[0]) < 3:
        return None
    columns = table_columns(text, grid)
    heads = [col["header"] for col in columns[1:]]
    if not columns[0]["unit"] or any(len(h) != 2 or h[0] != heads[0][0] for h in heads):
        return None
    rows = table_rows(text, grid)
    x = [read_reported_quantity(h[1]) for h in heads]
    y = [read_reported_quantity(row["cells"][0], columns[0]["unit"]) for row in rows]
    if any(not q or q["kind"] != "scalar" or not q["unit_raw"] or "operator" in q for q in x + y):
        return None
    if len(y) < 2 or any(len({q["value"] for q in axis}) != len(axis) for axis in (x, y)):
        return None
    if len({q["unit_raw"] for q in x}) != 1 or same_reported_unit(x[0]["unit_raw"], y[0]["unit_raw"]):
        return None
    return rows, grid, x, y


def expand_sample_matrix(shared, spec, axes, sources, reserved):
    """命名公式和两轴定义均有原文支撑时，按实际填值格补登记，在调用方副本上操作。"""
    ref, definition = spec["evidence_ids"]
    route = next((r for r in shared["synthesis_routes"] if r["route_id"] == spec["route_id"]), None)
    if not axes or not route or sources[definition]["origin"] != "text":
        return None
    if any({a["provenance_scope"] for a in shared["evidence_attributions"] if a["evidence_id"] == key}
           != {"this_work"} for key in (ref, definition)):
        return None
    rows, grid, x, y = axes
    template = spec["template"]
    symbols = spec["column_symbol"], spec["row_symbol"]
    names = spec["column_factor"].strip(), spec["row_factor"].strip()
    text = sources[definition]["quote"]
    if (template not in text or len(set(symbols)) != 2 or not all(names) or names[0] == names[1]
            or any(template.count(ch) != 1 for ch in symbols)):
        return None
    parts = re.split(rf"(?<![A-Za-z])([{''.join(symbols)}])(?![A-Za-z])", text.replace(template, ""))
    temperatures = {item["conditions"].get("temperature_factor") for item in route["operations"]}
    for symbol, name, axis in zip(symbols, names, (x, y), strict=True):
        unit = axis[0]["unit_raw"]
        if (name in temperatures or re.search(r"温度|temperature", name, re.I)) and not reported_temperature_unit(unit):
            return None
        if re.search(r"时间|时长|time|duration", name, re.I) and unit not in {"s", "min", "h", "d"}:
            return None
        descriptions = [s for key, s in zip(parts[1::2], parts[2::2], strict=True) if key == symbol]
        if len(descriptions) != 1 or not re.search(
            rf"(?<![A-Za-z]){re.escape(_label(unit))}(?![A-Za-z])", _label(descriptions[0]),
        ):
            return None
        numbers = re.findall(r"(?<![\d.])\d+(?:\.\d+)?", descriptions[0])
        if any(str(q["value"]) not in numbers for q in axis):
            return None

    material = spec["material_id"]
    original_targets = set(route["target_sample_state_ids"])
    batches = {b["sample_batch_id"]: b for b in shared["sample_batches"]}
    route_refs = set(route["evidence_ids"])
    route_refs.update(key for op in route["operations"] for key in op["evidence_ids"])
    states = defaultdict(list)
    for state in shared["sample_states"]:
        if (state["sample_state_id"] in original_targets
                and batches[state["sample_batch_id"]]["material_id"] != material):
            return None
        states[state["sample_batch_id"]].append(state)
    known = _sample_index(shared)
    used = reserved | {item[REGISTRIES[k]] for k in shared.keys() & REGISTRIES.keys() for item in shared[k]}
    cells, labels, confirmed = {}, set(), 0
    split_batches = set()
    for row, vertical in zip(rows, y, strict=True):
        i = row["id"]
        for col, horizontal in enumerate(x, 1):
            raw = row["cells"][col]
            if raw in {"", "-", "–", "—", "−"}:
                continue
            if (grid.origins[i][col] != (i, col) or not read_reported_quantity(raw)
                    or any(grid.origins[r][c] == (i, col) for r, c in ((i + 1, col), (i, col + 1))
                           if r < len(grid.rows) and c < len(grid.rows[i]))):
                cells[i, col] = None
                continue
            label = template.replace(symbols[0], str(horizontal["value"])).replace(symbols[1], str(vertical["value"]))
            key = _label(label)
            if key in labels:
                return None
            labels.add(key)
            factors = {name: {"raw_text": q["raw_text"], "value": q["value"], "unit": q["unit_raw"]}
                       for name, q in zip(names, (horizontal, vertical), strict=True)}
            # 系列中已点名的状态拥有稳定编号。仅当同一路线、完整代号和两轴原值吻合时拆出独立配方。
            named = [s for s in shared["sample_states"] if s["sample_state_id"] in original_targets
                     and mentions_reported_subject(s["reported_name"], label)]
            if len(named) > 1 or len(known[key]) > 1:
                cells[i, col] = None
                continue
            if named or known[key]:
                if named:
                    state = named[0]
                    batch_id = state["sample_batch_id"]
                    if known[key] - {batch_id}:
                        cells[i, col] = None
                        continue
                else:
                    batch_id = next(iter(known[key]))
                    if len(states[batch_id]) != 1:
                        cells[i, col] = None
                        continue
                    state = states[batch_id][0]
                batch = batches.get(batch_id)
                if (not batch or batch["material_id"] != material or state["sample_state_id"] in cells.values()
                        or state.get("preparation_route_id", spec["route_id"]) != spec["route_id"] or any(
                            state["sample_state_id"] in other["target_sample_state_ids"]
                            for other in shared["synthesis_routes"] if other is not route
                        )):
                    cells[i, col] = None
                    continue
                separate = len(states[batch_id]) > 1
                # 已经登记的完整代号可直接与命名公式交叉核对，显式的配方冲突只影响当前格。
                if not _matrix_factors_agree(state, batch, factors, separate):
                    cells[i, col] = None
                    continue
                if separate:
                    new_id = f"batch:grid:{ref}:{i}:{col}"
                    if new_id in used:
                        cells[i, col] = None
                        continue
                    split_batches.add(batch_id)
                    batch = {**batch, "sample_batch_id": new_id, "reported_name": label,
                             "factor_assignments": {**batch["factor_assignments"], **factors}}
                    if "field_evidence" in batch:
                        replaced = {field_pointer("factor_assignments", name) for name in names}
                        batch["field_evidence"] = {
                            path: proof for path, proof in batch["field_evidence"].items() if path not in replaced
                        }
                    shared["sample_batches"].append(batch)
                    state["sample_batch_id"] = new_id
                else:
                    for name, value in factors.items():
                        batch["factor_assignments"].setdefault(name, value)
                if state["reported_name"] != label:
                    state["source_aliases"] = list(dict.fromkeys([*state.get("source_aliases", ()), label]))
            else:
                batch_id, state_id = f"batch:grid:{ref}:{i}:{col}", f"state:grid:{ref}:{i}:{col}"
                if used.intersection({batch_id, state_id}):
                    cells[i, col] = None
                    continue
                batch = {"sample_batch_id": batch_id, "material_id": material, "reported_name": label,
                         "factor_assignments": factors, "evidence_ids": [ref, definition]}
                state = {"sample_state_id": state_id, "sample_batch_id": batch_id, "reported_name": label,
                         "evidence_ids": [ref, definition]}
                shared["sample_batches"].append(batch)
                shared["sample_states"].append(state)
            if confirmed < 2 and any(
                mentions_reported_subject(value, label)
                for s in sources.values() if s["origin"] in {"text", "figure"}
                for value in (s["quote"], s.get("figure_analysis", ""), s.get("figure_text", ""))
                if value and not value.lstrip().startswith(("![", "<img"))
            ):
                confirmed += 1
            state["preparation_route_id"] = spec["route_id"]
            for item in (state, batch):
                item["evidence_ids"] = list(dict.fromkeys([*item["evidence_ids"], ref, definition]))
            for name in names:
                batch.setdefault("field_evidence", {}).setdefault(
                    field_pointer("factor_assignments", name), {"evidence_ids": [ref, definition]},
                )
            if state["sample_state_id"] not in route["target_sample_state_ids"]:
                route["target_sample_state_ids"].append(state["sample_state_id"])
            cells[i, col] = state["sample_state_id"]
    if not any(cells.values()) or not (
        original_targets.intersection(cells.values()) or confirmed >= 2 and route_refs.intersection({ref, definition})
    ):
        return None
    unused = split_batches - {s["sample_batch_id"] for s in shared["sample_states"]}
    shared["sample_batches"] = [b for b in shared["sample_batches"] if b["sample_batch_id"] not in unused]
    for operation in route["operations"]:
        outputs = operation.get("output_sample_state_ids")
        if (outputs and set(outputs) == original_targets and original_targets.issubset(cells.values())
                and (operation["conditions"].get("temperature_factor") in names or operation is route["operations"][-1])):
            operation["output_sample_state_ids"] = list(route["target_sample_state_ids"])
    return cells


def _matrix_factors_agree(state, batch, factors, separate):
    """优先核实已有单值，系列范围只能在拆分批次时按原格取值。"""
    for name, value in factors.items():
        prior = state.get("state_factors", {}).get(name)
        common = batch["factor_assignments"].get(name)
        for param in (prior, common):
            if not param:
                continue
            if not same_reported_unit(param.get("unit"), value["unit"]):
                return False
            if param.get("value") == value["value"]:
                continue
            if not (separate and param is common and isinstance(param.get("value"), str)
                    and str(value["value"]) in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", param["value"])):
                return False
    return True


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


def bind_sample_aliases(record, aliases, sources, notices):
    """只接受正文明确等同、指向唯一状态且没有跨批次同名冲突的别称。"""
    states = {item["sample_state_id"]: item for item in record["sample_states"]}
    names, proposed = defaultdict(set), defaultdict(set)
    batch_names = _sample_index(record)
    for key, state in states.items():
        for name in reported_sample_names(state):
            names[_label(name)].add(key)
    for item in aliases:
        proposed[_label(item["alias"])].add(item["sample_state_id"])
    for item in aliases:
        ref, key = item["evidence_ids"][0], item["sample_state_id"]
        source, label, quote = sources[ref], item["alias"].strip(), item["quote"].strip()
        state = states.get(key)
        name = state["reported_name"] if state else ""
        text = unicodedata.normalize("NFKC", quote)
        pair = [re.escape(unicodedata.normalize("NFKC", word)) for word in (name, label)]
        link = r"\s*(?:\(\s*|(?:又称|简称|亦称|记作|记为|即|also known as|denoted as|abbreviated as)\s*)"
        if (state and label and quote and source["origin"] == "text" and source["quote"].count(quote) == 1
                and not batch_names[_label(label)] - {state["sample_batch_id"]}
                and proposed[_label(label)] | names[_label(label)] == {key}
                and mentions_reported_subject(quote, label) and mentions_reported_subject(quote, name)
                and any(re.search(r"(?<![A-Za-z0-9_-])" + a + link + b + r"(?![A-Za-z0-9_-])", text)
                        for a, b in (pair, pair[::-1]))):
            state["source_aliases"] = list(dict.fromkeys([*state.get("source_aliases", ()), label]))
            state["evidence_ids"] = list(dict.fromkeys([*state["evidence_ids"], ref]))
        else:
            notices.append(("ambiguous_sample_alias", f"别名「{label}」没有唯一的状态或等同依据，未自动合并。",
                            {"record": {"evidence_ids": [ref]}}))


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
