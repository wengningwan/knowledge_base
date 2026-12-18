"""从同版本的原句定位人工待核项，沿用工作台的原文建议格式。"""

from __future__ import annotations

import re


def prepare_review_advice(result):
    """仅提供同实验唯一原文摘录，不追加模型调用或替代人的选择。"""
    coverage = result["coverage"]
    paper = result["canonical"]
    sources = {e["evidence_id"]: e["quote_raw"] for e in paper["evidence"]
               if e["provenance_scope"] == "this_work" and e["extraction_origin"] == "text"}
    runs = {run["run_id"]: set(run["evidence_ids"]) for run in paper["experiment_runs"]}
    count = 0
    for issue in paper["validation_issues"]:
        task_id = issue["issue_id"]
        field = issue.get("candidate", {})
        allowed = runs.get(field.get("run_id"))
        if not allowed or "row" in field or not issue.get("review_kind"):
            continue
        comparison = coverage["review_context"].get(task_id, {}).get("comparison")
        term = comparison["name"] if comparison else field.get("raw_text")
        if not term or not term.strip() or len(term) > 180:
            continue
        pattern = re.compile(
            (r"(?<![A-Za-z0-9_])(?<!\d\.)" if term[0].isascii() and term[0].isalnum() else "")
            + re.escape(term)
            + (r"(?![A-Za-z0-9_]|\.\d)" if term[-1].isascii() and term[-1].isalnum() else "")
        )
        excerpts = []
        for ref in issue.get("evidence_ids", ()):
            text = sources.get(ref)
            if ref not in allowed or not text:
                continue
            for match in pattern.finditer(text):
                start = max(0, match.start() - (180 - len(term)) // 2)
                excerpts.append({"evidence_id": ref, "quote": text[start:start + 180], "action": "inspect"})
                if len(excerpts) > 1:
                    break
            if len(excerpts) > 1:
                break
        if len(excerpts) == 1 and len(excerpts[0]["quote"]) >= 8:
            coverage["review_context"].setdefault(task_id, {})["advice"] = excerpts[0]
            count += 1
    coverage["source_check"]["review_advice"] = {
        "status": "local_excerpts" if count else "not_needed", "submitted": 0, "accepted": count,
    }
