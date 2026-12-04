"""按文档汇总各环节的模型用量：只查数据库，按固定顺序判定每个环节的状态。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from yuxi.knowledge.base import FileStatus
from yuxi.knowledge.chunking.ragflow_like.presets import map_to_internal_parser_id, resolve_chunk_processing_params
from yuxi.knowledge.graphs.milvus_graph_service import GRAPH_CONFIG_KEY, GRAPH_TASK_TYPE
from yuxi.repositories.knowledge_base_repository import KnowledgeBaseRepository
from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.knowledge_structure_repository import KnowledgeStructureRepository
from yuxi.services.model_usage import COUNT_KEYS, coerce_stage_record, summarize_totals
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
)
LABELS = dict(STAGES)
PARSE_STAGES = tuple(key for key, _ in STAGES[:7])
OCR_STAGES = frozenset({"ocr_engine", "ocr_review"})
NON_MODEL_STAGES = frozenset({"ocr_engine"})
VECTOR_STAGES = frozenset({"chunking_embedding", "embedding"})
ACTIVE_STATUSES = frozenset({"pending", "running"})
# 任务超时上限 6 小时再加 1 小时；进行中的记录超过这个时间按中断处理。
STALE_AFTER = timedelta(hours=7)
GRAPH_VECTOR_NOTE = "图谱实体与关系的向量化按知识库分批处理，一批里混合多篇文档，无法按单篇文档统计，未计入上表。"
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens")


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


def _moment(value) -> datetime | None:
    """解析库内记录的 ISO 时间；列里的时间对象统一到 UTC。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _stale(value) -> bool:
    """进行中的记录距今超过任务超时上限加 1 小时即视为中断；时间无法读取时同样按中断处理。"""
    moment = _moment(value)
    return moment is None or utc_now() - moment > STALE_AFTER


def _earliest(values) -> str | None:
    """取最早的时间字符串；带与不带微秒的字符串不能直接按字面比较。"""
    moments = [(_moment(value), value) for value in values if isinstance(value, str)]
    moments = [item for item in moments if item[0] is not None]
    return min(moments, key=lambda item: item[0])[1] if moments else None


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


def _status_text(view: dict, graph_reasons=()) -> str:
    """状态补充说明只用固定文案，多种情况用“；”连接。"""
    parts = []
    if view["unknown_usage_requests"]:
        parts.append(f"{view['unknown_usage_requests']} 次请求未取得用量")
    if view["key"] == "figure_analysis":
        remaining = (view["items_total"] or 0) - (view["items_done"] or 0)
        if remaining > 0:
            parts.append(f"{remaining} 张图片未完成")
    parts.extend(f"{count} 个分块{reason}" for count, reason in graph_reasons)
    if view["status"] == "interrupted":
        parts.append("任务已结束，未落库的用量未记录")
    if view["key"] == "embedding" and view["status"] == "failed":
        parts.append("入库失败，已保留已完成批次的用量")
    return "；".join(parts)


def _graph_record(usages: list[dict], model) -> dict:
    """各块用量之和；某个 token 字段在任一有响应的块里未知时，汇总后该字段为空。"""
    record = {key: sum(item[key] for item in usages) for key in (*COUNT_KEYS, "returned")}
    for key in ("call_seconds", "queue_seconds"):
        record[key] = round(sum(item[key] for item in usages), 2)
    record["output_applicable"] = all(item["output_applicable"] for item in usages)
    for name in _TOKEN_FIELDS:
        values = [item[name] for item in usages if item["responses"]]
        record[name] = sum(values) if values and None not in values else None
    record.update(
        kind="model",
        status="completed",
        scope_id=None,
        model=model if isinstance(model, str) and model else None,
        started_at=_earliest(item["started_at"] for item in usages),
        recorded_at=_earliest(item["recorded_at"] for item in usages),
        finished_at=None,
        items_total=None,
        items_done=None,
        items_unit="块",
        batch_size=None,
        retried_items=None,
    )
    return record


def _graph_view(chunks: list[dict], config: dict) -> tuple[dict, bool]:
    """按文件聚合各块的图谱用量；任一块的用量不合法时整环节不可读取，不聚合、不跳过。"""
    succeeded = failed = pending = unrecorded = invalid = 0
    has_usage = False
    usages = []
    for item in chunks:
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        state = details.get("status") or "pending"
        if state == "succeeded":
            succeeded += 1
        elif state == "failed":
            failed += 1
        else:
            pending += 1
        raw = details.get("usage")
        if raw is None:
            unrecorded += state == "succeeded"
            continue
        has_usage = True
        record = coerce_stage_record(raw)
        if record is None:
            invalid += 1
        else:
            usages.append(record)
    if not config.get("locked") or not config.get("extractor_type"):
        status = "not_requested"
    elif not succeeded and not has_usage:
        status = "not_run"
    elif invalid:
        status = "unreadable"
    elif failed or pending or unrecorded:
        status = "incomplete"
    else:
        status = "completed"
    # 模型取各块用量里最近一次记录的模型标识：它反映实际抽取用的模型，不依赖知识库当前的配置。
    floor = datetime.min.replace(tzinfo=UTC)
    latest = max(
        (item for item in usages if item["model"]), key=lambda item: _moment(item["recorded_at"]) or floor, default=None
    )
    record = (
        _graph_record(usages, latest["model"] if latest else None)
        if usages and status not in {"unreadable", "not_requested"}
        else None
    )
    view = _view("graph_extraction", status, record)
    view.update(
        items_total=len(chunks),
        items_done=succeeded,
        unrecorded_chunks=unrecorded,
        since=record["recorded_at"] if record else None,
    )
    reasons = []
    if unrecorded:
        reasons.append((unrecorded, "抽取于用量统计上线前，未记录"))
    if failed:
        reasons.append((failed, "抽取失败"))
    if pending:
        reasons.append((pending, "待抽取"))
    view["status_text"] = _status_text(view, reasons)
    return view, has_usage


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


def _is_pdf(record) -> bool:
    name = str(record.minio_url or record.filename or "").split("?", 1)[0].rsplit("/", 1)[-1].lower()
    return (record.file_type or "").lower() == "pdf" or name.endswith(".pdf")


def _parse_applicable(key: str, *, is_pdf: bool, vision: bool, ocr: bool) -> bool:
    """插图在两条链路里都会写入初始状态，其余解析环节只属于所在链路。"""
    if not is_pdf:
        return False
    if key == "figure_analysis":
        return vision or ocr
    return ocr if key in OCR_STAGES else vision


async def read_document_model_usage(kb_id: str, file_id: str) -> dict:
    """读取一份文档各环节的用量；文件不存在、不属于该知识库或为文件夹时抛 DocumentUsageNotFound。"""
    record = await KnowledgeFileRepository().get_by_file_id(file_id, kb_id=kb_id)
    if record is None or record.is_folder:
        raise DocumentUsageNotFound(f"文件 {file_id} 不存在或不属于知识库 {kb_id}")
    kb = await KnowledgeBaseRepository().get_by_kb_id(kb_id)
    async with pg_manager.get_async_session_context() as session:
        revision = await KnowledgeStructureRepository().latest(session, kb_id=kb_id, file_id=file_id)
    chunks = await KnowledgeChunkRepository().list_graph_usage_by_file_id(file_id)

    # 两个参数列正常总是对象；被直接改库改坏时按空参数处理，不让读取接口报错。
    file_params = record.processing_params if isinstance(record.processing_params, dict) else None
    kb_params = kb.additional_params if kb is not None and isinstance(kb.additional_params, dict) else None
    params = dict(file_params or {})
    preset = resolve_chunk_processing_params(kb_params, file_params, None)["chunk_preset_id"]
    is_pdf = _is_pdf(record)
    vision = is_pdf and params.get("pdf_parse_mode", "ocr") == "model"
    ocr = is_pdf and not vision and str(params.get("ocr_engine") or "").strip() == "oxr_ocr"
    status = record.status
    ever_parsed = bool(record.markdown_file or record.parse_assets_file)

    usage = record.model_usage
    broken = usage is not None and (not isinstance(usage, dict) or usage.get("schema_version") != 1)
    stored = usage if usage is not None and not broken else {}
    pointer = record.parse_assets_file or ""
    # 解析记录与附属指针在同一条语句写入；两者指向不同版本意味着数据损坏。
    mismatch = (
        bool(pointer)
        and any(key in stored for key in PARSE_STAGES)
        and stored.get("parse_attempt_id") != pointer.rsplit("/", 2)[-2]
    )

    views = {}
    has_usage = False
    for key in PARSE_STAGES:
        applicable = _parse_applicable(key, is_pdf=is_pdf, vision=vision, ocr=ocr)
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
            fresh = status in {FileStatus.PARSED, FileStatus.UPLOADED}
            views["chunking_embedding"] = _view("chunking_embedding", "not_run" if fresh else "not_recorded")
    else:
        views["chunking_embedding"] = _stored_view(
            "chunking_embedding", stored["chunking_embedding"], never_parsed=False
        )

    raw = None if broken else stored.get("embedding")
    embedding_record = None if raw is None else coerce_stage_record(raw)
    if broken or (raw is not None and embedding_record is None):
        embedding_status = "unreadable"
    elif status == FileStatus.INDEXING:
        # 文件状态优先于记录：入库进行中时记录可能停在认领时的空值。
        embedding_status = "running"
    elif embedding_record is None:
        embedding_status = "not_run" if status in {FileStatus.PARSED, FileStatus.UPLOADED} else "not_recorded"
    elif embedding_record["status"] in ACTIVE_STATUSES:
        embedding_status = "interrupted"
    else:
        embedding_status = embedding_record["status"]
    views["embedding"] = _view("embedding", embedding_status, embedding_record)

    if not (is_pdf and preset == "paper"):
        views["structure"] = _view("structure", "not_applicable")
    elif revision is None:
        views["structure"] = _view("structure", "not_run")
    else:
        raw = revision.model_usage
        structure_record = None if raw is None else coerce_stage_record(raw)
        if raw is not None and structure_record is None:
            structure_status = "unreadable"
        elif revision.status == "pending":
            fresh = structure_record is not None and structure_record["status"] == "running"
            structure_status = "running" if fresh and not _stale(revision.created_at) else "pending"
        elif raw is None:
            structure_status = "not_recorded"
        elif revision.status in {"failed", "cancelled"} and structure_record["status"] == "running":
            structure_status = "interrupted"
        else:
            structure_status = structure_record["status"]
        views["structure"] = _view("structure", structure_status, structure_record)
        views["structure"]["scope_id"] = revision.revision_id

    config = dict(kb_params or {}).get(GRAPH_CONFIG_KEY)
    if not chunks:
        # 入库完成却没有分块，本文档不经过图谱抽取；尚未完成入库的文档则还没有轮到它。
        views["graph_extraction"] = _view(
            "graph_extraction", "not_applicable" if status == FileStatus.INDEXED else "not_run"
        )
    else:
        views["graph_extraction"], has_usage = _graph_view(chunks, config if isinstance(config, dict) else {})

    stages = [views[key] for key, _ in STAGES]
    for view in stages:
        if not view["status_text"]:
            view["status_text"] = _status_text(view)

    graph_active = False
    if chunks:
        active_task = await tasker.find_task_by_payload(
            task_type=GRAPH_TASK_TYPE, payload_match={"kb_id": kb_id}, statuses=set(ACTIVE_STATUSES)
        )
        graph_active = active_task is not None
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
        "last_unpublished_parse": _unpublished(stored.get("last_unpublished_parse")),
        "totals": summarize_totals(stages),
        "notes": [GRAPH_VECTOR_NOTE] if has_usage else [],
    }
