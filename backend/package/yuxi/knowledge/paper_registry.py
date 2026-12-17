"""为并发抽取产生的新增事实分配编号。"""

from yuxi.knowledge.adsorption_contract import REGISTRIES, remap_record_ids


def assign_batch_ids(answer: dict, batch: str, series_ids: dict) -> None:
    """每条新增事实独立编号。组内引用已在阶段入口排除歧义，只能指向本批观测、曲线或实验。"""
    observations = {}
    for collection in ("observations", "mechanism_claims", "missing_information"):
        key = REGISTRIES[collection]
        prefix = "obs" if key == "observation_id" else key.removesuffix("_id")
        for index, item in enumerate(answer.get(collection, ()), 1):
            local = item[key]
            item[key] = f"{prefix}:{batch}:{index}"
            if collection == "observations":
                observations[local] = item[key]
    remap_record_ids(answer.get("mechanism_claims", []), {"observation_id": observations})
    remap_record_ids(answer.get("missing_information", []), {"record_id": {**series_ids, **observations}})
