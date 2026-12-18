"""按论文原文核对观测，并由已核对的数表观测生成曲线点。"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from yuxi.knowledge.adsorption_contract import Notice
from yuxi.knowledge.adsorption_review import Measurement
from yuxi.knowledge.structure_tables import CellPosition, table_cells, table_grid

_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.])[+-]?(?:(?:\d{1,3}(?: \d{3})+|\d+)(?:\.\d+(?: \d{1,3})*)?|\.\d+)"
    r"(?:[eE][+-]?\d+|\s*(?:\\times|×|⋅|·|x)\s*10\s*\^?\s*\{?\s*[+-]?\d+\s*\}?)?"
    r"(?!\d|\.\d)"
)
_METRIC_COLUMNS = {"项目", "指标", "检测项目", "测定项目", "metric", "parameter", "property"}
_VALUE_COLUMNS = {"值", "数值", "结果", "检测值", "测定值", "检测结果", "value", "result", "measurement"}
_SAMPLE_COLUMNS = {"样品", "样本", "样品编号", "样品名称", "材料", "sample", "samplename", "sampleid", "material"}
_ESTIMATE = re.compile(r"推算|估算|估计|可求出|\bestimat(?:e|ed|ion)\b|\bproject(?:ed|ion)\b|\bderived\b", re.I)
_DIRECT_MEASUREMENT = re.compile(r"实测|测得|实地测量|\bmeasured\b", re.I)
_STANDARD_LIMIT = re.compile(r"标准限值|法规限值|\b(?:regulatory|permissible|standard) limit\b", re.I)
_TABLE_CAPTION = re.compile(r"^(?:表\s*|Table\s+)\d+", re.I)
_RESPECTIVE = re.compile(r"分别|\brespectively\b", re.I)
_PROSE_QUANTITY_LINK = re.compile(
    r"\s*(?:分别\s*)?(?:(?:高达|达到(?:了)?|可达|为|降至|增至|升至|低至|达|等于|得|=|:|"
    r"(?:is|was|were)\s+(?:estimated|calculated|projected)\s+(?:to be|at)|"
    r"(?:(?:is|are|was|were)\s+)?(?:in the range of|ranging(?:\s+from)?)\b|"
    r"(?:is|are|was|were|reached|of)\b)\s*)?\$?\s*",
    re.I,
)
_PROSE_OPERATOR = re.compile(
    r"(?P<operator><=|>=|[<>≤≥≈~≃]|\\(?:approx|sim|leq|geq)|约(?:为)?|不大于|不小于|小于|大于|不低于|不高于|低于|高于|"
    r"\b(?:approximately|approx|about|around|less than|greater than|at most|at least|up to|below|above)\b\.?)\s*$",
    re.I,
)
_TRAILING_OPERATOR = re.compile(r"\s*(?:或?以上|或?以下|or more\b|or less\b)", re.I)
_PROSE_RANGE = re.compile(r"\s*(?P<separator>[~–—至到±]|\\(?:pm|sim)|-(?=\s*[+-]?\d)|to\b)\s*", re.I)
_PROSE_RANGE_LINK = re.compile(r"\b(?:in the range of|ranging(?:\s+from)?)\s*\$?\s*$", re.I)
_PAREN_UNCERTAINTY = re.compile(r"\s*\(\s*(?:±|\\pm)\s*")
_UNIT_SYMBOL = (
    r"(?:(?:da|[fpnumcdhkMGTµμ])?(?:mol|bar|Pa|Hz|eV|[gmlLsKAVWJCNTΩFS])|"
    r"min|rpm|psi|ppm|ppb|a\.u\.|(?:wt|vol|at)\s*%|Å|°[CF]?|deg[CF]|[%‰]|\\%|[ahdy]|天|年|小时|分钟|秒|倍|次)"
)
_UNIT_POWER = r"(?:\s*\^\s*\{?[+-]?\d+\}?|[+-]?\d+)?"
_UNIT_TERM = rf"{_UNIT_SYMBOL}{_UNIT_POWER}"
_UNIT_GROUP = rf"(?:{_UNIT_TERM}|\(\s*{_UNIT_TERM}(?:\s*[·⋅*/]\s*{_UNIT_TERM})*\s*\){_UNIT_POWER})"
_PROSE_UNIT = re.compile(
    rf"\s*{_UNIT_GROUP}(?:(?:\s*[·⋅*/]\s*|\s+(?={_UNIT_SYMBOL}\s*\^?\s*-\d)){_UNIT_GROUP})*"
    r"(?![A-Za-z0-9_/·⋅^])"
)
_SENTENCE_BREAK = re.compile(r"[。！？!?\n]+|(?<=\.)\s+(?=[A-Z])")
_PROSE_CONJUNCTION = re.compile(r"\s*(?:[,、]\s*)?(?:和|与|及|以及|and\b|&)\s*|\s*[,、]\s*", re.I)
_SOURCE_MARKUP = re.compile(r"</?[A-Za-z][^>]*>|&(?:#[xX][0-9a-fA-F]+|#\d+|[A-Za-z]+);")
_DURATION_UNITS = {"s", "min", "h", "d", "秒", "分钟", "小时", "天"}

type TableMeasurement = tuple[dict, dict, str, CellPosition]


@dataclass
class _ProseValue:
    """保留可见正文位置以及对应的原始数量。"""

    value_span_id: str
    start: int
    end: int
    sentence: tuple[int, int]
    raw_start: int
    raw_end: int
    raw_sentence: str
    quantity: dict


def paper_table_rows(quote: str) -> list[list[str]] | None:
    """按原文保留逻辑表格的行列，待核表格返回空列表。"""
    spans = table_cells(quote, 0, len(quote))
    if spans is None:
        return None
    return [[_visible(quote[start:end]) for start, end in row] for row in spans]


def source_value_spans(source: dict, *, measured_only: bool = False, include_units: bool = False) -> list[dict]:
    """按可见正文顺序登记原值、邻近句及原字符串内的半开区间。"""
    _, values = _prose_layout(source)
    return [
        {
            "value_span_id": span.value_span_id, "start": span.raw_start, "end": span.raw_end,
            "raw_text": span.quantity["raw_text"], "sentence": span.raw_sentence,
            **({"unit": span.quantity["unit_raw"]} if include_units else {}),
        }
        for span in values if not measured_only or span.quantity["unit_raw"]
    ]


def audit_prose_value(
    source: dict, *, metric: str, quote: str, value_span_id: str,
    subject: str | None = None, subjects: set[str] | None = None, subject_source: dict | None = None,
) -> dict | None:
    """复用正文关系核对，供独立查漏确认量名与原值的对应。"""
    checked, _ = _ground_prose(
        {"metric": metric, "quote": quote, "value_span_id": value_span_id, "subject": subject},
        {}, {}, {"sample_state_ids": []}, {}, source, subjects or set(), subject_source,
    )
    return checked.get("value")


def reported_field_quantity_matches(value: dict, statement: str, *, headings: Iterable[str] = (), name: str = "") -> bool:
    """确认报告数量与声明一致，并从同一陈述或同列标题核对单位。"""
    raw = value["raw_text"]
    unit = value.get("unit_raw", value.get("unit"))
    if value.get("kind") in {"scalar", "range"}:
        expected = _quantity_numbers(value)
    elif isinstance(number := value.get("value"), (int, float)):
        expected = (Decimal(str(number)),)
    else:
        return not unit or _unit_key(unit) in _unit_key(statement)
    if not expected or expected != (_numeric_cell(raw)[0] or _numbers(raw)):
        return False
    if headings:
        units = [label for heading in headings for label in _heading_units(heading, name, unit)]
        return _table_value_matches(value, statement, units)
    return not unit or _number_unit_present(expected, unit, statement)


def same_reported_unit(left: str | None, right: str | None) -> bool:
    """按报告单位的排版等价规则比较，保留大小写和数量级。"""
    return _unit_key(left) == _unit_key(right)


def is_reported_unit(label: str) -> bool:
    """只把可识别的完整量纲当作表头单位，保留化学价态等括注。"""
    return _PROSE_UNIT.fullmatch(_number_text(label)) is not None


def reported_temperature_unit(unit: str | None) -> str | None:
    """按物理单位识别温度，统一记法并保留温标。"""
    key = _unit_key(unit)
    return {"°C": "°C", "degC": "°C", "K": "K", "°F": "°F", "degF": "°F"}.get(key)


def reported_temperature_at_value(source, anchor, value, unit, named_condition=None) -> bool:
    """核对结果原句中唯一明确连到实验的温度条件。"""
    text, spans = _prose_layout(source)
    selected = next((span for span in spans if span.value_span_id == anchor.get("value_span_id")), None)
    if selected is None:
        return False
    start, end = selected.sentence
    temperatures = [
        (span, reported_temperature_unit(span.quantity["unit_raw"]))
        for span in spans if span.sentence == selected.sentence
    ]
    temperatures = [(span, scale) for span, scale in temperatures if scale]
    if len(temperatures) != 1:
        return False
    span, scale = temperatures[0]
    quantity = span.quantity
    if (
        span.end > selected.start or scale != unit or quantity["kind"] != "scalar"
        or quantity["value"] != value or {"operator", "uncertainty"} & quantity.keys()
    ):
        return False
    if named_condition and reported_conditions_at_value(source, anchor, named_condition):
        return True
    return bool(
        re.search(r"(?:在|于|设为|\b(?:at|set\s+to))\s*$", text[start:span.start], re.I)
        or re.match(r"\s*(?:(?:的条件)?下|时)", text[span.end:end])
    )


def reported_conditions_at_value(source, anchor, conditions) -> bool:
    """从纵值原句复核图例要求的条件，复用正文并列取值规则。"""
    if not conditions:
        return True
    text, spans = _prose_layout(source)
    selected = next((span for span in spans if span.value_span_id == anchor.get("value_span_id")), None)
    if selected is None:
        return False
    start, end = selected.sentence
    for quote in _prose_quotes(_prose_label(anchor["quote"]), text, start, end):
        if not quote.start() <= selected.start < selected.end <= quote.end():
            continue
        for label in _prose_label(anchor["metric"]).finditer(text, quote.start(), quote.end()):
            group = _prose_value_group(text, spans, label, selected, end)
            if not group:
                continue
            prefix_end = min(label.start(), selected.start)
            if all(_point_condition_matches(text, spans, quote, label, group, selected, prefix_end, name, value)
                   for name, value in conditions.items()):
                return True
    return False


def is_loss_temperature(metric, raw, sentence, conditions):
    """判定紧跟失重描述且已列为温度条件的阈值。"""
    label = metric.replace("_", " ")
    return bool(
        re.fullmatch(r"(?:weight|mass) loss|失重(?:率)?", label, re.I)
        and re.fullmatch(r".*\d\s*(?:°[CF]|℃|℉|K)", raw)
        and re.search(re.escape(label) + r"\s*" + re.escape(raw), sentence, re.I)
        and any(value["raw_text"] == raw for value in conditions.values())
    )


def ground_paper_results(
    record: dict, sources: dict, subjects_by_run: dict[str, set[str]] | None = None,
) -> tuple[dict[str, list[Measurement]], list[Notice]]:
    """整理已验证的观测和曲线，并保留需重新核对的候选。"""
    tables = {}
    for ref, source in sources.items():
        quote = source["quote"]
        grid = table_grid(quote, 0, len(quote))
        if grid is None:
            continue
        # 多层表头和合并单元格由整表映射核对。
        tables[ref] = []
        if grid.header_rows == 1 and all(
            origin == (row, column) for row, origins in enumerate(grid.origins) for column, origin in enumerate(origins)
        ):
            tables[ref] = [[_visible(quote[start:end]) for start, end in row] for row in grid.rows]
    runs = {item["run_id"]: item for item in record["experiment_runs"]}
    entities = {item["entity_id"]: item for item in record["chemical_entities"]}
    entity_names = {item[field] for item in entities.values()
                    for field in ("reported_name", "canonical_name", "formula_ascii") if item.get(field)}
    series_by_id = {item["series_set_id"]: item for item in record["series_sets"]}
    states = {item["sample_state_id"]: item for item in record["sample_states"]}
    batches = {item["sample_batch_id"]: item for item in record["sample_batches"]}
    samples = {}
    for ref, item in states.items():
        batch = batches[item["sample_batch_id"]]
        state_factors = item.get("state_factors", {})
        samples[ref] = (item["reported_name"], {
            **batch, "state_factors": state_factors, "source_aliases": item.get("source_aliases", ()),
            "baseline_measurements": item.get("baseline_measurements", {}),
            "factor_assignments": {**batch["factor_assignments"], **state_factors},
            "state": item.get("state", ""), "parent_state_ids": item.get("parent_state_ids", []),
        })
    notices: list[Notice] = []
    measurements: dict[str, list[Measurement]] = {}
    rows_by_run: dict[str, list[TableMeasurement]] = defaultdict(list)
    proposed_subjects = defaultdict(set)
    condition_targets = {}
    fit_subjects_by_run = defaultdict(set)
    fit_curves_by_run = defaultdict(set)
    fit_curves_by_source = defaultdict(set)
    fit_mentions = defaultdict(list)
    metric_mentions = defaultdict(list)
    for observation in record["observations"]:
        run_id, series_id = observation["run_id"], observation.get("series_set_id")
        for result in observation.get("results", [observation]):
            if not (anchor := result.get("source_text")):
                continue
            fit = "fit_result" in result
            if fit and series_id:
                fit_curves_by_run[run_id].add(series_id)
                fit_curves_by_source[run_id, anchor["evidence_id"]].add(series_id)
                series = series_by_id.get(series_id)
                if (series and anchor.get("subject") and anchor.get("value_span_id")
                        and (len(series["series_members"]) == 1 or _fit_series_labels(series, observation)[2])):
                    fit_mentions[run_id, anchor["evidence_id"]].append((observation, result))
            if subject := anchor.get("subject"):
                key = "fit" if fit else _name(anchor["metric"], case_sensitive=True)
                proposed_subjects[run_id, key].add(subject)
                sample = observation.get("sample_state_id")
                if (not fit and not series_id and sample and anchor.get("value_span_id")
                        and _RESPECTIVE.search(anchor["quote"]) and runs[run_id]["sample_state_ids"] == [sample]
                        and _parallel_metric_subject(anchor, sample, states, batches)):
                    scope = (run_id, anchor["evidence_id"], sample, subject)
                    metric_mentions[scope].append((observation, anchor))
    fit_label = re.compile(r"拟合|回归|\b(?:fit(?:ted|ting)?|regression)\b", re.I)
    for run_id, curve_ids in fit_curves_by_run.items():
        kinds = {_name(series_by_id[series_id]["series_kind"]) for series_id in curve_ids if series_id in series_by_id}
        for series_id in runs[run_id]["series_set_ids"]:
            if series := series_by_id.get(series_id):
                kind = series["series_kind"]
                if _name(kind) in kinds or fit_label.search(kind):
                    curve_ids.add(series_id)
    for observation in record["observations"]:
        run_id, series_id = observation["run_id"], observation.get("series_set_id")
        if series_id in fit_curves_by_run[run_id] and any(
            "fit_result" in result for result in observation.get("results", [observation])
        ):
            targets = _fit_condition_targets(observation, fit_curves_by_run[run_id], series_by_id)
            condition_targets[observation["observation_id"]] = targets
            fit_subjects_by_run[run_id].update(targets)
    provenance = {item["evidence_id"]: item["provenance_scope"] for item in record["evidence"]}
    state_names, chemical_names = defaultdict(set), defaultdict(set)
    for key, item in states.items():
        for name in (item["reported_name"], *item.get("source_aliases", ())):
            state_names[_number_text(name).strip()].add(key)
    for key, item in entities.items():
        for field in ("reported_name", "canonical_name", "formula_ascii"):
            if item.get(field):
                chemical_names[_number_text(item[field]).strip()].add(key)
    layouts = {}
    kept = []
    for observation in record["observations"]:
        run = runs[observation["run_id"]]
        if (observation["observation_type"] == "quantitative_measurement" and observation.get("source_text")
                and not observation["source_text"].get("_adjudicated")
                and not observation["source_text"].get("_pending_review")):
            observation = _restore_qualitative_loss(observation, sources)
        grouped = "results" in observation
        results = observation["results"] if grouped else [observation]
        member_refs = {ref for result in results for ref in result["evidence_ids"]}
        accepted, proved = [], []
        for result in results:
            original = result
            anchor = result.get("source_text", {})
            fit = "fit_result" in result
            key = "fit" if fit else _name(anchor.get("metric", ""), case_sensitive=True)
            subjects = proposed_subjects[run["run_id"], key]
            if fit:
                subjects = subjects | (subjects_by_run or {}).get(run["run_id"], set())
            try:
                checked, reason = [], ""
                review = result.get("_review", {})
                if anchor.get("_pending_review") or review.get("_pending_review"):
                    reason = "首轮候选未获独立确认，保留原文位置待核。"
                elif review.get("_blocked"):
                    reason = review["_blocked"]
                elif review and (review.get("evidence_id") not in result["evidence_ids"]
                                 or provenance.get(review["evidence_id"]) == "cited_work"):
                    reason = "裁决的证据不属于本文候选。"
                elif anchor:
                    ref = anchor["evidence_id"]
                    subject_ref = anchor.get("subject_evidence_id")
                    if ref not in result["evidence_ids"] or (subject_ref and subject_ref not in result["evidence_ids"]):
                        reason = "所引正文位置不在候选事实的出处中。"
                    elif provenance.get(ref) == "cited_work" or anchor.get("this_work") is False:
                        reason = "引用研究的数值不能作为本文结果。"
                    elif anchor.get("_blocked"):
                        reason = anchor["_blocked"]
                    elif provenance.get(ref) == "mixed" and anchor.get("this_work") is not True:
                        reason = "混合出处需要单独确认该数值属于本文。"
                    elif anchor.get("_adjudicated"):
                        subject = _number_text(anchor.get("subject") or "").strip()
                        state = observation.get("sample_state_id")
                        entity = result.get("entity_id") or observation.get("entity_id")
                        if ((state and subject in state_names and state not in state_names[subject])
                                or (entity and subject in chemical_names and entity not in chemical_names[subject])):
                            reason = "裁决对象的登记名称与所选编号矛盾。"
                        else:
                            if ref not in layouts:
                                layouts[ref] = _prose_layout(sources[ref])
                            grounded, reason = _adjudicated_value(anchor, result, observation, run, sources, layouts[ref])
                            if grounded:
                                result = {**result, **grounded}
                    else:
                        subject_source = sources[subject_ref] if subject_ref and subject_ref != ref else None
                        if fit:
                            targets = condition_targets.get(observation["observation_id"], {})
                            restored = _restore_fit_subject(anchor, sources[ref], subject_source, targets)
                            if restored:
                                anchor, subject_source = restored, None
                                literal = _prose_label(anchor["subject"])
                                subjects = {name for name in subjects if not literal.search(_number_text(name))}
                                subjects |= fit_subjects_by_run[run["run_id"]]
                            if any(target != observation.get("series_set_id") for target in targets.values()):
                                reason = "拟合条件中的对象与原文主体或关联曲线不一致。"
                            if not anchor.get("subject") and (
                                fit_subjects_by_run[run["run_id"]] or len(fit_curves_by_source[run["run_id"], ref]) > 1
                            ):
                                reason = "需从原文确认所选拟合数值的对象。"
                        if not reason:
                            entity = entities.get(result.get("entity_id") or observation.get("entity_id"), {})
                            labels = [entity[field] for field in ("reported_name", "canonical_name", "formula_ascii")
                                      if entity.get(field)]
                            scope = (run["run_id"], ref, observation.get("sample_state_id"), anchor.get("subject"))
                            grounded, reason = _ground_prose(
                                anchor, result, observation, run, samples, sources[ref], subjects, subject_source,
                                entity_names=entity_names, entity_labels=labels,
                                fit_mentions=fit_mentions.get((run["run_id"], ref), ()) if fit else (),
                                metric_mentions=metric_mentions.get(scope) if not fit else None,
                            )
                            if grounded:
                                result = {**result, **grounded}
                                if fit and len(targets) == 1:
                                    target = next(iter(targets))
                                    if _prose_label(target).search(_number_text(anchor["quote"])):
                                        result["fit_result"] = {**result["fit_result"], "_verified_target": target}
                if not reason:
                    checked, reason = _ground_result(result, observation, run, samples, sources, tables)
            except (InvalidOperation, OverflowError):
                checked, reason = [], "所引数值格式超出可核对范围。"
            if (checked and fit and not anchor.get("_adjudicated")
                    and _fit_series_conflicts(anchor.get("subject"), observation, run, series_by_id, subjects)):
                checked, reason = [], "正文拟合主体与所关联曲线的目标不一致。"
            if not checked:
                rejected = {key: value for key, value in result.items() if key != "fit_result"}
                candidate = {**observation, "results": [rejected]} if grouped else rejected
                details = {"collection": "observations", "record": candidate, "submitted_metric": original["metric_id"]}
                if fit and anchor:
                    details["unresolved_fit"] = {
                        **anchor, "run_id": run["run_id"], "series_set_id": observation.get("series_set_id"),
                        "fit_result": result["fit_result"], "reason": reason,
                    }
                notices.append((
                    "unverified_observation",
                    f'{observation["observation_id"]} 的 {result["metric_id"]} 无法核对。{reason}',
                    details,
                ))
                continue
            member = {key: value for key, value in result.items() if key != "source_cell" or "fit_result" in result}
            field_refs = [hint["evidence_id"] for hint in member.get("field_sources", [])
                          if hint["evidence_id"] in result["evidence_ids"]]
            member["evidence_ids"] = list(dict.fromkeys([*(ref for _, _, _, refs in checked for ref in refs), *field_refs]))
            _, raw, cells, _ = checked[0]
            if cells and "value" in member:
                member["value"] = {**member["value"], "raw_text": raw}
                rows_by_run[run["run_id"]].extend((observation, member, ref, cell) for ref, cell in cells.items())
            accepted.append(member)
            proved.extend(checked)

        if not accepted:
            if not results:
                notices.append((
                    "empty_observation_value", f'{observation["observation_id"]} 没有可用结果。',
                    {"collection": "observations", "record": observation},
                ))
            continue
        if grouped:
            context = [ref for ref in observation["evidence_ids"] if ref not in member_refs]
            refs = [ref for member in accepted for ref in member["evidence_ids"]]
            kept.append({**observation, "results": accepted, "evidence_ids": list(dict.fromkeys([*context, *refs]))})
        else:
            kept.extend(accepted)
        measurements[observation["observation_id"]] = proved

    record["observations"] = kept
    for observation in kept:
        run = runs[observation["run_id"]]
        for member in observation.get("results", [observation]):
            anchor = member.get("source_text")
            if not anchor or "value" not in member or not anchor.get("subject"):
                continue
            if not re.fullmatch(r"[A-Z][a-z]?\s*\d[spdf] binding energy", anchor["metric"]):
                continue
            for name, value in list(run["conditions"].items()):
                if (value == member["value"] and _name(name).endswith("bindingenergy")
                        and _name(anchor["subject"]) in _name(name)):
                    del run["conditions"][name]
        if series := series_by_id.get(observation.get("series_set_id")):
            refs = series["observation_ids"]
            if observation["observation_id"] not in refs:
                refs.append(observation["observation_id"])
    _ground_curve_points(record["series_sets"], rows_by_run, sources, tables, notices)
    return measurements, notices


def _literal_evidence(source, quote, *, direct_label=False):
    """只查找送审的连续引文，图片地址和未经确认的图像描述不算原文。"""
    literal = _number_text(quote)
    if not literal:
        return ""
    texts = []
    if source["origin"] != "table" and not source["quote"].lstrip().startswith(("![", "<img")):
        texts.append(source["quote"])
    if direct_label:
        texts.extend((source.get("figure_text", ""), source.get("figure_analysis", "")[:4500]))
    pattern = r"\s*".join(re.escape(part) for part in literal.split())
    if literal[0].isdigit() or literal[0] == ".":
        pattern = r"(?<![\d.+<>≤≥≈~-])" + pattern
    if literal[-1].isdigit():
        pattern += r"(?!\d|\.\d|[eE][+-]?\d|\s*±)"
    elif literal[-1].isascii() and literal[-1].isalpha():
        pattern += r"(?![a-zA-Z0-9/^])"
    for text in texts:
        normalized = _number_text(text)
        for match in re.finditer(pattern, normalized):
            prefix = normalized[:match.start()]
            if literal[0].isdigit() and re.search(r"(?:[+≥≤≈~-]|[<>]=?|\d\s)\s*$", prefix):
                continue
            return match.group()
    return ""


def _quoted_quantity(anchor, result, source):
    """无正文编号时，在已裁决引文内核实明示数字、符号、单位和限定。"""
    value = result["value"]
    quote = _literal_evidence(source, anchor["quote"], direct_label=anchor.get("_direct_label"))
    expected = _quantity_numbers(value)
    raw, suffix = _numeric_cell(value["raw_text"])
    unit = value["unit_raw"]
    if (not quote or not expected or raw != expected
            or suffix and is_reported_unit(suffix) and not same_reported_unit(unit, suffix)):
        return False
    if any(_compact(value[key]) not in _compact(quote) for key in ("basis", "operator") if value.get(key)):
        return False
    if len(expected) > 1:
        pattern = _literal_pattern(value["raw_text"])
        return (pattern is not None and pattern.search(_compact(quote)) is not None
                and ("±" in value["raw_text"]) == ("uncertainty" in value)
                and (not unit or _number_unit_present(expected, unit, quote)))
    # 方程的系数可紧邻变量；仅在模型确认符号约定后接受负项的正参数。
    for match in _NUMBER.finditer(quote):
        number = _decimal(match.group())
        if (number != expected[0] and not (
            result.get("fit_result") and result.get("sign_convention") and anchor.get("_reviewed")
            and number < 0 and number == -expected[0]
        )):
            continue
        prefix = quote[:match.start()].rstrip()
        if prefix.endswith("-") and number > 0:
            continue
        operator = re.search(r"(?:<=|>=|[<>≤≥≈~≃])$", prefix)
        if _operator_key(operator[0] if operator else "") != _operator_key(value.get("operator", "")):
            continue
        if re.match(r"\s*±", quote[match.end():]):
            continue
        if unit and not _number_unit_present((number,), unit, quote[match.start():], before=len(match.group())):
            continue
        return True
    return False


def _adjudicated_value(anchor, result, observation, run, sources, layout):
    """复核后的语义归属由模型确定，程序从指定原位重读数量并比对明示限定。"""
    text, spans = layout
    explicit = result.get("value")
    selected = anchor.get("value_span_id")
    quote = anchor["quote"].strip()
    if not quote or not anchor["metric"].strip():
        return {}, "缺少可定位的引文或量名。"
    matches = []
    for span in spans:
        if selected and span.value_span_id != selected:
            continue
        if not selected and (not explicit or _quantity_numbers(explicit) != _quantity_numbers(span.quantity)):
            continue
        if quote == span.raw_sentence.strip() or any(
            match.start() <= span.start and span.end <= match.end()
            for match in _prose_quotes(_prose_label(quote), text, *span.sentence)
        ):
            matches.append(span)
    if not selected and explicit and not matches:
        source = sources[anchor["evidence_id"]]
        if not _quoted_quantity(anchor, result, source):
            return {}, "裁决引文、图中直接标注或报告值无法与送审出处对应。"
        position = result.get("position")
        if position and (position.get("value") != explicit.get("value") or not same_reported_unit(
            position.get("unit", position.get("unit_raw")), explicit["unit_raw"],
        )):
            return {}, "峰位与裁决原值或单位不一致。"
        metric, subject = anchor["metric"], anchor.get("subject")
        name = f"{subject} · {metric}" if subject and subject not in metric else metric
        return {"source_text": anchor, "metric_id": name, "value": explicit}, ""
    if len(matches) != 1:
        return {}, "裁决引文未唯一覆盖指定原值。"
    span = matches[0]
    quantity = dict(span.quantity)
    if not quantity["unit_raw"]:
        quantity["unit_raw"] = _shared_list_unit(text, spans, span, span.sentence[1])
    if explicit:
        raw = _compact(explicit["raw_text"])
        original = _compact(quantity["raw_text"])
        if quantity["unit_raw"] and not span.quantity["unit_raw"]:
            original += _compact(quantity["unit_raw"])
        if (explicit["kind"] != quantity["kind"] or _quantity_numbers(explicit) != _quantity_numbers(quantity)
                or explicit["unit_raw"] and not same_reported_unit(explicit["unit_raw"], quantity["unit_raw"])
                or "operator" in explicit and (
                    _operator_key(explicit["operator"]) != _operator_key(quantity.get("operator", ""))
                )
                or not raw or raw != original and not (
                    quantity["kind"] == "scalar" and _NUMBER.fullmatch(_number_text(explicit["raw_text"]).strip())
                    and _numbers(explicit["raw_text"]) == _quantity_numbers(explicit)
                )):
            return {}, "裁决的数值、单位、误差或限定与指定原值冲突。"
        for key in ("basis", "range_semantics"):
            if literal := explicit.get(key):
                if not any(_compact(literal) in _compact(sources[ref]["quote"]) for ref in result["evidence_ids"]):
                    return {}, "裁决的计量基准或区间限定缺少原文证据。"
                quantity[key] = literal
    if position := result.get("position"):
        if (position.get("value") != quantity.get("value")
                or not same_reported_unit(position.get("unit", position.get("unit_raw")), quantity["unit_raw"])):
            return {}, "峰位与裁决原值或单位不一致。"
    if _contradicts_local_condition(text, spans, span.sentence[0], span.start, observation, run):
        return {}, "明示条件与裁决条件矛盾。"
    metric, subject = anchor["metric"], anchor.get("subject")
    proof = {**anchor, "value_span_id": span.value_span_id, "quote": span.raw_sentence}
    sentence = _prose_label(span.raw_sentence).search(text, *span.sentence)
    label = _prose_label(metric).search(text, *span.sentence)
    if (subject and sentence and label
            and _unpaired_values(text, spans, sentence, label, span, observation, result, subject)):
        proof["_unpaired"] = True
    name = f"{subject} · {metric}" if subject and subject not in metric else metric
    return {"source_text": proof, "metric_id": name, "value": quantity}, ""


def _restore_qualitative_loss(observation, sources):
    """失重程度只用文字描述时保留原句，温度阈值只作为条件。"""
    anchor = observation["source_text"]
    source = sources[anchor["evidence_id"]]
    if not re.fullmatch(r"(?:weight|mass)[_ ]loss|失重(?:率)?", anchor["metric"], re.I):
        return observation
    for span in source_value_spans(source):
        if span["value_span_id"] != anchor.get("value_span_id") or not is_loss_temperature(
            anchor["metric"], span["raw_text"], span["sentence"], observation["conditions"],
        ):
            continue
        state = observation.get("sample_state_id")
        return {
            **{key: observation[key] for key in (
                "observation_id", "run_id", "series_set_id", "metric_id", "conditions", "data_origin", "evidence_ids",
            ) if key in observation},
            "observation_type": "reported_result", "sample_state_ids": [state] if state else [],
            "result": span["sentence"],
        }
    return observation


def _fit_condition_targets(observation, curve_ids, series_by_id):
    """识别只在同一实验的一条拟合曲线中出现的报告条件名称。"""
    curve_labels = {
        series_id: (*_fit_series_labels(series, observation)[1:], _number_text(series["x"]["quantity"] or ""))
        for series_id in curve_ids if (series := series_by_id.get(series_id))
    }
    targets = {}
    for condition in observation["conditions"].values():
        value = condition.get("value")
        if not isinstance(value, str) or condition.get("unit") or not (key := _name(value, case_sensitive=True)):
            continue
        pattern = _prose_label(value)
        matches = [series_id for series_id, labels in curve_labels.items() if any(pattern.search(label) for label in labels)]
        if len(matches) == 1:
            targets[key] = value, matches[0]
    return dict(targets.values())


def _restore_fit_subject(anchor, source, subject_source, targets):
    """主体缺失或不在原文时，以正文和曲线共同指明的唯一对象补齐。"""
    if subject := anchor.get("subject"):
        pattern = _prose_label(subject)
        if any(pattern.search(_number_text(item["quote"])) for item in (source, subject_source) if item):
            return None

    if len(targets) != 1:
        return None
    label = next(iter(targets))
    if not _prose_label(label).search(_number_text(source["quote"])):
        return None
    return {**anchor, "subject": label, "subject_evidence_id": anchor["evidence_id"]}


def _unsupported_point_condition(result, observation, run, sources, tables):
    """核对逐点数值条件，数表限定同行或表头，其他来源允许并列共用单位。"""
    cell = result.get("source_cell")
    direct = {key: observation[key] for key in ("temperature", "pressure", "loading") if key in observation}
    anchor = result.get("source_text") or result.get("_review", {})
    correction = anchor.get("_correction", {})
    for name, value in (*observation["conditions"].items(), *direct.items()):
        refs = set(result["evidence_ids"]) | set(observation["evidence_ids"])
        if name in run["conditions"] or name in run or anchor.get("_adjudicated"):
            refs.update(run["evidence_ids"])
        changed = (name in correction.get("changes", {}).get("conditions", {})
                   and value != correction["previous"]["conditions"].get(name))
        if value.get("kind") in {"scalar", "range"}:
            numbers = _quantity_numbers(value)
        elif isinstance(value.get("value"), (int, float)):
            numbers = (Decimal(str(value["value"])),)
        else:
            if changed and not any(
                _compact(value["raw_text"]) and _compact(value["raw_text"]) in _compact(sources[ref]["quote"])
                and (not value["value"] or _compact(value["value"]) in _compact(value["raw_text"]))
                for ref in refs
            ):
                return name
            continue
        if not numbers:
            return name
        unit = value.get("unit_raw", value.get("unit"))
        if changed:
            raw_numbers, suffix = _numeric_cell(value["raw_text"])
            if ((raw_numbers or _numbers(value["raw_text"])) != numbers
                    or suffix and is_reported_unit(suffix) and unit and not same_reported_unit(suffix, unit)):
                return name
        for ref in refs:
            source = sources[ref]
            if rows := tables.get(ref):
                if not cell or cell["evidence_id"] != ref:
                    continue
                row, column = cell["row"], cell["column"]
                parameter = {"raw_text": str(value.get("value")), **value}
                matched = _table_condition(name, parameter, rows[0], rows[row], exclude=column)
                if matched is True:
                    break
                if matched is False:
                    return name
                texts = [rows[0][column], *rows[row][:column], *rows[row][column + 1:]]
            else:
                texts = [sentence for sentence, _ in _literal_sources(source)]
                if source["origin"] == "figure":
                    texts.extend((source.get("figure_text", ""), source.get("figure_analysis", "")[:4500]))
            if changed and unit and source["origin"] == "text":
                text, spans = _prose_layout(source)
                if any(_quantity_numbers(span.quantity) == numbers and same_reported_unit(
                    unit, span.quantity["unit_raw"] or _shared_list_unit(text, spans, span, span.sentence[1]),
                ) for span in spans):
                    break
                if not anchor.get("_adjudicated"):
                    continue
            if any(
                set(numbers).issubset(actual := _numbers(text))
                and (not unit or _number_unit_present(numbers, unit, text) or (
                    re.search(r"[,、/]|和|及|\band\b", text, re.I) and _number_unit_present(actual, unit, text)
                )) for text in texts if text
            ):
                break
        else:
            return name
    return None


def _ground_result(result, observation, run, samples, sources, tables) -> tuple[list[Measurement], str]:
    """按坐标核对数表结果，或在所引原文中定位报告原值。"""
    refs = result["evidence_ids"]
    metric = result["metric_id"]
    value = result.get("value")
    anchor = result.get("source_text")
    if (anchor and (not value or "source_cell" in result)) or (
        "fit_result" in result and (not value or not (anchor or "source_cell" in result))
    ):
        return [], "正文核对需要一个独立的数值陈述出处。"
    basis = value.get("basis") if value else None
    display_metric = f"{metric} ({basis})" if basis else metric
    if value:
        expected = _quantity_numbers(value)
        raw_text = value["raw_text"]
        unit = value["unit_raw"]
        # 已从原位读出的区间要保留分隔符语义，避免把百分号后的短横线复读成负号。
        numeric_text = raw_text
        if anchor and value["kind"] == "range" and unit:
            numeric_text = re.sub(rf"({re.escape(unit)})\s*-(?=\d)", r"\1~", raw_text)
        if expected is None or not set(expected) <= set(_numbers(numeric_text)):
            return [], "数值与报告原值不一致。"

    checked: list[Measurement] = []
    if "source_cell" in result:
        anchor = result["source_cell"]
        ref, row, column = anchor["evidence_id"], anchor["row"], anchor["column"]
        rows = tables.get(ref)
        if ref not in run["evidence_ids"]:
            return [], "所引数表尚未由该实验的原文登记确认。"
        if ref not in refs or not rows or not 0 < row < len(rows) or not 0 <= column < len(rows[row]):
            return [], "所引表格、行或列无法定位。"
        if not _table_result_matches(result, observation, run, samples, rows, row, column):
            return [], "该单元格的原值、单位、指标、样品或条件与观测不一致。"
        raw = rows[row][column]
        label = (
            f"{display_metric} ({unit})"
            if value and _unit_key(unit) and not _number_unit_present(expected, unit, raw) else display_metric
        )
        checked.append((label, raw, {ref: (row, column)}, [ref]))
    elif value:
        if anchor:
            proved = [anchor["evidence_id"]]
            if (subject_ref := anchor.get("subject_evidence_id")) and subject_ref not in proved:
                proved.append(subject_ref)
        else:
            visual_refs = [ref for ref in refs if sources[ref]["origin"] in {"figure", "formula"}]
            proved = _prose_references(raw_text, metric, expected, unit, observation, run, samples, visual_refs, sources, tables)
        if not proved:
            return [], "正文需要原文分句定位，数表需要单元格位置，图和公式需要直接标注报告值。"
        label = (f"{display_metric} ({unit})"
                 if _unit_key(unit) and not _number_unit_present(expected, unit, raw_text) else display_metric)
        checked.append((label, raw_text, {}, proved))

    if (phrase := result.get("result")) and (value or "source_cell" not in result):
        review = result.get("_review") or result.get("source_text", {})
        if review.get("_adjudicated"):
            targets = refs if value else [review["evidence_id"]]
            proved = [ref for ref in targets if _literal_evidence(
                sources[ref], phrase, direct_label=review.get("_direct_label"),
            )]
        else:
            proved = _prose_references(phrase, None, None, None, observation, run, samples, refs, sources, tables)
        if not proved:
            return [], "所引原文未直接包含报告结果。"
        checked.append((metric, phrase, {}, proved))
    if checked and (name := _unsupported_point_condition(result, observation, run, sources, tables)):
        return [], f"结果的条件「{name}」缺少对应的原文数值或单位。"
    return checked, ""


@dataclass
class _ReportedAssignment:
    """原句核实的量名位置、共用单位和可区分状态的后置条件。"""

    label: re.Match
    shared_unit: str | None = None
    state_factor: str = ""


def _ground_prose(
    anchor, result, observation, run, samples, source, subjects, subject_source, *, entity_names=(), entity_labels=(),
    fit_mentions=(), metric_mentions=None,
) -> tuple[dict, str]:
    """从同一出处核对引文、量名和对象，读取程序定位的报告原值。"""
    metric, subject = anchor["metric"], anchor.get("subject")
    subject_name = _name(subject or "", case_sensitive=True)
    if (
        "source_cell" in result or not re.search(r"[^\W\d_]", _number_text(metric))
        or (subject is not None and not subject_name)
    ):
        return {}, "正文证据需要独立的量名和数值位置。"
    if "fit_result" in result and subjects and not subject:
        return {}, "拟合参数需要可定位的原文对象。"
    previous_text = ""
    invalid_subject_source = False
    if subject_source is not None:
        invalid_subject_source = (
            not subject or subject_source["origin"] != "text" or subject_source["page"] != source["page"]
            or not 0 <= source["start_char"] - subject_source["end_char"] <= 4
        )
        if not invalid_subject_source:
            before = _number_text(subject_source["quote"]).rstrip("。！？.!? \n")
            previous_text = _SENTENCE_BREAK.split(before)[-1]
    text, spans = _prose_layout(source)
    requested = anchor.get("value_span_id")
    if not requested and "value" not in result:
        return {}, "正文证据没有选择程序登记的数值位置。"
    selected = [span for span in spans if not requested or span.value_span_id == requested]
    if not selected:
        return {}, "所选数值位置在该出处中不存在。"

    quote_pattern, metric_pattern = _prose_label(anchor["quote"]), _prose_label(metric)
    own_names, other_names = _prose_sample_names(observation, run, samples)
    names = {
        key: name for name in subjects | own_names | other_names if (key := _name(name, case_sensitive=True))
    }
    if subject:
        names[subject_name] = subject
    patterns = {key: _prose_label(name) for key, name in names.items()}
    own_keys = {_name(name, case_sensitive=True) for name in own_names}
    other_keys = {_name(name, case_sensitive=True) for name in other_names}
    entity_keys = {_name(name, case_sensitive=True) for name in entity_labels}
    known_entities = {_name(name, case_sensitive=True) for name in entity_names}
    if subject_name in known_entities and entity_keys and subject_name not in entity_keys:
        return {}, "原句点名的物质与候选物质编号不一致。"
    if entity_keys:
        for name in entity_names:
            if name and name.strip() and (key := _name(name, case_sensitive=True)):
                patterns.setdefault(key, _prose_label(name))
    state_scope = _distinct_prose_state(observation.get("sample_state_id"), run, samples)
    process_durations = _prose_state_durations(observation, run, samples) if state_scope else []
    data_origin = observation.get("data_origin", "")
    measured = (_DIRECT_MEASUREMENT.search(data_origin) or "测量" in data_origin) and not _ESTIMATE.search(data_origin)
    reason = "引文没有覆盖所选原值、单位和限定词。"
    matched = {}
    for span in selected:
        start, end = span.sentence
        for quote in _prose_quotes(quote_pattern, text, start, end):
            if not quote.start() <= span.start < span.end <= quote.end():
                continue
            reason = "所选数值与量名未构成同一报告关系。"
            relation = _scientific_assignment(text, spans, quote, span, anchor, observation, samples, own_names)
            if not relation and subject_name in entity_keys:
                relation = _local_species_assignment(text, quote, span, metric_pattern, patterns[subject_name])
            if relation and entity_labels and subject_name not in entity_keys:
                continue
            if (not relation and metric_mentions and not subject_source
                    and (not entity_labels or any(mentions_reported_subject(metric, name) for name in entity_labels))):
                baselines = samples[observation["sample_state_id"]][1]["baseline_measurements"]
                relation = _parallel_metric_assignment(
                    text, spans, quote, span, anchor, observation, metric_mentions, baselines,
                )
            labels = [relation.label] if relation else list(metric_pattern.finditer(text, quote.start(), quote.end()))
            action = None
            if not labels and requested and not (fit_mentions or result.get("position") or result.get("fit_result")):
                if action := _quantity_action(text, metric, quote, span, observation.get("conditions", {})):
                    labels = [action]
            for label in labels:
                if (not relation and label.end() <= span.start
                        and _unit_key(span.quantity["unit_raw"]) in _DURATION_UNITS | {"次"}
                        and _excluded_action(text, label, span)):
                    continue
                group = [span] if relation or action else _prose_value_group(text, spans, label, span, end)
                comparison_owner = subject_name if relation else None
                if not group and subject:
                    comparison_owner = _prose_comparison_subject(text, spans, quote, label, span, subject_name)
                    if comparison_owner:
                        owner_keys = (
                            {_name(name, case_sensitive=True) for name in entity_labels} if entity_labels else own_keys
                        )
                        if owner_keys and comparison_owner not in owner_keys:
                            reason = "比较中的对象与候选样品或物质编号不一致。"
                            continue
                        group = [span]
                if not group:
                    continue
                reason = "原文中的对象与所选数值无法唯一配对。"
                owner = comparison_owner or _prose_subject(text, label, span, group, patterns, previous_text)
                if own_keys and owner in other_keys - own_keys:
                    reason = "该量值对应另一登记样品，未写入候选样品。"
                    continue
                if owner in known_entities and entity_keys and owner not in entity_keys:
                    reason = "量值紧邻或按次序对应的物质与候选物质不一致。"
                    continue
                statement_start = min(label.start(), span.start)
                clause_start = max(text.rfind(mark, start, statement_start) for mark in ",;") + 1
                clause_start = max(clause_start, start)
                scope = text[clause_start:max(label.end(), span.end)]
                reported_subject = subject
                process_level = False
                subject_source_valid = not invalid_subject_source
                process = _prose_process_matches(text, spans, start, statement_start, process_durations)
                if _contradicts_local_condition(
                    text, spans, start, statement_start, observation, run,
                ):
                    reason = "结果前明示的条件值或单位与所选条件不一致。"
                    continue
                if len(group) > 1:
                    conditions = observation.get("conditions", {})
                    position = group.index(span)
                    pair = _prose_parallel_condition(text, spans, quote, label, conditions)
                    if pair:
                        name, condition, values, parameter = pair
                        reason = "并列条件的数量、单位、次序或所选条件与结果不一致。"
                        if len(values) != len(group) or quote.end() < group[-1].end or not _scalar_condition_matches(
                            name, condition, values, position,
                        ):
                            continue
                        if subject and owner != subject_name:
                            before_metric = text[values[-1].end:label.start()]
                            if (
                                "fit_result" in result
                                and (collective := patterns[subject_name].match(text, parameter.start(), label.start()))
                                and collective.end() >= values[-1].end
                            ):
                                reported_subject = f"{name} = {condition['raw_text']}"
                                owner = subject_name
                            elif _parallel_condition_subject(subject, name, condition, before_metric):
                                if "fit_result" in result:
                                    owner = subject_name
                                else:
                                    reported_subject = None
                            elif re.search(rf"{_prose_label(subject).pattern}\s*的\s*$", before_metric):
                                owner = subject_name
                            elif re.match(rf"{patterns[subject_name].pattern}\s*的", label[0]) and not any(
                                key != subject_name and pattern.search(label[0]) for key, pattern in patterns.items()
                            ):
                                owner = subject_name
                            elif (
                                "fit_result" not in result and not (result.get("entity_id") or observation.get("entity_id"))
                                and owner is None and len(run["sample_state_ids"]) <= 1
                                and _prose_condition_without_subject(
                                    source, text, start, end, before_metric, patterns[subject_name], entity_names,
                                )
                                and all(
                                    key == name or _point_condition_matches(
                                        text, spans, quote, label, group, span, statement_start, key, value,
                                    ) for key, value in conditions.items()
                                )
                            ):
                                reported_subject = None
                                subject_source_valid = True
                    elif subject and _prose_list_assignment(text, quote, group, patterns[subject_name]):
                        owner = subject_name
                    elif not subject:
                        reason = "并列分类条件、共用条件或结果次序无法从原文确认。"
                        if not _prose_categorical_assignment(text, spans, quote, label, conditions, group, position):
                            continue
                    elif owner is None:
                        continue
                elif subject and owner is None:
                    tail = text[max(label.end(), span.end):quote.end()]
                    if _prose_postposed_subject(subject, tail) or (
                        process and any(mentions_reported_subject(name, subject) for name in own_names)
                    ):
                        owner = subject_name
                if not subject_source_valid:
                    reason = "所引对象不在紧邻的原文块中。"
                    continue
                if (reported_subject and owner is None and not state_scope and len(group) == 1
                        and _process_condition_scope(text, spans, start, statement_start, observation, run, samples)
                        and mentions_reported_subject(text, subject)
                        and all(mentions_reported_subject(samples[key][1]["reported_name"], subject)
                                for key in run["sample_state_ids"])):
                    owner = subject_name
                if reported_subject and owner != subject_name:
                    registered = own_keys | other_keys | known_entities
                    if (not fit_mentions or owner not in patterns or len(group) != 1 or subject_source
                            or owner in registered or subject_name in registered
                            or not _same_fit_phrase(
                                text, spans, span, patterns, subject_name, owner, observation, result, fit_mentions,
                            )):
                        continue
                if own_keys and owner not in own_keys and any(
                    mentions_reported_subject(text[start:end], name) for name in other_names
                ):
                    continue
                if state_scope:
                    name, factors = state_scope
                    context = _compact(text[clause_start:label.start()])
                    if process is False:
                        reason = "候选处理时长与所引数值对应的原文条件不一致。"
                        continue
                    if not (
                        mentions_reported_subject(scope, name) or any(factor.search(context) for factor in factors)
                        or process or relation and relation.state_factor and any(
                            factor.fullmatch(_compact(relation.state_factor)) for factor in factors
                        )
                    ):
                        process_level = (len(group) == 1 and owner not in own_keys | other_keys
                                         and _process_condition_scope(
                                             text, spans, start, statement_start, observation, run, samples,
                                         ))
                        if not process_level:
                            reason = "所引分句不能区分同批次的样品状态。"
                            continue
                if measured and (
                    _ESTIMATE.search(scope) or re.search(r"拟合|计算|\b(?:fit|calculated)\b", scope, re.I)
                    or "fit_result" in result or _ESTIMATE.search(run.get("run_type", ""))
                ):
                    reason = "原句报告推算或拟合结果，不能登记为实测值。"
                    continue
                if measured and _STANDARD_LIMIT.search(metric):
                    reason = "标准限值不能登记为实测值。"
                    continue
                quantity = dict(span.quantity)
                if relation and relation.shared_unit:
                    quantity["unit_raw"] = relation.shared_unit
                if len(group) > 1 and not quantity["unit_raw"] and all(
                    item.quantity["unit_raw"] is None for item in group[:-1]
                ):
                    if quote.end() < group[-1].end:
                        reason = "引文没有覆盖顺序列表末尾的共用单位。"
                        continue
                    quantity["unit_raw"] = group[-1].quantity["unit_raw"]
                if reported_temperature_unit(quantity["unit_raw"]) and re.fullmatch(
                    r"(?:weight|mass)[_ ]loss|失重(?:率)?", metric, re.I,
                ):
                    reason = "温度只能作为失重条件，不能作为失重量。"
                    continue
                if position := result.get("position"):
                    if (position.get("value") != quantity.get("value") or not same_reported_unit(
                        position.get("unit", position.get("unit_raw")), quantity["unit_raw"],
                    )):
                        reason = "峰位与原文数值或共用单位不一致。"
                        continue
                if explicit := result.get("value"):
                    reason = "模型填报的原值、单位或限定与原文位置不一致。"
                    raw = _literal_pattern(explicit["raw_text"])
                    if (
                        not raw or not raw.search(_compact(text[quote.start():quote.end()]))
                        or explicit["kind"] != quantity["kind"]
                        or _quantity_numbers(explicit) != _quantity_numbers(quantity)
                        or _unit_key(explicit["unit_raw"]) != _unit_key(quantity["unit_raw"])
                        or (("operator" in explicit or _compact(explicit["raw_text"]) != _compact(quantity["raw_text"]))
                            and _operator_key(explicit.get("operator", "")) != _operator_key(quantity.get("operator", "")))
                        or "uncertainty" in explicit and explicit["uncertainty"] != quantity.get("uncertainty")
                    ):
                        continue
                    for field in ("basis", "range_semantics"):
                        if (literal := explicit.get(field)) and _prose_label(literal).search(
                            text, quote.start(), quote.end(),
                        ):
                            quantity[field] = literal
                matched[span.value_span_id] = quantity, reported_subject, process_level

    if len(matched) != 1:
        return {}, reason if not matched else "引文同时命中多个原文数值位置。"
    value_span_id, (quantity, reported_subject, process_level) = next(iter(matched.items()))
    source_text = {**anchor, "value_span_id": value_span_id}
    if process_level:
        source_text["_submitted_state"] = observation["sample_state_id"]
    if subject != reported_subject:
        if reported_subject:
            source_text["subject"] = reported_subject
        else:
            source_text.pop("subject", None)
        source_text.pop("subject_evidence_id", None)
    name = (
        f"{reported_subject} · {metric}"
        if reported_subject and not _prose_label(reported_subject).search(_number_text(metric)) else metric
    )
    return {"source_text": source_text, "metric_id": name, "value": quantity,
            **({"sample_state_id": None} if process_level else {})}, ""


def _shared_list_unit(text, spans, selected, end):
    """只从同一并列数列中紧接的带单位读数继承单位。"""
    if selected.quantity["kind"] != "scalar" or "operator" in selected.quantity:
        return None
    previous = selected
    for item in spans:
        if item.start < selected.end:
            continue
        if (item.end > end or item.sentence != selected.sentence or item.quantity["kind"] != "scalar"
                or "operator" in item.quantity
                or not _PROSE_CONJUNCTION.fullmatch(text[previous.end:item.start])):
            break
        if unit := item.quantity["unit_raw"]:
            return unit
        previous = item
    return None


def _excluded_action(text, label, span):
    """排除紧邻否定、假设或作为后续操作前提的时长和次数。"""
    before = text[span.sentence[0]:label.start()]
    after = text[span.end:span.sentence[1]]
    return re.search(r"(?:不|未|无须|无需|禁止|建议|假设|若|\bnot|\bnever|\bif)\s*$", before, re.I) or re.match(
        r"\s*(?:后|时|再|然后|之后|before\b|after\b)", after, re.I,
    )


def _quantity_action(text, metric, quote, span, conditions):
    """量名省略次数或时长时，核实动作紧邻原值且单位和限定相符。"""
    match = re.fullmatch(r"(.{2,}?)(次数|总时间|时长|耗时| duration| count)", metric.strip(), re.I)
    if not match or span.quantity["kind"] != "scalar":
        return None
    unit = _unit_key(span.quantity["unit_raw"])
    count = match[2].lower() in {"次数", " count"}
    if unit not in ({"次"} if count else _DURATION_UNITS):
        return None
    if re.match(r"\s*[,、]?\s*(?:或|和|与|及|or\b|and\b)?\s*\d", text[span.end:span.sentence[1]], re.I):
        return None
    action = _prose_label(match[1])
    for label in action.finditer(text, quote.start(), span.start):
        if not re.fullmatch(r"\s*(?:为|达|用时|耗时)?\s*", text[label.end():span.start]):
            continue
        left = max(span.sentence[0], *(text.rfind(mark, span.sentence[0], label.start()) + 1 for mark in ",;"))
        clause = text[left:label.end()]
        if re.search(r"不|未|无须|无需|禁止|每次|分别|建议|假设|若|\b(?:not|never|each|if)\b", clause, re.I):
            continue
        if match[2] == "总时间" and not (
            re.search(r"共计|累计|总计", clause) or any(
                value.get("value") is not None and _unit_key(value.get("unit_raw", value.get("unit")))
                in _DURATION_UNITS | {"a", "年", "月", "周", "yr", "year"}
                and _prose_label(value["raw_text"]).search(text, left, label.start())
                for value in conditions.values()
            )
        ):
            continue
        return label
    return None


def _unpaired_values(text, spans, quote, label, span, observation, result, subject):
    """复核只确认同一对象的两项原值，不为未配对的分别陈述推算具体档位。"""
    if (observation.get("sample_state_id") or observation.get("sample_state_ids")
            or observation.get("series_set_id") or observation.get("entity_id")
            or result.get("entity_id") or result.get("fit_result") or result.get("position")
            or any(observation.get(key) for key in ("temperature", "loading", "pressure"))):
        return False
    pair = [item for item in spans if item.sentence == span.sentence]
    if len(pair) != 2 or not quote.start() <= label.start() < label.end() <= pair[0].start or pair[1].end > quote.end():
        return False
    prefix = text[quote.start():label.end()]
    conditions = observation["conditions"]
    owner = _prose_label(subject)
    adjacent = any(re.fullmatch(r"\s*的?\s*", text[match.end():label.start()])
                   for match in owner.finditer(text, quote.start(), label.start()))
    if (not conditions or not (owner.search(label[0]) or adjacent)
            or re.search(r"并非|不是|可能|假设|预计|或许|分别", prefix)
            or any(value.get("value") is not None or value.get("unit_raw", value.get("unit"))
                   or value.get("kind") == "range"
                   or not re.match(r"不同|various\b", value["raw_text"], re.I)
                   or not _prose_label(value["raw_text"]).search(prefix) for value in conditions.values())):
        return False
    unit = _unit_key(pair[0].quantity["unit_raw"])
    return bool(
        unit and unit == _unit_key(pair[1].quantity["unit_raw"])
        and all(item.quantity["kind"] == "scalar" and "operator" not in item.quantity for item in pair)
        and re.fullmatch(r"\s*分别\s*为\s*", text[label.end():pair[0].start])
        and re.fullmatch(r"\s*或\s*", text[pair[0].end:pair[1].start])
    )


def _same_prose_scope(peer, observation):
    """仅在曲线、样品与实验条件完全一致时共用正文中的并列关系。"""
    return all(peer.get(key) == observation.get(key) for key in (
        "series_set_id", "sample_state_id", "sample_state_ids", "conditions", "temperature", "pressure",
        "loading", "ordered_species_pair", "condition_context", "composition_basis",
    ))


def _parallel_metric_subject(anchor, sample, states, batches):
    """并列量名须有明确的登记主体，泛称还需同一出处唯一指向该状态。"""
    state = states[sample]
    subject = anchor["subject"]
    name = re.sub(r"^本(?:文|研究|工作|试验|实验)(?:中)?(?:所用|采用|使用)?的?\s*", "", subject)
    labels = (state["reported_name"], *state.get("source_aliases", ()))
    if any(mentions_reported_subject(subject, label) for key, item in states.items() if key != sample
           for label in (item["reported_name"], *item.get("source_aliases", ()))):
        return False
    if any(_name(name, case_sensitive=True) == _name(label, case_sensitive=True) for label in labels):
        return True
    owners = {key for key, item in states.items() if anchor["evidence_id"] in item["evidence_ids"]}
    if owners != {sample} or len(_name(name)) < 2:
        return False
    batch = batches[state["sample_batch_id"]]
    return any(mentions_reported_subject(label, name) for label in (*labels, batch["reported_name"]))


def _parallel_metric_assignment(text, spans, quote, span, anchor, observation, mentions, baselines):
    """同一主体的并列指标必须各有候选，且指标、原值与「分别」的次序完整对应。"""
    if len(mentions) < 2 or not _RESPECTIVE.search(quote[0]):
        return None
    subjects = list(_prose_label(anchor["subject"]).finditer(text, quote.start(), span.start))
    if len(subjects) != 1:
        return None
    start = subjects[0].end()
    values = [s for s in spans if s.sentence == span.sentence and s.start >= start and s.end <= quote.end()]
    if span not in values:
        return None
    metrics = defaultdict(set)
    for peer, claim in mentions:
        if _same_prose_scope(peer, observation):
            metrics[claim["value_span_id"]].add(claim["metric"])
    labels = []
    for value in values:
        names = metrics.get(value.value_span_id)
        if not names or len(names) != 1:
            break
        label = _prose_label(next(iter(names))).search(text, start, values[0].start)
        if not label:
            break
        link = text[start:label.start()]
        if not (_PROSE_CONJUNCTION.fullmatch(link) if labels else re.fullmatch(r"\s*的?\s*", link)):
            return None
        labels.append(label)
        start = label.end()
    if len(labels) < 2 or len({_name(label[0], case_sensitive=True) for label in labels}) != len(labels):
        return None
    group = _prose_value_group(text, spans, labels[-1], span, span.sentence[1])
    if group != values[:len(labels)]:
        return None
    unit = span.quantity["unit_raw"]
    if not unit:
        # 同一种物质的含量和选择性可能恰好同值，必须由同一样品同一指标的原格确认单位。
        unit = group[-1].quantity["unit_raw"]
        metric = _name(anchor["metric"], case_sensitive=True)
        matches = [value for name, value in baselines.items() if _name(name, case_sensitive=True) == metric]
        if (not unit or len(matches) != 1 or not same_reported_unit(matches[0]["unit_raw"], unit)
                or _quantity_numbers(matches[0]) != _quantity_numbers(span.quantity)
                or matches[0].get("operator") != span.quantity.get("operator")):
            return None
    return _ReportedAssignment(labels[group.index(span)], unit)


def _same_fit_phrase(text, spans, span, patterns, subject, owner, observation, result, mentions):
    """只承认同句同一处原文、同曲线和相同条件下其他参数引用的完整主体。"""
    start, end = span.sentence
    short = list(patterns[subject].finditer(text, start, end))
    full = list(patterns[owner].finditer(text, start, end))
    if (len(short) != 1 or len(full) != 1 or short[0].start() != full[0].start()
            or short[0].end() >= full[0].end() or full[0].end() > span.start):
        return False
    positions = {s.value_span_id for s in spans if s.sentence == span.sentence}
    entity = result.get("entity_id") or observation.get("entity_id")
    parameter = _name(result["fit_result"]["name"], case_sensitive=True)
    metric = _name(result["source_text"]["metric"], case_sensitive=True)
    matched = False
    for peer, member in mentions:
        anchor = member["source_text"]
        label = _name(anchor["subject"], case_sensitive=True)
        if anchor["value_span_id"] not in positions or label not in (owner, subject):
            continue
        if not _same_prose_scope(peer, observation):
            return False
        if (member.get("entity_id") or peer.get("entity_id")) != entity:
            return False
        if anchor["value_span_id"] == span.value_span_id:
            continue
        if (_name(member["fit_result"]["name"], case_sensitive=True) == parameter
                or _name(anchor["metric"], case_sensitive=True) == metric):
            return False
        if label == owner:
            matched = True
    return matched


def _process_condition_scope(text, spans, start, end, observation, run, samples):
    """同批过程仅在同句有明确的测点条件、没有状态或组别竞争时按实验保留。"""
    ids = run["sample_state_ids"]
    if (observation["observation_type"] != "quantitative_measurement" or len(ids) < 2
            or any(observation.get(key) for key in ("fit_result", "series_set_id", "ordered_species_pair"))
            or len({samples[key][1]["sample_batch_id"] for key in ids}) != 1):
        return False
    prefix = text[start:end]
    if (re.search(r"对照|分别|相比|\b(?:versus|respectively|control)\b", prefix, re.I)
            or any(mentions_reported_subject(prefix, label) for key in ids
                   for label in (samples[key][0], *samples[key][1].get("source_aliases", ())))):
        return False
    anchored = False
    for name, condition in observation["conditions"].items():
        if not isinstance(condition.get("value"), (int, float)):
            continue
        unit = _unit_key(condition.get("unit_raw", condition.get("unit")))
        if not unit and not mentions_reported_subject(prefix, name):
            return False
        candidates = [span for span in spans if start <= span.start < span.end <= end
                      and _unit_key(span.quantity["unit_raw"]) == unit]
        if not candidates:
            return False
        nearest = candidates[-1].quantity
        if (nearest.get("value") != condition["value"] or "operator" in nearest
                or "uncertainty" in nearest or "operator" in condition):
            return False
        anchored |= unit in _DURATION_UNITS or mentions_reported_subject(prefix, name)
    return anchored


def _local_species_assignment(text, quote, span, metric_pattern, species):
    """核对主体在量值后或饱和事件前的短句，限定到紧邻的物质和原文量名。"""
    before, after = text[quote.start():span.start], text[span.end:quote.end()]
    if not span.quantity["unit_raw"]:
        return None
    for label in metric_pattern.finditer(text, quote.start(), quote.end()):
        if (label.end() <= span.start and label[0] in {"吸附", "吸收", "脱附"}
                and not text[label.end():span.start].strip() and re.match(r"\s*" + species.pattern, after)):
            return _ReportedAssignment(label)
        if (label.start() >= span.end and label[0] in {"吸附饱和", "饱和", "穿透"}
                and re.search(species.pattern + r"\s*在\s*$", before)
                and re.fullmatch(r"\s*时(?:达到(?:吸附)?|发生)?\s*", text[span.end:label.start()])):
            return _ReportedAssignment(label)
    return None


def _scientific_assignment(text, spans, quote, span, anchor, observation, samples, own_names):
    """识别原句中可逐项对齐的谱峰、并列量值和整体拟合上限。"""
    subject = anchor.get("subject")
    if not subject:
        return None
    metric = _number_text(anchor["metric"])
    start, end = quote.span()
    before, after = text[start:span.start], text[span.end:end]
    unit = span.quantity["unit_raw"]
    subject_pattern = _prose_label(subject)
    if re.fullmatch(r"correlation coefficients?\s*\(?R2\)?", metric, re.I):
        label = _prose_label(metric).search(text, start, span.start)
        if (label and span.quantity.get("operator") == "≤" and not unit and not own_names
                and re.fullmatch(r"\s+(?:was|were)\s+", text[label.end():span.start])
                and re.match(r"\s*,\s*indicating that\s+" + subject_pattern.pattern, after, re.I)):
            return _ReportedAssignment(label)
    if level := re.fullmatch(r"([A-Z][a-z]?)\s*(\d[spdf]) binding energy", metric):
        levels = list(re.finditer(r"\b([A-Z][a-z]?)\s*(\d[spdf])\s+XPS spectra\b", text[:span.start]))
        label = re.compile(r"\b(?:peaks?|components)\b", re.I).search(text, start, span.start)
        if (label and levels and levels[-1].groups() == level.groups() and unit == "eV"
                and len(_SENTENCE_BREAK.findall(text[levels[-1].end():span.start])) <= 1 and re.match(
                    r"\s*(?:(?:is assigned to|belongs to|indicates the presence of)\s+" + subject_pattern.pattern
                    + r"(?=\s*[,.(;]|$)|\(\s*" + subject_pattern.pattern + r"\s*\))", after,
                )):
            return _ReportedAssignment(label)
    values = [item for item in spans if start <= item.start and item.end <= end]
    if re.fullmatch(r"(?:Raman (?:shift )?)?peak position", metric, re.I):
        label = re.compile(r"\btwo (?:distinct )?peaks at\s*", re.I).search(text, start, span.start)
        peaks = [item for item in values if label and item.start >= label.end()]
        if not label or len(peaks) < 2:
            return None
        left, right = peaks[:2]
        targets = re.findall(r"\b[\w′']+-band\b", text[right.end:end])
        if (label.end() == left.start and span in (left, right) and len(set(targets)) == len(targets) == 2
                and targets[peaks.index(span)] == subject and _PROSE_CONJUNCTION.fullmatch(text[left.end:right.start])
                and re.match(r",?\s*which were (?:mainly )?attributed to\b", text[right.end:end])
                and _RESPECTIVE.search(text[right.end:end]) and same_reported_unit(right.quantity["unit_raw"], "cm⁻¹")
                and (not unit or same_reported_unit(unit, "cm⁻¹"))):
            return _ReportedAssignment(label, right.quantity["unit_raw"])
    if re.fullmatch(r"isosteric heats? of adsorption", metric, re.I):
        label = re.compile(
            r"\bisosteric heats? of ([\w-]+) and ([\w-]+) adsorption on ([\w-]+) (?:were|are) in the range(?: of)?\s+",
            re.I,
        ).search(text, start, span.start)
        ranges = [item for item in values if item.quantity["kind"] == "range"]
        if (label and len(ranges) == 2 and span in ranges and label.end() == ranges[0].start
                and label[1] != label[2] and label[1 + ranges.index(span)] == subject and label[3] in own_names
                and unit and same_reported_unit(unit, ranges[1 - ranges.index(span)].quantity["unit_raw"])
                and _PROSE_CONJUNCTION.fullmatch(text[ranges[0].end:ranges[1].start])
                and re.match(r"\s*,?\s*(?:separately|respectively)\b", text[ranges[-1].end:end])):
            return _ReportedAssignment(label)
    if "correspondingly" in before and subject_pattern.search(before):
        return _paired_series(text, values, start, end, span, metric, observation, samples)
    return None


def _paired_series(text, values, start, end, span, metric, observation, samples):
    """同时核对前置共用比例、后置温度序列和批次登记的同名条件。"""
    parts = re.fullmatch(r"(.+? ratio)(?:\s*\(([\w/]+)\))?", metric, re.I)
    if not parts:
        return None
    symbol = rf"\s+\(?{re.escape(parts[2])}\)?" if parts[2] else ""
    label = re.compile(rf"\b{re.escape(parts[1])}s?{symbol} were correspondingly\s+").search(text, start, span.start)
    separator = re.compile(r"\s+when ([\w ]+) temperatures were\s+").search(text, span.end, end)
    if not label or not separator or not (sample := samples.get(observation.get("sample_state_id"))):
        return None
    group = [item for item in values if label.end() <= item.start < separator.start()]
    temperatures = [item for item in values if item.start >= separator.end()]
    if (len(group) != len(temperatures) or span not in group or len(group) < 2 or group[0].start != label.end()
            or group[-1].end != separator.start() or temperatures[0].start != separator.end()
            or not re.match(r"\s*,?\s*(?:separately|respectively)\b", text[temperatures[-1].end:end])
            or any(item.quantity["unit_raw"] for item in group)
            or any(not _PROSE_CONJUNCTION.fullmatch(text[left.end:right.start])
                   for items in (group, temperatures) for left, right in zip(items, items[1:]))):
        return None
    name = separator[1] + " temperature"
    factors = sample[1]["factor_assignments"]
    shared = re.findall(r"([\w/-]+)\s*=\s*([+-]?\d+(?:\.\d+)?)\b", text[start:label.start()])
    if len(shared) != len(observation["conditions"]) - 1:
        return None
    temperature = None
    for key, value in observation["conditions"].items():
        if key not in factors or value.get("value") is None or factors[key].get("value") != value["value"]:
            return None
        if not same_reported_unit(factors[key].get("unit", factors[key].get("unit_raw")),
                                  value.get("unit", value.get("unit_raw"))):
            return None
        if _name(key.replace("_", " ")) == _name(name):
            if not _scalar_condition_matches(key, value, temperatures, group.index(span)):
                return None
            temperature = factors[key]["raw_text"]
            continue
        variable = re.sub(r"(?:[_ ](?:weight|mass))?[_ ]ratio$", "", key, flags=re.I)
        pairs = [(label, raw) for label, raw in shared if _name(label.replace("/", "_")) == _name(variable)
                 and raw == value["raw_text"] and Decimal(raw) == Decimal(str(value["value"]))]
        if len(pairs) != 1:
            return None
        shared.remove(pairs[0])
    return _ReportedAssignment(label, state_factor=temperature) if temperature and not shared else None


def _contradicts_local_condition(text, spans, start, end, observation, run):
    """逐个核对同句明示变量，多个同名取值继续交给并列关系核对。"""
    start = max(start, text.rfind(";", start, end) + 1)
    preceding = [span for span in spans if start <= span.start < span.end <= end]
    if not preceding:
        return False
    conditions = {**run.get("conditions", {}), **observation.get("conditions", {})}
    for field in ("temperature", "pressure", "loading"):
        if field in observation:
            conditions[field] = observation[field]
    for name, condition in conditions.items():
        if not name.strip() or not isinstance(condition.get("value"), (int, float)) or "operator" in condition:
            continue
        # 一句中可重复报告多个过程测点，不能只因较早的时长也出现在句中就接受错配。
        unit = _unit_key(condition.get("unit_raw", condition.get("unit")))
        if unit in _DURATION_UNITS and name in observation["conditions"]:
            process = re.sub(r"(?:时间|时长|duration|time)$", "", name, flags=re.I).strip()
            if process and process != name:
                pattern = re.compile(_prose_label(process).pattern + r"\s*(?:为|持续|for\b|at\b)?\s*$", re.I)
                times = [span for span in preceding if _unit_key(span.quantity["unit_raw"]) == unit
                         and pattern.search(text, start, span.start)]
                if times:
                    point = times[-1]
                    tail = text[point.end:end]
                    if (point.quantity["kind"] == "scalar" and point.quantity["value"] != condition["value"]
                            and not re.match(r"\s*(?:[,、/]|and\b|和|及)\s*[+−-]?\d", tail, re.I)
                            and (len(times) > 1 or re.fullmatch(r"\s*(?:后|时|later\b)?\s*[,，]?\s*", tail, re.I))):
                        return True
        labels = list(_prose_label(name).finditer(text, start, end))
        if len(labels) != 1:
            continue
        label = labels[0]
        for candidate in preceding:
            if candidate.start < label.end():
                continue
            if not re.fullmatch(r"\s*(?:为|是|=|:|of|was|is|at)?\s*", text[label.end():candidate.start], re.I):
                break
            if re.match(r"\s*(?:[,、/]|and\b|和|及)\s*[+−-]?\d", text[candidate.end:end], re.I):
                break
            q = candidate.quantity
            if q["kind"] != "scalar" or "operator" in q or "uncertainty" in q:
                break
            unit = condition.get("unit_raw", condition.get("unit"))
            if q["value"] != condition["value"] or unit and q["unit_raw"] and not same_reported_unit(unit, q["unit_raw"]):
                return True
            break
    point = preceding[-1]
    if point.quantity["kind"] != "scalar" or {"operator", "uncertainty"} & point.quantity.keys():
        return False
    prefix, suffix = text[start:point.start], text[point.end:end]
    before = r"(?:^|[,;，]|\b(?:at|with|when)\s+|在|当|于)\s*(?:a\s+|the\s+)?"
    after = r"\s*(?:的条件下|条件下|时|下)?\s*[,，]?\s*(?:the\s+)?"
    label_first = re.fullmatch(after, suffix, re.I)
    value_first = re.search(before + "$", prefix, re.I)
    if not label_first and not value_first:
        return False
    aliases = {"temperature": ("温度", "temperature"), "pressure": ("压力", "pressure"), "loading": ("负载量", "loading")}
    conditions = {}
    for owner in (run, observation):
        for name, condition in owner.get("conditions", {}).items():
            labels = next((labels for labels in aliases.values() if name.casefold() in labels), (name,))
            conditions.update(dict.fromkeys(labels, condition))
        for field, labels in aliases.items():
            if field in owner:
                conditions.update(dict.fromkeys(labels, owner[field]))
    for name, condition in conditions.items():
        if not name.strip() or condition.get("value") is None or "operator" in condition:
            continue
        if (name in {"temperature", "pressure"} and isinstance(condition["value"], (int, float))
                and value_first and re.match(r"\s*(?:的)?(?:压力)?条件下", suffix)
                and point.quantity["unit_raw"] and same_reported_unit(
                    point.quantity["unit_raw"], condition.get("unit_raw", condition.get("unit")),
                ) and condition["value"] != point.quantity["value"]):
            return True
        label = _prose_label(name).pattern
        if name not in aliases:
            label = f"(?-i:{label})"
        if (label_first and re.search(before + label + r"\s*(?:为|是|=|:|of\b|was\b|is\b)?\s*$", prefix, re.I)
                or value_first and re.fullmatch(r"\s*的?\s*" + label + after, suffix, re.I)):
            reported_unit = point.quantity["unit_raw"]
            chosen_unit = condition.get("unit_raw", condition.get("unit"))
            declared = condition["value"]
            if isinstance(declared, str):
                literal = _number_text(declared).strip()
                number = _NUMBER.match(literal)
                if not number:
                    continue
                suffix_unit = literal[number.end():].strip()
                if suffix_unit and not is_reported_unit(suffix_unit):
                    continue
                chosen_unit = chosen_unit or suffix_unit
                try:
                    declared = _decimal(number[0])
                except InvalidOperation:
                    continue
            return Decimal(str(point.quantity["value"])) != Decimal(str(declared)) or bool(
                reported_unit and chosen_unit and not same_reported_unit(reported_unit, chosen_unit)
            )
    return False


def _prose_quotes(pattern, text, start, end):
    """在同一句中定位引文，允许引文包含原文的句末标点。"""
    delimiter = _SENTENCE_BREAK.match(text, end)
    return pattern.finditer(text, start, delimiter.end() if delimiter else end)


def _prose_condition_without_subject(source, text, start, end, tail, subject_pattern, entity_names) -> bool:
    """只在并列数量关系自足、且不涉及明确的其他物质时省略无据的对象。"""
    if subject_pattern.search(text, start, end) or any(
        mentions_reported_subject(text[start:end], name) for name in entity_names
    ):
        return False
    if re.fullmatch(r"\s*的\s*", tail):
        return True
    noun = re.fullmatch(r"\s*的\s*([^,;的]+?)\s*(?:对应|得到)\s*的\s*", tail)
    return bool(
        noun and _prose_label(noun[1]).search(_number_text(source.get("section", ""))) and subject_pattern.search(text)
    )


def _prose_postposed_subject(subject, tail) -> bool:
    """从值后的明确归属句核对完整对象，允许名称与描述间的「的」。"""
    if re.match(rf"\s*(?:为|是|属于)\s*{_prose_label(subject).pattern}\s*的", tail):
        return True
    name, separator, description = subject.rpartition(" ")
    return bool(
        separator and name and re.fullmatch(r"[\u3400-\u9fff]+", description)
        and re.fullmatch(rf"\s*(?:为|是|属于)\s*{_prose_label(f'{name}的{description}').pattern}\s*", tail)
    )


def _prose_value_group(text, spans, label, selected, sentence_end) -> list[_ProseValue]:
    """从量名紧邻处读取单个值或受「分别」约束的有序列表。"""
    if selected.end <= label.start():
        link = text[selected.end:label.start()]
        if selected.quantity["unit_raw"] and re.fullmatch(r"\s*(?:的\s*)?", link):
            return [selected]
        if ("峰" in label[0] and re.fullmatch(r"\s*处(?:的)?\s*", link)
                and _unit_key(selected.quantity["unit_raw"]) in {"cm-1", "eV"}):
            return [selected]
        return []
    values = [span for span in spans if span.sentence == selected.sentence and span.start >= label.end()]
    if not values:
        return []
    prefix = text[label.end():values[0].start]
    if (selected is values[0] and selected.quantity.get("operator") in {"<", ">", "≤", "≥"}
            and re.fullmatch(r"\s*(?:值\s*)?(?:全都|均|都)\s*", prefix)):
        return [selected]
    if not _PROSE_QUANTITY_LINK.fullmatch(prefix) or (
        _PROSE_RANGE_LINK.search(prefix) and selected.quantity["kind"] != "range"
    ):
        return []
    group = values[:1]
    for item in values[1:]:
        if not _PROSE_CONJUNCTION.fullmatch(text[group[-1].end:item.start]):
            break
        group.append(item)
    suffix = text[group[-1].end:sentence_end]
    if _RESPECTIVE.search(prefix) or re.match(r"\s*[,、]?\s*respectively\b", suffix, re.I):
        if re.match(r"\s*[,、]?\s*(?:或|or\b)\s*(?=[+-]?\d)", suffix, re.I):
            return []
        return group if len(group) > 1 and selected in group else []
    return [selected] if selected is group[0] else []


def _prose_comparison_subject(text, spans, quote, label, selected, subject):
    """核对同一句中分别点明对象且单位一致的两个比较值。"""
    values = [span for span in spans if span.sentence == selected.sentence and label.end() <= span.start < quote.end()]
    if len(values) < 2 or selected not in values[:2]:
        return None
    left, right = values[:2]
    first = re.fullmatch(r"\s*(?:of|for)\s+([^,;()]+?)\s+(?:is|are|was|were)\s*", text[label.end():left.start], re.I)
    second = re.fullmatch(
        r"\s*,?\s*(higher|lower)\s+than\s+that\s+of\s+([^,;()]+?)\s*\(\s*",
        text[left.end:right.start], re.I,
    )
    closing = re.match(r"\s*\)", text[right.end:quote.end()])
    if not first or not second or not closing:
        return None
    tail = text[right.end + closing.end():selected.sentence[1]]
    if re.match(r"\s*(?:\[\s*\d|\\cite\w*\{|\([^)]*\b(?:19|20)\d{2}\b)", tail):
        return None
    lvalue, rvalue = left.quantity, right.quantity
    if (
        lvalue["kind"] != "scalar" or rvalue["kind"] != "scalar"
        or not same_reported_unit(lvalue["unit_raw"], rvalue["unit_raw"])
        or not (lvalue["value"] > rvalue["value"] if second[1].casefold() == "higher"
                else lvalue["value"] < rvalue["value"])
    ):
        return None
    owners = [_name(name, case_sensitive=True) for name in (first[1], second[2])]
    return subject if owners[0] != owners[1] and owners[values.index(selected)] == subject else None


def _prose_parallel_condition(text, spans, quote, label, conditions) -> tuple[str, dict, list[_ProseValue], re.Match] | None:
    """读取通过条件名称和时序或对应关系连接到结果的并列数量。"""
    candidates = []
    for name, condition in conditions.items():
        if not name.strip() or type(condition.get("value")) not in (int, float):
            continue
        prefix = _scalar_condition_prefix(name, condition)
        parameter_pattern = _prose_label(prefix["label"] if prefix else name)
        for parameter in parameter_pattern.finditer(text, quote.start(), label.start()):
            values = [item for item in spans if parameter.end() <= item.start < item.end <= label.start()]
            if len(values) < 2:
                continue
            lead = text[parameter.end():values[0].start]
            tail = text[values[-1].end:label.start()]
            connectors = [text[left.end:right.start] for left, right in zip(values, values[1:])]
            if prefix and re.fullmatch(r"\s*(?:[=:]\s*)?", lead) and re.fullmatch(r"\s*的\s*", tail):
                if all((marker := re.search(rf"{parameter_pattern.pattern}\s*(?:[=:]\s*)?$", connector))
                       and _PROSE_CONJUNCTION.fullmatch(connector[:marker.start()]) for connector in connectors):
                    candidates.append((name, condition, values, parameter))
                continue
            if not re.fullmatch(r"\s*(?:分别\s*)?(?:为|=|:)\s*", lead) or any(
                not _PROSE_CONJUNCTION.fullmatch(connector) for connector in connectors
            ):
                continue
            if not re.fullmatch(
                r"\s*(?:时\s*,?\s*(?:[^,;的]+的)?|的[^,;]*(?:对应|得到)\s*的)\s*",
                tail,
            ):
                continue
            if not _RESPECTIVE.search(text, quote.start(), parameter.start()):
                candidates.append((name, condition, values, parameter))
    return candidates[0] if len(candidates) == 1 else None


def _scalar_condition_prefix(name, condition) -> re.Match | None:
    """读取无单位条件自身报告的量名，允许字段名补充初始限定。"""
    if condition.get("unit_raw", condition.get("unit")):
        return None
    match = re.match(
        r"(?P<label>[^\W\d_]+(?:[ _-][^\W\d_]+)*)(?:\s*[=:]\s*|\s+)(?=[+-]?(?:\d|\.\d))",
        _number_text(condition["raw_text"]),
    )
    if not match:
        return None
    label = _name(match["label"], case_sensitive=True)
    return match if _name(name, case_sensitive=True) in {label, f"初始{label}", f"initial{label}"} else None


def _scalar_condition_matches(name, condition, values, position) -> bool:
    """按并列位置核对精确标量，省略的单位由末项明确给出。"""
    unit = _unit_key(condition.get("unit_raw", condition.get("unit")))
    groups = [item.quantity for item in values]
    if any(
        item["kind"] != "scalar" or "operator" in item or "uncertainty" in item
        or (item["unit_raw"] and _unit_key(item["unit_raw"]) != unit) for item in groups
    ) or _unit_key(groups[-1]["unit_raw"]) != unit:
        return False
    raw = _number_text(condition["raw_text"])
    if prefix := _scalar_condition_prefix(name, condition):
        raw = raw[prefix.end():]
    if "operator" in condition or not _NUMBER.match(raw):
        return False
    raw_numbers, raw_unit = _numeric_cell(raw)
    expected = Decimal(str(condition["value"]))
    numbers = [Decimal(str(item["value"])) for item in groups]
    return (
        numbers[position] == expected and raw_numbers == (expected,) and _unit_key(raw_unit) in {"", unit}
        and len(set(numbers)) == len(numbers)
    )


def _parallel_condition_subject(subject, name, condition, before_metric) -> bool:
    """确认组合主体只复述已核实的条件和原文对象。"""
    text = _number_text(subject)
    match = re.fullmatch(rf"{_prose_label(name).pattern}\s*(?:为|=|:)\s*(.+?)(?:\s*的\s*(.+))?", text)
    if not match:
        return False
    numbers, unit = _numeric_cell(match[1])
    return (
        numbers == (Decimal(str(condition["value"])),)
        and _unit_key(unit) == _unit_key(condition.get("unit_raw", condition.get("unit")))
        and (not match[2] or bool(re.match(rf"\s*的\s*{_prose_label(match[2]).pattern}", before_metric)))
    )


def _prose_list_assignment(text, quote, group, subject) -> bool:
    """确认整个数值列表在原句中明确归属于同一主体。"""
    tail = text[group[-1].end:group[-1].sentence[1]]
    assignment = re.match(rf"\s*对应(?:的)?(?:是|为)\s*{subject.pattern}\s*的\s*([^,;]+)", tail)
    return bool(
        assignment and group[-1].end + assignment.end() <= quote.end()
        and not _PROSE_CONJUNCTION.search(assignment[1])
    )


def _prose_categorical_assignment(text, spans, quote, label, conditions, group, position) -> bool:
    """核对引文中明确列举的类别、顺序和共用条件。"""
    if not conditions or quote.end() < group[-1].end or not (
        _RESPECTIVE.search(text, label.end(), group[0].start)
        or re.match(r"\s*[,、]?\s*respectively\b", text[group[-1].end:quote.end()], re.I)
    ):
        return False

    before_quote = text[group[0].sentence[0]:quote.start()].rstrip()
    if before_quote and not before_quote.endswith((",", ";")):
        return False
    lead = text[quote.start():label.start()]
    clause = re.fullmatch(
        r"\s*(?P<listing>[^;]+?)\s*(?:条件下|后|时)\s*(?:,\s*|$)"
        r"(?:(?P<shared>[^,;]+?)\s*(?:条件下|时)\s*,\s*)?(?P<owner>[^,;的]+的)?\s*",
        lead,
    )
    possessive = not clause or bool(_PROSE_CONJUNCTION.search(clause["owner"] or ""))
    if possessive:
        clause = re.fullmatch(r"\s*(?P<shared>[^,;]+?)\s*时\s*,\s*(?P<listing>[^;]+?)\s*的\s*", lead)
        if not clause or not _PROSE_CONJUNCTION.search(clause["listing"]):
            return False
    if clause["shared"] and (
        _PROSE_CONJUNCTION.search(clause["shared"]) or re.search(r"或|\bor\b", clause["shared"], re.I)
    ):
        return False

    assignments = []
    for name, condition in conditions.items():
        value = condition.get("value")
        if not isinstance(value, str) or condition.get("unit_raw", condition.get("unit")):
            continue
        literal = _prose_label(value)
        if not value.strip() or not literal.fullmatch(_number_text(condition["raw_text"])):
            continue
        # 条件名可来自原文量名或引出该列表的原文动作。
        listing = re.match(
            rf"\s*(?:在\s*)?{_prose_label(name).pattern}\s*(?:分别\s*)?(?:(?:为|是|=|:)\s*)?",
            clause["listing"],
        )
        if not listing and not possessive:
            continue
        members = _PROSE_CONJUNCTION.split(clause["listing"][listing.end() if listing else 0:].strip())
        if len(members) != len(group) or len({re.sub(r"\s+", "", item) for item in members}) != len(members):
            continue
        if any(
            not re.fullmatch(r"[\w.+-]+(?:\s+[\w.+-]+)*", item) or re.search(r"或|等$|\b(?:or|etc)\b", item, re.I)
            for item in members
        ):
            continue
        if not listing:
            conjunction = f"(?:{_PROSE_CONJUNCTION.pattern})"
            joined = conjunction.join(_prose_label(member).pattern for member in members)
            if not re.search(
                rf"(?:^|[,;])\s*(?:加入了?|以)\s*{joined}\s*(?:分别\s*)?作(?:为)?\s*[^,;]*?的\s*"
                rf"{_prose_label(name).pattern}\s*(?:后|时)?\s*(?:[,;]|$)",
                before_quote,
            ):
                continue
        positions = [index for index, item in enumerate(members) if literal.fullmatch(item)]
        if len(positions) != 1:
            continue
        shared = [(key, item) for key, item in conditions.items() if key != name]
        if possessive and (len(shared) != 1 or type(shared[0][1].get("value")) not in (int, float)):
            continue
        if shared and (
            len(shared) != 1 or not clause["shared"] or not _prose_shared_condition(
                text, spans, quote.start() + clause.start("shared"), quote.start() + clause.end("shared"), *shared[0],
            )
        ):
            continue
        assignments.append(positions[0])
    return assignments == [position]


def _prose_shared_condition(text, spans, start, end, name, condition) -> bool:
    """确认并列结果共用的条件值及其原文关系。"""
    value = condition.get("value")
    parameter = rf"\s*(?:在\s*)?{_prose_label(name).pattern}\s*(?:为|是|=|:)\s*"
    if isinstance(value, str) and not condition.get("unit_raw", condition.get("unit")):
        literal = _prose_label(value)
        return bool(
            value.strip() and literal.fullmatch(_number_text(condition["raw_text"]))
            and re.fullmatch(rf"{parameter}{literal.pattern}\s*", text[start:end])
        )
    values = [item for item in spans if start <= item.start < item.end <= end]
    if type(value) not in (int, float) or len(values) != 1 or not _scalar_condition_matches(name, condition, values, 0):
        return False
    span = values[0]
    lead = text[start:span.start]
    duration = re.fullmatch(r"(.*?)(?:时间|时长|历时|\b(?:time|duration))", name.strip(), re.I)
    return not text[span.end:end].strip() and bool(
        re.fullmatch(parameter, lead)
        or (
            _unit_key(span.quantity["unit_raw"]) in _DURATION_UNITS
            and duration
            and (not duration[1].strip() or mentions_reported_subject(lead, duration[1].strip()))
            and (not lead.strip() or re.search(r"(?:进行到|持续|历时)\s*$", lead))
        )
    )


def _point_condition_matches(text, spans, quote, label, group, selected, end, name, condition):
    """确认条件在所选值之前明示，或由同句两组列表明确对应。"""
    option = {name: condition}
    position = group.index(selected)
    if len(group) > 1:
        if pair := _prose_parallel_condition(text, spans, quote, label, option):
            return len(pair[2]) == len(group) and _scalar_condition_matches(name, condition, pair[2], position)
        if _prose_categorical_assignment(text, spans, quote, label, option, group, position):
            return True
    start = selected.sentence[0]
    matches = list(_prose_label(name).finditer(text, start, end))
    if len(matches) != 1:
        return False
    parameter = matches[0]
    left = text[start:parameter.start()]
    if re.search(r"[\u3400-\u9fff]$", left) and not left.endswith(("在", "于", "当", "其")):
        return False
    boundary = re.search(r"[,;]|$", text[parameter.end():end])
    stop = parameter.end() + boundary.start()
    candidate = re.sub(r"\s*(?:的条件下|条件下|时)\s*$", "", text[parameter.start():stop])
    return _prose_shared_condition(text, spans, parameter.start(), parameter.start() + len(candidate), name, condition)


def _prose_subject(text, label, span, group, patterns, previous_text) -> str | None:
    """核对明确主体、相邻句承接和并列主体的原文次序。"""
    start, end = span.sentence
    mentions = sorted(
        ((match.start(), match.end(), name) for name, pattern in patterns.items()
         for match in pattern.finditer(text, start, label.end())),
        key=lambda item: (item[1], -item[0]),
    )
    # 同一字面位置优先用完整的主体名称。
    mentions = [item for item in mentions if not any(
        other != item and other[0] <= item[0] and other[1] >= item[1] for other in mentions
    )]
    if len(group) > 1:
        if not mentions:
            return None
        owners = mentions[-1:]
        for previous in reversed(mentions[:-1]):
            if not _PROSE_CONJUNCTION.fullmatch(text[previous[1]:owners[0][0]]):
                break
            owners.insert(0, previous)
        if len(owners) == len(group) and len({name for _, _, name in owners}) == len(group):
            return owners[group.index(span)][2]
        return None
    if mentions:
        if len(mentions) > 1 and _PROSE_CONJUNCTION.fullmatch(text[mentions[-2][1]:mentions[-1][0]]):
            return None
        return mentions[-1][2]
    if any(pattern.search(text, label.end(), end) for pattern in patterns.values()):
        return None
    breaks = list(_SENTENCE_BREAK.finditer(text, 0, start))
    if breaks:
        previous_start = breaks[-2].end() if len(breaks) > 1 else 0
        previous_text = text[previous_start:breaks[-1].start()]
    preceding = [name for name, pattern in patterns.items() if pattern.search(previous_text)]
    return preceding[0] if len(preceding) == 1 else None


def _prose_layout(source: dict) -> tuple[str, list[_ProseValue]]:
    """扫描可见正文并将字符位置映射回同一份冻结原文。"""
    if source["origin"] != "text":
        return "", []
    original = source["quote"]
    pieces, offsets = [], []
    for match in re.finditer(rf"{_SOURCE_MARKUP.pattern}|[\s\S]", original):
        part = match[0]
        if len(part) > 1 and part.startswith("<"):
            continue
        normal = unicodedata.normalize("NFKC", html.unescape(part)).replace("−", "-")
        pieces.append(normal)
        offsets.extend([(match.start(), match.end())] * len(normal))
    text = "".join(pieces)
    values = []
    delimiters = [*(match.span() for match in _SENTENCE_BREAK.finditer(text)), (len(text), len(text))]
    sentence_start = 0
    for sentence_end, next_sentence in delimiters:
        cursor = sentence_start
        while first := _NUMBER.search(text, cursor, sentence_end):
            operator = _PROSE_OPERATOR.search(text, cursor, first.start())
            start = operator.start() if operator else first.start()
            last = first
            separator = _PROSE_RANGE.match(text, first.end(), sentence_end)
            parenthesized = _PAREN_UNCERTAINTY.match(text, first.end(), sentence_end)
            quantity_end = first.end()
            if separator and (second := _NUMBER.match(text, separator.end(), sentence_end)):
                last = second
                quantity_end = second.end()
            elif parenthesized and (second := _NUMBER.match(text, parenthesized.end(), sentence_end)):
                if closing := re.match(r"\s*\)", text[second.end():sentence_end]):
                    last = second
                    quantity_end = second.end() + closing.end()
            unit_start = quantity_end + int(text[quantity_end:quantity_end + 1] == "$")
            unit = _PROSE_UNIT.match(text, unit_start, sentence_end)
            unit_end = unit.end() if unit else quantity_end
            # 紧凑区间的横线也可能被读作单位负幂。仅在右端重复完整单位时重新分界。
            if last is first and unit and not operator:
                for dash in re.finditer(r"-(?=\d)", text[unit_start:unit_end]):
                    boundary = unit_start + dash.start()
                    prefix = _PROSE_UNIT.fullmatch(text, unit_start, boundary)
                    right = _NUMBER.match(text, boundary + 1, sentence_end)
                    if (prefix and right and (suffix_unit := _PROSE_UNIT.match(text, right.end(), sentence_end))
                            and _unit_key(prefix[0]) == _unit_key(suffix_unit[0])):
                        unit, unit_end = prefix, boundary
                        break
            # 双端都带单位时，只有单位相同、边界完整且有序才合为一个原文位置。
            if (last is first and unit and not operator
                    and (link := _PROSE_RANGE.match(text, unit_end, sentence_end))
                    and link["separator"] not in ("±", r"\pm")
                    and (second := _NUMBER.match(text, link.end(), sentence_end))
                    and (right_unit := _PROSE_UNIT.match(text, second.end(), sentence_end))
                    and _unit_key(unit[0]) == _unit_key(right_unit[0])
                    and not re.match(r"[A-Za-z0-9_]|[./·⋅^]\w|\s*[/·⋅^%‰]", text[right_unit.end():sentence_end])):
                try:
                    if _decimal(first[0]) <= _decimal(second[0]):
                        last, separator, unit_end = second, link, right_unit.end()
                        unit = right_unit
                except InvalidOperation:
                    pass
            trailing = _TRAILING_OPERATOR.match(text, unit_end, sentence_end)
            end = trailing.end() if trailing else unit_end
            cursor = end
            suffix = text[end:sentence_end]
            if re.match(r"[A-Za-z0-9_]|[./·⋅^]\w|\s*[/·⋅^%‰]|\s*\([A-Za-z]+\s*[/·⋅^]", suffix):
                continue
            try:
                left, right = _decimal(first[0]), _decimal(last[0])
            except InvalidOperation:
                continue
            if not all(math.isfinite(float(number)) for number in (left, right)):
                continue
            raw_start, raw_end = offsets[start][0], offsets[end - 1][1]
            if closing := re.match(r"(?:</(?:sup|sub)>)+", original[raw_end:], re.I):
                raw_end += closing.end()
            unit_raw = None
            if unit:
                raw_unit_end = offsets[unit_end - 1][1]
                closing_unit = re.match(r"(?:</(?:sup|sub)>)+", original[raw_unit_end:], re.I)
                if closing_unit:
                    raw_unit_end += closing_unit.end()
                unit_raw = original[offsets[unit.start()][0]:raw_unit_end].strip()
            quantity = {"raw_text": original[raw_start:raw_end], "unit_raw": unit_raw}
            if last is first or parenthesized or separator["separator"] in ("±", r"\pm"):
                quantity.update(kind="scalar", value=int(left) if left == int(left) else float(left))
                if last is not first:
                    if right < 0:
                        continue
                    quantity["uncertainty"] = float(right)
            else:
                if left > right:
                    continue
                quantity.update(kind="range", minimum=float(left), maximum=float(right))
            if operator or trailing:
                prefix_key = _operator_key(operator["operator"]) if operator else ""
                suffix_key = _operator_key(trailing[0].strip()) if trailing else ""
                if prefix_key and suffix_key and prefix_key != suffix_key:
                    continue
                quantity["operator"] = prefix_key or suffix_key
            raw_sentence = original[offsets[sentence_start][0]:offsets[sentence_end - 1][1]]
            values.append(_ProseValue(
                f"v{len(values) + 1}", start, end, (sentence_start, sentence_end),
                raw_start, raw_end, raw_sentence, quantity,
            ))
        sentence_start = next_sentence
    return text, values


def _distinct_prose_state(sample_id, run, samples) -> tuple[str, list[re.Pattern]] | None:
    """提取同批次状态需要在数值分句直接出现的区别信息。"""
    if not sample_id:
        return None
    name, sample = samples[sample_id]
    competitors = [samples[ref] for ref in run["sample_state_ids"]
                   if ref != sample_id and samples[ref][1]["sample_batch_id"] == sample["sample_batch_id"]]
    if not competitors:
        return None
    if _name(name) in {_name(sample["reported_name"]), *(_name(label) for label, _ in competitors)}:
        name = ""
    factors = []
    for key, factor in sample.get("state_factors", {}).items():
        raw = _compact(factor["raw_text"])
        pattern = _literal_pattern(factor["raw_text"])
        if pattern and all(
            raw != _compact(other.get("factor_assignments", {}).get(key, {}).get("raw_text", ""))
            for _, other in competitors
        ):
            factors.append(pattern)
    return name, factors


def _prose_state_durations(observation, run, samples):
    """取能区别同批次前后状态的已报告工序和时长。"""
    sample_id = observation["sample_state_id"]
    label, sample = samples[sample_id]
    peers = [ref for ref in run["sample_state_ids"]
             if ref != sample_id and samples[ref][1]["sample_batch_id"] == sample["sample_batch_id"]]
    if not set(sample["parent_state_ids"]).intersection(peers):
        return []
    expected = []
    for name, value in observation["conditions"].items():
        match = re.fullmatch(r"(.+?)(?:\s*(?:时间|时长|历时)|\s+(?:time|duration))", name, re.I)
        if match is None or type(value.get("value")) not in (int, float):
            continue
        operation = match[1].strip()
        unit = _unit_key(value.get("unit_raw", value.get("unit")))
        if not operation or unit not in _DURATION_UNITS or "operator" in value:
            continue
        names = [operation]
        if re.fullmatch(r"[A-Za-z]{4,}ation", operation):
            names.extend(operation[:-3] + suffix for suffix in ("e", "ed", "ing"))
        own = (f'{label} {sample["state"]}', run["method"])
        if not all(any(mentions_reported_subject(text, term) for term in names) for text in own):
            continue
        if any(mentions_reported_subject(f'{samples[ref][0]} {samples[ref][1]["state"]}', term)
               for ref in peers for term in names):
            continue
        literals = "|".join(_prose_label(term).pattern for term in (name, *names))
        phrase = re.compile(rf"(?:{literals})\s*(?:为|[:=：]|is\b|of\b|for\b)?\s*$", re.I)
        token = "(?:" + "|".join(re.escape(term) for term in names) + ")"
        before = re.compile(
            rf"{token}前|(?:未经|未进行|未|无)\s*{token}|\b(?:before|prior to|without)\s+{token}\b", re.I,
        )
        expected.append((phrase, before, value["value"], unit))
    return expected


def _prose_process_matches(text, spans, start, stop, durations) -> bool | None:
    """从同句的最近工序取值核对后序状态，跳过处理前或多重归属。"""
    if len(durations) != 1:
        return None
    phrase, before, value, unit = durations[0]
    for item in reversed(spans):
        if not start <= item.start < item.end <= stop:
            continue
        quantity = item.quantity
        actual_unit = _unit_key(quantity["unit_raw"])
        if actual_unit not in _DURATION_UNITS:
            continue
        time_scope = text[item.end:stop]
        if not phrase.search(text, start, item.start):
            carried = re.match(r"\s*(?:后|时|later\b)", time_scope, re.I) and any(
                start <= prior.start < prior.end <= item.start and _unit_key(prior.quantity["unit_raw"]) == actual_unit
                and phrase.search(text, start, prior.start) for prior in spans
            )
            if not carried:
                return None
        return (
            actual_unit == unit and quantity["kind"] == "scalar" and "operator" not in quantity
            and quantity["value"] == value
            and not before.search(text, start, stop) and not re.match(r"\s*前|\s*(?:before|prior to)\b", time_scope, re.I)
        )
    return None


def _fit_series_conflicts(subject, observation, run, series_by_id, subjects) -> bool:
    """对比同一实验同类曲线的明确目标，避免拟合结果挂到另一目标。"""
    series = series_by_id.get(observation.get("series_set_id"))
    if not subject or not series:
        return False
    label = _prose_label(subject)
    selected = _fit_series_labels(series, observation)
    if any(label.search(text) for text in selected):
        return False
    for candidate in subjects:
        if _name(candidate, case_sensitive=True) != _name(subject, case_sensitive=True) and any(
            _prose_label(candidate).search(text) for text in selected
        ):
            return True
    for series_id in run["series_set_ids"]:
        if series_id not in series_by_id or series_id == series["series_set_id"]:
            continue
        alternatives = _fit_series_labels(series_by_id[series_id], observation)
        if selected[2] and label.fullmatch(alternatives[2]):
            return True
        for actual, alternate in zip(selected[:2], alternatives[:2], strict=True):
            if match := label.search(alternate):
                prefix, suffix = alternate[:match.start()], alternate[match.end():]
                if prefix and suffix and actual.startswith(prefix) and actual.endswith(suffix):
                    return True
    return False


def _fit_series_labels(series: dict, observation: dict) -> tuple[str, str, str]:
    """读取同时描述拟合曲线及拟合目标的标签。"""
    members = [
        member["label"] for member in series["series_members"] if member.get("label") and all(
            observation.get(field) is None or member[field] == observation[field]
            for field in ("sample_state_id", "entity_id")
        )
    ]
    member = members[0] if len(members) == 1 else ""
    return _number_text(series["series_kind"]), _number_text(series["y"]["quantity"] or ""), _number_text(member)


def _table_result_matches(result, observation, run, samples, rows, row_index, column) -> bool:
    """仅在锚定行列验证指标、值、单位及显式归属。"""
    header, row = rows[0], rows[row_index]
    value, metric = result.get("value", {}), result["metric_id"]
    unit, cell = value.get("unit_raw"), row[column]
    headings = [_name(title) for title in header]
    metric_fields = [index for index, title in enumerate(headings) if title in _METRIC_COLUMNS]
    row_metric = next((row[index] for index in (metric_fields or [0]) if index != column
                       and _heading_matches(row[index], metric, unit)), None)
    basis = value.get("basis")
    by_column = _heading_matches(header[column], metric, unit)
    by_row = row_metric is not None and (
        headings[column] in _VALUE_COLUMNS or (basis and _heading_matches(header[column], basis, unit))
    )
    sample_id = observation.get("sample_state_id")
    names, batch = samples.get(sample_id, ("", {}))
    own_labels = {_name(name) for name in (names, batch.get("reported_name", ""), *batch.get("source_aliases", ()))
                  if name}
    by_sample_column = row_metric is not None and _name(header[column]) in own_labels
    reviewed = result.get("_review", {}).get("_reviewed")
    if not reviewed and not (by_column or by_row or by_sample_column):
        return False
    if not reviewed and basis and row_metric is not None and not by_column and not by_sample_column:
        if not _heading_matches(header[column], basis, unit):
            return False

    unit_labels = [row[index] for index, title in enumerate(headings) if title in {"单位", "unit", "units"}]
    unit_labels.extend(_heading_units(header[column], metric if by_column else basis or header[column], unit))
    if reviewed and not by_column:
        heading = _number_text(header[column])
        if bracket := re.search(r"\(([^()]+)\)\s*$", heading):
            if is_reported_unit(bracket[1]) or same_reported_unit(bracket[1], unit):
                unit_labels.append(bracket[1])
        elif heading.endswith("%"):
            unit_labels.append("%")
    if row_metric is not None:
        unit_labels.extend(_heading_units(row_metric, metric, unit))
    if value and not _table_value_matches(value, cell, unit_labels, exact_raw=True):
        return False
    if not value and _compact(result["result"]) != _compact(cell):
        return False
    if reviewed:
        return True

    conditions = {**run["conditions"], **observation["conditions"]}
    factors = batch.get("factor_assignments", {})
    condition_matches = [_table_condition(name, item, header, row, exclude=column) for name, item in conditions.items()]
    factor_matches = [_table_condition(name, item, header, row, exclude=column) for name, item in factors.items()]
    if False in condition_matches or False in factor_matches:
        return False
    sample_fields = [index for index, title in enumerate(headings) if title in _SAMPLE_COLUMNS]
    labels = {_name(row[index]) for index in sample_fields or [0]}
    if by_sample_column:
        labels.add(_name(header[column]))
    matched_sample = bool(labels & own_labels)
    conflicting_samples = {
        ref for ref, (name, other_batch) in samples.items() if ref != sample_id
        and labels & {_name(label) for label in (
            name, other_batch["reported_name"], *other_batch.get("source_aliases", ()),
        ) if label.strip()}
    }
    if matched_sample and not conflicting_samples.intersection(run["sample_state_ids"]):
        return True
    if not matched_sample and (sample_fields or conflicting_samples):
        return False

    if len(run["sample_state_ids"]) > 1:
        # 多样品表必须由当前样品特有且在同行出现的因素定位。
        matched_factors = {name for name, matched in zip(factors, factor_matches, strict=True) if matched is True}
        if not matched_factors:
            return False
        for ref in run["sample_state_ids"]:
            if ref == sample_id:
                continue
            other_factors = samples[ref][1].get("factor_assignments", {})
            comparable = matched_factors & other_factors.keys()
            if comparable and all(_table_condition(name, other_factors[name], header, row, exclude=column) is True
                                  for name in comparable):
                return False
    # 随条件变化的横表需要至少一个可核对的同行条件或样品因素。
    if by_column and column != 0 and len(rows) > 2 and all(_numeric_cell(item[0])[0] for item in rows[1:]):
        return True in condition_matches or True in factor_matches
    return True


def _prose_references(raw, metric, expected, unit, observation, run, samples, refs, sources, tables) -> list[str]:
    """定位正文、图表标题或公式中的字面报告。"""
    own_names, other_names = _prose_sample_names(observation, run, samples)
    literal = _literal_pattern(raw)
    if literal is None:
        return []
    proved = []
    data_origin = observation.get("data_origin", "")
    claimed_measurement = _DIRECT_MEASUREMENT.search(data_origin) and not _ESTIMATE.search(data_origin)
    if claimed_measurement and any(_ESTIMATE.search(run.get(field, "")) for field in ("run_type", "method")):
        return []
    for ref in refs:
        source = sources.get(ref)
        if source is None or ref in tables:
            continue
        for sentence, origin in _literal_sources(source):
            if metric and _name(metric).replace("的", "") not in _name(sentence).replace("的", ""):
                continue
            if origin == "formula" and expected:
                expression = _number_text(sentence).removeprefix(r"\[").removesuffix(r"\]").strip("$ ")
                name, equals, right = expression.partition("=")
                parsed, suffix = _numeric_cell(right.strip("$ "))
                if not equals or _name(name) != _name(metric) or parsed != expected or _unit_key(suffix) != _unit_key(unit):
                    continue
            competing_samples = own_names and any(mentions_reported_subject(sentence, name) for name in other_names)
            if competing_samples and _RESPECTIVE.search(sentence):
                continue
            sentence = _number_text(sentence)
            characters = [(index, char) for index, original in enumerate(sentence)
                          if not original.isspace() for char in original.casefold()]
            for match in literal.finditer("".join(char for _, char in characters)):
                start, end = characters[match.start()][0], characters[match.end() - 1][0] + 1
                clauses = r"[,，;；]"
                prefix = re.split(clauses, sentence[:start])[-1]
                suffix = re.split(clauses, sentence[end:], maxsplit=1)[0]
                statement = prefix + sentence[start:end] + suffix
                if competing_samples and (
                    not any(mentions_reported_subject(statement, name) for name in own_names)
                    or any(mentions_reported_subject(statement, name) for name in other_names)
                ):
                    continue
                if expected and _unit_key(unit) and not _number_unit_present(
                    expected, unit, sentence[start:], before=end - start,
                ):
                    continue
                if claimed_measurement and _ESTIMATE.search(prefix + sentence[start:end]):
                    continue
                proved.append(ref)
                break
            if proved and proved[-1] == ref:
                break
    return proved


def _prose_sample_names(observation, run, samples) -> tuple[set[str], set[str]]:
    """按当前观测归属列出同一实验的样品名及可能混淆的样品名。"""
    sample_ids = observation.get("sample_state_ids", [])
    if sample_id := observation.get("sample_state_id"):
        sample_ids = [sample_id]
    names = {ref: {samples[ref][0], samples[ref][1]["reported_name"], *samples[ref][1].get("source_aliases", ())}
             for ref in {*sample_ids, *run["sample_state_ids"]}}
    own_names = {name for ref in sample_ids for name in names[ref]}
    other_names = {name for ref in run["sample_state_ids"] if ref not in sample_ids for name in names[ref]} - own_names
    return own_names, other_names


def _literal_sources(source: dict):
    """只从 Markdown 字面提取可校对的正文、公式和题注。"""
    origin = source["origin"]
    quote = source["quote"].lstrip()
    if (origin in {"text", "formula"} or (origin == "figure" and not quote.startswith(("![", "<img")))
            or (origin == "table" and _TABLE_CAPTION.match(quote))):
        for sentence in re.split(r"[。！？\n]+|(?<=[.!?])\s+(?=[A-Z])", _visible(quote)):
            yield sentence, origin


def _ground_curve_points(series_sets, rows_by_run, sources, tables, notices) -> None:
    """同一实验、样品及数表行同时支持两轴时才发布坐标。"""
    for series in series_sets:
        series_id = series["series_set_id"]
        source = series["source"]
        refs = set(series["evidence_ids"])
        refs.update(series["x"].get("evidence_ids", []))
        refs.update(series["y"].get("evidence_ids", []))
        members = series["series_members"]
        points = [defaultdict(list) for _ in members]
        linked_observations = dict.fromkeys(series["observation_ids"])
        if series.get("axis_consistency_status") != "needs_review":
            for observation, result, ref, (row, column) in rows_by_run[series["run_id"]]:
                if ref not in refs or (observation.get("series_set_id") or series_id) != series_id:
                    continue
                value = result["value"]
                if (value["kind"] != "scalar" or _operator_key(value.get("operator", ""))
                        or not _axis_matches(series["y"], result["metric_id"], value["unit_raw"])):
                    continue
                header, cells = tables[ref][0], tables[ref][row]
                x_values = [
                    condition["value"] for name, condition in observation["conditions"].items()
                    if type(condition.get("value")) in (int, float)
                    and not _operator_key(condition.get("operator", ""))
                    and _axis_matches(series["x"], name, condition.get("unit", condition.get("unit_raw")))
                    and _table_condition(name, condition, header, cells, exclude=column) is True
                ]
                if len(set(x_values)) != 1:
                    continue
                matches = [index for index, member in enumerate(members)
                           if _curve_member_matches(member, observation, result, header, cells)]
                if len(matches) == 1:
                    points[matches[0]][(x_values[0], value["value"])].append(ref)
                    linked_observations[observation["observation_id"]] = None

        series["observation_ids"] = list(linked_observations)

        rejected = []
        for member, by_point in zip(members, points, strict=True):
            unsupported = [
                point
                for point in member["data_points"] or []
                if not set(point["evidence_ids"]) <= set(by_point.get((point["x"], point["y"]), []))
            ]
            if unsupported:
                rejected.append({**member, "data_points": unsupported})
            member["data_points"] = [
                {"x": x, "y": y, "evidence_ids": list(dict.fromkeys(point_refs))}
                for (x, y), point_refs in sorted(by_point.items())
            ] or None
        if rejected:
            notices.append((
                "unverified_curve_point", f"{series_id} 有坐标缺少同一数表行与曲线归属的支持。",
                {"collection": "series_sets", "record": {**series, "series_members": rejected}},
            ))
        if any(points):
            source["data_availability"] = "reported_points"
        elif (refs.intersection(tables) or any(sources[ref]["origin"] == "table" for ref in refs)
              or series.get("axis_consistency_status") == "needs_review"):
            source["data_availability"] = "needs_review"
        elif source.get("figure") or any(sources[ref]["origin"] == "figure" for ref in refs):
            source["data_availability"] = "figure_only_not_digitized"
        else:
            source["data_availability"] = "not_reported"


def _curve_member_matches(member, observation, result, header, row) -> bool:
    """对照曲线成员声明的样品、物质和分支。"""
    if member["sample_state_id"] != observation.get("sample_state_id"):
        return False
    if member["entity_id"] and member["entity_id"] != (result.get("entity_id") or observation.get("entity_id")):
        return False
    branches = member.get("branches", [])
    if branches and (len(branches) != 1 or _name(branches[0]) not in {_name(text) for text in [*header, *row]}):
        return False
    return all(_table_condition(name, condition, header, row) is not False
               for name, condition in member.get("conditions", {}).items())


def _axis_matches(axis: dict, name: str, unit: str | None) -> bool:
    """坐标轴与原报告量同名且单位等同。"""
    return _unit_key(axis.get("unit_raw", axis["unit"])) == _unit_key(unit) and any(
        _heading_matches(name, axis[key], unit) for key in ("quantity", "symbol") if axis.get(key)
    )


def _table_condition(name, parameter, header, row, *, exclude=None) -> bool | None:
    """核对原表中同名列的条件，缺列与不一致分别返回。"""
    unit = parameter.get("unit", parameter.get("unit_raw"))
    columns = [index for index, title in enumerate(header) if index != exclude and _heading_matches(title, name, unit)]
    if not columns:
        return None
    if len(columns) != 1:
        return False
    column = columns[0]
    value = parameter.get("value")
    if type(value) in (int, float) or parameter.get("kind") == "range":
        return _table_value_matches(parameter, row[column], _heading_units(header[column], name, unit))
    return _name(row[column]) in {_name(str(value)), _name(parameter["raw_text"])}


def _table_value_matches(value: dict, cell: str, unit_labels: list[str], *, exact_raw: bool = False) -> bool:
    """原数值必须完整出现在同一单元格，单位可来自同行列标签。"""
    expected = _quantity_numbers(value)
    if expected is None:
        return False
    unit = _unit_key(value.get("unit_raw", value.get("unit")))
    observed, suffix = _numeric_cell(cell)
    raw_text = value["raw_text"]
    if observed != expected or not set(expected) <= set(_numbers(raw_text)):
        return False
    if exact_raw:
        raw_numbers, raw_unit = _numeric_cell(raw_text)
        if raw_numbers != observed or raw_unit and _unit_key(raw_unit) != unit:
            return False
    prefix = re.match(r"(?:<=|>=|[<>≤≥≈~≃=])", _number_text(cell).strip("$ "))
    reported_operator = _operator_key(prefix[0] if prefix else "")
    if _operator_key(value.get("operator", "")) != reported_operator:
        return False
    units = {_unit_key(label) for label in unit_labels if label.strip()}
    if suffix:
        units.add(_unit_key(suffix))
    return units == {unit} or not unit and not units


def _quantity_numbers(value: dict) -> tuple[Decimal, ...] | None:
    """取得标量或范围的有序数量值。"""
    if value.get("kind") == "range":
        minimum, maximum = Decimal(str(value["minimum"])), Decimal(str(value["maximum"]))
        return (minimum, maximum) if minimum <= maximum else None
    values = (Decimal(str(value["value"])),)
    return (*values, Decimal(str(value["uncertainty"]))) if "uncertainty" in value else values


def _numeric_cell(cell: str) -> tuple[tuple[Decimal, ...], str]:
    """读取数值单元格中的量及其独立单位后缀。"""
    text = _number_text(cell).strip("$ ")
    first = _NUMBER.search(text)
    if first is None or not re.fullmatch(r"[\s<>=≤≥≈~≃]*", text[:first.start()]):
        return (), ""
    rest = text[first.end():]
    separator = re.match(r"\s*(?:[~～–—至到±]|-(?=\s*[+−-]?\d)|to\b)\s*", rest, re.I)
    if separator and (second := _NUMBER.match(rest, separator.end())):
        return (_decimal(first.group()), _decimal(second.group())), rest[second.end():].strip()
    return (_decimal(first.group()),), rest.strip()


def _number_unit_present(expected, unit: str, text: str, *, before: int | None = None) -> bool:
    """将报告单位限定在该数值之后，允许其后还有正文。"""
    normalized = _unit_key(unit)
    text = _number_text(text)
    for match in _NUMBER.finditer(text):
        if before is not None and match.end() > before:
            break
        if _decimal(match.group()) not in expected:
            continue
        suffix = text[match.end():].lstrip()
        # 先检查原文单位边界，再忽略单位排版空白。
        for end in range(1, min(len(suffix), max(32, len(unit) * 3)) + 1):
            if end < len(suffix) and re.match(r"[A-Za-z0-9/^+−-]", suffix[end]):
                continue
            if _unit_key(suffix[:end]) == normalized:
                return True
    return False


def _numbers(text: str) -> tuple[Decimal, ...]:
    """提取原文中的十进制数字，包括排版分组的数字。"""
    return tuple(_decimal(match.group()) for match in _NUMBER.finditer(_number_text(text)))


def _decimal(text: str) -> Decimal:
    """读取十进制或乘十幂写法。"""
    text = re.sub(r"\s*(?:\\times|×|⋅|·|x)\s*10\s*\^?\s*\{?\s*([+-]?\d+)\s*\}?", r"e\1", text)
    return Decimal(text.replace(" ", ""))


def _number_text(text: str) -> str:
    """统一数字中的兼容字符、空格与数学负号。"""
    return unicodedata.normalize("NFKC", _visible(text)).replace("−", "-")


def _heading_matches(label: str, name: str, unit: str | None) -> bool:
    """识别同名标签及附有原单位的表头。"""
    if _name(label) == _name(name):
        return True
    return bool(_heading_units(label, name, unit))


def _heading_units(label: str, name: str, unit: str | None) -> list[str]:
    """读取同名表头用斜线或尾括号引出的单位。"""
    label = _number_text(label).strip("$ ").replace(r"\%", "%")
    wanted = _name(name)
    if label.endswith("%") and _name(label[:-1]) == wanted:
        return ["%"]
    for slash in re.finditer("/", label):
        prefix, suffix = label[:slash.start()], label[slash.end():].strip()
        if suffix and (_name(prefix) == wanted or _name(label) == wanted and _unit_key(suffix) == _unit_key(unit)):
            return [suffix]
    if bracket := re.search(r"\(([^()]*)\)\s*$", label):
        suffix = bracket[1].strip()
        if suffix and _name(label[:bracket.start()]) == wanted and (unit or re.search(r"\s\(", label)):
            return [suffix]
    return []


def _operator_key(operator: str) -> str:
    """等同数表中表达同一数量限定的符号和常见文字。"""
    key = _number_text(operator).casefold()
    return {
        "=": "", "exact": "", "<=": "≤", ">=": "≥", "~": "≈", "≃": "≈",
        "约": "≈", "约为": "≈", "approximately": "≈", "approximate": "≈", "approx": "≈", "approx.": "≈",
        "about": "≈", "around": "≈",
        r"\approx": "≈", r"\sim": "≈", r"\leq": "≤", r"\geq": "≥",
        "低于": "<", "高于": ">", "不低于": "≥", "不高于": "≤",
        "小于": "<", "less than": "<", "less_than": "<", "below": "<",
        "大于": ">", "greater than": ">", "greater_than": ">", "above": ">",
        "不大于": "≤", "不小于": "≥", "at most": "≤", "at least": "≥", "up to": "≤",
        "以下": "≤", "或以下": "≤", "or less": "≤", "以上": "≥", "或以上": "≥", "or more": "≥",
    }.get(key, key)


def _unit_key(text: str | None) -> str:
    """统一单位的排版差异，保留大小写与数量级。"""
    if text is None:
        return ""
    text = _number_text(text).strip().replace(r"\%", "%").replace(r"\cdot", "·")
    text = re.sub(r"\s*(?:[·⋅*]\s*|\s+)([A-Za-zµμÅ]+)\s*\^?\s*\{?\s*-1\s*\}?\s*(?=\)?$)", r"/\1", text)
    text = re.sub(r"[\s$^{}·⋅]", "", text)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return "" if text == "1" else text


def _visible(text: str) -> str:
    """还原可见文字并保留原表符号。"""
    return html.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text)).strip()


def _name(text: str, *, case_sensitive: bool = False) -> str:
    """忽略标签排版空白、数学下标与括号样式。"""
    normal = _number_text(text)
    return re.sub(r"[\s_$(){}]", "", normal if case_sensitive else normal.casefold())


def _compact(text: str) -> str:
    """忽略 PDF 排版空白以定位引用字面量。"""
    return re.sub(r"\s", "", _number_text(text).casefold())


def _literal_pattern(raw: str) -> re.Pattern | None:
    """防止报告数值仅命中正文中另一数值的子串。"""
    literal = _compact(raw)
    if not literal:
        return None
    left = r"(?<![\d.+-])" if literal[0].isdigit() or literal[0] in ".+-" else ""
    right = r"(?!\d|\.\d)" if literal[-1].isdigit() else ""
    return re.compile(left + re.escape(literal) + right)


def mentions_reported_subject(text: str, name: str) -> bool:
    """按原文对象名边界匹配，避免编号前缀混淆。"""
    name = r"\s*".join(re.escape(part) for part in _number_text(name).casefold().split())
    return bool(name and re.search(rf"(?<![a-z0-9_-]){name}(?![a-z0-9_-])", _number_text(text).casefold()))


def _prose_label(text: str) -> re.Pattern:
    """定位保持大小写的原文标签，避免匹配到另一符号内部。"""
    normal = _number_text(text)
    literal = r"\s*".join(re.escape(char) for char in normal if not char.isspace())
    left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", normal) else ""
    right = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_]$", normal) else ""
    return re.compile(left + literal + right)
