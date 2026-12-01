"""为并发抽取产生的新增事实分配编号。"""

from collections import defaultdict

from yuxi.knowledge.adsorption_contract import REGISTRIES, remap_record_ids


def assign_batch_ids(record: dict, answer: dict, batch: str) -> None:
    """重绑新增事实和组内引用，沿用全篇已经登记的身份。"""
    overrides = {}
    references = defaultdict(set)
    for collection in ("observations", "mechanism_claims", "missing_information"):
        key = REGISTRIES[collection]
        known = {item[key] for item in record[collection]}
        prefix = "obs" if key == "observation_id" else key.removesuffix("_id")
        ids = {}
        for index, item in enumerate(answer.get(collection, ()), 1):
            local = item[key]
            if local not in known:
                canonical = ids.setdefault(local, f"{prefix}:{batch}:{index}")
                references[local].add(canonical)
        overrides[key] = ids
    overrides["record_id"] = {
        local: next(iter(matches)) for local, matches in references.items() if len(matches) == 1
    }
    remap_record_ids(answer, overrides)
