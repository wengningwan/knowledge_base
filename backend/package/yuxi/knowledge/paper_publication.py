"""按模型声明的原文位置写入首轮和复核结果，回读 V5 落点。"""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from decimal import InvalidOperation

from yuxi.knowledge.adsorption_contract import REGISTRIES, field_pointer, output_schema
from yuxi.knowledge.paper_grounding import (
    quoted_position,
    reviewed_measurement,
    same_observation_reading,
    same_reported_unit,
)
from yuxi.knowledge.paper_observation_merge import grounded_observation_members
from yuxi.knowledge.paper_sources import compact_source, reported_sample_names
from yuxi.knowledge.table_observations import read_reported_quantity, table_columns, table_rows


class ReviewWriter:
    """所有阶段共用原格展开、正文定位、引用检查和字段回读。"""

    def __init__(self, final, measurements, restatements, sources, notices, submissions, curve_scopes):
        """建立正式目录和本轮写入凭据。"""
        self.final, self.measurements = final, measurements
        self.restatements, self.sources, self.notices = restatements, sources, notices
        self.registry = {name: {obj[key]: obj for obj in final.get(name, ())} for name, key in REGISTRIES.items()}
        self.runs = self.registry["experiment_runs"]
        self.tables = {}
        self.projected = {}
        self.pending_mappings = defaultdict(dict)
        self.resolved_cells = set()
        self.curves = {}
        self.curve_scopes = curve_scopes
        self.failures = {}
        self.expected = defaultdict(list)
        self.verdicts = {}
        self.log = []
        self.sequence = 0
        self.keys = {id(obj): f"{batch}/{name}/{index}" for (batch, name, index), obj in submissions.links.items()}
        self.merges = []
        self.relocated = {}
        self.original_offsets = {}
        self.original_cells = defaultdict(list)
        self.table_owners = {}
        self.inventory = []
        self.initial = True
        self.changed = {}
        self.updates = {}
        self.written_cells = defaultdict(list)
        self.condition_cells = set()
        self.positions = {}
        self.review_keys = {}
        self.sample_names = defaultdict(set)
        for uid, state in self.registry["sample_states"].items():
            for label in reported_sample_names(state):
                self.sample_names[compact_source(label)].add(uid)
        self.complete_scopes = {}
        self.reported_samples = defaultdict(dict)
        self.used_ids = {uid for objects in self.registry.values() for uid in objects}
        self.used_ids.update((final["record_id"], final["document"]["document_id"]))
        for route in final["synthesis_routes"]:
            for op in route["operations"]:
                self.used_ids.update((op["operation_id"], op.get("output_intermediate_id")))
                self.used_ids.update(use["reagent_use_id"] for use in op.get("reagent_uses", ()))

    def extract(self, observations, mappings, run_details, covered, gaps):
        """首次写入保留模型提交身份和原表位置，待复核项不丢原始输入。"""
        for detail in run_details:
            self._update(self.keys[id(detail)], "experiment_runs", deepcopy(detail))
        self.base_mappings = tuple(mappings)
        for i, mapping in enumerate(self.base_mappings):
            key = self.keys.get(id(mapping), f"matrix/{i}")
            self._table(key, mapping, [], covered, gaps)
        for obs in observations:
            start = len(self.final["observations"])
            for index, member in enumerate(obs.get("results", [obs])):
                self._observation(obs, index, {}, {}, None, member.get("source_cell"))
            written = self.final["observations"][start:]
            if len(written) > 1:
                for claim in self.final["mechanism_claims"]:
                    ids = claim["supported_by_observation_ids"]
                    if obs["observation_id"] in ids:
                        ids.extend(item["observation_id"] for item in written[1:])
        self._settle_cells(gaps)
        self.changed.clear()
        self.written_cells.clear()
        self.condition_cells.clear()
        self.finish()

    def start_review(self, notices, submissions):
        """冻结送审时的原格和成员编号，所有增量都以同一版为基准。"""
        self.projected.clear()
        self.updates.clear()
        self.complete_scopes.clear()
        self.reported_samples.clear()
        self.initial = False
        self.initial_entries = defaultdict(list)
        self.revised_fields = defaultdict(dict)
        for records in self.expected.values():
            for obj, _, entry in records:
                self.initial_entries[id(obj)].append(entry)
        self.notices = notices
        self.keys.update({id(obj): f"{batch}/{name}/{i}" for (batch, name, i), obj in submissions.links.items()})
        for name, key in REGISTRIES.items():
            self.registry[name] = {item[key]: item for item in self.final[name]}
        for obs in self.final["observations"]:
            oid = obs["observation_id"]
            for index, (member, proofs) in enumerate(grounded_observation_members(obs, self.measurements[oid])):
                self.original_offsets[id(member)] = index
                if oid.startswith("obs:table:"):
                    self.table_owners[id(member)] = obs, proofs
                    for ref, cell in proofs[0][2].items():
                        self.original_cells[obs["run_id"], ref, cell].append(member)

    def publish(self, answer, corrections, columns, originals, mappings, covered, gaps, target_refs):
        """同批的局部映射与整列修正按行互补，合并等待全部原格落定。"""
        for detail in answer.get("run_details", ()):
            self._update(self.keys[id(detail)], "experiment_runs", detail)
        for update in answer.get("sample_updates", ()):
            name = "sample_batches" if "factor_assignments" in update else "sample_states"
            self._update(self.keys[id(update)], name, update)

        corrections_by_column = {
            (r["run_id"], r["evidence_ids"][0], r["column"]): r["sample_state_id"] for r in columns
        }
        corrected = defaultdict(list)
        initial = self.base_mappings if columns else ()
        for mapping in answer.get("table_mappings", ()):
            key = self.keys[id(mapping)]
            self._inherit_mapping(mapping)
            for col in mapping["result_columns"]:
                coordinate = mapping["run_id"], mapping["evidence_ids"][0], col
                if coordinate in corrections_by_column:
                    state = corrections_by_column[coordinate]
                    mapping["column_states"] = [
                        *(s for s in mapping.get("column_states", ()) if s["column"] != col),
                        {"column": col, "sample_state_id": state},
                    ]
                    corrected[coordinate].append((key, mapping))
            self._table(key, mapping, mappings, covered, gaps)
        for review in columns:
            ref, col = review["evidence_ids"][0], review["column"]
            key = (review["run_id"], ref, col, review["sample_state_id"])
            self.review_keys[self.keys[id(review)]] = key
            handled = set()
            for owner, mapping in corrected[key[:3]]:
                handled.update(mapping.get("result_rows", self._grid(ref)[0]))
                self.expected[key].extend(row for row in self.expected[owner] if row[2].get("column") == col)
                if owner in self.failures:
                    self.failures[key] = self.failures[owner]
            for original in initial:
                if (original["run_id"] != key[0] or original["evidence_ids"][0] != ref
                        or col not in original["result_columns"]):
                    continue
                rows = []
                for row in original.get("result_rows", self._grid(ref)[0]):
                    if row in handled:
                        continue
                    existing = self.original_cells[key[0], ref, (row, col)]
                    if existing:
                        self._assign_column(key, row, existing)
                        handled.add(row)
                    else:
                        rows.append(row)
                if not rows:
                    continue
                handled.update(rows)
                mapping = {**original, "result_columns": [col], "result_rows": rows,
                           "column_states": [{"column": col, "sample_state_id": key[3]}],
                           "curve_bindings": [b for b in original.get("curve_bindings", ()) if b["y_column"] == col]}
                self._table(key, mapping, mappings, covered, gaps)
            if not handled:
                self._fail(key, "缺少该列的原表映射", [ref])
            elif any(obj.get("sample_state_id") != key[3] for obj, _, _ in self.expected[key]
                     if "observation_id" in obj):
                self._fail(key, "原格分量与列裁决的样品不一致", [ref], column=col)
        for item, review, span, cell in corrections:
            self.verdicts[item["candidate_id"]] = deepcopy((item, review, cell))
            args = originals[item["observation_id"]], item["member"], review, item, span, cell
            if review.get("merge_into"):
                self.merges.append(args)
            else:
                self._observation(*args)
        for obs in answer.get("observations", ()):
            for index, member in enumerate(obs.get("results", [obs])):
                source = member.get("source_cell") or member.get("source_text") or {}
                if source.get("evidence_id", member["evidence_ids"][0]) not in target_refs:
                    self._fail(member["_submission_key"], "新增结果的直接出处不在本批目标内", member["evidence_ids"])
                    continue
                self._observation(obs, index, {}, {}, None, member.get("source_cell"))
        if self.changed:
            self._replace_cells()
            self._settle_cells(gaps)
            self.changed.clear()

    def finish(self, candidates=None, decisions=(), originals=None):
        """按送审时的成员编号落实合并，再更新双向引用。"""
        for args in self.merges:
            self._observation(*args)
        for decision in decisions:
            cid = decision.get("candidate_id")
            item = candidates.get(cid) if candidates else None
            if not item or not decision["eligible"]:
                continue
            if decision["action"] == "reject" or self.complete(cid):
                original = originals[item["observation_id"]]
                key = original.get("results", [original])[item["member"]]["_submission_key"]
                self.failures.pop(key, None)
            if item.get("current_id") and (decision["action"] == "reject" or any(
                "observation_id" in obj for obj, _, _ in self.expected.get(cid, ())
            )):
                self._retire(item["current_id"], cid)
        if not self.initial:
            for obs in self.final["observations"]:
                for binding, key, ref, row in self.curves.get(obs["observation_id"], ()):
                    if obs.get("series_set_id") != binding["series_set_id"]:
                        continue
                    rows, headers = self._grid(ref)
                    result = obs.get("results", [obs])[0]
                    self._point(key, binding, obs, rows[row], headers, row, result["value"], ref)
        members = defaultdict(list)
        required = defaultdict(set)
        for obs in self.final["observations"]:
            if series := obs.get("series_set_id"):
                members[series].append(obs["observation_id"])
            required[obs["run_id"]].update(obs.get("sample_state_ids", [obs.get("sample_state_id")]))
        for series in self.final["series_sets"]:
            series["observation_ids"] = members[series["series_set_id"]]
            required[series["run_id"]].update(m["sample_state_id"] for m in series["series_members"])
        for run_id, (key, requested, refs) in self.complete_scopes.items():
            combined = list(dict.fromkeys([*requested, *self.reported_samples[run_id]]))
            omitted = required[run_id] - {None} - set(combined)
            if omitted:
                self._fail(key, "完整样品范围与现存观测或曲线引用矛盾", refs)
            else:
                self.runs[run_id]["sample_state_ids"] = combined

    def _settle_cells(self, gaps):
        """同一实验原格的分量全部补齐，才结清首轮映射失败。"""
        resolved = set()
        for key, pending in list(self.pending_mappings.items()):
            for pos, count in list(pending.items()):
                choices = self.written_cells.get(pos, ())
                if pos in self.condition_cells or sum("value" in m for _, m in choices) >= count:
                    resolved.add(pos)
                    del pending[pos]
            if not pending:
                del self.pending_mappings[key]
                self.failures.pop(key, None)
        self.resolved_cells.update(resolved)
        gaps[:] = [g for g in gaps if (g["run_id"], g["evidence_id"], (g["row"], g["column"])) not in resolved]

    def reconcile_cells(self, comparisons):
        """只用同一实验、同一原格的正式分量结清首轮清单或明确的角色变更。"""
        for item in comparisons:
            if "row" not in item:
                continue
            pos = item["run_id"], item["evidence_id"], (item["row"], item["column"])
            choices = self.written_cells.get(pos, ())
            if choices and item.get("unsplit") and pos in self.resolved_cells:
                item.update(status="accepted", found=True, destination_role="components")
                item.pop("reason", None)
                continue
            if not choices and pos in self.condition_cells:
                item.update(status="accepted", found=True, destination_role="condition")
                item.pop("reason", None)
                continue
            matches = [(obs, m) for obs, m in choices if m.get("value", {}).get("raw_text") == item["raw_text"]]
            if len(matches) == 1 and sum(
                same_observation_reading(matches[0][1].get("value"), old.get("value")) for old in self.original_cells[pos]
            ) <= 1:
                obs, member = matches[0]
                item.update(status="accepted", found=True, metric=member["metric_id"], conditions=obs["conditions"],
                            sample_state_id=obs.get("sample_state_id"),
                            entity_id=member.get("entity_id") or obs.get("entity_id"))
                item.pop("reason", None)

    def complete(self, key):
        """一列或一个候选的全部写入均需存在。"""
        return bool(self.expected.get(key)) and key not in self.failures

    def verify(self, summary):
        """正式字段和证据落定后先回读，再生成裁决状态与人工校对事项。"""
        locations = {}
        for name in REGISTRIES:
            for i, obj in enumerate(self.final.get(name, ())):
                locations[id(obj)] = f"/{name}/{i}"
                if name == "observations":
                    for j, member in enumerate(obj.get("results", ())):
                        locations[id(member)] = f"/{name}/{i}/results/{j}"
                if name == "series_sets":
                    for j, member in enumerate(obj["series_members"]):
                        locations[id(member)] = f"/{name}/{i}/series_members/{j}"
        missing = 0
        for key, records in self.expected.items():
            for obj, wanted, entry in records:
                if entry["status"] == "superseded":
                    continue
                if "destination" in entry:
                    if entry["status"] == "partial":
                        self.failures[key] = "列的部分原格未落实"
                    continue
                path = locations.get(id(obj))
                entry["destination"] = path
                fields = _differences(wanted, obj if path else {})
                if path:
                    for name in entry.get("exact", ()):
                        if name == "conditions":
                            fields.extend(field_pointer(name, label) for label in obj.get(name, {}).keys() - wanted[name].keys())
                        elif set(obj.get(name, ())) != set(wanted[name]):
                            fields.append(field_pointer(name))
                    fields.extend(field_pointer(name) for name in entry.get("absent", ()) if name in obj)
                    if entry.get("numeric") and "value" not in obj:
                        fields.append("/value")
                    fields = list(dict.fromkeys(fields))
                if fields and path and entry in self.initial_entries.get(id(obj), ()):
                    replaced = {
                        field: by for field in fields for prefix, by in self.revised_fields[id(obj)].items()
                        if field == prefix or field.startswith(prefix + "/")
                    }
                    if replaced:
                        entry["replaced_fields"] = replaced
                        fields = [field for field in fields if field not in replaced]
                if fields:
                    missing += len(fields)
                    entry.update(status="partial", missing=fields)
                    reason = "最终字段缺失或被其他裁决更改：" + "、".join(fields)
                    self.failures[key] = reason
                    if key not in self.verdicts:
                        self.notices.append(("unresolved_candidate_review", reason, {
                            "record": {"evidence_ids": obj.get("evidence_ids", [])},
                        }))
        summary["publication_outcomes"] = dict(Counter(item["status"] for item in self.log))
        summary["confirmed_fields_missing"] = missing
        summary["write_failures"] = len(self.failures)

    def link_trace(self, trace):
        """把提交明细关联到回读过的同版落点。"""
        entries = defaultdict(list)
        positions = {id(item): i for i, item in enumerate(self.log)}
        for i, item in enumerate(self.log):
            entries[item["key"]].append(i)
        for row in trace:
            submission = row.get("submission_key")
            if not submission:
                continue
            key = row.get("candidate_id") or self.review_keys.get(submission, submission)
            indices = [*entries.get(key, ()), *(positions[id(item)] for _, _, item in self.expected.get(key, ()))]
            if indices:
                row["publication_indices"] = sorted(set(indices))
            if key in self.failures:
                if row.get("review_outcome") == "verified":
                    row["review_outcome"] = "unverified"
                row["status"] = "partial" if self.expected.get(key) else "manual"
                row["reason"] = self.failures[key]

    def _retire(self, oid, cid):
        """只撤换 AI 明确排除或已成功改判的首轮独立成员，同步依赖和回读记录。"""
        obj = self.registry["observations"].get(oid)
        if obj is None:
            return
        target = next((row["observation_id"] for row, _, _ in self.expected.get(cid, ())
                       if "observation_id" in row and row is not obj), None)
        for claim in self.final["mechanism_claims"]:
            ids = claim["supported_by_observation_ids"]
            if oid in ids:
                claim["supported_by_observation_ids"] = list(dict.fromkeys(
                    target if key == oid else key for key in ids if key != oid or target
                ))
        for row in self.final["missing_information"]:
            if row["record_id"] == oid:
                row["record_id"] = target or obj["run_id"]
        self.final["observations"].remove(obj)
        del self.registry["observations"][oid]
        del self.measurements[oid]
        for part in [obj, *obj.get("results", ())]:
            for entry in self.initial_entries.pop(id(part), ()):
                entry.update(status="superseded", replaced_by=cid)

    def _expect_observation(self, key, obs, member, shared, specific, **location):
        """从写入前的候选和裁决覆盖预期，清空、整组替换和位置读数单独回查。"""
        if key not in self.verdicts:
            self._expect(key, obs, shared, **location)
            if member is not obs:
                self._expect(key, member, specific, **location)
            return
        candidate, review, cell = self.verdicts[key]
        group = dict(shared)
        detail = group if member is obs else {}
        detail.update(specific)
        if review["action"] != "merge":
            group["conditions"] = candidate["conditions"]
            if "sample_state_ids" in candidate:
                group["sample_state_ids"] = candidate["sample_state_ids"]
            else:
                group["sample_state_id"] = candidate["sample_state_id"]
            if candidate.get("series_set_id"):
                group["series_set_id"] = candidate["series_set_id"]
            if "result" in candidate:
                detail["result"] = candidate["result"]
            if candidate["submitted_value"] and not review.keys() & {"source_cell", "value_span_id", "quote"}:
                detail["value"] = candidate["submitted_value"]
        group["run_id"] = review.get("target_run_id", candidate["run_id"])
        for name in ("sample_state_id", "sample_state_ids", "series_set_id", "conditions", "temperature",
                     "pressure", "loading", "selectivity", "loading_domain", "condition_context"):
            if name in review:
                group[name] = review[name]
        for name in ("value", "result", "position", "peak_name", "assignment", "sign_convention"):
            if name in review:
                detail[name] = review[name]
        if "result_details" in review:
            detail["result_details"] = {**detail.get("result_details", {}), **review["result_details"]}
        if "entity_id" in review:
            group["entity_id"] = detail["entity_id"] = review["entity_id"]
        if review["action"] != "merge" or "metric" in review or "subject" in review:
            metric = review.get("metric", candidate["metric"])
            subject = review.get("subject", candidate.get("subject"))
            detail["metric_id"] = f"{subject} · {metric}" if subject and subject not in metric else metric
        detail["evidence_ids"] = list(dict.fromkeys([*detail.get("evidence_ids", ()), *review["evidence_ids"]]))
        numeric = obs["observation_type"] != "reported_result" and bool(
            candidate.get("submitted_value") or candidate.get("value_span_id") or review.get("value")
            or review.get("value_span_id") or review.get("fit_result")
        )
        if cell:
            path = "/value" if numeric else "/result"
            detail["field_evidence"] = {path: {"table_cells": {cell["evidence_id"]: [cell["row"], cell["column"]]}}}
        exact = [name for name in ("conditions", "sample_state_ids") if name in review]
        absent = []
        if group.get("series_set_id", False) is None:
            group.pop("series_set_id")
            absent.append("series_set_id")
        if member is not obs:
            self._expect(key, obs, group, exact=exact, absent=absent, **location)
            exact, absent = [], []
        if detail.get("entity_id", False) is None and (member is not obs or "sample_state_ids" in obs):
            detail.pop("entity_id")
            absent.append("entity_id")
        self._expect(key, member, detail, exact=exact, absent=absent, numeric=numeric, **location)

    def _expect(self, key, obj, fields, **location):
        """写入时冻结预期，避免回读时引用同一个可变值。"""
        wanted = {k: deepcopy(v) for k, v in fields.items() if not k.startswith("_") and k not in {
            "results", "field_sources", "source_text", "source_cell", "fit_result", "observation_id", "observation_type",
        }}
        if not wanted.get("field_evidence"):
            wanted.pop("field_evidence", None)
        entry = {"key": key, "fields": list(wanted), "status": "written", **location}
        if "observation_id" in obj:
            entry["observation_id"] = obj["observation_id"]
        self.log.append(entry)
        self.expected[key].append((obj, wanted, entry))

    def _fail(self, key, reason, refs, **location):
        """保留未写入的实际原因和原位。"""
        self.failures[key] = reason
        self.log.append({"key": key, "status": "manual", "reason": reason, "evidence_ids": refs, **location})
        if self.initial:
            return
        if not isinstance(key, str) or "/" in key:
            self.notices.append(("unresolved_candidate_review", f"复核项 {key} 未落实。{reason}",
                                 {"record": {"evidence_ids": refs}}))

    def _update(self, key, collection, detail):
        """在现有实验或样品上更新模型明确指定的字段。"""
        obj = self.registry[collection].get(detail[REGISTRIES[collection]])
        refs = detail["evidence_ids"]
        if obj is None:
            self._fail(key, "目标编号不存在", refs)
            return
        self._expect(key, obj, {k: v for k, v in detail.items() if k != "complete_sample_scope"})
        for name in ("sample_state_ids", "species_entity_ids"):
            if name not in detail:
                continue
            registry = self.registry["sample_states" if name == "sample_state_ids" else "chemical_entities"]
            if set(detail[name]) - registry.keys():
                self._fail(key, f"{name} 引用未登记编号", refs)
                continue
            obj[name] = list(dict.fromkeys([*obj[name], *detail[name]]))
            if name == "sample_state_ids":
                self.reported_samples[detail["run_id"]].update(dict.fromkeys(detail[name]))
            if name == "sample_state_ids" and detail.get("complete_sample_scope"):
                prior = self.complete_scopes.get(detail["run_id"])
                if prior and set(prior[1]) != set(detail[name]):
                    self._fail(key, "同一实验收到不同的完整样品范围", refs)
                else:
                    self.complete_scopes[detail["run_id"]] = key, detail[name], refs
        for name in ("conditions", "parameter_definitions", "calculation_settings",
                     "factor_assignments", "baseline_measurements"):
            for label, value in detail.get(name, {}).items():
                path = field_pointer(name, label)
                if _quantity_conflict(value):
                    self._fail(key, "申报原值与数值或单位矛盾", refs, field=path)
                    continue
                if self.updates.setdefault((id(obj), name, label), value) != value:
                    self._fail(key, "同一字段收到不同复核值", refs, field=path)
                    continue
                fields = obj.setdefault(name, {})
                if not self.initial:
                    self.revised_fields[id(obj)][path] = key
                if fields.get(label) != value:
                    obj.get("field_evidence", {}).pop(path, None)
                if name == "factor_assignments" and label in fields:
                    # 制备步骤与配方共用投料、温度对象。
                    fields[label].clear()
                    fields[label].update(value)
                else:
                    fields[label] = value
        if "equation_reported" in detail:
            previous = self.updates.setdefault((id(obj), "equation_reported"), detail["equation_reported"])
            if previous != detail["equation_reported"]:
                self._fail(key, "同一实验收到不同方程", refs, field="/equation_reported")
            else:
                if obj.get("equation_reported") != previous:
                    obj.get("field_evidence", {}).pop("/equation_reported", None)
                obj["equation_reported"] = previous
                if not self.initial:
                    self.revised_fields[id(obj)]["/equation_reported"] = key
        if detail.get("field_sources"):
            if self.initial:
                obj.setdefault("field_sources", []).extend(detail["field_sources"])
            else:
                self._bind_sources(key, obj, obj, detail["field_sources"])
        obj["evidence_ids"] = list(dict.fromkeys([*obj["evidence_ids"], *refs]))

    def _observation(self, original, index, review, candidate, span, cell):
        """组内裁决按独立成员写入，保留同组其他成员原有归属。"""
        source = original.get("results", [original])[index]
        key = review.get("candidate_id") or source["_submission_key"]
        obs = deepcopy({k: v for k, v in original.items() if k != "results"})
        if "results" in original:
            member = deepcopy(source)
            obs["results"] = [member]
        else:
            member = obs
        anchor = member.pop("source_text", None) or member.pop("_review", {})
        anchor.pop("_pending_review", None)
        refs = review.get("evidence_ids", member["evidence_ids"])
        ref = (cell or {}).get("evidence_id") or (refs[0] if review else anchor.get("evidence_id", refs[0]))
        numeric = bool("value" in member or anchor.get("value_span_id") or "fit_result" in member
                       or "fit_result" in review or "value_span_id" in review)
        if review:
            shared = ("temperature", "pressure", "loading", "selectivity", "loading_domain", "condition_context")
            specific = ("position", "peak_name", "assignment", "sign_convention")
            definition = "paper_observation_member" if member is not obs else "observations_" + obs["observation_type"]
            allowed = output_schema()["$defs"][definition]["properties"]
            if (any(name in review and name not in allowed for name in specific)
                    or "sample_state_ids" in review and "sample_state_ids" not in obs
                    or "sample_state_id" in review and "sample_state_id" not in obs
                    or "result" in review and "result" not in allowed
                    or ("value" in review or "fit_result" in review) and obs["observation_type"] == "reported_result"):
                self._fail(key, "修改字段不属于该 V5 观测类型", refs)
                return
            obs["run_id"] = review.get("target_run_id", obs["run_id"])
            for name in ("sample_state_ids", "sample_state_id", "series_set_id", "conditions", *shared):
                if name in review:
                    if review[name] is None and name == "series_set_id":
                        obs.pop(name, None)
                    else:
                        obs[name] = deepcopy(review[name])
            if "metric" in review and member.get("fit_result") and "fit_result" not in review:
                member["fit_result"]["name"] = review["metric"]
            if "entity_id" in review:
                if member is not obs:
                    obs["entity_id"] = review["entity_id"]
                if review["entity_id"] is None and (member is not obs or "sample_state_ids" in obs):
                    member.pop("entity_id", None)
                else:
                    member["entity_id"] = review["entity_id"]
            for name in ("value", "result", "fit_result", *specific):
                if name in review:
                    member[name] = deepcopy(review[name])
            if "result_details" in review:
                if member is not obs:
                    for label in review["result_details"]:
                        obs.get("result_details", {}).pop(label, None)
                member.setdefault("result_details", {}).update(deepcopy(review["result_details"]))
            anchor.update(_reviewed=key, this_work=True)
            if span and candidate.get("value_span_id") and candidate["evidence_id"] == ref:
                anchor["_correction"] = {
                    "previous": {k: candidate[k] for k in ("run_id", "metric", "sample_state_id", "entity_id",
                                                           "subject", "conditions", "value_span_id")},
                    "changes": {"run_id": obs["run_id"], "conditions": obs["conditions"],
                                "value_span_id": span["value_span_id"],
                                **{k: review[k] for k in ("subject", "metric", "sample_state_id", "entity_id") if k in review}},
                    "series": obs.get("series_set_id"),
                }
            if span:
                anchor["value_span_id"] = span["value_span_id"]
            else:
                anchor.pop("value_span_id", None)
        metric = review.get("metric") or member["metric_id"]
        subject = review.get("subject", anchor.get("subject"))
        member["metric_id"] = f"{subject} · {metric}" if subject and subject not in metric else metric
        quote = review.get("quote") or (anchor.get("quote") if anchor.get("evidence_id") == ref else None)
        if ref not in self.sources:
            self._fail(key, "原文编号不存在", refs)
            return
        if not quote and member.get("value") and not cell and not anchor.get("value_span_id"):
            quote = member["value"]["raw_text"]
        if not quote and not member.get("value") and member.get("result"):
            # 文字结论可为复核后的释义，未给连续引文时保留原块级证据。
            quote = member["result"] if member["result"] in self.sources[ref]["quote"] else ""
        if (not quote and member.get("result") and self.sources[ref]["origin"] == "figure" and not cell
                or self.sources[ref]["origin"] == "table" and not cell and (numeric or member.get("value"))):
            self._fail(key, "图表结果需要可定位的标注、引文或原格", refs)
            return
        anchor.update(evidence_id=ref, metric=metric, quote=quote or "", _adjudicated=True,
                      _direct_label=review.get("direct_label", anchor.get("direct_label")) is True)
        if subject:
            anchor["subject"] = subject
        matched_refs = [ref]
        if quote and not cell and len(refs) > 1:
            match = quoted_position([ref, *(item for item in refs if item != ref)], self.sources, quote)
            if match and len(match[1]) > 1:
                anchor["_excerpt"], matched_refs = match
        evidence = self.registry["evidence"].get(ref)
        if not evidence or anchor.get("this_work") is False:
            self._fail(key, "本文证据编号不存在或模型标明属于引用研究", refs)
            return
        if evidence["provenance_scope"] in {"mixed", "cited_work"} and not (
            review.get("this_work") is True or not review and (anchor.get("this_work") or cell)
        ):
            self._fail(key, "混合或引用出处未确认属于本文", refs)
            return
        member.pop("source_cell", None)
        cells, raw, unit = {}, None, None
        if cell:
            rows, headers = self._grid(ref)
            row, col = cell["row"], cell["column"]
            if row not in rows or not 0 <= col < min(len(rows[row]), len(headers)):
                self._fail(key, "原表坐标不存在", refs)
                return
            cells[ref] = row, col
            raw, unit = rows[row][col], headers[col]["unit"]
            member["source_cell"] = cell
            anchor["quote"] = raw
        moved = numeric and bool(review) and "value" not in review and (
            cell and cell != candidate.get("source_cell")
            or span and (ref != candidate["evidence_id"] or span["value_span_id"] != candidate["value_span_id"])
            or not span and not cell and "quote" in review and (
                review["action"] != "confirm" or ref != candidate["evidence_id"] or quote != candidate["quote"]
            )
        )
        try:
            if moved and cell and (reading := read_reported_quantity(raw, unit)):
                if "basis" in member.get("value", {}):
                    reading["basis"] = member["value"]["basis"]
                member["value"] = reading
                moved = False
            reason = reviewed_measurement(member, anchor, self.sources[ref], self.positions, raw, unit,
                                          reread=moved or numeric and "value" not in member)
        except (InvalidOperation, OverflowError):
            reason = "原文数字超出可表示范围"
        needs_value = obs["observation_type"] == "quantitative_measurement" or (
            numeric and obs["observation_type"] != "reported_result"
        )
        if reason or "value" not in member and (needs_value or "result" not in member):
            self._fail(key, reason or "缺少原始量值", refs)
            return
        for owner, name in ((obs, "conditions"), (member, "result_details")):
            for label, data in list(owner.get(name, {}).items()):
                if _quantity_conflict(data):
                    self._fail(key, "字段原值与数值或单位矛盾", refs, field=field_pointer(name, label))
                    return
        member["source_text" if not cell and "value" in member else "_review"] = anchor
        member["evidence_ids"] = list(dict.fromkeys([ref, *refs, *member["evidence_ids"]]))
        obs["evidence_ids"] = list(dict.fromkeys([*obs["evidence_ids"], *member["evidence_ids"]]))
        proofs = []
        if value := member.get("value"):
            label = member["metric_id"]
            if value["unit_raw"]:
                label += f" ({value['unit_raw']})"
            proofs.append((label, value["raw_text"], cells, matched_refs))
        if "result" in member:
            proofs.append((member["metric_id"], member["result"], cells, matched_refs if quote else member["evidence_ids"]))
        if not self._write(key, obs, member, proofs, review):
            return
        if evidence["provenance_scope"] == "cited_work":
            evidence["provenance_scope"] = "mixed"
        if review:
            proof = source.get("source_text") or source.get("_review", {})
            proof.pop("_pending_review", None)
            proof["_reviewed"] = key

    def _write(self, key, obs, member, proofs, review=None, **location):
        """检查目录和结构关系后写入，不按名称、单位习惯或实验类型筛选。"""
        refs = obs["evidence_ids"]
        run = self.runs.get(obs["run_id"])
        samples = set(obs.get("sample_state_ids", [obs.get("sample_state_id")])) - {None}
        entities = {obs.get("entity_id"), member.get("entity_id"), *obs.get("ordered_species_pair", {}).values()} - {None}
        if (not run or samples - self.registry["sample_states"].keys()
                or entities - self.registry["chemical_entities"].keys()
                or set(refs) - self.registry["evidence"].keys()):
            self._fail(key, "实验、样品、物质或证据编号不存在", refs, **location)
            return False
        if sid := obs.get("series_set_id"):
            if not self._series_matches(sid, obs["run_id"], samples):
                if not review or "series_set_id" in review:
                    self._fail(key, "曲线编号与实验或成员编号矛盾", refs, **location)
                    return False
                obs.pop("series_set_id")
                self._fail(key, "改判后原曲线不再匹配，已保留观测，曲线关联待核", refs, **location)
        merge = review and review.get("merge_into")
        if merge:
            offset = review.get("merge_member")
            oid, offset = self.relocated.get((merge, offset), (merge, offset))
            merged = self._merge(oid, offset, obs, member, proofs, review)
            if not merged:
                self._fail(key, "目标不存在、成员不唯一或同一字段明确冲突", refs)
                return False
            target, result = merged
        else:
            oid = self._append(obs, proofs)
            target, result = obs, member
            self._expect_observation(key, obs, member, obs, member, **location)
            for ref, coordinate in proofs[0][2].items():
                pos = obs["run_id"], ref, coordinate
                self.written_cells[pos].append((obs, member))
                self.changed[pos] = key
        if review and review.get("field_sources"):
            self._bind_sources(key, target, result, review["field_sources"])
        for field, values in (("sample_state_ids", sorted(samples)), ("species_entity_ids", sorted(entities)),
                              ("evidence_ids", refs)):
            run[field] = list(dict.fromkeys([*run[field], *values]))
        if fit := member.get("fit_result"):
            self._fit(key, run, obs, member, fit)
        return True

    def _bind_sources(self, key, obs, member, hints):
        """将裁决的逐字段证据绑定到组或成员，直接核对原文和坐标。"""
        bindings = {}
        for hint in hints:
            path, ref = hint["path"], hint["evidence_id"]
            parts = [p.replace("~1", "/").replace("~0", "~") for p in path.split("/")[1:]]
            owner = member if parts[0] in member else obs
            current = owner
            for name in parts:
                if isinstance(current, dict) and name in current:
                    current = current[name]
                elif isinstance(current, list) and name.isdecimal() and int(name) < len(current):
                    current = current[int(name)]
                else:
                    current = None
                    break
            text = self.sources[ref]["quote"]
            if "row" in hint:
                row, col = hint["row"], hint["column"]
                cells = self._grid(ref)[0].get(row, ())
                text = cells[col] if 0 <= col < len(cells) else ""
            if current is None or not hint["quote"].strip() or compact_source(hint["quote"]) not in compact_source(text):
                self._fail(key, "指定字段或证据原文不存在", [ref], field=path)
                continue
            binding = bindings.setdefault(path, {"evidence_ids": []})
            if ref not in binding["evidence_ids"]:
                binding["evidence_ids"].append(ref)
            if "row" in hint:
                binding.setdefault("table_cells", {})[ref] = [row, col]
            owner.setdefault("field_evidence", {})[path] = binding
            if ref not in owner["evidence_ids"]:
                owner["evidence_ids"].append(ref)
            self._expect(key, owner, {"field_evidence": {path: binding}})

    def _series_matches(self, sid, run_id, samples):
        """曲线、实验及明确指定的样品须能同时通过 V5 引用检查。"""
        series = self.registry["series_sets"].get(sid)
        if not series or series["run_id"] != run_id:
            return False
        states = {v["sample_state_id"] for v in series["series_members"]} - {None}
        return not states or not samples - states

    def _append(self, obs, proofs):
        """登记独立观测及与其成员同序的证据。"""
        oid = obs.get("observation_id") if self.initial else None
        if not oid or oid in self.used_ids:
            prefix = "table" if self.initial and "observation_id" not in obs else "review"
            self.sequence += 1
            while f"obs:{prefix}:{self.sequence}" in self.used_ids:
                self.sequence += 1
            oid = f"obs:{prefix}:{self.sequence}"
        self.used_ids.add(oid)
        obs["observation_id"] = oid
        self.final["observations"].append(obs)
        self.registry["observations"][oid] = obs
        self.measurements[oid] = proofs
        return oid

    def _merge(self, oid, offset, obs, member, proofs, review):
        """按指定编号和唯一量值合并，保留来源与可表示的补充字段。"""
        target = self.registry["observations"].get(oid)
        value = member.get("value")
        if not target or not value or target["run_id"] != obs["run_id"]:
            return False
        pairs = grounded_observation_members(target, self.measurements[oid])
        if offset is None or not 0 <= offset < len(pairs):
            return False
        other, checks = pairs[int(offset)]
        if not same_observation_reading(value, other.get("value")):
            return False
        # 组外条件落到观测，量值和指标落到指定成员。预期来自裁决，保留目标未涉及的字段。
        group = output_schema()["$defs"]["observations_result_group"]["properties"]
        shared = {k: v for k, v in obs.items() if k in group and k not in {
            "observation_id", "observation_type", "results", "field_evidence",
        } and (v is not None or k in review)}
        specific = {k: v for k, v in member.items() if not k.startswith("_") and k not in {
            "source_cell", "source_text", "fit_result", "metric_id", "value", "field_evidence",
        } and (member is not obs or k not in group)}
        if member is obs:
            for name in ("result_details", "field_sources"):
                if name in obs:
                    shared.pop(name, None)
                    specific[name] = obs[name]
        elif "field_sources" in obs:
            shared["field_sources"] = obs["field_sources"]
        if "metric" in review or "subject" in review:
            specific["metric_id"] = member["metric_id"]
        specific["value"] = value if "value" in review else {
            k: v for k, v in value.items() if k not in {"raw_text", "unit_raw"}
        }
        specific["evidence_ids"] = obs["evidence_ids"]
        if "series_set_id" in review:
            shared["series_set_id"] = review["series_set_id"]
        elif "series_set_id" not in shared and (sid := target.get("series_set_id")):
            samples = {shared.get("sample_state_id", target.get("sample_state_id"))} - {None}
            if not self._series_matches(sid, obs["run_id"], samples):
                shared["series_set_id"] = None
                self._fail(review["candidate_id"], "合并后样品与目标原曲线矛盾，保留结果并核对曲线归属", obs["evidence_ids"])
        if "entity_id" in review:
            shared["entity_id"] = review["entity_id"]
            if target is not other:
                specific["entity_id"] = review["entity_id"]
        elif entity := specific.get("entity_id") or shared.get("entity_id"):
            shared.pop("entity_id", None)
            specific["entity_id"] = entity
        if target is other:
            for name in ("result_details", "field_sources"):
                if name in shared:
                    base = shared.pop(name)
                    extra = specific.get(name, {})
                    specific[name] = {**base, **extra} if name == "result_details" else [*base, *extra]
        updates = []
        for obj, fields in ((target, shared), (other, specific)):
            definition = "observations_" + target["observation_type"] if obj is target else "paper_observation_member"
            allowed = output_schema()["$defs"][definition]["properties"]
            for name, data in fields.items():
                if name not in allowed and name != "field_sources":
                    return False
                current = obj.get(name)
                if name in {"conditions", "result_details", "value"}:
                    if name != "value" and any(k not in review.get(name, {}) and k in (current or {})
                                               and _different_amount(current[k], v) for k, v in data.items()):
                        return False
                    if not (name in {"conditions", "value"} and name in review):
                        data = {**(current or {}), **data}
                elif name == "field_sources":
                    data = [*(current or ()), *data]
                elif name == "evidence_ids":
                    data = list(dict.fromkeys([*current, *data]))
                elif name not in review and data is not None and current != data and current is not None and (
                    name.endswith(("_id", "_ids")) and name != "metric_id" or name == "ordered_species_pair"
                    or _different_amount(current, data)
                ):
                    return False
                updates.append((obj is target, name, data))
        self._expect_observation(review["candidate_id"], target, other, shared, specific, merged=True)
        for is_group, name, data in updates:
            obj = target if is_group else other
            if name in review or name == "metric_id" and ("metric" in review or "subject" in review):
                self.revised_fields[id(obj)][field_pointer(name)] = review["candidate_id"]
            if data is None and (name == "series_set_id" or name == "entity_id" and obj is not target):
                obj.pop(name, None)
            else:
                obj[name] = data
        if target is not other:
            for label in review.get("result_details", {}):
                target.get("result_details", {}).pop(label, None)
        changed = {field_pointer(name) for name in review if name != "result_details"}
        changed.update(field_pointer("result_details", label) for label in review.get("result_details", {}))
        if "metric_id" in specific:
            changed.add("/metric_id")
        for obj in (target, other):
            links = obj.get("field_evidence", {})
            for path in list(links):
                if any(path == field or path.startswith(field + "/") for field in changed):
                    del links[path]
        if "source_text" in member:
            self.restatements.setdefault(id(other), []).append((obs, member, value["raw_text"]))
        else:
            other.setdefault("_cell_submissions", []).append((obs["observation_id"], member))
        label, _, cells, refs = checks[0]
        if "metric_id" in specific or "value" in review:
            label = other["metric_id"]
            if unit := other["value"]["unit_raw"]:
                label += f" ({unit})"
        checks[0] = (label, other["value"]["raw_text"], {**cells, **proofs[0][2]},
                     list(dict.fromkeys([*refs, *proofs[0][3]])))
        if "result" in member:
            checks[1:] = [(other["metric_id"], *proofs[-1][1:])]
        elif len(checks) == 2 and "metric_id" in specific:
            checks[1] = (other["metric_id"], *checks[1][1:])
        self.measurements[oid] = [proof for _, group in pairs for proof in group]
        return target, other

    def _fit(self, key, run, obs, member, fit):
        """按实际条件和成员区分同名拟合量，单独回读实验汇总。"""
        target, name = fit["target"], fit["name"]
        params = run.get(target) or {}
        run[target] = params
        value = member["value"]
        if name in params:
            context = [obs.get("series_set_id"), obs.get("sample_state_id"), member.get("entity_id") or obs.get("entity_id")]
            context.extend(f"{k}={v['raw_text']}" for k, v in obs["conditions"].items())
            for field in ("temperature", "pressure"):
                if amount := obs.get(field):
                    context.append(f"{field}={amount['value']} {amount['unit']}")
            name = " · ".join(filter(None, [*context, name]))
            if name in params:
                name = f"{name} · {obs['observation_id']}"
        params[name] = value
        if target == "model_parameters":
            run.pop("model_parameters_missing_reason", None)
        fit["_published"] = True
        self._expect(key, run, {target: {name: value}})

    def _assign_column(self, key, row, members):
        """只改变原格所属样品，直接保留各分量已装配的条件、证据和读数。"""
        run_id, ref, col, sample = key
        for old in members:
            owner, proofs = self.table_owners[id(old)]
            obs = deepcopy({k: v for k, v in owner.items() if k != "results"})
            member = deepcopy({k: v for k, v in old.items() if k not in {"_cell_submissions", "field_sources"}})
            obs.update(sample_state_id=sample, results=[member])
            obs.get("field_evidence", {}).pop("/sample_state_id", None)
            if (sid := obs.get("series_set_id")) and not self._series_matches(sid, run_id, {sample} - {None}):
                obs.pop("series_set_id")
                self._fail(key, "更正后的样品不在原曲线中，保留结果并核对曲线归属", [ref], row=row, column=col)
            self._write(key, obs, member, list(proofs), row=row, column=col)

    def _grid(self, ref):
        """只解析一次原表，统一原始行列编号。"""
        if ref not in self.tables:
            text = self.sources[ref]["quote"]
            self.tables[ref] = {row["id"]: row["cells"] for row in table_rows(text)}, table_columns(text)
        return self.tables[ref]

    def _inherit_mapping(self, patch):
        """同一实验、原表和行列范围只有一份底稿时补齐省略项，显式空数组可清除。"""
        ref = patch["evidence_ids"][0]
        columns = set(patch["result_columns"])
        rows = set(patch.get("result_rows", ()))
        bases = [m for m in self.base_mappings
                 if m["run_id"] == patch["run_id"] and m["evidence_ids"][0] == ref
                 and columns and columns <= set(m["result_columns"])
                 and (not rows or "result_rows" not in m or rows <= set(m["result_rows"]))]
        if not bases or any(m != bases[0] for m in bases[1:]):
            return
        base = bases[0]
        for field, value in base.items():
            if not field.startswith("_") and field not in {"result_columns", "condition_columns"}:
                patch.setdefault(field, deepcopy(value))
        for field, index in (("row_states", "row"), ("column_states", "column"),
                             ("curve_bindings", "y_column"), ("common_conditions", "name")):
            if not patch.get(field):
                continue
            merged = {item[index]: item for item in base.get(field, ())}
            merged.update({item[index]: item for item in patch[field]})
            patch[field] = list(merged.values())

    def _table(self, key, mapping, mappings, covered, gaps):
        """按模型指定行列读取原格，只替换本次成功写入的坐标。"""
        ref, run_id = mapping["evidence_ids"][0], mapping["run_id"]
        # 复核可能重新提交或继承绑定，仍以曲线原结果批的出处为限。
        if bindings := mapping.get("curve_bindings"):
            curve_scope = self.curve_scopes.get(run_id, set())
            kept = []
            for binding in bindings:
                refs = [ref, *binding.get("evidence_ids", ())]
                if set(refs) - curve_scope:
                    self.notices.append(("unverified_curve_binding", "曲线原表或关联依据超出本子实验结果范围，保留原格。",
                                         {"record": {"run_id": run_id, "evidence_ids": refs}}))
                else:
                    kept.append(binding)
            mapping["curve_bindings"] = kept

        rows, headers = self._grid(ref)
        run = self.runs.get(run_id)
        selected = mapping.get("result_rows", list(rows))
        instruction = json.dumps({field: value for field, value in mapping.items()
                                  if field not in {"result_rows", "result_columns"} and not field.startswith("_")},
                                 sort_keys=True)
        scope = self.registry["evidence"].get(ref, {}).get("provenance_scope")
        if (not run or not selected or not headers
                or scope in {"mixed", "cited_work"} and "result_rows" not in mapping):
            self._fail(key, "目标实验或本文原表不存在", [ref])
            return
        bindings = {v["column"]: v["sample_state_id"] for v in mapping.get("column_states", ())}
        states = {v["row"]: v.get("sample_state_id") for v in mapping.get("row_states", ())}
        row_labels = {v["row"]: v["label"] for v in mapping.get("row_states", ())}
        row_condition = mapping.get("row_condition", {})
        sample_column = mapping.get("sample_column", mapping.get("sample_state_by_condition_column"))
        condition_columns = list(dict.fromkeys([*mapping["condition_columns"],
                                                 *([row_condition["column"]] if row_condition else [])]))
        axes = {col for axis in mapping.get("value_axes", ()) if axis["role"] == "condition" for col in axis["columns"]}
        ambiguous = set(condition_columns) & set(mapping["result_columns"]) - axes
        for col in sorted(ambiguous):
            self._fail(key, "同列的横向条件缺少分量或逐格裁决，保留该列原结果", [ref], column=col)
        changed = set()
        requested = set()
        for row in selected:
            data = rows.get(row)
            indices = list(condition_columns)
            indices.extend(c for c in (sample_column, mapping.get("metric_column")) if c is not None)
            if not data or any(not 0 <= col < min(len(headers), len(data)) for col in indices):
                self._fail(key, "原表行列越界", [ref], row=row)
                continue
            conditions, links = {}, {}
            for col in condition_columns:
                if not data[col].strip() or col in mapping["result_columns"]:
                    continue
                name = (row_condition["name"] if row_condition.get("column") == col
                        else " · ".join(headers[col]["header"]) or f"列 {col}")
                if name in conditions:
                    name += f" ({col})"
                conditions[name] = read_reported_quantity(data[col], headers[col]["unit"]) or {
                    "raw_text": data[col], "value": data[col], "unit": headers[col]["unit"],
                }
                links[field_pointer("conditions", name)] = {"evidence_ids": [ref], "table_cells": {ref: [row, col]}}
            for common in mapping.get("common_conditions", ()):
                name, quote = common["name"], common["quote"]
                source = self.sources[common["evidence_ids"][0]]
                if quote not in source["quote"]:
                    self._fail(key, "共有条件引文不存在", common["evidence_ids"], row=row)
                    continue
                value = read_reported_quantity(quote) or {"raw_text": quote, "value": quote, "unit": None}
                if name in conditions:
                    if conditions[name] != value:
                        self._fail(key, "共有条件与原格同名异值", common["evidence_ids"], row=row, field=name)
                    continue
                conditions[name] = value
                links[field_pointer("conditions", name)] = {"evidence_ids": common["evidence_ids"]}
            refs = list(dict.fromkeys([ref, *(k for link in links.values() for k in link["evidence_ids"])]))
            written = False
            if not mapping["result_columns"] and conditions:
                if len(selected) > 1:
                    conditions = {f"{k} (行 {row})": v for k, v in conditions.items()}
                    links = {f"{k} (行 {row})": v for k, v in links.items()}
                self._update(key, "experiment_runs", {"run_id": run_id, "conditions": conditions, "evidence_ids": refs})
                applied = {field_pointer("conditions", name) for name, value in conditions.items()
                           if run["conditions"].get(name) == value}
                links = {path: link for path, link in links.items() if path in applied}
                run.setdefault("field_evidence", {}).update(links)
                written = bool(links)
            for col in dict.fromkeys(mapping["result_columns"]):
                if not 0 <= col < min(len(headers), len(data)):
                    self._fail(key, "原表结果列越界", [ref], row=row, column=col)
                    continue
                raw = data[col].strip()
                if not raw or raw in {"—", "-", "/"}:
                    self.log.append({"key": key, "row": row, "column": col, "status": "empty"})
                    continue
                requested.add((row, col))
                if col in ambiguous:
                    continue
                projection = instruction, row, col
                if projection in self.projected:
                    self.expected[key].extend(self.projected[projection])
                    changed.add((row, col))
                    written = True
                    continue
                start = len(self.expected[key])
                matrix = self.sources[ref].get("sample_matrix", {})
                state = bindings.get(col, states.get(row))
                if (matrix.get("run_id") == run_id and (row, col) in matrix["cells"]
                        and col not in bindings and row not in states and mapping.get("sample_scope") != "experiment"):
                    state = matrix["cells"][row, col]
                    if not state:
                        self._fail(key, "矩阵原格缺少样品编号", [ref], row=row, column=col)
                        continue
                if state is None and col not in bindings and mapping.get("sample_scope") != "experiment":
                    label = row_labels.get(row) or (data[sample_column] if sample_column is not None else "")
                    ids = self.sample_names.get(compact_source(label), set()) if label else set()
                    if len(ids) == 1:
                        state = next(iter(ids))
                    elif (label or mapping.get("sample_scope") == "state") and not any(
                        a["role"] == "sample" and col in a["columns"] for a in mapping.get("value_axes", ())
                    ):
                        self._fail(key, "样品行缺少唯一登记编号", [ref], row=row, column=col)
                        continue
                metric_col = mapping.get("metric_column")
                metric = data[metric_col] if metric_col is not None and 0 <= metric_col < len(data) else ""
                metric = metric.strip() or " · ".join(headers[col]["header"]) or f"列 {col}"
                parts = self._parts(mapping, col, raw, headers[col]["unit"], state)
                if self.initial:
                    for value, sample, entity, extra in parts or [({"raw_text": raw}, state, None, {})]:
                        self.inventory.append({
                            "run_id": run_id, "evidence_id": ref, "row": row, "column": col,
                            "metric": metric, "raw_text": value["raw_text"], "conditions": extra | conditions,
                            **({"unsplit": True} if not parts else {}),
                            **({"sample_state_id": sample} if sample else {}),
                            **({"entity_id": entity} if entity else {}),
                        })
                if not parts:
                    self._fail(key, "原格量值、单位或分量编号无法对应", [ref], row=row, column=col)
                    continue
                for value, sample, entity, extra in parts:
                    for name in extra.keys() & conditions.keys():
                        if extra[name] != conditions[name]:
                            self._fail(key, "分量条件与行条件同名异值", [ref], row=row, column=col, field=name)
                    member = {"metric_id": metric, "value": value, "evidence_ids": [ref]}
                    obs = {"observation_type": "result_group", "run_id": run_id, "sample_state_id": sample,
                           "entity_id": entity, "conditions": extra | conditions, "evidence_ids": refs,
                           "results": [member], "field_evidence": dict(links)}
                    prior = [m for m in self.original_cells[run_id, ref, (row, col)]
                             if same_observation_reading(m.get("value"), value)]
                    if len(prior) == 1:
                        owner, _ = self.table_owners[id(prior[0])]
                        if (sample is None and col not in bindings and row not in states
                                and mapping.get("sample_scope") != "experiment"):
                            obs["sample_state_id"] = owner["sample_state_id"]
                        if (owner.get("series_set_id") and obs["sample_state_id"] == owner["sample_state_id"]
                                and not any(b["y_column"] == col for b in mapping.get("curve_bindings", ()))):
                            obs["series_set_id"] = owner["series_set_id"]
                        obs["conditions"] = {**owner["conditions"], **obs["conditions"]}
                        for name in ("condition_context", "temperature", "pressure", "loading", "selectivity",
                                     "loading_domain", "composition_basis", "result_details"):
                            if name in owner:
                                obs[name] = deepcopy(owner[name])
                        if "entity_id" not in mapping and entity is None:
                            obs["entity_id"] = prior[0].get("entity_id", owner.get("entity_id"))
                        for path, link in owner.get("field_evidence", {}).items():
                            if path.startswith("/conditions/"):
                                obs["field_evidence"].setdefault(path, link)
                        obs["evidence_ids"] = list(dict.fromkeys([*refs, *owner["evidence_ids"]]))
                    proof = [(metric, value["raw_text"], {ref: (row, col)}, [ref])]
                    if self._write(key, obs, member, proof, row=row, column=col):
                        changed.add((row, col))
                        written = True
                        for binding in mapping.get("curve_bindings", ()):
                            if binding["y_column"] == col:
                                sid = binding["series_set_id"]
                                if (obs.get("series_set_id", sid) != sid
                                        or not self._series_matches(sid, run_id, {obs["sample_state_id"]} - {None})):
                                    self._fail(key, "曲线编号与实验或样品不一致", [ref], row=row, column=col)
                                    continue
                                self.curves.setdefault(obs["observation_id"], []).append((binding, key, ref, row))
                                obs["series_set_id"] = sid
                if (row, col) in changed and key not in self.failures:
                    self.projected[projection] = self.expected[key][start:]
            if written:
                for col in condition_columns:
                    if any(e.get("table_cells", {}).get(ref) == [row, col] for e in links.values()):
                        changed.add((row, col))
                        pos = run_id, ref, (row, col)
                        self.condition_cells.add(pos)
                        self.changed[pos] = key
        if self.initial:
            for row, col in sorted(requested - changed):
                count = next((len(a["labels"]) for a in mapping.get("value_axes", ())
                              if a["layout"] == "cell" and col in a["columns"]), 1)
                self.pending_mappings[key][run_id, ref, (row, col)] = count
                gaps.append({"run_id": run_id, "evidence_id": ref, "row": row, "column": col,
                             "role": "result", "metric": " · ".join(headers[col]["header"]) or f"列 {col}",
                             "raw_text": rows[row][col], "reason": self.failures.get(key, "原格缺少可写入的分量")})
        if not changed:
            self._fail(key, "未定位到可写入原格", [ref])
            return
        if scope == "cited_work":
            self.registry["evidence"][ref]["provenance_scope"] = "mixed"
        covered.add((run_id, ref))
        if not self.initial:
            mapping["_requested_cells"] = sorted(requested)
        mappings.append(mapping)

    def _parts(self, mapping, col, raw, unit, state):
        """按裁决中的分隔符与标签顺序读取，编号由目录约束。"""
        axis = next((a for a in mapping.get("value_axes", ()) if col in a["columns"]), None)
        labels, pieces = [None], [raw]
        if axis and axis["layout"] == "cell":
            pieces = raw.split(axis.get("separator", "/"))
            labels = axis["labels"]
        elif axis:
            if len(axis["columns"]) != len(axis["labels"]):
                return []
            labels = [axis["labels"][axis["columns"].index(col)]]
        if len(labels) != len(pieces):
            return []
        result = []
        for label, piece in zip(labels, pieces, strict=True):
            value = read_reported_quantity(piece.strip(), unit)
            if not value:
                return []
            sample, entity, extra = state, mapping.get("entity_id"), {}
            if axis:
                role = axis["role"]
                if role == "condition":
                    extra[axis.get("name") or "条件"] = read_reported_quantity(label) or {
                        "raw_text": label, "value": label, "unit": None,
                    }
                else:
                    registry = self.registry["sample_states" if role == "sample" else "chemical_entities"]
                    if label in registry:
                        ids = {label}
                    elif role == "sample":
                        ids = self.sample_names.get(compact_source(label), set())
                    else:
                        ids = {k for k, v in registry.items() if label in (
                            v["reported_name"], v.get("canonical_name"), v.get("formula_ascii"),
                        )}
                    if len(ids) != 1:
                        return []
                    if role == "sample":
                        sample = next(iter(ids))
                    else:
                        entity = next(iter(ids))
            result.append((value, sample, entity, extra))
        return result

    def _point(self, key, binding, obs, data, headers, row, y, ref):
        """显式曲线绑定只读取同一行的两个坐标。"""
        col = binding["x_column"]
        series = self.registry["series_sets"].get(binding["series_set_id"])
        options = [m for m in series["series_members"] if m["sample_state_id"] == obs["sample_state_id"]
                   and (not obs["entity_id"] or m["entity_id"] == obs["entity_id"])] if series else []
        x = read_reported_quantity(data[col], headers[col]["unit"]) if 0 <= col < min(len(data), len(headers)) else None
        if (len(options) != 1 or series["run_id"] != obs["run_id"] or not x
                or any(v["kind"] != "scalar" or "operator" in v or v["unit_raw"] and series[axis]["unit"]
                       and not same_reported_unit(v["unit_raw"], series[axis]["unit"]) for axis, v in (("x", x), ("y", y)))):
            self._fail(key, "曲线成员、同一行坐标或单位无法对应", [ref], row=row, column=binding["y_column"])
            return
        member = options[0]
        point = {"x": x["value"], "y": y["value"], "evidence_ids": [ref]}
        points = member["data_points"] or []
        if point not in points:
            points.append(point)
        member["data_points"] = points
        series["evidence_ids"] = list(dict.fromkeys([*series["evidence_ids"], ref, *binding.get("evidence_ids", ())]))
        self._expect(key, obs, {"series_set_id": series["series_set_id"]}, row=row, column=binding["y_column"])
        self._expect(key, member, {"data_points": [point]}, row=row, column=binding["y_column"])

    def _replace_cells(self):
        """按原格内的读数替换首轮成员，保留未覆盖分量和送审时的合并编号。"""
        kept = []
        redirects = {}
        for obs in self.final["observations"]:
            oid = obs["observation_id"]
            if not oid.startswith("obs:table:"):
                kept.append(obs)
                continue
            pairs = grounded_observation_members(obs, self.measurements[oid])
            remaining, replacements = [], []
            for member, proofs in pairs:
                offset = self.original_offsets[id(member)]
                pos = next(((obs["run_id"], ref, cell) for _, _, cells, _ in proofs for ref, cell in cells.items()
                            if (obs["run_id"], ref, cell) in self.changed), None)
                if not pos:
                    remaining.append((member, proofs))
                    continue
                _, ref, position = pos
                key = self.changed[pos]
                choices = self.written_cells.get(pos, ())
                value = member.get("value")
                options = [(obj, m) for obj, m in choices if same_observation_reading(value, m.get("value"))]
                old_parts = self.original_cells[pos]
                ordered = len(choices) == len(old_parts) and all(
                    same_observation_reading(old.get("value"), new.get("value"))
                    for old, (_, new) in zip(old_parts, choices, strict=True)
                )
                if ordered:
                    options = [choices[next(i for i, old in enumerate(old_parts) if old is member)]]
                if ordered or len(options) == 1 and sum(
                    same_observation_reading(value, old.get("value")) for old in old_parts
                ) == 1:
                    obj, target = options[0]
                    self.relocated[oid, offset] = obj["observation_id"], 0
                    replacements.append(obj["observation_id"])
                    if oid in self.curves and obj.get("series_set_id") == obs.get("series_set_id"):
                        self.curves.setdefault(obj["observation_id"], [
                            (binding, key, ref, row) for binding, _, ref, row in self.curves[oid]
                        ])
                    allowed = "paper_observation_member" if "results" in obj else "observations_" + obj["observation_type"]
                    fields = output_schema()["$defs"][allowed]["properties"]
                    for name in (member.keys() & fields.keys()) - {"result", "field_evidence", "entity_id"}:
                        target.setdefault(name, member[name])
                    if "result" in fields and "result" in member and "result" not in target:
                        target["result"] = member["result"]
                        self.measurements[obj["observation_id"]].append(proofs[-1])
                    if "basis" in member["value"]:
                        target["value"].setdefault("basis", member["value"]["basis"])
                    if "result_details" in member:
                        target["result_details"] = {**member["result_details"], **target["result_details"]}
                    if hints := member.get("field_sources"):
                        target.setdefault("field_sources", []).extend(hints)
                    if aliases := self.restatements.pop(id(member), []):
                        self.restatements.setdefault(id(target), []).extend(aliases)
                    if submissions := member.get("_cell_submissions"):
                        target.setdefault("_cell_submissions", []).extend(submissions)
                    for item in (obj, target):
                        item["evidence_ids"] = list(dict.fromkeys([*item["evidence_ids"], *member["evidence_ids"]]))
                elif choices or pos not in self.condition_cells:
                    remaining.append((member, proofs))
                    if options:
                        self._fail(key, "同格有多个同值分量，保留原记录待核", [ref], cell=position)
                    continue
                elif (member.get("_cell_submissions") or self.restatements.get(id(member))
                      or any(oid in claim["supported_by_observation_ids"] for claim in self.final["mechanism_claims"])
                      or any(row["record_id"] == oid for row in self.final["missing_information"])):
                    remaining.append((member, proofs))
                    self._fail(key, "改为条件的原格仍有关联证据", [ref], cell=position)
                    continue
                else:
                    self.relocated[oid, offset] = None, None
                for obj in (obs, member):
                    for entry in self.initial_entries.pop(id(obj), ()):
                        entry.update(status="superseded", replaced_by=key)
                self.log.append({"status": "superseded", "observation_id": oid, "evidence_id": ref,
                                 "cell": position, "metric": member["metric_id"], "key": key})
            if len(remaining) != len(pairs):
                for index, (member, _) in enumerate(remaining):
                    self.relocated[oid, self.original_offsets[id(member)]] = oid, index
            if replacements:
                redirects[oid] = list(dict.fromkeys(([oid] if remaining else []) + replacements))
            if remaining:
                obs["results"] = [m for m, _ in remaining]
                self.measurements[oid] = [proof for _, checks in remaining for proof in checks]
                kept.append(obs)
            else:
                del self.measurements[oid]
                del self.registry["observations"][oid]
        self.final["observations"] = kept
        if redirects:
            for claim in self.final["mechanism_claims"]:
                claim["supported_by_observation_ids"] = list(dict.fromkeys(
                    new for old in claim["supported_by_observation_ids"] for new in redirects.get(old, [old])
                ))
            for row in self.final["missing_information"]:
                if row["record_id"] in redirects:
                    row["record_id"] = redirects[row["record_id"]][0]


def _different_amount(left, right):
    """判断合并时同一个量的数字或明示单位是否冲突。"""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    a, b = left.get("unit_raw", left.get("unit")), right.get("unit_raw", right.get("unit"))
    return bool(a and b and not same_reported_unit(a, b)) or any(
        isinstance(left.get(k), (int, float)) and isinstance(right.get(k), (int, float)) and left[k] != right[k]
        for k in ("value", "minimum", "maximum", "uncertainty")
    )


def _quantity_conflict(value):
    """仅在原值能无歧义解析时比较数字和明示单位。"""
    if not isinstance(value, dict) or "raw_text" not in value or "uncertainty" in value:
        return False
    raw = read_reported_quantity(value["raw_text"])
    if not raw:
        return False
    if value.get("kind") == "range":
        if any(value[k] != raw.get(k) for k in ("minimum", "maximum")):
            return True
    elif isinstance(value.get("value"), (int, float)) and value["value"] != raw.get("value"):
        return True
    unit = value.get("unit_raw", value.get("unit"))
    return bool(unit and raw["unit_raw"] and not same_reported_unit(unit, raw["unit_raw"]))


def _differences(wanted, actual, path=""):
    """枚举未落到同一对象的原始路径，允许规范化附加字段。"""
    if isinstance(wanted, dict) and isinstance(actual, dict):
        missing = []
        for name, value in wanted.items():
            child = path + field_pointer(name)
            if name not in actual:
                missing.append(child)
            else:
                missing.extend(_differences(value, actual[name], child))
        return missing
    if isinstance(wanted, list) and isinstance(actual, list):
        if "/table_cells/" in path:
            return [] if wanted == actual else [path]
        return [f"{path}/{index}" for index, value in enumerate(wanted) if value not in actual]
    return [] if wanted == actual else [path]
