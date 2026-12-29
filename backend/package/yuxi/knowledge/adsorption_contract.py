"""论文规范 JSON 的共享形状与同文档引用约束。"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from copy import deepcopy
from functools import cache
from graphlib import CycleError, TopologicalSorter
from importlib.resources import files
from itertools import pairwise

from jsonschema import Draft202012Validator

STRUCTURE_VERSION = 5
READABLE_STRUCTURE_VERSIONS = (2, 3, 4, STRUCTURE_VERSION)
STRUCTURE_PROMPT_VERSION = "paper-evidence-v35"
UNRESOLVED_TABLE_METRIC = "unresolved_table_metric"
REGISTRIES = {
    "evidence": "evidence_id",
    "chemical_entities": "entity_id",
    "material_identities": "material_id",
    "sample_batches": "sample_batch_id",
    "sample_states": "sample_state_id",
    "synthesis_routes": "route_id",
    "experiment_runs": "run_id",
    "series_sets": "series_set_id",
    "observations": "observation_id",
    "mechanism_claims": "claim_id",
    "missing_information": "missing_id",
    "validation_issues": "issue_id",
}
_BATCH_MAPS = {"temperature_by_sample", "per_sample_values"}
_DYNAMIC_MAPS = _BATCH_MAPS | {
    # 表格分量按整数列号索引，已绑定的轴值不参与批次编号重绑或引用遍历。
    "_correction",
    "pdf_page_to_printed_page", "factor_assignments", "parameter_definitions", "model_parameters",
    "reported_background_values", "fit_quality_summary", "result_details", "baseline_measurements",
}
_REFERENCE_ALIASES = {
    "numerator_entity_id": "entity_id",
    "denominator_entity_id": "entity_id", "preferential_component_entity_id": "entity_id",
    "parent_state_id": "sample_state_id", "target_sample_state_id": "sample_state_id",
    "input_sample_state_id": "sample_state_id", "output_sample_state_id": "sample_state_id",
    "preparation_route_id": "route_id", "input_run_id": "run_id",
    "supported_by_observation_id": "observation_id",
    "input_intermediate_id": "intermediate_id", "output_intermediate_id": "intermediate_id",
    "species_entity_id": "entity_id",
}
_TYPED_REFERENCES = set(REGISTRIES.values()) | {"document_id", "intermediate_id"}
_INDEPENDENT_MEMBERS = {
    "observations": "results", "synthesis_routes": "operations", "series_sets": "series_members",
    "figure_assignments": "panels",
}
_SERIES_DEFINITIONS = ("paper_series", "paper_series_source")
type Notice = tuple[str, str] | tuple[str, str, dict]
type RecordPosition = tuple[str, int]


@cache
def output_schema() -> dict:
    """读取随后端包发布的规范 JSON Schema。"""
    return json.loads(files(__package__).joinpath("adsorption_schema.json").read_text(encoding="utf-8"))


def stage_schema(fields: tuple[str, ...]) -> dict:
    """从导出契约派生阶段输出，程序负责生成派生字段。"""
    schema = output_schema()
    nonempty_text = {"type": "string", "minLength": 1}
    record_id_ref = {"$ref": "#/$defs/record_identifier"}
    evidence_ids_ref = {"$ref": "#/$defs/evidence_identifiers"}
    source_scope = {
        "type": "object", "required": ["evidence_ids"], "additionalProperties": False,
        "properties": {"evidence_ids": {"type": "array", "items": record_id_ref, "uniqueItems": True}},
    }
    inventory_run = {
        "type": "object", "required": ["run_id", "name", "methods", "results"], "additionalProperties": False,
        "properties": {
            "run_id": record_id_ref, "name": nonempty_text, "methods": source_scope, "results": source_scope,
            "design": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["label", "role", "evidence_ids"],
                "properties": {
                    "label": nonempty_text, "evidence_ids": {**evidence_ids_ref, "maxItems": 1},
                    "role": {"enum": ["sample_factor", "test_condition", "control", "treatment", "outcome"]},
                },
            }},
        },
        "anyOf": [{"properties": {side: {"properties": {"evidence_ids": {"minItems": 1}}}}}
                  for side in ("methods", "results")],
    }
    evidence_fields = schema["$defs"]["evidence"]["properties"]
    table_index = {"type": "integer", "minimum": 0}
    table_indices = {"type": "array", "items": table_index}
    fit_target = {"enum": ["model_parameters", "fit_quality_summary"]}
    field_sources = {
        "type": "array", "items": {
            "type": "object", "required": ["path", "evidence_id", "quote"], "additionalProperties": False,
            "properties": {
                "path": schema["$defs"]["field_evidence"]["propertyNames"],
                "evidence_id": record_id_ref, "quote": nonempty_text,
                "row": table_index, "column": table_index,
            },
            "dependentRequired": {"row": ["column"], "column": ["row"]},
        },
    }
    audit_fact = {
        "type": "object", "required": ["evidence_ids", "target", "name", "quote"], "additionalProperties": False,
        "properties": {
            "target": {"enum": [
                "conditions", "parameter_definitions", "model_parameters", "fit_quality_summary",
                "observations", "result_details", "series_sets", "mechanism_claims", "experiment_runs", "synthesis_routes",
                "chemical_entities", "material_identities", "sample_batches", "sample_states",
            ]},
            "evidence_ids": {**evidence_ids_ref, "maxItems": 1},
            "name": nonempty_text, "quote": nonempty_text, "subject": nonempty_text, "raw_text": nonempty_text,
            "run_id": record_id_ref, "subject_evidence_id": record_id_ref, "value_span_id": nonempty_text,
        },
    }
    internal_items = {
        "candidate_reviews": {
            "type": "object", "additionalProperties": False,
            "required": ["candidate_id", "run_id", "evidence_ids", "action", "reason"],
            "properties": {
                "candidate_id": nonempty_text, "run_id": record_id_ref,
                "evidence_ids": evidence_ids_ref,
                "value": {"$ref": "#/$defs/paper_quantity"},
                "series_set_id": {"anyOf": [record_id_ref, {"type": "null"}]},
                "result": nonempty_text, "result_details": {"$ref": "#/$defs/paper_conditions"},
                "action": {"enum": ["confirm", "correct", "merge", "reject", "conflict", "manual"]},
                "metric": nonempty_text, "subject": nonempty_text, "reason": nonempty_text,
                "sample_state_id": {"anyOf": [record_id_ref, {"type": "null"}]},
                "sample_state_ids": {"$ref": "#/$defs/record_identifiers"},
                "quote": nonempty_text, "direct_label": {"type": "boolean"},
                "entity_id": {"anyOf": [record_id_ref, {"type": "null"}]},
                "conditions": {"$ref": "#/$defs/paper_conditions"},
                "target_run_id": record_id_ref, "value_span_id": nonempty_text,
                "merge_into": record_id_ref, "merge_member": table_index, "this_work": {"type": "boolean"},
            },
        },
        "sample_updates": {
            "type": "object", "additionalProperties": False, "required": ["evidence_ids"],
            "oneOf": [{"required": ["sample_batch_id", "factor_assignments"],
                       "properties": {"sample_state_id": False, "baseline_measurements": False}},
                      {"required": ["sample_state_id", "baseline_measurements"],
                       "properties": {"sample_batch_id": False, "factor_assignments": False}}],
            "properties": {
                "evidence_ids": evidence_ids_ref, "sample_batch_id": record_id_ref, "sample_state_id": record_id_ref,
                "factor_assignments": {"$ref": "#/$defs/reported_parameters"},
                "field_sources": field_sources,
                "baseline_measurements": schema["$defs"]["paper_state"]["properties"]["baseline_measurements"],
            },
        },
        "column_reviews": {
            "type": "object", "additionalProperties": False,
            "required": ["run_id", "evidence_ids", "column", "header", "sample_state_id", "state_label", "reason"],
            "properties": {
                "run_id": record_id_ref, "evidence_ids": {**evidence_ids_ref, "maxItems": 1},
                "column": table_index, "header": nonempty_text, "sample_state_id": record_id_ref,
                "state_label": nonempty_text, "reason": nonempty_text,
            },
        },
        "non_result_values": {
            "type": "object", "required": ["evidence_ids", "value_span_id", "reason"], "additionalProperties": False,
            "properties": {
                "evidence_ids": {**evidence_ids_ref, "maxItems": 1}, "value_span_id": nonempty_text,
                "reason": {"enum": ["condition", "cited_work", "repeated", "background"]},
            },
        },
        "excluded_sources": {
            "type": "object", "required": ["evidence_ids", "reason"], "additionalProperties": False,
            "properties": {
                "evidence_ids": evidence_ids_ref,
                "reason": {"enum": ["cited_work", "background", "repeated", "non_experimental"]},
            },
        },
        "sample_aliases": {
            "type": "object", "additionalProperties": False,
            "required": ["sample_state_id", "alias", "quote", "evidence_ids"],
            "properties": {
                "sample_state_id": record_id_ref, "alias": nonempty_text, "quote": nonempty_text,
                "evidence_ids": {**evidence_ids_ref, "maxItems": 1},
            },
        },
        "sample_matrices": {
            "type": "object", "additionalProperties": False,
            "required": ["evidence_ids", "material_id", "route_id", "template", "row_symbol", "column_symbol",
                         "row_factor", "column_factor"],
            "properties": {
                "evidence_ids": {**evidence_ids_ref, "minItems": 2, "maxItems": 2},
                "material_id": record_id_ref, "route_id": record_id_ref,
                "template": {"type": "string", "minLength": 2, "maxLength": 64},
                "row_symbol": {"type": "string", "pattern": "^[A-Za-z]$"},
                "column_symbol": {"type": "string", "pattern": "^[A-Za-z]$"},
                "row_factor": nonempty_text, "column_factor": nonempty_text,
            },
        },
        "sample_tables": {
            "type": "object", "required": ["evidence_ids", "material_id", "sample_column", "factor_columns"],
            "additionalProperties": False,
            "properties": {
                "evidence_ids": {**evidence_ids_ref, "maxItems": 1}, "material_id": record_id_ref,
                "sample_column": table_index, "route_id": record_id_ref,
                "factor_columns": {**table_indices, "minItems": 1, "uniqueItems": True},
            },
        },
        "experiment_inventory": {
            "type": "object", "required": ["name", "runs"], "additionalProperties": False,
            "properties": {
                "name": nonempty_text, "runs": {"type": "array", "minItems": 1, "items": inventory_run},
            },
        },
        "figure_assignments": {
            "type": "object", "additionalProperties": False,
            "required": ["anchor", "status", "run_ids", "reason", "evidence_ids"],
            "properties": {
                "anchor": record_id_ref, "status": {"enum": ["assigned", "non_curve", "unassigned"]},
                "run_ids": {"type": "array", "items": record_id_ref, "uniqueItems": True},
                "reason": {**nonempty_text, "pattern": "\\S"}, "evidence_ids": evidence_ids_ref,
                "panels": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["label", "locator", "evidence_id", "quote", "run_ids"],
                    "properties": {
                        "label": {**nonempty_text, "pattern": "\\S"},
                        "locator": nonempty_text,
                        "condition": {"type": "string"},
                        "evidence_id": record_id_ref, "quote": nonempty_text,
                        "run_ids": {"type": "array", "items": record_id_ref, "uniqueItems": True},
                    },
                }},
            },
        },
        "figure_results": {
            "type": "object", "additionalProperties": False,
            "required": ["anchor", "run_id", "series_set_ids"],
            "properties": {
                "anchor": record_id_ref, "run_id": record_id_ref,
                "series_set_ids": {"type": "array", "items": record_id_ref, "uniqueItems": True},
                "no_series": {"type": "boolean"},
                "reason": {**nonempty_text, "pattern": "\\S"},
                "panel_results": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["panel_id", "series_set_ids"],
                    "properties": {
                        "panel_id": {"anyOf": [record_id_ref, {"type": "null"}]},
                        "series_set_ids": {"type": "array", "items": record_id_ref, "uniqueItems": True},
                        "reason": {**nonempty_text, "pattern": "\\S"},
                    },
                }},
            },
        },
        "run_details": {
            "type": "object", "required": ["run_id", "evidence_ids"], "additionalProperties": False,
            "properties": {
                "run_id": record_id_ref, "evidence_ids": evidence_ids_ref,
                **{name: schema["$defs"]["paper_run"]["properties"][name] for name in (
                    "conditions", "parameter_definitions", "calculation_settings", "equation_reported",
                    "sample_state_ids", "species_entity_ids",
                )},
                "field_sources": field_sources,
                "complete_sample_scope": {"type": "boolean"},
            },
        },
        "reported_conflicts": {
            "type": "object", "required": ["run_id", "name", "claims", "reason"], "additionalProperties": False,
            "properties": {
                "run_id": record_id_ref, "name": nonempty_text, "reason": nonempty_text,
                "claims": {"type": "array", "minItems": 2, "maxItems": 4, "items": {
                    "type": "object", "required": ["evidence_ids"], "additionalProperties": False,
                    "properties": {"evidence_ids": {**evidence_ids_ref, "maxItems": 1}, "quote": nonempty_text,
                                   "row": table_index, "column": table_index},
                    "oneOf": [{"required": ["quote"]}, {"required": ["row", "column"]}],
                    "dependentRequired": {"row": ["column"], "column": ["row"]},
                }},
            },
        },
        "bibliography_sources": {
            "type": "object", "required": ["field", "evidence_ids", "quote"], "additionalProperties": False,
            "properties": {
                "field": schema["$defs"]["paper_document"]["properties"]["field_evidence"]["propertyNames"],
                "evidence_ids": {**evidence_ids_ref, "maxItems": 1}, "quote": nonempty_text,
            },
        },
        "evidence_attributions": {
            "type": "object", "required": ["evidence_id", "provenance_scope"], "additionalProperties": False,
            "properties": {name: evidence_fields[name] for name in ("evidence_id", "provenance_scope")},
        },
        "audit_facts": audit_fact,
        "table_mappings": {
            "type": "object", "required": ["run_id", "evidence_ids", "condition_columns", "result_columns"],
            "additionalProperties": False,
            "properties": {
                "run_id": record_id_ref, "entity_id": record_id_ref,
                "evidence_ids": {**evidence_ids_ref, "maxItems": 1},
                "sample_scope": {"enum": ["experiment", "state"]},
                "condition_columns": table_indices, "result_columns": table_indices,
                "common_conditions": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["name", "quote", "evidence_ids"],
                    "properties": {"name": nonempty_text, "quote": nonempty_text,
                                   "evidence_ids": {**evidence_ids_ref, "maxItems": 1}},
                }},
                "value_axes": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["columns", "layout", "role", "labels"],
                    "properties": {
                        "columns": {**table_indices, "minItems": 1, "uniqueItems": True},
                        "layout": {"enum": ["cell", "columns"]},
                        "role": {"enum": ["condition", "species", "sample"]},
                        "name": nonempty_text,
                        "labels": {"type": "array", "minItems": 2, "uniqueItems": True, "items": nonempty_text},
                        "separator": {"enum": ["/", ";", "；", "、", "|"]},
                    },
                }},
                "result_rows": {**table_indices, "minItems": 1, "uniqueItems": True},
                "ignored_columns": table_indices, "metric_column": table_index, "sample_column": table_index,
                "sample_state_by_condition_column": table_index,
                "row_condition": {
                    "type": "object", "required": ["column", "name"], "additionalProperties": False,
                    "properties": {"column": table_index, "name": nonempty_text},
                },
                "curve_bindings": {"type": "array", "items": {
                    "type": "object", "required": ["series_set_id", "x_column", "y_column"],
                    "additionalProperties": False,
                    "properties": {"series_set_id": record_id_ref, "x_column": table_index, "y_column": table_index,
                                   "evidence_ids": evidence_ids_ref},
                }},
                "row_states": {"type": "array", "items": {
                    "type": "object", "required": ["row", "label"], "additionalProperties": False,
                    "properties": {
                        "row": table_index, "sample_state_id": record_id_ref, "label": nonempty_text,
                    },
                }},
                "column_states": {"type": "array", "items": {
                    "type": "object", "required": ["column", "sample_state_id"], "additionalProperties": False,
                    "properties": {"column": table_index, "sample_state_id": {"anyOf": [record_id_ref, {"type": "null"}]}},
                }},
            },
        },
    }
    if "document" in fields:
        conflict = internal_items["reported_conflicts"]
        conflict["required"].remove("run_id")
        del conflict["properties"]["run_id"]
    properties = {
        name: (
            {"type": "array", "items": internal_items[name]}
            if name in internal_items else schema["properties"][name]
        )
        for name in fields
        if name != "shared_sources"
    }
    if "shared_sources" in fields:
        properties["shared_sources"] = source_scope
    definitions = {}
    derived_fields = {
        "paper_document": {"field_evidence"},
        "paper_run": {"series_set_ids", "model_parameters", "fit_quality_summary"},
        "paper_series": {"observation_ids"},
        "paper_series_source": {"data_availability"},
        "paper_operation_conditions": {"temperature_by_sample"},
        "paper_reagent_ratio": {"per_sample_values"},
        "paper_scalar": {"normalized_value", "unit_canonical"},
        "paper_range": {"normalized_value", "unit_canonical"},
        "missing_information": {"review_task_ids", "review_resolutions"},
        "validation_issues": {"review_kind", "candidate", "review_resolution"},
    }
    source_cell = {
        "type": "object", "required": ["evidence_id", "row", "column"], "additionalProperties": False,
        "properties": {
            "evidence_id": record_id_ref,
            "row": {"type": "integer", "minimum": 1},
            "column": {"type": "integer", "minimum": 0},
        },
    }
    source_text = {
        "type": "object", "required": ["evidence_id"], "additionalProperties": False,
        "properties": {"evidence_id": record_id_ref, "metric": nonempty_text, "quote": nonempty_text,
                       "subject": nonempty_text, "this_work": {"type": "boolean"},
                       "direct_label": {"type": "boolean"},
                       "value_span_id": nonempty_text, "subject_evidence_id": record_id_ref},
        "dependentRequired": {"subject_evidence_id": ["subject"]},
        "anyOf": [{"required": ["quote"]}, {"required": ["value_span_id"]}],
    }
    quantity_options = [{"required": ["value"]}, {
        "required": ["source_text"], "properties": {"source_text": {"required": ["value_span_id"]}},
    }]
    fit_result = {
        "type": "object", "required": ["target", "name"], "additionalProperties": False,
        "properties": {"target": fit_target, "name": nonempty_text},
    }
    internal_items["candidate_reviews"]["properties"].update(
        source_cell=source_cell, fit_result=fit_result, field_sources=field_sources,
        **{name: schema["$defs"]["observations_result_group"]["properties"][name]
           for name in ("temperature", "pressure", "loading", "selectivity", "loading_domain", "condition_context")},
        **{name: schema["$defs"]["paper_observation_member"]["properties"][name]
           for name in ("position", "peak_name", "assignment", "sign_convention")},
    )
    internal_items["candidate_reviews"]["not"] = {"required": ["value_span_id", "source_cell"]}
    result_fields = {"source_cell": source_cell, "source_text": source_text, "fit_result": fit_result}
    stage_fields = {
        "paper_operation_conditions": {"temperature_factor": nonempty_text},
        "paper_reagent_ratio": {"sample_factor": nonempty_text},
        "observations_result_group": {"results": {"type": "array", "items": {"$ref": "#/$defs/paper_observation_member"}}},
        "observations_quantitative_measurement": result_fields,
        "observations_reported_result": {"source_text": source_text},
        "paper_observation_member": result_fields,
    }

    def include(value):
        """递归收集所选字段引用的定义。"""
        if isinstance(value, dict):
            if "$ref" in value:
                name = value["$ref"].rsplit("/", 1)[-1]
                if name not in definitions:
                    shape = schema["$defs"][name]
                    properties = shape.get("properties", {})
                    omitted = derived_fields.get(name, set()) | (
                        properties.keys() & {"field_evidence", "review_status", "sample_reported", "custom_parameters"}
                    )
                    if name in {"paper_entity", "paper_state"}:
                        omitted.discard("custom_parameters")
                    if "review_status" in properties and "method_reported" in properties:
                        omitted.add("method_reported")
                    fields_to_add = stage_fields.get(name, {})
                    if name != "paper_document" and "field_evidence" in properties:
                        fields_to_add = {**fields_to_add, "field_sources": field_sources}
                    if omitted or fields_to_add:
                        optional = omitted | ({"source"} if name == "paper_series" else set())
                        # 闭合曲线对象由额外属性规则拒绝派生字段，开放对象仍需逐项禁填。
                        closed_series = name in _SERIES_DEFINITIONS and shape.get("additionalProperties") is False
                        shape = {
                            **shape,
                            "properties": {
                                **{key: field for key, field in shape["properties"].items() if key not in omitted},
                                **({} if closed_series else dict.fromkeys(omitted, False)),
                                **fields_to_add,
                            },
                            "required": [key for key in shape.get("required", []) if key not in optional],
                        }
                        if name in {"observations_quantitative_measurement", "observations_reported_result"}:
                            shape["required"].append("run_id")
                            shape.pop("if")
                            shape.pop("then")
                        if name in {"observations_quantitative_measurement", "paper_observation_member"}:
                            shape = {
                                **shape,
                                "required": [key for key in shape["required"] if key != "value"],
                                "anyOf": [*quantity_options, *([{"required": ["result"]}]
                                          if name == "paper_observation_member" else [])],
                                "dependentSchemas": {"fit_result": {"anyOf": quantity_options}},
                                "not": {"required": ["source_cell", "source_text"]},
                                "if": {"required": ["fit_result"]},
                                "then": {"anyOf": [{"required": ["source_cell"]}, {"required": ["source_text"]}]},
                            }
                    definitions[name] = shape
                    include(shape)
            for child in value.values():
                include(child)
        elif isinstance(value, list):
            for child in value:
                include(child)

    include(properties)
    optional_lists = {"sample_tables", "sample_matrices", "sample_aliases", "non_result_values", "excluded_sources"}
    optional_lists.update(("candidate_reviews", "column_reviews", "sample_updates", "figure_assignments", "figure_results"))
    if "observations" not in fields:
        optional_lists.add("reported_conflicts")
    if "sample_updates" in fields:
        optional_lists.update(("observations", "reported_conflicts", "run_details"))
    return {
        "type": "object", "properties": properties,
        "required": [name for name in properties if name not in optional_lists],
        "additionalProperties": False, "$defs": definitions,
    }


def validate_shape(value: dict, schema: dict) -> None:
    """拒绝缺失字段、额外字段或错误类型，诊断只包含字段路径和规则。"""
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    error = next(validator.iter_errors(value), None)
    if error is not None:
        raise ValueError(f"规范 JSON 校验失败（{error.json_path}，{error.validator}）")


def filter_stage_records(value: dict, schema: dict, stage: str, source_ids: set[str],
                         *, scoped_refs: dict, submission_batch: str = "", submissions=None) -> tuple[dict, list[Notice]]:
    """保留合格候选，题录错误仍由调用方重试。"""
    if not isinstance(value, dict):
        raise ValueError("模型响应须为 JSON 对象")
    properties = schema["properties"]
    notices: list[Notice] = []
    if value.keys() - properties.keys():
        notices.append(("invalid_stage_field", f"{stage} 阶段包含模板以外的字段，已忽略。"))
    result = {}
    for name, shape in properties.items():
        candidate = value.get(name)
        if shape.get("type") != "array":
            validate_shape(candidate, {**shape, "$defs": schema["$defs"]})
            result[name] = candidate
            continue
        result[name] = []
        if name not in value and name not in schema["required"]:
            continue
        if not isinstance(candidate, list):
            notices.append(("invalid_collection", f"{stage} 阶段的 {name} 缺失或类型错误。"))
            continue
        validator = Draft202012Validator(
            {**shape["items"], "$defs": schema["$defs"]}, format_checker=Draft202012Validator.FORMAT_CHECKER,
        )
        entity_fields = schema["$defs"]["paper_entity"]["properties"] if name == "chemical_entities" else None
        if name in {"sample_batches", "sample_states"}:
            definition = "paper_batch" if name == "sample_batches" else "paper_state"
            field_sources = schema["$defs"][definition]["properties"]["field_sources"]["items"]
            sample_source_validator = Draft202012Validator({**field_sources, "$defs": schema["$defs"]})
        if name == "series_sets":
            point_schema = schema["$defs"]["paper_series_member"]["properties"]["data_points"]["items"]
            point_validator = Draft202012Validator({**point_schema, "$defs": schema["$defs"]})
        child_field = _INDEPENDENT_MEMBERS.get(name)
        for index, item in enumerate(candidate, 1):
            member_positions = []
            location = f"{stage} 的 {name} 第 {index} 条"
            if name == "table_mappings" and isinstance(item, dict):
                # 列状态中的 null 表示比较列，必须原样保留。
                if item.get("entity_id") is None:
                    item = {key: field for key, field in item.items() if key != "entity_id"}
                if isinstance(item.get("curve_bindings"), list):
                    curve_shape = shape["items"]["properties"]["curve_bindings"]["items"]
                    curve_validator = Draft202012Validator({**curve_shape, "$defs": schema["$defs"]})
                    valid = [binding for binding in item["curve_bindings"]
                             if curve_validator.is_valid(binding) and not evidence_references(binding) - source_ids]
                    if len(valid) != len(item["curve_bindings"]):
                        notices.append(("invalid_curve_binding", f"{location}的部分曲线绑定无效，继续核对原表。",
                                        _curve_notice_context(item, source_ids)))
                        item = {**item, "curve_bindings": valid}
            if entity_fields is not None and isinstance(item, dict) and item.keys() - entity_fields.keys():
                item = {key: field for key, field in item.items() if key in entity_fields}
                notices.append(("invalid_entity_field", f"{location}包含模板以外的物质字段，已忽略多余字段。"))
            if name in {"sample_batches", "sample_states"} and isinstance(item, dict) and "field_sources" in item:
                item = _filter_sample_field_sources(item, name, sample_source_validator, source_ids, notices, location)
            if (name == "observations" and isinstance(item, dict)
                    and item.get("observation_type") == "quantitative_measurement"
                    and "author_interpretation" in item):
                # 作者解释属于文字结果，保留独立的量值与证据供后续核对。
                notices.append(("unsupported_interpretation", f"{location}的附带解释不属于定量字段，保留量值。",
                                {"collection": name, "record": item}))
                item = {key: field for key, field in item.items() if key != "author_interpretation"}
            if name == "series_sets" and isinstance(item, dict):
                members = item.get("series_members")
                for member_index, member in enumerate(members if isinstance(members, list) else (), 1):
                    if not isinstance(member, dict) or not isinstance(member.get("data_points"), list):
                        continue
                    points = member["data_points"]
                    kept = []
                    first_error = None
                    for point_index, point in enumerate(points, 1):
                        error = next(point_validator.iter_errors(point), None)
                        if error is None and not evidence_references(point) - source_ids:
                            kept.append(point)
                        elif error is not None and first_error is None:
                            first_error = f"第 {point_index} 点{_shape_problem(error, schema)}"
                    if len(kept) != len(points):
                        position = f"{location}的 series_members 第 {member_index} 项 data_points"
                        notices.append(("invalid_curve_point", f"{position} {first_error or '部分坐标出处错误'}。",
                                        _curve_notice_context(item, source_ids)))
                        member["data_points"] = kept or None
            if child_field and isinstance(item, dict) and isinstance(item.get(child_field), list):
                if validator.is_valid({**item, child_field: []}):
                    kept = []
                    for member_index, member in enumerate(item[child_field], 1):
                        if name == "synthesis_routes" and isinstance(member, dict):
                            conditions = member.get("conditions", {})
                            if isinstance(conditions, dict):
                                fields = schema["$defs"]["paper_operation_conditions"]["properties"]
                                # 只移入契约唯一指定的层级，两个位置相互矛盾时保留原样交给校验。
                                moved = {key: member[key] for key in fields.keys() & member.keys()
                                         if key not in conditions or member[key] == conditions[key]}
                                if moved:
                                    member = {key: value for key, value in member.items() if key not in moved}
                                    conditions = {**conditions, **moved}
                                    member["conditions"] = conditions
                                qualifiers = {}
                                for key, param in conditions.items():
                                    if (isinstance(param, dict) and param.keys() <= {"value", "unit", "raw_text"}
                                            and isinstance(fields.get(key), dict) and fields[key].get("type") == "string"
                                            and isinstance(param.get("raw_text"), str) and param["raw_text"].strip()):
                                        qualifiers[key] = param["raw_text"]
                                if qualifiers:
                                    member = {**member, "conditions": {**conditions, **qualifiers}}
                        entry = {**item, child_field: [member]}
                        error = next(validator.iter_errors(entry), None)
                        if error is None and not evidence_references(member) - source_ids:
                            kept.append(member)
                            member_positions.append(member_index - 1)
                        else:
                            reason = _shape_problem(error, schema) if error is not None else "出处错误"
                            notices.append((
                                "invalid_member", f"{location}的 {child_field} 第 {member_index} 项{reason}。",
                                {"collection": name, "record": entry},
                            ))
                    if name == "observations":
                        member_refs = {
                            ref for member in item[child_field] if isinstance(member, dict)
                            and isinstance(member.get("evidence_ids"), list)
                            for ref in member["evidence_ids"] if isinstance(ref, str)
                        }
                        context = [ref for ref in item["evidence_ids"] if ref in source_ids and ref not in member_refs]
                        if set(item["evidence_ids"]) - source_ids - member_refs:
                            notices.append(("invalid_evidence_reference", f"{location}的部分观测上下文出处无法定位。"))
                        kept_refs = [ref for member in kept for ref in member["evidence_ids"]]
                        item = {**item, "evidence_ids": list(dict.fromkeys([*context, *kept_refs]))}
                    item = {**item, child_field: kept}
            if name == "run_details" and validator.is_valid(item) and item["run_id"] in scoped_refs:
                allowed = scoped_refs[item["run_id"]]
                if evidence_references(item) - allowed:
                    notices.append(("invalid_experiment_scope", f"{location}含跨实验出处，仅保留可独立定位的字段。",
                                    {"collection": name, "record": item}))
                    item = _scoped_run_detail(item, allowed)
                    if not item:
                        continue
            error = next(validator.iter_errors(item), None)
            if error is not None:
                notices.append(("invalid_record_shape", f"{location}{_shape_problem(error, schema)}。",
                                {"collection": name, "record": item}))
            elif evidence_references(item) - source_ids:
                notices.append(("invalid_evidence_reference", f"{location}引用了无法定位的原文块。",
                                {"collection": name, "record": item}))
            elif name == "evidence_attributions" and item["evidence_id"] not in source_ids:
                notices.append(("invalid_evidence_attribution", f"{location}不能定位到本次原文。"))
            elif name == "observations" and item["observation_id"].startswith("obs:table:"):
                notices.append(("invalid_observation_id", f"{location}使用了程序生成的表格观测编号。",
                                {"collection": name, "record": item}))
            elif name == "sample_states" and item["sample_state_id"].startswith("state:table:"):
                notices.append(("invalid_sample_state_id", f"{location}使用了程序生成的表格状态编号。",
                                {"collection": name, "record": item}))
            else:
                if name in {"table_mappings", "sample_tables", "column_reviews"}:
                    _normalize_table_indices(item)
                elif name == "candidate_reviews" and "source_cell" in item:
                    _normalize_table_indices(item["source_cell"])
                elif name == "observations":
                    for offset, member in enumerate(item.get("results", [item])):
                        if submission_batch:
                            original = member_positions[offset] if member_positions else offset
                            member["_submission_key"] = f"{submission_batch}/observations/{index - 1}/{original}"
                        if "source_cell" in member:
                            _normalize_table_indices(member["source_cell"])
                owners = (item, *item.get("results", ())) if name == "observations" else (item,)
                for owner in owners:
                    if isinstance(owner, dict) and "field_sources" in owner:
                        _normalize_table_indices(owner["field_sources"])
                result[name].append(item)
                if submissions is not None and name != "observations":
                    submissions.links[submission_batch, name, index - 1] = item
    return result, notices


def _curve_notice_context(item, source_ids):
    """父记录尚未校验，疑点只关联原表或曲线在本批可见的直接出处。"""
    refs = item.get("evidence_ids")
    visible = [ref for ref in refs if isinstance(ref, str) and ref in source_ids] if isinstance(refs, list) else []
    return {"record": {"evidence_ids": visible}}


def _shape_problem(error, schema):
    """只从契约取字段名，实例路径和异常文本可能含模型提交的任意键值。"""
    fields = [key for step, key in pairwise(error.schema_path) if step == "properties"]
    if error.validator == "required":
        fields.append(next(key for key in error.validator_value if key not in error.instance))
    elif error.validator == "additionalProperties":
        for name in _SERIES_DEFINITIONS:
            if error.schema != schema["$defs"].get(name):
                continue
            allowed = error.schema["properties"]
            for key in output_schema()["$defs"][name]["properties"]:
                if key not in allowed and key in error.instance:
                    fields.append(key)
                    break
    return f"格式错误（{'.'.join(fields) or '$'}，{error.validator or '禁填'}）"


def _scoped_run_detail(item, allowed):
    """隔离越界引用，仅保留模型逐字段指定了本实验独立证据的参数。"""
    fields = {}
    proofs = []
    for hint in item.get("field_sources", ()):
        ref = hint["evidence_id"]
        if ref not in allowed or ref not in item["evidence_ids"]:
            continue
        path = re.sub(r"^/run_details/\d+/", "/", hint["path"])
        for field in ("conditions", "calculation_settings", "parameter_definitions"):
            for name, value in item.get(field, {}).items():
                if path == field_pointer(field, name):
                    fields.setdefault(field, {})[name] = value
                    proofs.append({**hint, "path": path})
    if not proofs:
        return None
    return {"run_id": item["run_id"], "evidence_ids": list(dict.fromkeys(p["evidence_id"] for p in proofs)),
            "field_sources": proofs, **fields}


def _normalize_table_indices(value):
    """这些映射中所有数字都是已通过 integer 校验的坐标，JSON 的 1.0 也须能用作下标。"""
    if not isinstance(value, (list, dict)):
        return
    keys = range(len(value)) if isinstance(value, list) else value.keys()
    for key in keys:
        if isinstance(value[key], float):
            value[key] = int(value[key])
        else:
            _normalize_table_indices(value[key])


def filter_record_references(record: dict, notices: list[Notice]) -> None:
    """逐轮剔除歧义编号及其依赖，依据曲线记录重建实验曲线反向引用。"""
    while True:
        notice_count = len(notices)
        problems = _reference_problems(record, notices=notices)
        if not problems and len(notices) == notice_count:
            break
        for (collection, index), reason in problems.items():
            notices.append(("invalid_record_reference", f"{collection} 第 {index + 1} 条已剔除。{reason}",
                            {"collection": collection, "record": record[collection][index]}))
        for collection in REGISTRIES:
            record[collection] = [
                item for index, item in enumerate(record[collection]) if (collection, index) not in problems
            ]
    series_by_run = _series_by_run(record)
    for index, run in enumerate(record["experiment_runs"], 1):
        if "series_set_ids" not in run:
            continue
        expected = series_by_run.get(run["run_id"], [])
        if run["series_set_ids"] != expected:
            if set(run["series_set_ids"]) != set(expected) or len(run["series_set_ids"]) != len(expected):
                notices.append(("inconsistent_series_reference", f"第 {index} 条实验的曲线编号已按有效曲线整理。"))
            run["series_set_ids"] = expected


def validate_references(record: dict) -> None:
    """拒绝重复编号、悬空引用、类别错配和不一致的实验曲线关联。"""
    if problems := _reference_problems(record):
        raise ValueError(next(iter(problems.values())))
    sources = {item["evidence_id"] for item in record["evidence"]
               if item["document_id"] == record["document"]["document_id"]}
    if evidence_references(record["document"]) - sources:
        raise ValueError("论文题录引用了不存在或不属于本文的原文证据")
    series_by_run = _series_by_run(record)
    for run in record["experiment_runs"]:
        if set(run.get("series_set_ids", [])) != set(series_by_run.get(run["run_id"], [])):
            raise ValueError("规范 JSON 中实验和曲线的双向编号不一致")


def validate_shared_sample_registry(shared: dict, *, record_id: str, evidence_ids: set[str], notices: list[Notice]) -> None:
    """在并行提取前核对已提交的样品及其必要引用。"""
    for kind, message, *details in notices:
        if (kind in {"invalid_record_shape", "invalid_evidence_reference", "invalid_sample_state_id"}
                and details and details[0].get("collection") == "sample_states"):
            raise ValueError(f"共用资料有样品状态未通过校验。{message}")

    lineage = {state["sample_state_id"]: state.get("parent_state_ids", []) for state in shared["sample_states"]}
    route_targets = {target for route in shared["synthesis_routes"] for target in route["target_sample_state_ids"]}
    if missing := route_targets - lineage.keys():
        raise ValueError(f"共用资料的制备目标样品未登记：{', '.join(sorted(missing))}。")
    if not lineage:
        return
    try:
        TopologicalSorter(lineage).prepare()
    except CycleError as error:
        raise ValueError("共用资料的样品前序状态形成循环。") from error

    # 使用成品的剔除规则追踪样品是否因前序状态、批次或制备路线失效而消失。
    candidate = {
        **{name: deepcopy(shared.get(name, [])) for name in REGISTRIES},
        "record_id": record_id,
        "document": shared["document"],
        "evidence": [{"evidence_id": ref} for ref in evidence_ids],
    }
    filter_record_references(candidate, [])
    lost = lineage.keys() - {state["sample_state_id"] for state in candidate["sample_states"]}
    if lost:
        raise ValueError(f"共用资料的样品关联无效，请核对批次、前序状态和制备路线：{', '.join(sorted(lost))}。")


def evidence_references(value: object) -> set[str]:
    """收集需从本次解析正文物化的出处编号。"""
    refs = set()
    for key, child in _fields(value):
        if key == "evidence_ids":
            refs.update(child)
        elif key in {"source_cell", "source_text"}:
            refs.add(child["evidence_id"])
        elif key == "field_sources":
            refs.update(hint["evidence_id"] for hint in child)
        elif key == "subject_evidence_id":
            refs.add(child)
    return refs


def remap_record_ids(value: dict | list, ids_by_type: dict[str, dict[str, str]]) -> None:
    """按编号类别重绑批次记录的声明、关联和按样品取值。"""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                remap_record_ids(item, ids_by_type)
        return
    for key, child in value.items():
        field = paper_reference_field(key)
        if key in _BATCH_MAPS:
            batch_ids = ids_by_type.get("sample_batch_id", {})
            value[key] = {batch_ids.get(old, old): parameter for old, parameter in child.items()}
        elif field in ids_by_type and not isinstance(child, dict):
            ids = ids_by_type[field]
            value[key] = (list(dict.fromkeys(ids.get(old, old) for old in child))
                          if isinstance(child, list) else ids.get(child, child))
        elif key not in _DYNAMIC_MAPS and isinstance(child, (dict, list)):
            remap_record_ids(child, ids_by_type)


def field_pointer(*parts: str) -> str:
    """生成同一记录内的 JSON Pointer，保留论文原始字段名。"""
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


def _filter_sample_field_sources(item, collection, validator, source_ids, notices, location):
    """修正可唯一定位的参数路径并独立隔离错误出处。"""
    field = "baseline_measurements" if collection == "sample_states" else "factor_assignments"
    factors = item.get(field, {})
    paths = {f"/{field}/{name}": field_pointer(field, name) for name in factors} if isinstance(factors, dict) else {}
    known_paths = {field_pointer(name) for name in item.keys() - {"evidence_ids", "field_sources", field}}
    known_paths.update(paths.values())

    raw_hints = item["field_sources"]
    accepted = []
    for index, hint in enumerate(raw_hints if isinstance(raw_hints, list) else [None], 1):
        path = hint.get("path") if isinstance(hint, dict) else None
        if isinstance(path, str) and path in paths and path not in known_paths:
            hint = {**hint, "path": paths[path]}
        if validator.is_valid(hint) and hint["path"] in known_paths and hint["evidence_id"] in source_ids:
            accepted.append(hint)
            continue
        label = path[:160] if isinstance(path, str) and path else f"第 {index} 项"
        notices.append(("unverified_sample_field_source", f"{location}的字段出处 {label} 待核对。",
                        {"collection": collection, "record": {
                            REGISTRIES[collection]: item.get(REGISTRIES[collection]),
                            "evidence_ids": item.get("evidence_ids", []),
                        }}))
    return {**item, "field_sources": accepted}


def _reference_problems(record: dict, *, notices: list[Notice] | None = None) -> dict[RecordPosition, str]:
    """找出编号声明或引用有问题的记录位置。"""
    ids = defaultdict(set)
    owners = defaultdict(list)
    problems = {}
    duplicate_steps = defaultdict(set)

    def register(field, value, position=None):
        """登记编号类别，并保留重复声明的位置。"""
        ids[field].add(value)
        owners[value].append(position)

    register("record_id", record["record_id"])
    register("document_id", record["document"]["document_id"])
    for collection, field in REGISTRIES.items():
        for index, item in enumerate(record[collection]):
            position = (collection, index)
            register(field, item[field], None if collection == "evidence" else position)
            if collection == "synthesis_routes":
                for step_index, operation in enumerate(item["operations"], 1):
                    step_position = (*position, step_index)
                    register("operation_id", operation["operation_id"], step_position)
                    if intermediate := operation.get("output_intermediate_id"):
                        if intermediate in ids["sample_state_id"]:
                            # 同一物料已由样品登记拥有身份，制备产物只引用该状态。
                            ids["intermediate_id"].add(intermediate)
                        else:
                            register("intermediate_id", intermediate, step_position)
                    for reagent in operation.get("reagent_uses", []):
                        register("reagent_use_id", reagent["reagent_use_id"], step_position)
    for value, positions in owners.items():
        if len(positions) > 1:
            if positions.count(None) > 1:
                raise ValueError("规范 JSON 的文档或原文编号重复")
            for position in positions:
                if position is None:
                    continue
                if notices is not None and len(position) == 3:
                    duplicate_steps[position[:2]].add(position[2])
                else:
                    problems[position[:2]] = f"记录编号重复（{value}），无法确定归属。"
    series_runs = {run["run_id"] for run in record["experiment_runs"] if "series_set_ids" in run}
    series_by_id = {series["series_set_id"]: series for series in record["series_sets"]}
    runs = {run["run_id"]: run for run in record["experiment_runs"]}
    try:
        TopologicalSorter({key: run.get("input_run_ids", []) for key, run in runs.items()}).prepare()
    except CycleError as error:
        cycle = set(error.args[1])
        for index, run in enumerate(record["experiment_runs"]):
            if run["run_id"] in cycle:
                problems[("experiment_runs", index)] = "实验输入引用形成循环。"
    for collection in REGISTRIES:
        for index, item in enumerate(record[collection]):
            position = (collection, index)
            if position in problems:
                continue
            if collection == "series_sets" and item["run_id"] not in series_runs:
                problems[position] = "对应实验没有可登记该曲线的字段。"
                continue
            if collection == "series_sets":
                run = runs[item["run_id"]]
                if notices is None and any(_curve_member_has_unknown_subject(member, run)
                                           for member in item["series_members"]):
                    problems[position] = "曲线的样品或物质未在对应实验中登记。"
                    continue
            if (collection == "observations" and item["observation_type"] in {
                "quantitative_measurement", "reported_result", "result_group",
            } and ("run_id" in item or "review_status" not in item)):
                run = runs.get(item.get("run_id"))
                if run is None:
                    problems[position] = "观测引用了不存在的实验。"
                    continue
                samples = item.get("sample_state_ids", [])
                if item.get("sample_state_id") is not None:
                    samples = [item["sample_state_id"]]
                if not set(samples) <= set(run.get("sample_state_ids", [])):
                    problems[position] = "观测样品未在所关联实验中登记。"
                    continue
                entities = [item.get("entity_id"), *item.get("ordered_species_pair", {}).values()]
                if notices is None and isinstance(results := item.get("results"), list):
                    entities.extend(result.get("entity_id") for result in results)
                if not (set(entities) - {None}) <= set(run.get("species_entity_ids", [])):
                    problems[position] = "观测物种未在所关联实验中登记。"
                    continue
                if series_id := item.get("series_set_id"):
                    series = series_by_id.get(series_id, {})
                    members = {member["sample_state_id"] for member in series.get("series_members", [])} - {None}
                    if series.get("run_id") != item["run_id"] or (members and not set(samples) <= members):
                        reason = "观测引用的曲线与实验或样品归属不一致。"
                        if notices is None:
                            problems[position] = reason
                            continue
                        notices.append(("invalid_observation_series", f'{item["observation_id"]}: {reason}'))
                        del item["series_set_id"]
            child_field = _INDEPENDENT_MEMBERS.get(collection)
            if notices is not None and child_field and isinstance(item.get(child_field), list):
                kept = []
                for member_index, member in enumerate(item[child_field], 1):
                    reason = (
                        "步骤编号重复，无法确定归属。" if member_index in duplicate_steps.get(position, ())
                        else _reference_error(member, ids, owners)
                    )
                    if not reason and collection == "observations" and (entity := member.get("entity_id")):
                        if entity not in run["species_entity_ids"]:
                            reason = "结果的物种未在所关联实验中登记。"
                    if not reason and collection == "series_sets" and _curve_member_has_unknown_subject(member, run):
                        reason = "曲线成员的样品或物质未在关联实验中登记。"
                    if reason:
                        notices.append((
                            "invalid_member_reference",
                            f"{collection} 第 {index + 1} 条的 {child_field} 第 {member_index} 项已剔除。{reason}",
                            {"collection": collection, "record": {**item, child_field: [member]}},
                        ))
                    else:
                        kept.append(member)
                item[child_field] = kept
            ignore_series = notices is not None and collection == "experiment_runs"
            if reason := _reference_error(item, ids, owners, ignore_series=ignore_series):
                problems[position] = reason
    return problems


def _reference_error(item, ids, owners, *, ignore_series=False) -> str | None:
    """找出记录中第一个无法解析的编号。"""
    for key, value in _fields(item):
        if ignore_series and key == "series_set_ids":
            continue
        field = paper_reference_field(key)
        if key in _BATCH_MAPS:
            invalid = value.keys() - ids["sample_batch_id"]
        elif field == "record_id" or field in _TYPED_REFERENCES:
            allowed = owners if field == "record_id" else ids[field]
            refs = value if isinstance(value, list) else [value]
            invalid = any(ref is not None and ref not in allowed for ref in refs)
        else:
            continue
        if invalid:
            return f"{key} 包含不存在或类别错误的编号。"
    return None


def paper_reference_field(key: str) -> str | None:
    """还原规范文档中的引用类别，普通编号字段没有引用目标。"""
    name = key[:-1] if key.endswith("_ids") else key
    field = _REFERENCE_ALIASES.get(name, name)
    return field if field in _TYPED_REFERENCES or field == "record_id" else None


def _curve_member_has_unknown_subject(member, run) -> bool:
    """辨认尚未在该实验登记的单个曲线成员。"""
    sample, entity = member["sample_state_id"], member["entity_id"]
    return (sample is not None and sample not in run["sample_state_ids"]
            or entity is not None and entity not in run["species_entity_ids"])


def _series_by_run(record: dict) -> dict[str, list[str]]:
    """按实验收集当前曲线编号。"""
    result = defaultdict(list)
    for series in record["series_sets"]:
        result[series["run_id"]].append(series["series_set_id"])
    return result


def _fields(value):
    """遍历嵌套记录的字段和值。"""
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(child, dict) and (
                child.keys() == {"raw_text", "value", "unit"} or child.get("kind") in ("scalar", "range")
            ):
                # 原文参数名属于论文内容，不按名称解释为编号引用。
                continue
            yield key, child
            if key not in _DYNAMIC_MAPS and key != "_correction":
                yield from _fields(child)
    elif isinstance(value, list):
        for child in value:
            yield from _fields(child)
