"""独立人工验收。先冻结原文清单，再逐项核对首次下载的 V5 JSON。"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

DATA = ("document", "experiment", "sample_condition", "result", "curve", "claim", "missing")
CATEGORIES = (*DATA, "main_experiment", "review")


def read_file(path):
    """指纹和内容使用同一次读取的字节。"""
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), data.decode("utf-8-sig")


def unique_fields(pairs):
    """防止重复键覆盖人工判定。"""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 中有重复键")
    return result


def download_number(raw):
    """与首次导出指纹一致，忽略整数值浮点的写法。"""
    value = float(raw)
    return int(value) if value.is_integer() else value


def load_json(path):
    """读取本地验收材料。"""
    digest, text = read_file(path)
    data = json.loads(text, object_pairs_hook=unique_fields, parse_float=download_number)
    if not isinstance(data, dict):
        raise ValueError("验收文件顶层须为对象")
    return digest, data


def pointer(key):
    """转义 JSON Pointer 的单段路径。"""
    return str(key).replace("~", "~0").replace("/", "~1")


def fields(item, path, names):
    """展开实际存在的独立条件、配方因素和拟合参数。"""
    for name in names:
        values = item.get(name)
        if isinstance(values, dict):
            for key in values:
                yield "sample_condition", f"{path}/{name}/{pointer(key)}"
        elif isinstance(values, list):
            for index in range(len(values)):
                yield "sample_condition", f"{path}/{name}/{index}"


def output_items(paper, groups):
    """按交付事实展开核对单元，组内条件和证据随相应结果核对。"""
    if not paper.get("record_id") or not paper["document"].get("title"):
        raise ValueError("请使用同版下载的完整论文 JSON")
    for name in ("evidence", "chemical_entities", "material_identities", "sample_batches", "sample_states",
                 "synthesis_routes", "experiment_runs", "series_sets", "observations", "mechanism_claims",
                 "missing_information", "validation_issues"):
        if not isinstance(paper[name], list):
            raise ValueError(f"下载文件中缺少完整的 {name}")
    if any("review_resolution" in row for row in paper["validation_issues"]) or any(
        "review_status" in row for row in paper["observations"]
    ):
        raise ValueError("请提供人工校对前的首次下载文件")
    for i, _ in enumerate(groups):
        yield "main_experiment", f"/coverage/experiment_inventory/{i}"
    for key, value in paper["document"].items():
        if key not in {"document_id", "pdf_page_to_printed_page", "field_evidence", "custom_parameters"} and value:
            yield "document", f"/document/{pointer(key)}"
    for name, category in (
        ("experiment_runs", "experiment"), ("chemical_entities", "sample_condition"),
        ("material_identities", "sample_condition"), ("sample_batches", "sample_condition"),
        ("sample_states", "sample_condition"), ("synthesis_routes", "sample_condition"),
        ("mechanism_claims", "claim"), ("missing_information", "missing"), ("validation_issues", "review"),
    ):
        for i, item in enumerate(paper[name]):
            path = f"/{name}/{i}"
            if name == "validation_issues" and not item.get("review_kind"):
                continue
            if name == "missing_information" and (item.get("review_task_ids") or item["status"] == "needs_review"):
                continue
            if name != "synthesis_routes":
                yield category, path
            yield from fields(item, path, (
                "factor_assignments", "conditions", "feed", "adsorptives",
                "calculation_settings", "parameter_definitions",
            ))
            for key in ("temperature", "pressure", "pressure_domain", "loading_domain", "equation_reported"):
                if item.get(key) is not None:
                    yield "sample_condition", f"{path}/{key}"
            for key in ("model_parameters", "fit_quality_summary", "baseline_measurements"):
                for label in item.get(key) or {}:
                    yield "result", f"{path}/{key}/{pointer(label)}"
            for k, op in enumerate(item.get("operations", [])):
                child = f"{path}/operations/{k}"
                yield "sample_condition", child
                yield from fields(op, child, ("conditions", "reagent_uses"))
    for i, obs in enumerate(paper["observations"]):
        path = f"/observations/{i}"
        results = obs.get("results")
        if results is None:
            paths = [path]
        else:
            keys = results if isinstance(results, dict) else range(len(results))
            paths = [f"{path}/results/{pointer(key)}" for key in keys]
        for result in paths:
            yield "result", result
        for name in obs.get("result_details", {}):
            yield "result", f"{path}/result_details/{pointer(name)}"
    for i, series in enumerate(paper["series_sets"]):
        path = f"/series_sets/{i}"
        for k, member in enumerate(series["series_members"]):
            child = f"{path}/series_members/{k}"
            yield "curve", child
            for n, _ in enumerate(member.get("data_points") or []):
                yield "result", f"{child}/data_points/{n}"


def projected_points(paper):
    """列出同实验、同对象且共用出处的已有观测，仅供人工核定同源曲线点。"""
    result = {}
    for i, series in enumerate(paper["series_sets"]):
        for j, member in enumerate(series["series_members"]):
            for k, point in enumerate(member.get("data_points") or []):
                path = f"/series_sets/{i}/series_members/{j}/data_points/{k}"
                for n, obs in enumerate(paper["observations"]):
                    if (obs["run_id"] == series["run_id"] and obs["observation_id"] in series["observation_ids"]
                            and member["sample_state_id"] == obs.get("sample_state_id")
                            and set(obs["evidence_ids"]).intersection(point["evidence_ids"])):
                        result.setdefault(path, []).append(f"/observations/{n}")
    return result


def nonempty(value):
    """判定非空说明或编号。"""
    return isinstance(value, str) and bool(value.strip())


def reference_items(gold, source, digest):
    """要求应提取项可追溯到冻结原文的原句、原格或图注。"""
    if gold.get("source_sha256") != digest or not gold.get("items"):
        raise ValueError("应提取清单为空或原文指纹不一致")
    items = {}
    for row in gold["items"]:
        key = row["id"]
        if (not nonempty(key) or key in items or row["category"] not in CATEGORIES
                or not nonempty(row["expected"]) or not nonempty(row["quote"]) or row["quote"] not in source
                or type(row.get("critical", False)) is not bool):
            raise ValueError("清单编号重复、分类或说明无效，或引文无法在原文定位")
        items[key] = row
    return items


def counts(expected, actual, correct):
    """分母为零时保留不适用，比例范围为零到一。"""
    return {
        "expected": expected, "actual": actual, "correct": correct,
        "coverage": correct / expected if expected else None,
        "precision": correct / actual if actual else None,
    }


def score(review, fingerprints, expected, outputs, points):
    """只统计同类别、一对一、人工确认的正确项。"""
    if any(review.get(k) != v for k, v in fingerprints.items()):
        raise ValueError("原文、参考清单或下载文件已变更，需要重新核对")
    pending, matched, errors, projections = set(outputs), set(), [], {}
    for row in review["items"]:
        key = row["category"], row["path"]
        if key not in pending:
            raise ValueError("判定重复或路径不属于本次下载")
        pending.remove(key)
        match = row["match"]
        if related := row.get("projection_of"):
            if (match is not None or row["error"] is not None or row["critical"] is not False
                    or ("result", related) not in outputs
                    or not any(related == obs or related.startswith(obs + "/results/")
                               for obs in points.get(row["path"], []))):
                raise ValueError("同源坐标必须指向关联观测中的实际结果且不重复计分")
            projections[row["path"]] = related
        elif match is None and nonempty(row["error"]) and type(row["critical"]) is bool:
            errors.append(row)
        elif (nonempty(match) and match in expected and match not in matched
              and expected[match]["category"] == key[0] and row["error"] is None and row["critical"] is False):
            matched.add(match)
        else:
            raise ValueError(f"{key} 缺少判定、重复匹配或类别不一致")
    if pending:
        raise ValueError(f"尚有 {len(pending)} 个输出未判定")
    gold = Counter(row["category"] for row in expected.values())
    actual = Counter(category for category, _ in outputs)
    actual["result"] -= len(projections)
    correct = Counter(expected[key]["category"] for key in matched)
    missing = sorted(expected.keys() - matched)
    totals = [sum(bucket[c] for c in DATA) for bucket in (gold, actual, correct)]
    return {
        **fingerprints, "total": counts(*totals), "projections": projections,
        "categories": {c: counts(gold[c], actual[c], correct[c]) for c in CATEGORIES},
        "matched": sorted(matched), "missing": missing, "errors": errors,
        "critical_missing": [key for key in missing if expected[key].get("critical")],
        "critical_errors": sum(error["critical"] for error in errors),
    }


def evaluate(args):
    """依次产生空白清单、待核对路径和逐篇报告。"""
    digest, source = read_file(args.source)
    if not args.gold and not args.paper and not args.review and not args.cards:
        return {"source_sha256": digest, "items": []}
    if not args.gold or not args.paper:
        raise ValueError("核对下载文件时需同时提供 paper 和 --gold")
    gold_digest, gold = load_json(args.gold)
    expected = reference_items(gold, source, digest)
    paper_digest, paper = load_json(args.paper)
    fingerprints = {"source_sha256": digest, "gold_sha256": gold_digest, "paper_sha256": paper_digest}
    groups = []
    if args.cards:
        fingerprints["cards_sha256"], cards = load_json(args.cards)
        coverage = cards["coverage"]
        actual = json.dumps(paper, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if (cards["status"] != "draft" or cards["schema_version"] != 5 or cards["source_sha256"] != digest
                or coverage["source_check"]["initial_export"]["sha256"] != hashlib.sha256(actual.encode()).hexdigest()):
            raise ValueError("卡片详情、原文和首次下载的 JSON 对应不上")
        groups = coverage["experiment_inventory"]
    else:
        expected = {key: row for key, row in expected.items() if row["category"] != "main_experiment"}
    outputs = list(output_items(paper, groups))
    points = projected_points(paper)
    if not args.review:
        return {**fingerprints, "items": [
            {"category": category, "path": path, "match": None, "error": None, "critical": False,
             **({"projection_of": None, "linked_observations": points[path]} if path in points else {})}
            for category, path in outputs
        ]}
    _, review = load_json(args.review)
    if ("cards_sha256" in review) != bool(args.cards):
        raise ValueError("请沿用生成判定表时的卡片详情文件")
    result = score(review, fingerprints, expected, outputs, points)
    result["verified_initial_export"] = bool(args.cards)
    if not args.cards:
        result["categories"]["main_experiment"] = None
        result["scope"] = "仅核对 JSON，未确认初次下载指纹和主实验计划"
    else:
        result["elapsed_seconds"] = coverage.get("elapsed_seconds")
        result["model_execution"] = coverage.get("model_execution")
    return result


def main():
    """仅向标准输出写入 UTF-8 JSON，原文件保持不变。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("paper", type=Path, nargs="?")
    parser.add_argument("--gold", type=Path)
    parser.add_argument("--cards", type=Path)
    parser.add_argument("--review", type=Path)
    args = parser.parse_args()
    try:
        result = evaluate(args)
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        parser.error(str(error))
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
