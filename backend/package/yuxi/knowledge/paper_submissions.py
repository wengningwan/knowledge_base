"""给模型原始提交分配不可复用的位置，发布时从正式记录回查。"""

from collections import Counter, defaultdict

from yuxi.knowledge.adsorption_contract import REGISTRIES, field_pointer
from yuxi.knowledge.paper_observation_merge import grounded_observation_members
from yuxi.knowledge.table_observations import table_mapping_cells, table_rows


class PaperSubmissions:
    """只在一次结构化内保存原始回复和处理去向，持久化在修订诊断。"""

    def __init__(self):
        """重试、缓存和并发批次各自占用独立位置。"""
        self.answers = {}
        self.visible_refs = {}
        self.failed = {}
        self.links = {}
        self.replacements = {}

    def capture(self, batch, answer, source_ids):
        """在格式、出处和成员检查前保存已解码回复，后续操作只修改副本。"""
        if isinstance(answer, dict):
            self.answers[batch] = answer
            self.visible_refs[batch] = source_ids

    def confirmations(self):
        """计入格式校验前的确认意图，避免格式错误掩盖未落实的裁决。"""
        for batch, answer in self.answers.items():
            reviews = answer.get("candidate_reviews")
            if batch in self.failed or not batch.startswith("audit-") or not isinstance(reviews, list):
                continue
            for review in reviews:
                if (isinstance(review, dict) and isinstance(review.get("candidate_id"), str)
                        and review.get("action") in ("confirm", "correct", "merge")):
                    yield review["candidate_id"]

    def repairs(self, record, sources):
        """给现有局部复核提供未进入装配的观测，保留提交编号供原位修复。"""
        admitted = {member.get("_submission_key") for obs in record["observations"]
                    for member in obs.get("results", [obs])}
        pending = defaultdict(list)
        for batch, answer in self.answers.items():
            if batch in self.failed or not batch.startswith(("results-", "joint-")):
                continue
            for key, obs, member in self._members(batch, answer):
                if key in admitted or not isinstance(member, dict) or not isinstance(obs, dict):
                    continue
                refs = [anchor.get("evidence_id") for k in ("source_cell", "source_text")
                        if isinstance(anchor := member.get(k), dict)]
                for obj in (member, obs):
                    if isinstance(obj.get("evidence_ids"), list):
                        refs.extend(obj["evidence_ids"])
                ref = next((r for r in refs if isinstance(r, str) and r in self.visible_refs[batch] and r in sources), None)
                if ref:
                    pending[ref].append({
                        "observation_id": key, "run_id": obs.get("run_id"), "evidence_id": ref,
                        "member": member, "conditions": obs.get("conditions"),
                        "sample_state_id": obs.get("sample_state_id"),
                    })
        return pending

    def link_repairs(self, offered, observations):
        """仅允许本批次、同出处、单一返回成员承接原提交。"""
        refs = {item["observation_id"]: item["evidence_id"] for item in offered}
        counts = Counter(obs["observation_id"] for obs in observations)
        for obs in observations:
            key = obs["observation_id"]
            members = obs.get("results", [obs])
            if key in refs and counts[key] == 1 and len(members) == 1:
                member = members[0]
                anchor = member.get("source_text") or member.get("source_cell")
                if refs[key] in member["evidence_ids"] and (not anchor or anchor["evidence_id"] == refs[key]):
                    self.replacements[member["_submission_key"]] = key

    def trace_fields(self, trace, final):
        """按原回复位置记录直接字段的最终路径，派生及协议字段单列。"""
        registry = {name: {obj[field]: (f"/{name}/{i}", obj) for i, obj in enumerate(final.get(name, ()))}
                    for name, field in REGISTRIES.items()}
        observations = {key: (obs, member) for batch, answer in self.answers.items()
                        for key, obs, member in self._members(batch, answer)}
        for row in trace:
            key = row.get("submission_key")
            if not key:
                continue
            batch, _, remainder = key.partition("/")
            name, _, index = remainder.rpartition("/")
            if key in observations:
                name = "observations"
            target = row.get("destination")
            if key in observations:
                original, member = observations[key]
                path, obj = registry[name].get(target, (None, {}))
                if isinstance(original, dict) and member is not original:
                    row["group_fields"] = self._fields(original, obj, path, exclude={"results"})
                    offset = row.get("destination_member", 0)
                    if path and "results" in obj:
                        path, obj = f"{path}/results/{offset}", obj["results"][offset]
                row["fields"] = self._fields(member, obj, path)
                if path:
                    row["path"] = path
            else:
                container = self.answers[batch][name]
                original = container[int(index)] if isinstance(container, list) else container
                if name == "document" and isinstance(original, dict):
                    row["path"] = "/document"
                    row["fields"] = self._fields(original, final["document"], "/document")
                    continue
                collection = "experiment_runs" if name == "run_details" else name
                if name == "sample_updates" and isinstance(original, dict):
                    collection = "sample_batches" if "sample_batch_id" in original else "sample_states"
                    target = original.get(REGISTRIES[collection])
                path, obj = registry.get(collection, {}).get(target, (None, {})) if isinstance(target, str) else (None, {})
                if path:
                    row["path"] = path
                row["fields"] = self._fields(original, obj, path)

    @staticmethod
    def _fields(original, actual, path, *, exclude=()):
        """原值变化独立于裁决是否落实，保留每个叶字段的比对状态。"""
        fields = defaultdict(list)

        def visit(value, current, pointer, present):
            """数组按下标回读，标量编号集合按成员回读。"""
            if isinstance(value, dict) and value:
                for k, child in value.items():
                    if not pointer and k in exclude:
                        continue
                    found = isinstance(current, dict) and k in current
                    visit(child, current[k] if found else None, pointer + field_pointer(k), found)
            elif isinstance(value, list) and value:
                for i, child in enumerate(value):
                    items = current if isinstance(current, list) else []
                    index = items.index(child) if isinstance(child, str) and child in items else i
                    visit(child, items[index] if index < len(items) else None, f"{pointer}/{i}", index < len(items))
            else:
                status = "unchanged" if present and current == value else "changed" if present else "not_direct"
                fields[status].append(pointer)

        visit(original, actual, "", bool(path))
        return dict(fields)

    def reconcile(self, final, trace, decisions, mappings, measurements, sources, problems, recipes):
        """逐成员对账；只有有最终落点的提交计入正式保存。"""
        resolved = {row["submission_key"]: row for row in trace if "submission_key" in row}
        errors = {}
        for _, message, *details in problems:
            if not details or not isinstance(details[0], dict):
                continue
            item = details[0].get("record")
            if isinstance(item, dict):
                for member in item["results"] if isinstance(item.get("results"), list) else [item]:
                    if isinstance(member, dict) and isinstance(member.get("_submission_key"), str):
                        errors[member["_submission_key"]] = message
        for batch, answer in self.answers.items():
            for key, obs, member in self._members(batch, answer):
                if key not in resolved:
                    row = {"submission_key": key, "status": "retry" if batch in self.failed else "manual",
                           "reason": self.failed.get(batch) or errors.get(key) or "格式、编号或出处未通过，未进入正式装配"}
                    trace.append(row)
                    resolved[key] = row
                row = resolved[key]
                if row["status"] == "unresolved":
                    row["status"] = "manual"
                    row.setdefault("reason", errors.get(key) or "未能在正式结果定位该成员，保留原提交待核")
                if isinstance(obs, dict):
                    row["original_id"] = obs.get("observation_id")
                    if "author_interpretation" in obs and obs.get("observation_type") == "quantitative_measurement":
                        row["unmapped_fields"] = ["author_interpretation"]
                if isinstance(member, dict):
                    row.setdefault("metric", member.get("metric_id"))

        for key, row in resolved.items():
            if key in self.replacements and row.get("destination"):
                original = resolved[self.replacements[key]]
                if original["status"] == "manual":
                    original.update(status="repaired", replacement=key, destination=row["destination"],
                                    destination_member=row["destination_member"])
                    original.pop("reason", None)
                    if "destinations" in row:
                        original["destinations"] = row["destinations"]

        cells = defaultdict(list)
        for obs in final["observations"]:
            oid = obs["observation_id"]
            for offset, (_, proofs) in enumerate(grounded_observation_members(obs, measurements[oid])):
                seen = set()
                for _, raw, positions, _ in proofs:
                    for ref, position in positions.items():
                        if (ref, tuple(position)) in seen:
                            continue
                        seen.add((ref, tuple(position)))
                        cells[obs["run_id"], ref, tuple(position)].append({
                            "observation_id": oid, "member": offset, "raw_text": raw,
                        })
        registry = {name: {item[field]: item for item in final.get(name, ())} for name, field in REGISTRIES.items()}
        for batch, answer in self.answers.items():
            for name, items in answer.items():
                if name == "observations":
                    continue
                if not isinstance(items, list):
                    trace.append({"submission_key": f"{batch}/{name}/0", "collection": name,
                                  "status": "retry" if batch in self.failed else "intermediate",
                                  "reason": self.failed.get(batch) or "单对象阶段输入，见原始提交及字段比对"})
                    continue
                for index in range(len(items)):
                    key = f"{batch}/{name}/{index}"
                    linked = self.links.get((batch, name, index))
                    row = {"submission_key": key, "collection": name}
                    if batch in self.failed:
                        row.update(status="retry", reason=self.failed[batch])
                    elif linked is None:
                        row.update(status="manual", reason="原提交未通过校验或无法唯一对应到接纳的记录")
                    elif name in registry:
                        uid = linked[REGISTRIES[name]]
                        if uid in registry[name]:
                            row.update(status="registered", destination=uid)
                            if name == "synthesis_routes":
                                row.update(self._route_outcomes(items[index], registry[name][uid]))
                            elif name == "experiment_runs":
                                missing = {k: [v for v in items[index].get(k, ()) if v not in registry[name][uid].get(k, ())]
                                           for k in ("sample_state_ids", "species_entity_ids", "input_run_ids")}
                                if any(missing.values()):
                                    row.update(status="partial", missing_references=missing)
                        else:
                            row.update(status="manual", reason="最终登记中缺少该编号")
                    elif name == "table_mappings":
                        ref = linked["evidence_ids"][0]
                        selected = [m for m in mappings if m["run_id"] == linked["run_id"]
                                    and m["evidence_ids"][0] == ref]
                        row.update(evidence_id=ref, run_id=linked["run_id"])
                        if not any(all(m.get(k) == v for k, v in linked.items() if not k.startswith("_"))
                                   for m in selected):
                            row.update(status="superseded" if selected else "manual", reason="最终映射未沿用本次声明")
                        else:
                            row.update(self._table_outcomes(linked, sources[ref], cells, final))
                    elif name in {"candidate_reviews", "column_reviews"}:
                        decision = next((d for d in decisions if all(d.get(k) == v for k, v in linked.items())), None)
                        row["status"] = decision["outcome"] if decision else "manual"
                        if decision:
                            row["candidate_id"] = decision.get("candidate_id")
                            row["reason"] = decision.get("check_failure") or decision.get("reason")
                    elif name == "sample_updates":
                        registry_name = "sample_batches" if "sample_batch_id" in linked else "sample_states"
                        uid = linked[REGISTRIES[registry_name]]
                        obj = registry[registry_name].get(uid)
                        fields = {k: value for k, value in linked.items() if k != "field_sources"}
                        row.update(status="registered" if obj and self._contains(obj, fields) else "manual", destination=uid)
                    elif name == "run_details":
                        run = next((r for r in final["experiment_runs"] if r["run_id"] == linked["run_id"]), {})
                        missing = [field for field in linked
                                   if field not in {"run_id", "complete_sample_scope", "field_sources"}
                                   and (field not in run or not self._contains(run[field], linked[field]))]
                        row.update(status="manual" if missing else "registered", destination=linked["run_id"],
                                   unmatched_fields=missing)
                    elif name == "experiment_inventory":
                        keys = [run["run_id"] for run in linked["runs"]]
                        matches = [k for k in keys if k in registry["experiment_runs"]]
                        row.update(status="registered" if matches == keys else "manual", destinations=matches)
                    elif name == "sample_aliases":
                        uid = linked["sample_state_id"]
                        registered = linked["alias"].strip() in registry["sample_states"].get(uid, {}).get("source_aliases", ())
                        row.update(status="bound" if registered else "manual", sample_state_id=uid)
                    elif name in {"sample_tables", "sample_matrices"}:
                        ref = linked["evidence_ids"][0]
                        if name == "sample_matrices":
                            matrix = sources[ref].get("sample_matrix", {}).get("cells", {})
                            targets = [k for k in matrix.values() if k in registry["sample_states"]]
                        else:
                            targets = [k for k, item in registry["sample_batches"].items()
                                       if ref in recipes and ref in item["evidence_ids"]
                                       and item["material_id"] == linked["material_id"]]
                        row.update(status="expanded" if targets else "manual", evidence_id=ref, destinations=targets)
                    elif name in {"reported_conflicts", "audit_facts"}:
                        refs = {r for claim in linked.get("claims", [linked]) for r in claim["evidence_ids"]}
                        ids = [item["issue_id"] for item in final["validation_issues"]
                               if refs <= set(item.get("evidence_ids", ()))
                               and (not linked.get("run_id") or linked["run_id"] in item["record_ids"])]
                        row.update(status="review", related_issues=ids)
                    else:
                        row.update(status="intermediate", reason="阶段辅助信息，原始内容保留在本批提交中")
                    trace.append(row)
        expected = {key for b, a in self.answers.items() for key, _, _ in self._members(b, a)}
        if resolved.keys() != expected:
            raise ValueError("观测提交与最终去向数量不一致")

    @staticmethod
    def _route_outcomes(original, route):
        """按步骤和试剂使用编号核对，不能由路线编号代替子项。"""
        steps = {step["operation_id"]: step for step in route["operations"]}
        outcomes = []
        for index, raw in enumerate(original["operations"]):
            key = raw.get("operation_id") if isinstance(raw, dict) else None
            step = steps.get(key) if isinstance(key, str) else None
            if not step:
                outcomes.append({"index": index, "status": "manual"})
                continue
            uses = {item["reagent_use_id"]: item["entity_id"] for item in step.get("reagent_uses", ())}
            submitted = raw.get("reagent_uses", [])
            missing = [i for i, use in enumerate(submitted) if not isinstance(use, dict)
                       or not isinstance(use.get("reagent_use_id"), str)
                       or uses.get(use["reagent_use_id"]) != use.get("entity_id")] if isinstance(submitted, list) else []
            outcomes.append({"index": index, "operation_id": key, "unmapped_reagent_indices": missing,
                             "status": "partial" if missing else "registered"})
        complete = all(item["status"] == "registered" for item in outcomes)
        return {"status": "registered" if complete else "partial", "operations": outcomes}

    @staticmethod
    def _table_outcomes(mapping, source, cells, final):
        """按行列分量回查，禁止只因同表有一条成功就标为全表成功。"""
        run, ref = mapping["run_id"], mapping["evidence_ids"][0]
        if not mapping["result_columns"]:
            paths = {proof["table_cells"][ref][1]: path for item in final["experiment_runs"] if item["run_id"] == run
                     for path, proof in item.get("field_evidence", {}).items()
                     if path.startswith("/conditions/") and ref in proof.get("table_cells", {})}
            missing = sorted(set(mapping["condition_columns"]) - paths.keys())
            return {"status": "mapped" if paths and not missing else "manual",
                    "condition_paths": {str(col): path for col, path in paths.items()}, "missing_columns": missing}
        axes = {col: axis for axis in mapping.get("value_axes", ())
                if axis["layout"] == "cell" for col in axis["columns"]}
        rows = {r["id"]: r["cells"] for r in table_rows(source["quote"])} if axes else {}
        positions = []
        selected = mapping.get("_requested_cells")
        if selected is None:
            selected = sorted(table_mapping_cells(mapping, source))
        for row, col in selected:
            if col not in mapping["result_columns"]:
                continue
            targets = cells.get((run, ref, (row, col)), [])
            axis = axes.get(col)
            expected = len(axis["labels"]) if axis else 1
            missing = []
            if axis:
                data = rows.get(row, [])
                parts = data[col].split(axis.get("separator", "/")) if col < len(data) else []
                available = Counter(target["raw_text"].strip() for target in targets)
                for index in range(expected):
                    if index >= len(parts) or not available[parts[index].strip()]:
                        missing.append(index)
                    else:
                        available[parts[index].strip()] -= 1
            positions.append({"row": row, "column": col, "expected": expected, "destinations": targets,
                              "missing_components": missing, "status": "published" if targets and not missing else "manual"})
        complete = positions and all(item["status"] == "published" for item in positions)
        return {"status": "mapped" if complete else "manual", "cells": positions}

    @staticmethod
    def _contains(actual, submitted):
        """补录字段只按原键值比较，容许最终记录有额外字段。"""
        if isinstance(submitted, dict) and isinstance(actual, dict):
            return all(k in actual and PaperSubmissions._contains(actual[k], v) for k, v in submitted.items())
        if isinstance(submitted, list) and isinstance(actual, list):
            return all(item in actual for item in submitted)
        return actual == submitted

    @staticmethod
    def _members(batch, answer):
        """按原数组下标保留错误成员，组内删项不改变相邻成员身份。"""
        rows = answer.get("observations", [])
        for index, obs in enumerate(rows if isinstance(rows, list) else [rows]):
            members = obs.get("results") if isinstance(obs, dict) else None
            for offset, member in enumerate(members if isinstance(members, list) and members else [obs]):
                yield f"{batch}/observations/{index}/{offset}", obs, member
