"""按文档汇总各环节的模型用量：只查数据库，按固定顺序判定每个环节的状态。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from yuxi.knowledge.base import FileStatus
from yuxi.knowledge.chunking.ragflow_like.presets import map_to_internal_parser_id, resolve_chunk_processing_params
from yuxi.knowledge.graphs.milvus_graph_service import GRAPH_CONFIG_KEY, GRAPH_TASK_TYPE
from yuxi.repositories.knowledge_base_repository import KnowledgeBaseRepository
from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.knowledge_graph_repository import KnowledgeGraphRepository
from yuxi.repositories.knowledge_structure_repository import KnowledgeStructureRepository
from yuxi.services.model_usage import (
    coerce_stage_record,
    graph_usage_summary,
    record_time,
    summarize_totals,
    vector_stage_status,
)
from yuxi.services.task_service import tasker
from yuxi.storage.postgres.manager import pg_manager
from yuxi.utils.datetime_utils import utc_isoformat, utc_now


class DocumentUsageNotFound(Exception):
    """文件不存在、不属于该知识库或为文件夹；路由据此返回 404。"""

STAGES = (
    ("ocr_engine", "OCR 识别"),
    ("ocr_review", "OCR 模型复核"),
    ("model_recognition", "视觉识别"),
    ("recognition_page_review", "逐页校对"),
    ("recognition_seam", "跨页接缝"),
    ("recognition_final", "成稿终审"),
    ("figure_analysis", "插图解析"),
    ("chunking_embedding", "语义分块向量化"),
    ("embedding", "入库向量化"),
    ("structure", "实验卡片结构化"),
    ("graph_extraction", "图谱抽取"),
    ("graph_vector", "实体与关系向量化"),
)
LABELS = dict(STAGES)
PARSE_STAGES = tuple(key for key, _ in STAGES[:7])
OCR_STAGES = frozenset({"ocr_engine", "ocr_review"})
NON_MODEL_STAGES = frozenset({"ocr_engine"})
VECTOR_STAGES = frozenset({"chunking_embedding", "embedding", "graph_vector"})
# 文件行上每次入库都会被替换的两条记录；被替换后转入历史。
INDEX_STAGES = ("embedding", "chunking_embedding")
# 图谱数据被删除或重置之前转入历史的两条记录。
GRAPH_STAGES = ("graph_extraction", "graph_vector")
ACTIVE_STATUSES = frozenset({"pending", "running"})
# 任务超时上限 6 小时再加 1 小时；进行中的记录超过这个时间按中断处理。
STALE_AFTER = timedelta(hours=7)
_FLOOR = datetime.min.replace(tzinfo=UTC)


def _view(key: str, status: str, record: dict | None = None) -> dict:
    """按接口契约补齐环节的全部字段；没有记录或不可读取时数值为空。"""
    view = {
        "key": key,
        "label": LABELS.get(key, key),
        "kind": "non_model" if key in NON_MODEL_STAGES else "model",
        "status": status,
        "status_text": "",
        "scope_id": None,
        "model": None,
        "calls": None,
        "responses": None,
        "failed_requests": None,
        "returned": None,
        "truncated_responses": None,
        "rejected_responses": None,
        "cache_hits": None,
        "input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "cached_input_tokens": None,
        "output_applicable": key not in VECTOR_STAGES,
        "unknown_usage_requests": None,
        "raw_usage_responses": None,
        "normalized_usage_responses": None,
        "total_mismatch_responses": None,
        "call_seconds": None,
        "queue_seconds": None,
        "started_at": None,
        "finished_at": None,
        "recorded_at": None,
        "elapsed_ms": None,
        "pages": None,
        "items_total": None,
        "items_done": None,
        "items_unit": None,
        "batch_size": None,
        "retried_items": None,
        "unrecorded_chunks": None,
        "since": None,
    }
    if record:
        view.update({name: value for name, value in record.items() if name != "status"})
    return view


def _stale(value) -> bool:
    """进行中的记录距今超过任务超时上限加 1 小时即视为中断；时间无法读取时同样按中断处理。"""
    moment = record_time(value)
    return moment is None or utc_now() - moment > STALE_AFTER


def _started(view: dict) -> datetime:
    moment = record_time(view["started_at"])
    return moment if moment is not None else _FLOOR


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _stored_view(key: str, raw, *, never_parsed: bool, stale_statuses=frozenset()) -> dict:
    """库内没有记录时区分从未处理与处理于统计上线之前；记录不合法时为不可读取。"""
    if raw is None:
        return _view(key, "not_run" if never_parsed else "not_recorded")
    record = coerce_stage_record(raw)
    if record is None:
        return _view(key, "unreadable")
    view = _view(key, record["status"], record)
    if record["status"] in stale_statuses and _stale(record["recorded_at"]):
        view["status"] = "interrupted"
    return view


def _status_text(view: dict, graph_reasons=(), notes=()) -> str:
    """状态补充说明只用固定文案，多种情况用“；”连接。"""
    parts = []
    if view["unknown_usage_requests"]:
        parts.append(f"{view['unknown_usage_requests']} 次请求未取得用量")
    if view["key"] == "figure_analysis":
        remaining = (view["items_total"] or 0) - (view["items_done"] or 0)
        if remaining > 0:
            parts.append(f"{remaining} 张图片未完成")
    parts.extend(f"{count} 个分块{reason}" for count, reason in graph_reasons)
    parts.extend(notes)
    if view["status"] == "interrupted":
        parts.append("任务已结束，未落库的用量未记录")
    if view["key"] == "embedding" and view["status"] == "failed":
        parts.append("入库失败，已保留已完成批次的用量")
    return "；".join(parts)


def _graph_view(chunks: list[dict], config: dict) -> dict:
    """按文件聚合各块的图谱抽取用量；任一块的用量不合法时整环节不可读取，不聚合、不跳过。"""
    summary = graph_usage_summary(chunks)
    if not config.get("locked") or not config.get("extractor_type"):
        status = "not_requested"
    else:
        status = summary["status"]
    record = summary["record"] if status not in {"unreadable", "not_requested"} else None
    view = _view("graph_extraction", status, record)
    view.update(
        items_total=summary["items_total"],
        items_done=summary["items_done"],
        unrecorded_chunks=summary["unrecorded_chunks"],
        since=summary["since"],
    )
    reasons = []
    if summary["unrecorded_chunks"]:
        reasons.append((summary["unrecorded_chunks"], "抽取于用量统计上线前，未记录"))
    if summary["failed_chunks"]:
        reasons.append((summary["failed_chunks"], "抽取失败"))
    if summary["pending_chunks"]:
        reasons.append((summary["pending_chunks"], "待抽取"))
    view["status_text"] = _status_text(view, reasons)
    return view


def _unpublished(value) -> dict | None:
    """最近一次未发布的解析尝试原样返回，各环节补上名称并校验形状。"""
    if not isinstance(value, dict):
        return None
    stages = value.get("stages") if isinstance(value.get("stages"), dict) else {}
    views = []
    for key, raw in stages.items():
        record = None if raw is None else coerce_stage_record(raw)
        views.append(_view(key, record["status"] if record else "unreadable", record))
    return {
        "attempt_id": _text(value.get("attempt_id")),
        "status": _text(value.get("status")),
        "started_at": _text(value.get("started_at")),
        "ended_at": _text(value.get("ended_at")),
        "reason": _text(value.get("reason")),
        "stages": views,
    }


def _history_views(raw, keys: tuple[str, ...]) -> list[dict]:
    """历次尝试留下的记录；被替换的进行中记录按中断列出，不能还显示进行中。"""
    views = []
    for entry in raw if isinstance(raw, list) else []:
        for key in keys:
            record = entry.get(key) if isinstance(entry, dict) else None
            if record is None:
                continue
            view = _stored_view(key, record, never_parsed=False)
            if view["status"] in ACTIVE_STATUSES:
                view["status"] = "interrupted"
            views.append(view)
    return views


def _structure_view(revision, *, superseded: bool = False) -> dict:
    """由结构化版本行得到环节视图；被更新版本替换的尝试不可能仍在进行，进行中的记录按中断列出。"""
    raw = revision.model_usage
    record = None if raw is None else coerce_stage_record(raw)
    if raw is not None and record is None:
        status = "unreadable"
    elif revision.status == "pending":
        fresh = record is not None and record["status"] == "running"
        status = "running" if fresh and not _stale(revision.created_at) else "pending"
    elif raw is None:
        status = "not_recorded"
    elif revision.status in {"failed", "cancelled"} and record["status"] == "running":
        status = "interrupted"
    else:
        status = record["status"]
    if superseded and status in ACTIVE_STATUSES:
        status = "interrupted"
    view = _view("structure", status, record)
    view["scope_id"] = revision.revision_id
    return view


def _is_pdf(record) -> bool:
    name = str(record.minio_url or record.filename or "").split("?", 1)[0].rsplit("/", 1)[-1].lower()
    return (record.file_type or "").lower() == "pdf" or name.endswith(".pdf")


def _parse_applicable(key: str, *, is_pdf: bool, vision: bool, ocr: bool, ran_ocr: bool) -> bool:
    """插图解析对所有 PDF 链路写入状态；OCR 识别仅限实际运行引擎的 PDF；复核仅 OXR，识别类仅模型模式。"""
    if not is_pdf:
        return False
    if key == "figure_analysis":
        return True
    if key == "ocr_engine":
        return ran_ocr
    return ocr if key in OCR_STAGES else vision


async def read_document_model_usage(kb_id: str, file_id: str) -> dict:
    """读取一份文档各环节的用量；文件不存在、不属于该知识库或为文件夹时抛 DocumentUsageNotFound。"""
    record = await KnowledgeFileRepository().get_by_file_id(file_id, kb_id=kb_id)
    if record is None or record.is_folder:
        raise DocumentUsageNotFound(f"文件 {file_id} 不存在或不属于知识库 {kb_id}")
    kb = await KnowledgeBaseRepository().get_by_kb_id(kb_id)
    async with pg_manager.get_async_session_context() as session:
        revisions = await KnowledgeStructureRepository().list_by_file(session, kb_id=kb_id, file_id=file_id)
    chunks = await KnowledgeChunkRepository().list_graph_usage_by_file_id(file_id)
    # 图谱向量化的状态取自实体与三元组的实况；没有分块的文档不经过图谱，不必查询（空计数等于没有任何向量记录）。
    vector_counts = (
        await KnowledgeGraphRepository().count_vector_statuses_by_kb_id(kb_id, file_id=file_id) if chunks else {}
    )
    graph_active = False
    if chunks:
        active_task = await tasker.find_task_by_payload(
            task_type=GRAPH_TASK_TYPE, payload_match={"kb_id": kb_id}, statuses=set(ACTIVE_STATUSES)
        )
        graph_active = active_task is not None

    # 两个参数列正常总是对象；被直接改库改坏时按空参数处理，不让读取接口报错。
    file_params = record.processing_params if isinstance(record.processing_params, dict) else None
    kb_params = kb.additional_params if kb is not None and isinstance(kb.additional_params, dict) else None
    params = dict(file_params or {})
    preset = resolve_chunk_processing_params(kb_params, file_params, None)["chunk_preset_id"]
    is_pdf = _is_pdf(record)
    status = record.status
    ever_parsed = bool(record.markdown_file or record.parse_assets_file)

    usage = record.model_usage
    broken = usage is not None and (not isinstance(usage, dict) or usage.get("schema_version") != 1)
    stored = usage if usage is not None and not broken else {}
    # 没有入库记录时：从没解析成功过，或者当前这一版是用量统计上线后发布的（入库认领就会写下记录），
    # 都不可能入过库，按尚未执行；只有上线前发布的版本才可能是上线前入过库而没有记录。
    never_indexed = (
        not ever_parsed
        or bool(stored.get("parse_attempt_id"))
        or status in {FileStatus.PARSED, FileStatus.UPLOADED}
    )
    pointer = record.parse_assets_file or ""
    # 解析记录与附属指针在同一条语句写入；两者指向不同版本意味着数据损坏。
    mismatch = (
        bool(pointer)
        and any(key in stored for key in PARSE_STAGES)
        and stored.get("parse_attempt_id") != pointer.rsplit("/", 2)[-2]
    )

    # 请求可以省略默认引擎，也可能已经为下一轮重做改过参数。当前用量以已发布的同版记录为准。
    vision = is_pdf and params.get("pdf_parse_mode", "ocr") == "model"
    engine = str(params.get("ocr_engine") or "").strip()
    if is_pdf and pointer and not mismatch:
        published = stored.get("ocr_engine")
        if isinstance(published, dict) and _text(published.get("engine")):
            engine, vision = published["engine"], False
        elif "model_recognition" in stored:
            vision = True
    ocr = is_pdf and not vision and engine == "oxr_ocr"
    ran_ocr = is_pdf and not vision and engine not in {"", "disable"}
    views = {}
    for key in PARSE_STAGES:
        applicable = _parse_applicable(key, is_pdf=is_pdf, vision=vision, ocr=ocr, ran_ocr=ran_ocr)
        if broken or (applicable and mismatch):
            views[key] = _view(key, "unreadable")
        elif not applicable:
            views[key] = _view(key, "not_applicable")
        else:
            views[key] = _stored_view(
                key, stored.get(key), never_parsed=not ever_parsed, stale_statuses=ACTIVE_STATUSES
            )

    if broken:
        views["chunking_embedding"] = _view("chunking_embedding", "unreadable")
    elif map_to_internal_parser_id(preset) != "semantic":
        views["chunking_embedding"] = _view("chunking_embedding", "not_applicable")
    elif "chunking_embedding" not in stored:
        if status == FileStatus.INDEXING:
            views["chunking_embedding"] = _view("chunking_embedding", "running")
        else:
            views["chunking_embedding"] = _view("chunking_embedding", "not_run" if never_indexed else "not_recorded")
    else:
        views["chunking_embedding"] = _stored_view(
            "chunking_embedding", stored["chunking_embedding"], never_parsed=False
        )

    raw = None if broken else stored.get("embedding")
    embedding_record = None if raw is None else coerce_stage_record(raw)
    if broken or (raw is not None and embedding_record is None):
        embedding_status = "unreadable"
    elif status == FileStatus.INDEXING and (embedding_record is None or embedding_record["status"] in ACTIVE_STATUSES):
        # 文件状态优先于记录：入库进行中时记录可能停在认领时的空值；记录已有终态（结构化阶段的入库中）按记录展示。
        embedding_status = "running"
    elif embedding_record is None:
        embedding_status = "not_run" if never_indexed else "not_recorded"
    elif embedding_record["status"] in ACTIVE_STATUSES:
        embedding_status = "interrupted"
    else:
        embedding_status = embedding_record["status"]
    views["embedding"] = _view("embedding", embedding_status, embedding_record)

    if not (is_pdf and preset == "paper"):
        views["structure"] = _view("structure", "not_applicable")
        older_structure = []
    elif not revisions:
        views["structure"] = _view("structure", "not_run")
        older_structure = []
    else:
        views["structure"] = _structure_view(revisions[-1])
        # 更早的版本行是一次次真实发生的结构化尝试：发出过请求的计入合计并单独列出。
        older_structure = [
            view
            for view in (_structure_view(item, superseded=True) for item in revisions[:-1])
            if view["calls"]
        ]

    config = dict(kb_params or {}).get(GRAPH_CONFIG_KEY)
    if not chunks:
        # 入库完成却没有分块，本文档不经过图谱抽取；尚未完成入库的文档则还没有轮到它。
        views["graph_extraction"] = _view(
            "graph_extraction", "not_applicable" if status == FileStatus.INDEXED else "not_run"
        )
    else:
        views["graph_extraction"] = _graph_view(chunks, config if isinstance(config, dict) else {})

    raw = None if broken else stored.get("graph_vector")
    vector_record = None if raw is None else coerce_stage_record(raw)
    vector_notes: list[str] = []
    if broken or (raw is not None and vector_record is None):
        vector_status = "unreadable"
    elif vector_record is None and not any(vector_counts.values()):
        # 图谱抽取不适用的文档没有实体与关系可向量化；其余情况是还没有向量化过。
        extraction_status = views["graph_extraction"]["status"]
        vector_status = "not_applicable" if extraction_status in {"not_applicable", "not_requested"} else "not_run"
    elif vector_record is None:
        # 向量已经建好却没有任何用量记录：构建于用量统计上线之前，或用量写入失败。
        vector_status = "not_recorded"
    else:
        # 累计记录只说明消耗，是否做成取决于这些向量记录现在的状态。
        vector_status, reasons = vector_stage_status(
            vector_counts, vector_record["status"], graph_active=graph_active
        )
        vector_notes = [f"{count} 条{reason}" for count, reason in reasons]
    views["graph_vector"] = _view("graph_vector", vector_status, vector_record)
    views["graph_vector"]["status_text"] = _status_text(views["graph_vector"], notes=vector_notes)

    stages = [views[key] for key, _ in STAGES]
    for view in stages:
        if not view["status_text"]:
            view["status_text"] = _status_text(view)

    unpublished = _unpublished(stored.get("last_unpublished_parse"))
    # 当前版本之外有记录的尝试：被替换的入库记录与图谱记录、更早的结构化版本、未发布的解析尝试，
    # 以及处理于用量统计上线之前的未记录占位。合计的额外部分直接取这份清单，计入合计的每一笔都能在清单里找到。
    previous: list[dict] = []
    if not broken:
        previous += [dict(view, attempt="parse") for view in _history_views(stored.get("parse_history"), PARSE_STAGES)]
        previous += [dict(view, attempt="index") for view in _history_views(stored.get("index_history"), INDEX_STAGES)]
        previous += [dict(view, attempt="graph") for view in _history_views(stored.get("graph_history"), GRAPH_STAGES)]
    previous += [dict(view, attempt="structure") for view in older_structure]
    previous += [dict(view, attempt="parse") for view in (unpublished["stages"] if unpublished else [])]
    previous.sort(key=_started)
    polling = (
        status in {FileStatus.PARSING, FileStatus.INDEXING}
        or graph_active
        or any(view["status"] in ACTIVE_STATUSES for view in stages)
    )
    return {
        "schema_version": 1,
        "file_id": file_id,
        "generated_at": utc_isoformat(),
        "poll_after_seconds": 10 if polling else None,
        "showing_previous_parse": status in {FileStatus.PARSING, FileStatus.ERROR_PARSING} and ever_parsed,
        "stages": stages,
        "last_unpublished_parse": unpublished,
        "previous_attempts": previous,
        "totals": summarize_totals(stages, extra=previous),
    }
