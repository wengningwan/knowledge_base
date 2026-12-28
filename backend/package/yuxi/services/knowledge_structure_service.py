"""在原文入库后抽取实验草稿，管理读取、审核及重试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections import Counter

from yuxi.knowledge.adsorption_contract import (
    READABLE_STRUCTURE_VERSIONS,
    STRUCTURE_PROMPT_VERSION,
    STRUCTURE_VERSION,
    REGISTRIES,
    UNRESOLVED_TABLE_METRIC,
    evidence_references,
    output_schema,
    validate_references,
    validate_shape,
)
from yuxi.knowledge.chunking.source import source_sha256
from yuxi.knowledge.experiment_corrections import (
    experiment_correction_tasks,
    record_review_action,
    undo_review_action,
)
from yuxi.knowledge.experiment_review import (
    ExperimentReviewRequest,
    ExperimentReviewValidationError,
    experiment_review_records,
    validate_experiment_review,
)
from yuxi.knowledge.paper_field_evidence import locate_reviewed_table_value
from yuxi.knowledge.paper_parameters import (
    PaperParameterRequest,
    project_parameters,
    retain_current_edits,
    save_parameter_changes,
)
from yuxi.knowledge.paper_review_export import customer_paper, reviewed_paper, reviewed_table_observations
from yuxi.permissions import ResourcePermission
from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.knowledge_structure_repository import (
    KnowledgeStructureRepository,
    StructureConflictError,
    StructureNotFoundError,
    is_structure_failure_message,
)
from yuxi.repositories.task_repository import TaskRepository
from yuxi.services.model_usage import stats_record
from yuxi.services.pdf_model_execution import PdfModelExecutor, PdfModelUnavailable, content_digest, resume_model_digest
from yuxi.services.task_service import TaskContext, tasker
from yuxi.storage.postgres.manager import pg_manager
from yuxi.utils.datetime_utils import utc_isoformat, utc_now
from yuxi.utils.logging_config import logger

TASK_TYPE = "knowledge_structure"


async def finish_index_with_structure(
    *, kb_id, file_id, operator_id, markdown_file, source_hash, data,
    processing_task_id=None, processing_owner=None, usage_patch=None,
):
    """同事务发布原文 indexed 与结构化任务意图，事务提交后才投递。"""
    repo = KnowledgeStructureRepository()
    published_file = None
    structure_task = None

    async def finish(session, task):
        """复用 owning Task 行锁，随后取得文件行锁。"""
        nonlocal published_file, structure_task
        if task is not None and task.cancel_requested:
            raise asyncio.CancelledError("原文入库已取消")
        published_file, kb = await repo.finish_index(
            session, kb_id=kb_id, file_id=file_id, uid=operator_id, markdown_file=markdown_file,
            data=data, task_id=processing_task_id, owner=processing_owner, usage_patch=usage_patch,
        )
        structure_task = await _create_structure_intent(
            session, file=published_file, model_spec=kb.llm_model_spec,
            source_hash=source_hash, operator_id=operator_id, reuse_batches=True,
        )
        # 结构化接管文件终态：新建意图或已有同输入在途任务时保持入库中，成功由 finish_success
        # 置已入库、失败由 finish_failure 落 error_indexing；非 PDF 无结构化环节直接置已入库。
        delegated = structure_task is not None
        if not delegated and _is_pdf_file(published_file):
            latest = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            delegated = latest is not None and latest.status == "pending"
        if delegated:
            published_file.status = "indexing"

    if processing_task_id is not None and processing_owner is not None:
        await TaskContext(processing_task_id, processing_owner).run_owned_transaction(finish)
    elif processing_task_id is None and processing_owner is None:
        async with pg_manager.get_async_session_context() as session:
            await finish(session, None)
    else:
        raise ValueError("入库任务缺少完整执行身份")
    if structure_task is not None:
        await _publish_structure_task(structure_task)
    return published_file


async def read_experiment_cards(kb_id, file_id, *, uid):
    """读取当前文档草稿及任务状态，旧正文版本不作为当前卡片返回。"""
    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            file, _kb = await repo.require_file(
                session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.READ,
            )
            revision = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            if revision is None:
                return {
                    "status": "not_generated", "cards": [], "evidence": [],
                    "source_sha256": await _not_generated_source_sha256(file, kb_id=kb_id, file_id=file_id),
                    "message": (
                        "Paper 分块入库成功后自动生成实验草稿；已有文档可重新入库。"
                        if _is_pdf_file(file) else "规范实验 JSON 需要可核对页码的 PDF 原件。"
                    ),
                }
            coverage = dict(revision.coverage or {})
            result = {
                "status": revision.status, "revision_id": revision.revision_id, "schema_version": revision.schema_version,
                "task_id": revision.task_id, "source_sha256": revision.source_sha256,
                "model_spec": (coverage.get("resume_input") or {}).get("model") or revision.model_spec,
                "saved_batches": len(coverage.get("stage_results") or {}),
                "resume_ready": bool(
                    coverage.get("resume_input") and coverage.get("stage_results")
                    and revision.prompt_version == STRUCTURE_PROMPT_VERSION and revision.schema_version == STRUCTURE_VERSION
                ),
                "coverage": {
                    key: value for key, value in coverage.items()
                    if key not in {
                        "manual_review", "review_candidates", "canonical", "correction_tasks", "numeric_issue_candidates",
                        "experiment_inventory", "parameter_edits", "stage_results", "resume_input", "fact_index", "review_context",
                    }
                },
                "message": revision.error_message or "", "cards": [], "evidence": [],
                "review_status": "machine_only",
                # 结构化失败落库的 error_indexing：分块与向量完好，面板可直接续跑而无需重试入库。
                "structure_only_resume": (
                    file.status == "error_indexing" and is_structure_failure_message(file.error_message)
                ),
            }
            source_check = dict(coverage.get("source_check") or {})
            if "figure_groups" in source_check:
                source_check.pop("figure_groups")
                result["coverage"]["source_check"] = source_check
            if file.markdown_file != revision.markdown_file:
                result.update(status="stale", structure_only_resume=False, message="正文已变化，请重新入库生成当前版本实验草稿。")
                return result
            markdown = await _read_structure_markdown(revision.markdown_file, kb_id=kb_id, file_id=file_id)
            if source_sha256(markdown) != revision.source_sha256:
                result.update(status="stale", structure_only_resume=False, message="正文内容与抽取版本不一致，请重新入库。")
                return result
            if "experiment_inventory" in coverage:
                result["coverage"]["experiment_inventory"] = coverage["experiment_inventory"]
            if revision.status == "draft":
                result["cards"], result["evidence"] = await repo.read_result(session, revision)
                result["canonical_available"] = (
                    revision.schema_version in READABLE_STRUCTURE_VERSIONS and isinstance(coverage.get("canonical"), dict)
                )
                if result["canonical_available"]:
                    groups, sources = await _revision_figure_groups(revision, markdown, result["evidence"])
                    source_check["figure_groups"] = _workspace_figure_groups(groups, sources, markdown, revision)
                    result["coverage"]["source_check"] = source_check
                result["review"] = {
                    "version": coverage.get("manual_review", {}).get("version", 0),
                    "records": list(experiment_review_records(result["cards"], coverage).values()),
                }
                result["review"]["tasks"] = experiment_correction_tasks(
                    coverage, result["evidence"], {item["record_id"]: item for item in result["review"]["records"]},
                )
                if result["canonical_available"]:
                    result["evidence"] = _workspace_evidence(result["evidence"], "quote")
                if coverage.get("review_source") == "canonical":
                    result["review"]["table_observations"] = reviewed_table_observations(coverage)
                if coverage.get("partial_result"):
                    count = sum(not item["resolution"] for item in result["review"]["tasks"])
                    if count:
                        result["message"] = f"已保留可用数据，还有 {count} 项待人工校对。"
                    elif coverage.get("review_source") in {"two_rounds", "source_grounded", "canonical"}:
                        result["message"] = "已保留可用数据。未核实项可在下载 JSON 的校验说明中查看。"
                    else:
                        result["message"] = "已保留可用数据。提取异常可在人工校对页的技术说明中查看。"
                elif not result["cards"]:
                    result["message"] = (
                        "已生成可下载的结构化 JSON，当前结果未归入样品卡。"
                        if result["canonical_available"] else "本次没有组装出带明确出处的实验记录。"
                    )
                elif (revision.coverage or {}).get("source_coverage") == "partial":
                    result["message"] = "已保留完成组装的实验记录，部分内容仍缺少完整的取值或归属证据。"
                else:
                    result["message"] = "实验记录已自动组装，可逐项查看原文出处。"
            elif revision.status == "pending":
                task = await TaskRepository().get_by_id(revision.task_id)
                if task is None:
                    result.update(status="failed", message="实验任务记录不可用，请重试。")
                else:
                    result.update(status=task.status, progress=task.progress, message=task.message or "等待生成实验草稿")
            return result


async def read_inline_figure(kb_id, file_id, *, uid, revision_id, start):
    """只返回当前可读修订中、确属图组成员的内嵌原图。"""
    from yuxi.knowledge.paper_figure_reading import inline_figure_image
    from yuxi.knowledge.paper_sources import figure_image_source

    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            revision, markdown = await _current_paper(repo, session, kb_id, file_id, uid, revision_id)
            _, evidence = await repo.read_result(session, revision)
            groups, sources = await _revision_figure_groups(revision, markdown, evidence)
            for group in groups:
                for ref in group["image_ids"]:
                    source = sources.get(ref, {})
                    if source.get("start_char") != start:
                        continue
                    quote = _figure_quote(markdown, source)
                    url = figure_image_source(quote) if quote else None
                    if url and (image := await asyncio.to_thread(inline_figure_image, url)):
                        return image
    raise StructureNotFoundError("未找到可核对的同版内嵌插图")


async def _revision_figure_groups(revision, markdown, evidence):
    """仅在冻结正文和本版审核范围一致时，恢复图位与旧曲线的明确引用。"""
    from yuxi.knowledge.paper_figures import build_figure_groups
    from yuxi.knowledge.paper_sources import figure_label_matches, read_markdown_paper_sources
    from yuxi.storage.minio import StorageError

    check = revision.coverage.get("source_check") or {}
    if "figure_groups" in check:
        return check["figure_groups"], {
            item["canonical_evidence_id"]: item for item in evidence if item.get("canonical_evidence_id")
        }
    if not evidence:
        return [], {}
    canonical = revision.coverage["canonical"]
    try:
        assets = await _read_structure_assets(revision, None)
    except (StorageError, OSError, ValueError) as exc:
        # 历史附属对象可能已经清理，不能用当前解析版本补图。
        logger.warning("历史图组解析关系不可用 revision_id=%s error=%s", revision.revision_id, type(exc).__name__)
        assets = None
    try:
        indexed, *_ = await asyncio.to_thread(read_markdown_paper_sources, markdown, assets, [])
    except ValueError as exc:
        logger.warning("历史图组原文无法定位 revision_id=%s error=%s", revision.revision_id, type(exc).__name__)
        return [], {}

    # 新旧索引分段可能不同，不能沿用重新编号的 ev:source-N。
    fragments = {ref for source in indexed.values() for ref in source.get("attribution_refs", [])}
    spans = {(item["start_char"], item["end_char"]): item for ref, item in indexed.items() if ref not in fragments}
    counts = Counter(item.get("canonical_evidence_id") for item in evidence)
    originals = {item["evidence_id"]: item for item in canonical.get("evidence", [])}
    sources = {}
    by_span = {}
    aliases = {}
    for item in sorted(evidence, key=lambda row: (not row.get("canonical_evidence_id"), row["evidence_id"])):
        ref = item.get("canonical_evidence_id")
        if ref and counts[ref] != 1:
            continue
        span = item.get("start_char"), item.get("end_char")
        if not all(type(offset) is int for offset in span):
            continue
        source = spans.get(span)
        if not source or source["quote"] != item.get("quote"):
            continue
        page = item.get("page")
        if page and source["page"] and page != source["page"]:
            continue
        if ref in originals and originals[ref].get("quote_raw") != source["quote"]:
            continue
        primary = by_span.setdefault(span, ref or item["evidence_id"])
        if ref:
            aliases[ref] = primary
        if primary in sources:
            continue
        source.pop("attribution_refs", None)
        source["page"] = source["page"] or page
        if item.get("bbox") and not source.get("bbox"):
            source["bbox"] = item["bbox"]
        sources[primary] = source

    groups = build_figure_groups(markdown, sources)
    owners = {}
    for index, group in enumerate(groups):
        group["series_set_ids"] = []
        for ref in (*group["image_ids"], *group["caption_ids"], *group["marker_ids"]):
            owners[ref] = index

    # 旧版审核编号只用于展示。曲线必须显式引用同一组的规范图证，正文提及不参与匹配。
    figures = {ref for ref, item in originals.items() if item.get("extraction_origin") == "figure"}
    for series in canonical.get("series_sets", []):
        refs = evidence_references(series)
        matches = {owners[aliases[ref]] for ref in refs if aliases.get(ref) in owners}
        if len(matches) == 1 and all(aliases.get(ref) in owners for ref in refs & figures):
            group = groups[matches.pop()]
            if figure_label_matches(series.get("source", {}).get("figure"), group["location"]):
                group["series_set_ids"].append(series["series_set_id"])
    return groups, sources


def _workspace_figure_groups(groups, sources, markdown, revision):
    """从已核验的同版原文范围投影图片代理地址，不改写修订或导出。"""
    from yuxi.knowledge.paper_sources import PDF_FIGURE_PLACEHOLDER, figure_image_source
    from yuxi.knowledge.utils.kb_utils import build_kb_image_proxy_url
    from yuxi.services.knowledge_figure_analysis_service import figure_image_object

    _, _, attempt_id = _markdown_object(revision.markdown_file, revision.kb_id, revision.file_id)
    projected = []
    for group in groups:
        # 失效图位也保留空槽，后续分图仍按 image_ids 对齐字段出处。
        images = [None] * len(group["image_ids"])
        warnings = [group["warning"]] if group.get("warning") else []
        for index, ref in enumerate(group["image_ids"]):
            source = sources.get(ref, {})
            quote = _figure_quote(markdown, source)
            if not quote:
                warnings.append("缺少可核对的同版原图出处。")
                continue
            if PDF_FIGURE_PLACEHOLDER.fullmatch(quote):
                warnings.append("此处仅保留了原 PDF 的插图位置。")
                continue
            url = figure_image_source(quote)
            if not url:
                warnings.append("无法确定唯一的原图地址。")
                continue
            if url.startswith("data:image/"):
                images[index] = (
                    f"/api/knowledge/databases/{revision.kb_id}/images/paper/"
                    f"{revision.file_id}/{revision.revision_id}/{source['start_char']}"
                )
                continue
            try:
                image = figure_image_object(
                    url, kb_id=revision.kb_id, file_id=revision.file_id, attempt_id=attempt_id,
                )
            except ValueError:
                warnings.append("无法核实原图属于本次解析，已停止加载。")
                continue
            images[index] = build_kb_image_proxy_url(image)
        item = {**group, "images": images}
        if warnings:
            item["warning"] = " ".join(dict.fromkeys(warnings))
        projected.append(item)
    return projected


def _figure_quote(markdown, source):
    """按同版审核证据的半开区间读取单张原图标记。"""
    start, end = source.get("start_char"), source.get("end_char")
    if (source.get("origin") == "figure" and type(start) is int and type(end) is int
            and 0 <= start < end <= len(markdown)):
        return markdown[start:end]
    return None


async def read_experiment_json(kb_id, file_id, *, uid, revision_id, reviewed=True, workspace=False):
    """在当前正文版本内读取机器底稿或带审核回执的正式导出。"""
    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            revision, _ = await _current_paper(repo, session, kb_id, file_id, uid, revision_id)
            coverage = revision.coverage
            canonical = coverage["canonical"]
            if not reviewed and not workspace:
                return canonical
            editable = coverage.get("review_source") == "canonical"
            if coverage.get("manual_review") and (not workspace or editable):
                cards, evidence = await repo.read_result(session, revision)
                canonical = reviewed_paper(coverage, cards, evidence)
            edits = coverage.get("parameter_edits", {})
            if workspace:
                canonical = {**canonical, "evidence": _workspace_evidence(canonical["evidence"], "quote_raw")}
                if not editable:
                    return {"paper": canonical, "records": {}, "version": 0, "editable": False}
                return {**project_parameters(canonical, edits), "editable": True}
            return _parameter_export(canonical, edits) if editable else canonical


def _workspace_evidence(evidence, field):
    """旧修订的图片标记只供服务端定位，工作台与校对界面均使用鉴权代理。"""
    return [
        {**item, field: ""} if item.get("origin", item.get("extraction_origin")) == "figure"
        and item[field].lstrip()[:4].lower().startswith(("![", "<img")) else item
        for item in evidence
    ]


async def _current_paper(repo, session, kb_id, file_id, uid, revision_id):
    """按文件权限、修订和冻结正文指纹核对规范记录及原图的读取边界。"""
    file, _ = await repo.require_file(
        session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.READ,
    )
    revision = await repo.latest(session, kb_id=kb_id, file_id=file_id)
    if (revision is None or revision.status != "draft" or revision.schema_version not in READABLE_STRUCTURE_VERSIONS
            or not isinstance((revision.coverage or {}).get("canonical"), dict)):
        raise StructureNotFoundError("当前文档还没有可下载的规范 JSON")
    if revision.revision_id != revision_id or file.markdown_file != revision.markdown_file:
        raise StructureConflictError("实验草稿或正文已更新，请刷新后下载")
    markdown = await _read_structure_markdown(revision.markdown_file, kb_id=kb_id, file_id=file_id)
    if source_sha256(markdown) != revision.source_sha256:
        raise StructureConflictError("正文内容已变化，请重新入库")
    return revision, markdown


async def save_paper_parameters(kb_id, file_id, *, uid, change: PaperParameterRequest):
    """保存当前规范记录内的一组参数改动。"""
    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            file, _kb = await repo.require_file(
                session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.MANAGE, lock=True,
            )
            revision = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            if (
                revision is None or revision.status != "draft" or revision.revision_id != change.revision_id
                or revision.source_sha256 != change.source_sha256 or file.markdown_file != revision.markdown_file
                or file.status not in {"indexed", "done"}
            ):
                raise StructureConflictError("论文结果或正文已更新，请重新打开页面")
            coverage = revision.coverage or {}
            if coverage.get("review_source") != "canonical":
                raise ValueError("该历史版本请重新生成结构化结果后编辑参数")
            previous = coverage.get("parameter_edits", {})
            if change.version != previous.get("version", 0) or change.review_version != coverage.get("manual_review", {}).get("version", 0):
                raise StructureConflictError("论文结果已被修改，请重新打开页面")
            markdown = await _read_structure_markdown(revision.markdown_file, kb_id=kb_id, file_id=file_id)
            if source_sha256(markdown) != change.source_sha256:
                raise StructureConflictError("正文内容已变化，请重新入库")
            cards, evidence = await repo.read_result(session, revision)
            paper = reviewed_paper(coverage, cards, evidence)
            edits = save_parameter_changes(paper, previous, change)
            try:
                _parameter_export(paper, edits)
            except ValueError as exc:
                raise ValueError("请保留模板必填项，并检查修改的内容、单位和关联记录") from exc
            await repo.save_parameter_edits(session, revision, edits)
    return {**project_parameters(paper, edits), "editable": True}


async def save_experiment_review(kb_id, file_id, *, uid, change: ExperimentReviewRequest):
    """在文档锁与当前正文版本内保存修改或补录。"""
    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            file, _kb = await repo.require_file(
                session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.MANAGE, lock=True,
            )
            revision = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            if (
                revision is None or revision.status != "draft" or revision.revision_id != change.revision_id
                or revision.source_sha256 != change.source_sha256 or file.markdown_file != revision.markdown_file
                or file.status not in {"indexed", "done"}
            ):
                raise StructureConflictError("实验草稿或正文已更新，请重新打开页面")
            coverage = dict(revision.coverage or {})
            review = coverage.get("manual_review", {})
            if change.version != review.get("version", 0):
                raise StructureConflictError("记录已被修改，请重新打开页面")
            markdown = await _read_structure_markdown(revision.markdown_file, kb_id=kb_id, file_id=file_id)
            if source_sha256(markdown) != change.source_sha256:
                raise StructureConflictError("正文内容已变化，请重新入库")
            cards, evidence = await repo.read_result(session, revision)
            records = experiment_review_records(cards, coverage)
            task = None
            undo = change.action == "undo"
            if undo and (coverage.get("review_source") != "canonical" or not change.task_id
                         or any(value is not None for value in (
                             change.record_id, change.fragment_id, change.resolution, change.fields, change.sample_state_id,
                         ))):
                raise ExperimentReviewValidationError("撤销只能指定当前草稿的一条校对任务")
            if change.task_id is not None:
                task = next((item for item in experiment_correction_tasks(coverage, evidence, records)
                             if item["task_id"] == change.task_id), None)
                if task is None:
                    raise ExperimentReviewValidationError("该校对任务不属于当前草稿")
                if change.action not in {"save", "resolve", "undo"}:
                    raise ExperimentReviewValidationError("请选择保存校对结果或处理说明")
                if change.record_id is not None and change.record_id != task.get("record_id"):
                    raise ExperimentReviewValidationError("校对任务与目标记录不一致")
            record_id = task.get("record_id") if task else change.record_id
            fragment_id = task.get("fragment_id") if task else change.fragment_id
            if task is None and fragment_id is not None and record_id is not None:
                raise ExperimentReviewValidationError("该原文片段不能用于当前记录")
            if record_id is not None and record_id not in records:
                raise ExperimentReviewValidationError("该实验记录不属于当前草稿")
            if fragment_id is not None and record_id is None:
                if not any(
                    fact["fact_id"] == fragment_id for fact in coverage.get("unassigned_facts", [])
                ):
                    raise ExperimentReviewValidationError("该原文片段不能用于当前记录")
                if any(record.get("fragment_id") == fragment_id for record in records.values()):
                    raise StructureConflictError("该原文片段已整理，请重新打开页面")
            if task is None and (change.resolution is not None or change.action == "resolve"):
                raise ExperimentReviewValidationError("请指定当前校对任务")
            candidate = task.get("candidate", {}) if task else {}
            column_values = candidate.get("table_values")
            column_save = bool(column_values and change.action == "save")
            if column_save:
                if change.sample_state_id not in candidate["sample_state_ids"] or change.fields is not None:
                    raise ExperimentReviewValidationError("请选择当前结果列对应的样品状态")
            elif change.sample_state_id is not None:
                raise ExperimentReviewValidationError("当前操作不能确认数表样品归属")
            record = None
            resolution_evidence = None
            if undo:
                if not task.get("can_undo"):
                    raise ExperimentReviewValidationError("这条校对没有可撤销的提交")
            elif column_save:
                resolution_evidence = task["fields"]["evidence_ids"]
            elif change.action == "resolve":
                if change.resolution is None:
                    raise ExperimentReviewValidationError("请选择处理说明")
                if change.resolution == "unreported" and task["kind"] != "missing":
                    raise ExperimentReviewValidationError("仅缺失资料可以标记为原文未提供")
                if change.resolution == "checked":
                    resolution_evidence = (
                        change.fields.evidence_ids if change.fields else task["fields"]["evidence_ids"]
                    )
                    known_evidence = {item["evidence_id"] for item in evidence}
                    if task["kind"] != "source" or not resolution_evidence:
                        raise ExperimentReviewValidationError("请先定位疑点的原文出处")
                    if any(ref not in known_evidence for ref in resolution_evidence):
                        raise ExperimentReviewValidationError("所选出处不属于当前正文草稿")
                if record_id is not None and change.resolution != "checked":
                    record = {**records[record_id], "status": "excluded"}
            elif change.action == "exclude":
                if record_id is None:
                    raise ExperimentReviewValidationError("请指定要排除的记录")
                record = {**records[record_id], "status": "excluded"}
            else:
                if change.fields is None:
                    raise ExperimentReviewValidationError("请填写实验字段")
                editing = change.action == "save" and (record_id is not None or task is not None)
                validate_experiment_review(
                    change.fields, evidence, confirm=change.action == "confirm", edit=editing,
                )
                requires_evidence = task is not None or editing and coverage.get("review_source") == "canonical"
                if requires_evidence and not change.fields.evidence_ids:
                    raise ExperimentReviewValidationError("请为校对结果选择原文出处")
                if task is not None and task["kind"] == "source" and record_id is None:
                    raise ExperimentReviewValidationError("原文疑点请记录核对结论；已有数据可在样品结果中直接修改")
                record_id = record_id or f"manual-{uuid.uuid4().hex}"
                record = {
                    **change.fields.model_dump(), "record_id": record_id,
                    "status": "edited" if editing else "confirmed" if change.action == "confirm" else "pending",
                }
                fragment_id = fragment_id or records.get(record_id, {}).get("fragment_id")
                if fragment_id is not None:
                    record["fragment_id"] = fragment_id
                previous = records.get(record_id, {})
                for key in ("canonical_id", "canonical_sample_id", "canonical_result_slot"):
                    if key in previous:
                        record[key] = previous[key]
                baseline = previous or (task["fields"] if task else {})
                # 补录空表头时，原格只证明未改动的结果值，不能用新填的指标另找同值格。
                filling_metric = (
                    task is not None and task.get("detail") == UNRESOLVED_TABLE_METRIC
                    and record["kind"] == "measurement" and record["result"] == candidate.get("raw_text")
                    and (not previous or (
                        previous["sample"] == record["sample"] and previous["result"] == record["result"]
                    ))
                )
                if filling_metric or all(
                    record[field] == baseline.get(field) for field in ("kind", "sample", "metric", "result")
                ):
                    cells = (previous or task or {}).get("table_cells", {})
                    if retained := {ref: position for ref, position in cells.items() if ref in record["evidence_ids"]}:
                        record["table_cells"] = retained
                if record["kind"] == "measurement" and "table_cells" not in record and record["result"]:
                    known_rows = (previous or task or {}).get("table_cells", {})
                    positions = {}
                    for source in evidence:
                        ref = source["evidence_id"]
                        if ref not in record["evidence_ids"] or source.get("origin") != "table":
                            continue
                        row = known_rows[ref][0] if ref in known_rows and record["sample"] == baseline.get("sample") else None
                        if position := locate_reviewed_table_value(source["quote"], record["metric"], record["result"], row):
                            positions[ref] = position
                    if positions:
                        record["table_cells"] = positions
            version = change.version + 1
            updated_at = utc_now().isoformat()
            items = dict(review.get("items", {}))
            if record is not None:
                items[record["record_id"]] = {"record": record, "operator_id": uid, "updated_at": updated_at}
                records[record["record_id"]] = record
            resolutions = dict(review.get("resolutions", {}))
            history = review.get("history", {})
            if undo:
                history = undo_review_action(review, task, items, resolutions, uid, updated_at)
            elif task is not None:
                resolutions[task["task_id"]] = {
                    "outcome": "saved" if change.action == "save" else change.resolution,
                    "record_id": record["record_id"] if record else task.get("record_id"),
                    "evidence_ids": resolution_evidence,
                    "operator_id": uid, "updated_at": updated_at,
                    **({"sample_state_id": change.sample_state_id} if column_save else {}),
                }
                if coverage.get("review_source") == "canonical":
                    history = record_review_action(review, task, resolutions, uid, updated_at)
            review = {"version": version, "items": items, "resolutions": resolutions, "history": history}
            reviewed_coverage = {**coverage, "manual_review": review}
            if undo:
                records = experiment_review_records(cards, reviewed_coverage)
            edits = coverage.get("parameter_edits")
            workspace = None
            if coverage.get("review_source") == "canonical":
                published = reviewed_paper(reviewed_coverage, cards, evidence)
                validate_shape(published, output_schema())
                validate_references(published)
                if edits:
                    retained = retain_current_edits(published, edits)
                    if undo and retained != edits:
                        raise ExperimentReviewValidationError("撤销会影响已保存的参数修改，请先核对关联记录")
                    edits = retained
                    _parameter_export(published, edits)
                    await repo.save_parameter_edits(session, revision, edits)
                workspace = {**project_parameters(published, edits or {}), "editable": True}
            table_observations = (
                reviewed_table_observations(reviewed_coverage) if coverage.get("review_source") == "canonical" else []
            )
            await repo.save_review(session, revision, review)
            tasks = experiment_correction_tasks(reviewed_coverage, evidence, records)
    return {
        "version": version, "record": record, "tasks": tasks,
        **({"records": list(records.values())} if undo else {}),
        "table_observations": table_observations, "workspace": workspace,
    }


def _parameter_export(paper, edits, *, export_paths=None):
    """组装可下载的客户 JSON 并核对字段与关联约束。"""
    projected = project_parameters(paper, edits, export=True)
    if edits.get("records"):
        validate_shape(projected, output_schema())
        validate_references(projected)
    canonical = customer_paper(projected, original=paper if projected is not paper else None, export_paths=export_paths)
    validate_shape(canonical, output_schema())
    validate_references(canonical)
    return canonical


def _check_initial_export(paper):
    """按首次下载路径核对记录身份、结果归属和成员数量。"""
    export_paths = {}
    exported = _parameter_export(paper, {}, export_paths=export_paths)
    for source, destination in export_paths.items():
        if _export_value(paper, source) != _export_value(exported, destination):
            raise ValueError(f"下载转换改变了原始字段 {source}")
    for name, key in REGISTRIES.items():
        if [row[key] for row in exported[name]] != [row[key] for row in paper[name]]:
            raise ValueError(f"下载转换改变了 {name} 记录或顺序")
    for original, row in zip(paper["observations"], exported["observations"], strict=True):
        if row is original:
            continue
        if any(row.get(key) != original.get(key) for key in (
            "run_id", "sample_state_id", "sample_state_ids", "entity_id", "conditions", "evidence_ids",
        )) or len(row["results"]) < len(original["results"]):
            raise ValueError("下载转换改变了结果归属或遗漏结果成员")
    # 浏览器保存时将 1.0、-0.0 分别写成 1、0。与独立验收脚本按同一数值语义计算指纹。
    normalized = json.loads(json.dumps(exported, ensure_ascii=False), parse_float=_download_number)
    formatted = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "sha256": hashlib.sha256(formatted.encode("utf-8")).hexdigest(),
        "counts": {name: len(exported[name]) for name in REGISTRIES},
        "field_paths": export_paths,
    }


def _export_value(paper, pointer):
    """按转换实际产生的 JSON Pointer 回读具名字段。"""
    value = paper
    for segment in pointer.split("/")[1:]:
        key = segment.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def _download_number(raw):
    """消除浏览器下载对整数值浮点的格式差异。"""
    value = float(raw)
    return int(value) if value.is_integer() else value


async def retry_experiment_cards(kb_id, file_id, *, uid, revision_id, expected_source_sha256):
    """只对当前失败或取消版本重试，拒绝并发页面覆盖新任务。"""
    repo = KnowledgeStructureRepository()
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            file, kb = await repo.require_file(
                session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.MANAGE, lock=True,
            )
            previous = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            if (
                previous is None or previous.revision_id != revision_id
                or previous.source_sha256 != expected_source_sha256
                or previous.markdown_file != file.markdown_file
                or previous.status not in {"failed", "cancelled"}
            ):
                raise StructureConflictError("实验草稿或正文已变化，请刷新后重试")
            # 结构化失败落库的 error_indexing（错误带前缀）说明分块与向量完好，允许直接续跑抽取。
            structure_only_failure = file.status == "error_indexing" and is_structure_failure_message(file.error_message)
            if file.status not in {"indexed", "done"} and not structure_only_failure:
                raise StructureConflictError("文件未处于已入库状态，请先在文件列表执行「重试入库」再继续结构化")
            if not await repo.has_paper_chunks(
                session, kb_id=kb_id, file_id=file_id, source_sha256=expected_source_sha256,
            ):
                raise StructureConflictError("论文分块已变化，请重新入库")
            if not _is_pdf_file(file):
                raise ValueError("规范实验 JSON 需要可核对页码的 PDF 原件")
            markdown = await _read_structure_markdown(file.markdown_file, kb_id=kb_id, file_id=file_id)
            if source_sha256(markdown) != expected_source_sha256:
                raise StructureConflictError("正文内容已变化，请重新入库")
            coverage = previous.coverage or {}
            snapshot = coverage.get("resume_input")
            model_spec = previous.model_spec or kb.llm_model_spec
            if snapshot:
                model_spec = snapshot["model"]
                try:
                    digest = resume_model_digest(model_spec)
                except PdfModelUnavailable as exc:
                    raise StructureConflictError(str(exc)) from exc
                if (
                    digest != snapshot["model_digest"] or previous.prompt_version != STRUCTURE_PROMPT_VERSION
                    or previous.schema_version != STRUCTURE_VERSION
                ):
                    raise StructureConflictError("模型或抽取规则已变化，请重新结构化")
            task = await _create_structure_intent(
                session, file=file, model_spec=model_spec, source_hash=expected_source_sha256,
                operator_id=uid, reuse_batches=True,
            )
        await _publish_structure_task(task)
    return {"status": "pending", "task_id": task.id}


async def restructure_experiment_cards(kb_id, file_id, *, uid, model_spec, expected_source_sha256):
    """对已入库的 paper 文档用指定模型全新生成一个实验卡片版本。"""
    repo = KnowledgeStructureRepository()
    model_spec = model_spec.strip()
    if not model_spec:
        raise ValueError("请选择用于本次结构化的模型")
    from yuxi.models.providers.cache import model_cache

    info = model_cache.get_model_info(model_spec)
    if info is None:
        raise ValueError("所选模型不存在或已被删除，请重新选择")
    if info.model_type != "chat":
        raise ValueError("实验卡片结构化只支持对话模型，请重新选择")
    async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
        async with pg_manager.get_async_session_context() as session:
            file, _kb = await repo.require_file(
                session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.MANAGE, lock=True,
            )
            if not _is_pdf_file(file):
                raise ValueError("规范实验 JSON 需要可核对页码的 PDF 原件")
            # 同「继续结构化」：结构化失败落库的 error_indexing 允许直接换模型全新抽取。
            structure_only_failure = file.status == "error_indexing" and is_structure_failure_message(file.error_message)
            if file.status not in {"indexed", "done"} and not structure_only_failure:
                raise StructureConflictError("文件未处于已入库状态，请先在文件列表执行「重试入库」再重新结构化")
            latest = await repo.latest(session, kb_id=kb_id, file_id=file_id)
            if latest is not None and latest.status == "pending":
                raise StructureConflictError("已有结构化任务进行中，请等待完成或先取消")
            if not await repo.has_paper_chunks(
                session, kb_id=kb_id, file_id=file_id, source_sha256=expected_source_sha256,
            ):
                raise ValueError("当前正文没有论文分块位置，请使用论文分块重新入库后再结构化")
            markdown = await _read_structure_markdown(file.markdown_file, kb_id=kb_id, file_id=file_id)
            if source_sha256(markdown) != expected_source_sha256:
                raise StructureConflictError("正文内容已变化，请刷新后重试")
            task = await _create_structure_intent(
                session, file=file, model_spec=model_spec, source_hash=expected_source_sha256,
                operator_id=uid, reuse_batches=False,
            )
        # 前置校验已排除非 PDF 与进行中；None 属于不变量破坏。
        if task is None:
            raise StructureConflictError("重新结构化意图创建失败，请刷新后重试")
        await _publish_structure_task(task)
    logger.info(
        "[knowledge_structure] action=restructure kb_id={} file_id={} task_id={} model_spec={} operator_id={}",
        kb_id, file_id, task.id, model_spec, uid,
    )
    return {"status": "pending", "task_id": task.id}


async def run_knowledge_structure(context):
    """从冻结正文分批抽取，只有有效 lease 可以保存草稿。"""
    from yuxi.knowledge.structure import extract_paper_record
    from yuxi.services.paper_review_advice import prepare_review_advice

    repo = KnowledgeStructureRepository()
    file_repo = KnowledgeFileRepository()
    control = StructureTaskControl(context)
    await control.check_cancelled()
    await control.set_progress(5, "读取冻结 Markdown 和同版分块位置")
    revision = None
    resolved_model_spec = None
    try:
        async with file_repo.lock_file_operation(control.kb_id, control.file_id, control):
            async with pg_manager.get_async_session_context() as session:
                revision, file = await repo.require_input(
                    session, task_id=context.task_id, uid=context.payload["operator_id"],
                )
            model_spec = revision.model_spec
            if not model_spec:
                # 库内未设入库模型时回落系统默认；两者皆空维持显式报错，不静默跳过。
                from yuxi.config.options import system_options

                model_spec = str((await system_options.get())["default_ingestion_model"] or "").strip()
                if not model_spec:
                    raise ValueError("请在知识库详情 → 配置 → 基础信息中选择入库模型并保存，再重试实验卡片任务")
            resolved_model_spec = model_spec
            await _record_structure_usage(context, repo, control, revision, "running", model_spec=model_spec)
            markdown = await _read_structure_markdown(
                revision.markdown_file, kb_id=revision.kb_id, file_id=revision.file_id,
            )
            if source_sha256(markdown) != revision.source_sha256:
                raise ValueError("冻结正文指纹不匹配，停止实验抽取")
            _, _, control.parse_attempt_id = _markdown_object(revision.markdown_file, revision.kb_id, revision.file_id)
            saved = revision.coverage or {}
            previous_input = saved.get("resume_input")
            figure_pointer = previous_input["figure_pointer"] if previous_input else file.parse_assets_file
            parse_assets = await _read_structure_assets(revision, figure_pointer)
            chunks = []
            for chunk in await KnowledgeChunkRepository().list_by_file_id(revision.file_id):
                source = chunk.source_metadata
                if (
                    chunk.kb_id == revision.kb_id and chunk.file_id == revision.file_id and isinstance(source, dict)
                    and source.get("chunk_preset_id") == "paper" and source.get("source_sha256") == revision.source_sha256
                ):
                    chunks.append({"chunk_index": chunk.chunk_index, "source_spans": source.get("source_spans")})
        await control.check_cancelled()
        executor = await PdfModelExecutor(model_spec, control=control, stage="paper_structure").initialize(max_tokens=12000)
        snapshot = {
            "contract": 1, "model": model_spec, "model_digest": executor.resume_digest,
            "source": revision.source_sha256, "parse_attempt": control.parse_attempt_id, "chunks": content_digest(chunks),
            "assets": content_digest(parse_assets), "figure_pointer": figure_pointer,
            "schema": STRUCTURE_VERSION, "prompt": STRUCTURE_PROMPT_VERSION,
        }
        if previous_input and previous_input != snapshot:
            if not context.payload.get("reuse_batches"):
                raise StructureConflictError("模型、正文证据或抽取规则已变化，请重新结构化")
            # 继承路径的批次无法复用（分块配置或附属数据漂移）：清空转全新重跑，不再把重试入库打回失败。
            logger.warning(f"[knowledge_structure] task_id={context.task_id} resume_input_mismatch fresh_restart")
            previous_input = None
        if not previous_input:
            await control.publish_inventory(resume_input=snapshot)
        control.input_digest = content_digest([revision.kb_id, revision.file_id, snapshot])
        if previous_input and context.payload.get("reuse_batches"):
            control.stage_results = saved.get("stage_results", {})
        result = await extract_paper_record(
            markdown, file_id=revision.file_id, executor=executor, parse_assets=parse_assets, chunks=chunks,
            reuse_batches=bool(control.stage_results), control=control,
        )
        result["coverage"]["source_check"]["initial_export"] = await asyncio.to_thread(
            _check_initial_export, result["canonical"],
        )
        prepare_review_advice(result)
        await control.check_cancelled()
        # 使用现有文件操作锁与 Task lease 事务，排除正文发布与迟到写入。
        async with file_repo.lock_file_operation(revision.kb_id, revision.file_id, control):
            usage = stats_record(
                control.usage_stats(), status="completed", scope_id=revision.revision_id, model=model_spec,
                finished_at=utc_isoformat(),
            )

            async def save(session, task):
                """取消标志与证据写入在同一 owning transaction 裁决。"""
                if task.cancel_requested:
                    raise asyncio.CancelledError("实验抽取已取消")
                await repo.save_result(
                    session, task_id=context.task_id, uid=context.payload["operator_id"], result=result, model_usage=usage,
                )

            await context.run_owned_transaction(save)
        return {
            "revision_id": revision.revision_id, "card_count": len(result["cards"]),
            "reused_batches": control.usage_stats().get("cache_hits", 0),
        }
    except asyncio.CancelledError:
        # 版本尚未读出时无从写入；之后任何位置的取消都把已发生的用量写成终态再抛出。
        if revision is not None:
            await _record_structure_usage(context, repo, control, revision, "cancelled", model_spec=resolved_model_spec)
        raise
    except Exception:
        if revision is not None:
            # 写入自身出错（例如租约已失效）不能替换原始异常，任务的失败钩子仍要拿到真实原因；
            # 用户发起的真实取消不在这里吞，原样抛出。
            try:
                await _record_structure_usage(context, repo, control, revision, "failed", model_spec=resolved_model_spec)
            except asyncio.CancelledError:
                if context.cancellation_reason != "lease_lost":
                    raise
                logger.warning(f"[model_usage] task_id={context.task_id} stage=structure terminal_usage_not_written reason=lease_lost")
        raise


async def _record_structure_usage(context, repo, control, revision, status, *, model_spec=None) -> None:
    """在任务租约事务内写入版本行的用量；租约失效时写不进去，记录停留进行中并由读取方判为中断。

    model_spec 传入 worker 解析后的实际执行模型（含系统默认回落），缺省回退库内登记值。
    """
    usage = stats_record(
        control.usage_stats(), status=status, scope_id=revision.revision_id,
        model=model_spec or revision.model_spec,
        finished_at=None if status == "running" else utc_isoformat(),
    )

    async def write(session, task):
        """按任务标识锁版本行，不经过 require_input：旧任务常因出现新版本而失败，仍要留下用量。"""
        await repo.mark_model_usage_in_session(session, task_id=context.task_id, model_usage=usage)

    try:
        await context.run_owned_transaction(write)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f"[model_usage] task_id={context.task_id} structure_usage_write_failed error={type(exc).__name__}")


async def finish_knowledge_structure(session, task, result):
    """复用 Task success 事务发布机器草稿。"""
    await KnowledgeStructureRepository().finish_success(session, task, result)


async def fail_knowledge_structure(session, task, error):
    """复用 Task failure 事务记录取消、失联或抽取失败。"""
    await KnowledgeStructureRepository().finish_failure(session, task, error)


class StructureTaskControl:
    """让领域抽取在模型调用之间核对取消、权限和正文版本。"""

    def __init__(self, context: TaskContext):
        """保留 durable Task 的唯一执行上下文，并登记本次抽取的模型执行器。"""
        self.context = context
        self.task_id = context.task_id
        self.attempt_id = context.task_id
        self.parse_attempt_id: str | None = None
        self.kb_id = context.payload["kb_id"]
        self.file_id = context.payload["file_id"]
        self.executors: list = []
        self.stage_results: dict = {}
        self.input_digest = ""

    def register_executor(self, executor) -> None:
        """由模型执行器在创建时调用，成功、失败与取消路径都据此取得用量快照。"""
        self.executors.append(executor)

    def usage_stats(self) -> dict:
        """返回第一个已登记执行器的统计；模型尚未创建时返回空字典。"""
        return self.executors[0].stats() if self.executors else {}

    async def read_figure_image(self, url: str) -> bytes | None:
        """只读取冻结正文指向的同次解析图片，撤权或取消时停止。"""
        from yuxi.services.knowledge_figure_analysis_service import figure_image_object
        from yuxi.storage.minio import get_minio_client

        if not self.parse_attempt_id:
            raise ValueError("尚未确认本次论文解析版本")
        try:
            name = figure_image_object(
                url, kb_id=self.kb_id, file_id=self.file_id, attempt_id=self.parse_attempt_id,
            )
        except ValueError:
            return None
        await self.check_cancelled()
        client = get_minio_client()
        try:
            return await client.adownload_file(client.KB_BUCKETS["images"], name)
        except Exception as error:
            logger.warning("[knowledge_structure] task_id={} figure_download_failed error={}",
                           self.task_id, type(error).__name__)
            return None

    async def check_cancelled(self):
        """撤权、正文变化或 Task 失权后停止抽取。"""
        await self.context.raise_if_cancelled()
        async with pg_manager.get_async_session_context() as session:
            await KnowledgeStructureRepository().require_input(
                session, task_id=self.context.task_id, uid=self.context.payload["operator_id"],
            )

    async def set_progress(self, progress, message):
        """同步 Task 和 Worker 日志中的真实阶段进度。"""
        reused = self.usage_stats().get("cache_hits", 0)
        if reused:
            message += f"（累计复用 {reused} 批）"
        await self.context.set_progress(progress, message)
        logger.info("[knowledge_structure] task_id={} progress={}% {}", self.task_id, progress, message)

    def saved_batch(self, key, stage):
        """核对回执、批次和尝试标识，业务校验仍由原阶段完成。"""
        entry = self.stage_results.get(key)
        if not isinstance(entry, dict):
            return None
        batch, answer = entry.get("batch"), entry.get("answer")
        if batch not in (f"{stage}:1", f"{stage}:2"):
            return None
        if entry.get("digest") != content_digest([key, batch, answer]):
            return None
        return batch, answer

    async def save_batch(self, key, batch, answer):
        """仅提交已通过阶段校验的原始回复及其提交位置。"""
        await self.publish_inventory(checkpoint=(key, {
            "batch": batch, "answer": answer, "digest": content_digest([key, batch, answer]),
        }))

    async def publish_inventory(self, inventory=None, *, checkpoint=None, resume_input=None):
        """以同一任务、文件和权限边界提交阶段成果。"""
        async with KnowledgeFileRepository().lock_file_operation(self.kb_id, self.file_id, self):
            async def save(session, task):
                """在写入清单前核对 lease 行上的取消标记。"""
                if task.cancel_requested:
                    raise asyncio.CancelledError("实验抽取已取消")
                await KnowledgeStructureRepository().save_extraction_progress(
                    session, task_id=self.task_id, uid=self.context.payload["operator_id"], inventory=inventory,
                    checkpoint=checkpoint, resume_input=resume_input,
                )

            await self.context.run_owned_transaction(save)

    def remaining_seconds(self) -> float:
        """用当前任务的单调时钟截止时间限制诊断写入等待。"""
        deadline = self.context.deadline
        return max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0


async def _create_structure_intent(session, *, file, model_spec, source_hash, operator_id, reuse_batches=False):
    """在文件行锁内合并同输入的在途任务，或原子创建新修订。"""
    if not _is_pdf_file(file):
        return None
    repo = KnowledgeStructureRepository()
    previous = await repo.latest(session, kb_id=file.kb_id, file_id=file.file_id)
    if (
        previous is not None and previous.status == "pending" and previous.markdown_file == file.markdown_file
        and previous.source_sha256 == source_hash and previous.model_spec == model_spec
    ):
        return None
    # 未固定完整输入的旧批次无法核对解析版本。库未指定模型时沿用上次实际执行的模型。
    saved = (previous.coverage or {}) if previous is not None else {}
    pinned = (saved.get("resume_input") or {}).get("model")
    inherit = bool(
        reuse_batches and previous is not None and previous.status in {"failed", "cancelled"}
        and previous.source_sha256 == source_hash and previous.markdown_file == file.markdown_file
        and previous.prompt_version == STRUCTURE_PROMPT_VERSION and previous.schema_version == STRUCTURE_VERSION
        and pinned and (not model_spec or pinned == model_spec)
    )
    payload = {"kb_id": file.kb_id, "file_id": file.file_id, "operator_id": operator_id, "reuse_batches": inherit}
    if inherit:
        model_spec = pinned
        payload["resume_from_revision_id"] = previous.revision_id
    task = await tasker.create_in_session(
        session, name=f"实验卡片：{file.filename}", task_type=TASK_TYPE, payload=payload,
    )
    revision = await repo.create_revision(
        session, task_id=task.id, file=file, model_spec=model_spec,
        source_sha256=source_hash, operator_id=operator_id,
    )
    if inherit:
        # 新修订必须在投递前已拥有全部恢复输入，即使刚排队就被取消也能继续。
        revision.parse_assets_file = previous.parse_assets_file
        revision.coverage = {k: v for k, v in saved.items() if k in {"resume_input", "stage_results"}}
        await repo.flush_extraction(session)
    return task


def _is_pdf_file(file) -> bool:
    """用知识文件登记的类型判断是否可安排 PDF 结构化任务。"""
    return file.file_type == "pdf" or (not file.file_type and file.filename.lower().endswith(".pdf"))


async def _not_generated_source_sha256(file, *, kb_id, file_id):
    """为未生成草稿的文档补当前正文指纹；指针异常时返回空，面板展示不受影响。"""
    if not _is_pdf_file(file) or not file.markdown_file:
        return None
    try:
        markdown = await _read_structure_markdown(file.markdown_file, kb_id=kb_id, file_id=file_id)
    except Exception as exc:
        logger.warning(f"[knowledge_structure] not_generated_sha_failed file_id={file_id} error={type(exc).__name__}")
        return None
    return source_sha256(markdown)


async def _publish_structure_task(task):
    """投递失败保留 pending 意图，由已有 publisher 补发。"""
    try:
        await tasker.publish(task)
    except Exception as exc:
        logger.warning("实验任务投递待补发 task_id=%s error=%s", task.id, type(exc).__name__)


async def _read_structure_markdown(pointer, *, kb_id, file_id):
    """仅读取当前文档解析目录的 MinIO 正文，不访问任意外部 URL。"""
    from yuxi.storage.minio import get_minio_client

    bucket, name, _ = _markdown_object(pointer, kb_id, file_id)
    return (await get_minio_client().adownload_file(bucket, name)).decode("utf-8")


def _markdown_object(pointer, kb_id, file_id):
    """校验冻结正文对象并取得唯一的解析批次。"""
    from yuxi.knowledge.utils.kb_utils import parse_minio_url
    from yuxi.storage.minio import get_minio_client

    client = get_minio_client()
    bucket, name = parse_minio_url(pointer)
    prefix = f"{kb_id}/parsed/{file_id}/"
    parts = name.removeprefix(prefix).split("/")
    if (
        bucket != client.KB_BUCKETS["parsed"] or not name.startswith(prefix)
        or len(parts) != 2 or any(part in {"", ".", ".."} for part in parts)
        or "\\" in name or not name.endswith(".md")
    ):
        raise ValueError("正文对象不属于当前文档解析目录，请重新解析")
    return bucket, name, parts[0]


async def _read_structure_assets(revision, current_assets_file):
    """附属数据必须属于冻结正文的同次解析版本。"""
    import json

    from yuxi.knowledge.utils.kb_utils import parse_minio_url
    from yuxi.storage.minio import get_minio_client

    if not revision.parse_assets_file:
        return None
    client = get_minio_client()
    markdown_bucket, markdown_name, attempt_id = _markdown_object(
        revision.markdown_file, revision.kb_id, revision.file_id,
    )

    async def read(pointer):
        """只读取当前解析版本目录中的附属对象。"""
        bucket, name = parse_minio_url(pointer)
        if (
            bucket != markdown_bucket or bucket != client.KB_BUCKETS["parsed"]
            or name.rsplit("/", 1)[0] != markdown_name.rsplit("/", 1)[0]
            or not name.endswith(".json") or "\\" in name or ".." in name.split("/")
        ):
            raise ValueError("实验输入的正文与附属数据版本不一致")
        result = json.loads((await client.adownload_file(bucket, name)).decode("utf-8"))
        if not isinstance(result, dict) or result.get("schema_version") != 1 or any(
            result.get(key) != value for key, value in (
                ("kb_id", revision.kb_id), ("file_id", revision.file_id), ("attempt_id", attempt_id),
            )
        ):
            raise ValueError("实验输入附属数据归属不匹配")
        return result

    frozen = await read(revision.parse_assets_file)
    stage = frozen.get("metadata", {}).get("figure_analysis", {})
    if (
        current_assets_file and current_assets_file != revision.parse_assets_file and stage.get("task_id")
        and stage.get("status") in {"pending", "running"}
    ):
        current = await read(current_assets_file)
        published = current.get("metadata", {}).get("figure_analysis", {})
        if (
            published.get("task_id") == stage["task_id"] and published.get("analysis_revision")
            and published.get("status") in {"completed", "incomplete"}
        ):
            return {**frozen, "figures": current["figures"]}
    return frozen
