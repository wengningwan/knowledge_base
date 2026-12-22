"""逐页原图模型识别，整份成功后才交回原有发布流程。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
import uuid
from collections import defaultdict
from datetime import UTC, datetime

from yuxi.knowledge.parser.base import DocumentParserException
from yuxi.knowledge.parser.pdf_final_source import check_final_page_joins, check_final_source_page
from yuxi.knowledge.parser.pdf_native import (
    count_pdf_pages,
    extract_native_figures,
    native_figure_context,
    read_native_page_async,
    render_pdf_region_async,
)
from yuxi.knowledge.parser.pdf_recognition import (
    FIGURE_LOCATION_PROMPT,
    PROMPT_VERSION,
    RECOGNITION_PROMPT,
    InvalidRecognitionResponse,
    normalize_recognition_page,
    parse_figure_locations,
)
from yuxi.knowledge.parser.pdf_recognition_source import check_recognition_source, printed_source_rows
from yuxi.knowledge.parser.pdf_structure import render_document
from yuxi.knowledge.parser.result import ParsedDocument
from yuxi.models.chat import ModelRequestError
from yuxi.permissions import ResourcePermissionDenied
from yuxi.services.model_usage import UsageAccount
from yuxi.services.pdf_model_execution import (
    InvalidPdfModelResponse,
    PdfModelExecutor,
    PdfModelUnavailable,
    content_digest,
    run_pdf_workers,
)
from yuxi.services.pdf_recognition_review_service import (
    attach_recognition_review_images,
    collect_recognition_uncertainties,
    review_recognition_final,
    review_recognition_page,
    review_recognition_seam,
)
from yuxi.utils.logging_config import logger


class PdfRecognitionError(DocumentParserException):
    """只公开页号、安全原因和请求身份，不携带文档或供应商原文。"""

    def __init__(self, page: int | None, reason: str, request_id: str | None = None, detail: str | None = None):
        """把失败定位绑定到当前识别页和请求。"""
        self.page, self.reason, self.request_id = page, reason, request_id
        if page is not None:
            location = f"第 {page} 页"
        else:
            location = "校对环节" if reason == "review_incomplete" else "读取页数"
        explanation = {
            "incomplete_page": "模型未完整识别本页",
            "response_truncated": "模型输出达到长度上限，内容不完整",
            "invalid_formula_delimiters": "模型返回的独立公式含无效或不配对的定界符",
            "credentials_rejected": "模型供应商凭据被拒绝",
            "rate_limited": "模型供应商限流，请稍后重试",
            "image_not_supported": "所选模型不支持当前图像输入",
            "connection_failed": "模型服务连接失败",
            "provider_timeout": "模型服务响应超时",
            "provider_unavailable": "模型服务暂时不可用",
            "provider_error": "模型服务请求失败",
            "pdf_page_count_failed": "无法读取PDF页数",
            "page_render_failed": "无法渲染原PDF页面",
            "shared_model_unavailable": "共享模型并发服务不可用",
            "recognition_model_required": "请显式选择文档识别模型",
            "recognition_model_unavailable": "文档识别模型配置或共享服务不可用",
            "task_deadline_exceeded": "解析任务超过剩余执行时间",
            "recognition_failed": "文档模型识别未完成",
            "review_incomplete": "自动校对未完成，继续解析只补失败的校对，已识别正文和已通过的校对将复用",
        }.get(reason, "模型返回内容不符合识别格式")
        message = f"PDF 模型识别失败：{location}，{explanation}"
        if detail:
            message += f"（{detail}）"
        super().__init__(
            f"{message}（reason={reason}，request_id={request_id or '-'}）",
            "pdf_model_recognition",
            reason,
        )


async def recognize_pdf_document(file_path: str, params: dict, control=None) -> ParsedDocument:
    """有界按需渲染并发识别全部页，失败收敛在途且不发布部分结果。"""
    from pypdfium2 import PdfiumError

    from yuxi.services.pdf_document_service import enrich_document

    model_spec = params.get("document_recognition_model")
    if not isinstance(model_spec, str) or not model_spec.strip():
        raise PdfRecognitionError(1, "recognition_model_required")
    model_spec = model_spec.strip()
    if control:
        await control.check_cancelled()
    try:
        total = await asyncio.to_thread(count_pdf_pages, file_path)
    except Exception:
        raise PdfRecognitionError(None, "pdf_page_count_failed") from None
    executor = PdfModelExecutor(model_spec, control=control, stage="recognition")
    try:
        await executor.initialize()
    except Exception:
        raise PdfRecognitionError(1, "recognition_model_unavailable") from None

    stage = {
        "status": "running",
        "model": model_spec,
        "prompt_version": PROMPT_VERSION,
        "total_pages": total,
        "pages": [],
        "warnings": [],
    }
    results = {}
    figure_context = {}
    failure = None
    progress_lock = asyncio.Lock()
    prefix = (
        f"[pdf_recognition] task_id={getattr(control, 'task_id', None) or '-'}"
        f" file_id={getattr(control, 'file_id', None) or '-'}"
        f" attempt_id={getattr(control, 'attempt_id', None) or '-'}"
    )
    review_spec = str(params.get("document_review_model") or "").strip()
    review_executor = None
    review_stage = {"model": review_spec, "corrected": 0, "failed_checks": []}
    source_check = {"native_pages": 0, "eligible_blocks": 0, "compared_blocks": 0, "flagged_blocks": 0}
    failed_source_pages = []
    if review_spec:
        try:
            review_executor = await PdfModelExecutor(
                review_spec, control=control, stage="recognition_review"
            ).initialize()
        except (ValueError, PdfModelUnavailable) as exc:
            review_stage["failed_checks"].append("setup")
            logger.warning(f"{prefix} review=setup error={type(exc).__name__}")

    page_prompt = "完整转写随附的当前一页原图，严格返回协议JSON。"
    page_control = control if control and control.context else None
    if page_control:
        snapshot = {
            "contract": 1, "pages": total, "source": await asyncio.to_thread(_pdf_digest, file_path),
            "recognition": executor.resume_digest,
            "prompt": content_digest([PROMPT_VERSION, RECOGNITION_PROMPT, page_prompt]),
            "review": review_executor.resume_digest if review_executor else None,
            "params": {
                "pdf_parse_mode": "model", "document_recognition_model": model_spec,
                "document_review_model": review_spec, "image_analysis_model": params.get("image_analysis_model", ""),
            },
        }
        await page_control.prepare_pdf(snapshot)

    async def check_review(label, operation, *, document=None) -> None:
        """独立记录可选校对失败，保留本次已识别正文。"""
        try:
            changes = await operation
        except ResourcePermissionDenied:
            raise
        except (ValueError, OSError, PdfiumError, ModelRequestError, PdfModelUnavailable) as exc:
            reason = exc.reason if isinstance(exc, (InvalidRecognitionResponse, ModelRequestError)) else type(exc).__name__
            review_stage["failed_checks"].append(label)
            if document is not None:
                for row in document.reviews:
                    if row.get("source_targets"):
                        row.update(
                            source_review_error=reason,
                            reason="模型未完成原图疑点复核，请对照原图确认",
                        )
            logger.warning(f"{prefix} review={label} status=failed error={type(exc).__name__} reason={reason}")
        else:
            review_stage["corrected"] += changes

    async def recognize(page: int) -> None:
        """单个worker持有一页原图，最多重试一次且绝不切换解析模式。"""
        nonlocal failure
        if failure is not None:
            raise failure
        if control:
            await control.check_cancelled()
        record = {
            "page": page,
            "status": "running",
            "blank": None,
            "request_ids": [],
            "attempts": [],
            "warnings": [],
        }
        stage["pages"].append(record)
        try:
            image = await render_pdf_region_async(file_path, page, [0, 0, 1, 1])
        except Exception:
            failure = PdfRecognitionError(page, "page_render_failed")
            raise failure from None
        page_result = None
        if page_control:
            input_hash = content_digest([snapshot["source"], snapshot["recognition"], page, content_digest(image)])
            cached = page_control.read_page("recognition", page, input_hash)
            if cached:
                try:
                    page_result = normalize_recognition_page(cached, page)
                except InvalidRecognitionResponse:
                    pass
                else:
                    page_control.reused["recognition"] += 1
                    record["reused"] = True
                    executor.record_cache_hit("vision")
        attempts = (1, 2) if page_result is None else ()
        for attempt in attempts:
            if failure is not None:
                raise failure
            if control:
                await control.check_cancelled()
            request_id = uuid.uuid4().hex
            record["request_ids"].append(request_id)
            outcome = {
                "request_id": request_id,
                "status": "running",
                "reason": None,
                "started_at": datetime.now(UTC).isoformat(),
                # 结局标记：是否收到响应、响应是否被截断，供汇总时区分失败、截断与未通过校验。
                "response_received": False,
                "truncated": False,
                "stop_reasons": {"finish_reason": None, "stop_reason": None},
                "usage": _recognition_usage(None),
                "queue_seconds": None,
                "call_seconds": None,
                "finished_at": None,
            }
            record["attempts"].append(outcome)
            started = time.monotonic()
            try:
                response = await executor.request(
                    page_prompt,
                    image,
                    system_prompt=RECOGNITION_PROMPT,
                    batch_id=f"page-{page}",
                    attempt=attempt,
                    request_id=request_id,
                )
                outcome.update(
                    response_received=True,
                    truncated=response.truncated,
                    usage=_recognition_usage(response.usage),
                    stop_reasons={
                        "finish_reason": response.finish_reason,
                        "stop_reason": response.stop_reason,
                    },
                    queue_seconds=round(response.queue_seconds, 3),
                    call_seconds=round(response.call_seconds, 3),
                    finished_at=datetime.now(UTC).isoformat(),
                )
                if response.truncated:
                    raise InvalidRecognitionResponse("response_truncated")
                page_result = normalize_recognition_page(response.text, page)
                if control:
                    await control.check_cancelled()
                outcome["status"] = "completed"
                if not any(value is not None for value in outcome["stop_reasons"].values()):
                    record["warnings"].append("stop_reason_not_reported")
            except asyncio.CancelledError:
                outcome["status"] = record["status"] = "cancelled"
                raise
            except Exception as exc:
                reason, retryable = _recognition_failure(exc)
                outcome.update(status="failed", reason=reason, finished_at=datetime.now(UTC).isoformat())
                logger.warning(
                    f"{prefix} page={page} status=failed request_id={request_id} attempt={attempt}"
                    f" reason={reason} elapsed_s={time.monotonic() - started:.2f}"
                )
                if not retryable or attempt == 2:
                    record["status"] = "failed"
                    failure = PdfRecognitionError(page, reason, request_id)
                    raise failure from None
            else:
                # 写库失败必须向外传播，不能当作模型失败再次计费。
                if page_control:
                    await page_control.save_page("recognition", page, input_hash, response.text)
                logger.info(
                    f"{prefix} page={page} status=completed request_id={request_id}"
                    f" attempt={attempt} elapsed_s={time.monotonic() - started:.2f}"
                )
                break
        record.update(status="blank" if page_result.metadata["blank"] else "completed", blank=page_result.metadata["blank"])
        if page_result.diagnostics:
            record["warnings"].append("unclear_regions")
        if ignored_captions := page_result.metadata.get("ignored_caption_references"):
            record["warnings"].append("invalid_caption_reference")
            record["ignored_caption_references"] = ignored_captions
        try:
            native = await read_native_page_async(file_path, page)
        except (PdfiumError, OSError, ValueError) as exc:
            failed_source_pages.append(page)
            logger.warning(f"{prefix} source_check=unavailable page={page} error={type(exc).__name__}")
            native = []
        coverage = await asyncio.to_thread(check_recognition_source, page_result, native)
        # 校对可能修改图注，等待校对时只保留印刷行，不保留逐字符数据。
        lines = [
            (row["content"], row["bbox"]) for row in printed_source_rows(native)
        ] if page_result.figures else []
        del native
        for name, count in coverage.items():
            source_check[name] += count

        if control:
            await control.check_cancelled()
        if review_executor is not None:
            await check_review(
                f"page-{page}",
                review_recognition_page(file_path, page, image, page_result, review_executor),
                document=page_result,
            )
        if lines:
            figure_context.update(native_figure_context(page_result.blocks, lines))
        # 等上一条消息落库后再更新页数，避免独立会话乱序提交。
        async with progress_lock:
            results[page] = page_result
            if control and control.context is not None:
                await control.context.set_message(
                    f"PDF 已处理 {len(results)}/{total} 页，复用识别 {control.reused['recognition']} 页、"
                    f"校对 {control.reused['review']} 页，剩余 {total - len(results)} 页"
                )

    await run_pdf_workers(range(1, total + 1), recognize, executor.concurrency)

    if review_executor is not None and total > 1:
        if control and control.context is not None:
            await control.context.set_message("PDF 校对跨页续接")

        async def review_seam(page: int) -> None:
            """只在相邻两页已完成各自校对后检查接续。"""
            await check_review(
                f"seam-{page}",
                review_recognition_seam(file_path, page, results[page], results[page + 1], review_executor),
            )

        await run_pdf_workers(range(1, total), review_seam, review_executor.concurrency)
    if control:
        await control.check_cancelled()
    result = ParsedDocument(
        metadata={
            "engine": "model",
            "pdf_parse_mode": "model",
            "parsed_pages": [],
            "review_status": "not_requested",
        },
    )
    for page in range(1, total + 1):
        current = results[page]
        collect_recognition_uncertainties(current)
        for row in current.reviews:
            row.pop("source_targets", None)
        for block in current.blocks:
            block["order"] = len(result.blocks)
            result.blocks.append(block)
        result.figures.extend(current.figures)
        result.reviews.extend(current.reviews)
        result.diagnostics.extend(current.diagnostics)
        result.metadata["parsed_pages"].append(page)
    if failed_source_pages:
        source_status = "partial" if source_check["compared_blocks"] else "unavailable"
    elif source_check["compared_blocks"]:
        source_status = "compared"
    else:
        source_status = "no_comparable_text"
    result.metadata["recognition_source_check"] = {
        "status": source_status, **source_check, "failed_pages": sorted(failed_source_pages),
    }
    logger.info(f"{prefix} source_check={source_status} coverage={source_check}")
    native_figures = await _resolve_figures(result, file_path, executor, stage["pages"], control, figure_context)
    result = await enrich_document(result, file_path, params, control, native_figures=native_figures)
    if not result.markdown.strip():
        raise DocumentParserException("模型未识别到可用正文", "pdf_model_recognition", "empty_recognition")
    if review_executor and control and control.context:
        await control.context.set_message("PDF 成稿终审")
    review_stage["corrected"] += await _review_final_document(
        result, file_path, prefix, control, review_executor, check_review,
    )
    if review_executor:
        for page in result.metadata["final_source_check"]["unverified_pages"]:
            if f"final-{page}" not in review_stage["failed_checks"]:
                review_stage["failed_checks"].append(f"final-{page}-unverified")
    # 三次校对共用一个执行器，分组统计随元数据交给发布与失败快照；未选校对模型时也写入，
    # 发布时才能把三个环节记为“未启用”而不是“未记录”。
    if review_executor is not None:
        review_stage["execution"] = review_executor.stats()
    result.metadata["recognition_review"] = review_stage
    if review_stage["failed_checks"]:
        # 已启用的校对未完成就停止发布：正文不发布、页回执保留，由「继续解析」只补失败的校对。
        logger.warning(f"{prefix} review=incomplete checks={review_stage['failed_checks']}")
        raise PdfRecognitionError(
            None, "review_incomplete", detail=_review_failure_detail(review_stage["failed_checks"]),
        )
    if any(row["status"] == "unresolved" for row in result.reviews):
        result.metadata["review_status"] = "needs_review"
    elif review_spec:
        result.metadata["review_status"] = "completed"
    await attach_recognition_review_images(result, file_path, control)
    stage["pages"].sort(key=lambda item: item["page"])
    stage["status"] = "completed"
    attempts = [outcome for page in stage["pages"] for outcome in page["attempts"]]
    stage["usage"] = {
        key: (
            sum(outcome["usage"][key] for outcome in attempts)
            if all(outcome["usage"][key] is not None for outcome in attempts)
            else None
        )
        for key in ("input", "output", "total", "reasoning", "cached_input")
    }
    stage["usage"]["unit"] = "token"
    if any(stage["usage"][key] is None for key in ("input", "output", "total")):
        stage["warnings"].append("incomplete_usage")
    result.metadata["model_recognition"] = stage
    return result


def _pdf_digest(file_path):
    """按本次实际读取的原件绑定恢复点。"""
    with open(file_path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


async def _resolve_figures(result, file_path, executor, pages, control, figure_context) -> dict:
    """先提取原生插图，仅对未解决的图位按页请求一次视觉定位。"""
    from pypdfium2 import PdfiumError

    from yuxi.knowledge.parser.pdf_repair_rules import overlap_fraction

    if not result.figures:
        return {}
    # 校准信息只参与定位，保留校对和持久化使用的原始块及其坐标。
    blocks = [
        {**block, **figure_context[block["id"]]} if block["id"] in figure_context else block
        for block in result.blocks
    ]
    sources = await extract_native_figures(file_path, blocks, result.figures, result.diagnostics)
    pending = defaultdict(dict)
    occupied = defaultdict(dict)
    for figure in result.figures:
        block_id, page = figure["id"], figure["page"]
        source = sources.get(block_id, {})
        if source.get("data"):
            occupied[page][block_id] = source["bbox"]
        elif not source.get("grouped_into") and not source.get("retry_with"):
            pending[page][block_id] = {
                "bbox": source.get("bbox", figure["bbox"]),
                "caption": source.get("main_caption", {}).get("content", figure.get("caption", "")),
            }
    if not pending:
        return sources
    locations = {}

    async def locate(record):
        """按页收集补定位结果，同一组子图只请求一次。"""
        page = record["page"]
        targets = pending[page]
        if control:
            await control.check_cancelled()
        try:
            image = await render_pdf_region_async(file_path, page, [0, 0, 1, 1])
        except (PdfiumError, OSError, ValueError):
            record["warnings"].append("figure_location_render_failed")
            boxes, failures = {}, dict.fromkeys(targets, "原页渲染失败")
        else:
            boxes, failures = await _locate_page_figures(record, targets, image, executor, control)
        locations.update(boxes)
        for key in targets.keys() - boxes.keys():
            sources.setdefault(key, {})["location_failure"] = failures.get(key, "未返回可靠的插图位置")

    await run_pdf_workers([record for record in pages if record["page"] in pending], locate, executor.concurrency)
    if control:
        await control.check_cancelled()
    if not locations:
        return sources
    try:
        candidates = await extract_native_figures(
            file_path, blocks, result.figures, result.diagnostics, locations=locations
        )
    except (PdfiumError, OSError, ValueError) as exc:
        result.diagnostics.append({"kind": "figure_location_extraction_failed", "reason": type(exc).__name__})
        for key in locations:
            sources.setdefault(key, {})["location_failure"] = "无法读取原生绘图"
        return sources

    # 同时核对首次取得的图片和本轮候选的实际范围，避免两个图位争用同一幅图。
    for page, targets in pending.items():
        boxes = occupied[page]
        boxes.update({key: candidates[key]["bbox"] for key in targets if candidates.get(key, {}).get("data")})
        for key in targets.keys() & locations.keys():
            if key not in boxes:
                sources.setdefault(key, {})["location_failure"] = (
                    candidates.get(key, {}).get("reason") or "原生对象未能确认完整边界"
                )
                continue
            box = boxes[key]
            if any(
                other_id != key and max(overlap_fraction(box, other), overlap_fraction(other, box)) >= 0.1
                for other_id, other in boxes.items()
            ):
                sources.setdefault(key, {})["location_failure"] = "与同页其他插图重叠"
                continue
            sources[key] = candidates[key]
    for key, candidate in candidates.items():
        owner = candidate.get("grouped_into")
        if owner and sources.get(owner, {}).get("data"):
            sources[key] = candidate
    return sources


async def _locate_page_figures(record, targets, image, executor, control) -> tuple[dict, dict]:
    """整页仅作为定位输入，按实际发送的请求记录用量与结局。"""
    page = record["page"]
    prompt = json.dumps(targets, ensure_ascii=False)
    page_control = control if control and control.context else None
    if page_control:
        input_hash = content_digest([executor.resume_digest, page, FIGURE_LOCATION_PROMPT, prompt, content_digest(image)])
        cached = page_control.read_page("location", page, input_hash)
        if cached:
            try:
                boxes, failures = parse_figure_locations(cached, targets)
            except InvalidRecognitionResponse:
                pass
            else:
                if not failures:
                    executor.record_cache_hit("vision")
                    page_control.reused["location"] += 1
                    record["location_reused"] = True
                    return boxes, failures
    account = UsageAccount()
    request_id = uuid.uuid4().hex
    response = None
    reason = None
    try:
        response = await executor.request(
            prompt,
            image,
            system_prompt=FIGURE_LOCATION_PROMPT,
            batch_id=f"figure-location-{record['page']}",
            request_id=request_id,
            request_account=account,
        )
        if response.truncated:
            raise InvalidRecognitionResponse("response_truncated")
        boxes, failures = parse_figure_locations(response.text, targets)
        if failures and not boxes:
            executor.reject(response)
            reason = "invalid_figure_locations"
            record["warnings"].append("figure_location_failed")
        elif failures:
            record["warnings"].append("figure_location_partial")
    except Exception as exc:
        if control:
            await control.check_cancelled()
        if response is not None and not response.truncated:
            executor.reject(response)
        reason, _ = _recognition_failure(exc)
        record["warnings"].append("figure_location_failed")
        boxes, failures = {}, dict.fromkeys(targets, reason)
    else:
        if page_control and not failures:
            await page_control.save_page("location", page, input_hash, response.text)

    # 准入失败没有供应商调用。非文本响应仍保留供应商已报告的用量。
    if account.calls:
        record["request_ids"].append(request_id)
        record["attempts"].append({
            "request_id": request_id,
            "purpose": "figure_location",
            "status": "failed" if reason else "completed",
            "reason": reason,
            "started_at": account.started_at,
            "finished_at": account.last_activity_at,
            "response_received": bool(account.responses),
            "truncated": account.last_response_truncated,
            "usage": _recognition_usage(response.usage if response else account.tokens()),
            "queue_seconds": round(account.queue_seconds, 3),
            "call_seconds": round(account.call_seconds, 3),
        })
    return boxes, failures


async def _review_final_document(result, file_path, prefix, control, executor, check_review) -> int:
    """所有页用同一份成稿快照，终审结束后再汇总改动。"""
    from pypdfium2 import PdfiumError

    by_page = defaultdict(list)
    for block in result.blocks:
        by_page[block["page"]].append(block)
    pages = result.metadata["parsed_pages"]
    full_draft = result.markdown if len(result.markdown) <= 24_000 else None
    headings = [{"page": block["page"], "title": block["content"][:160]} for block in result.blocks if block["type"] == "title"]
    blocks = {block["id"]: block for block in result.blocks}
    native_failed_pages, candidates, outcomes = [], {}, {}
    native_by_page = {}

    async def review_page(page: int) -> None:
        """查找本页原文候选，并让终审模型检查这一页。"""
        if control:
            await control.check_cancelled()
        try:
            native = await read_native_page_async(file_path, page)
        except (PdfiumError, OSError, ValueError) as exc:
            native_failed_pages.append(page)
            logger.warning(f"{prefix} final_source_check=unavailable page={page} error={type(exc).__name__}")
            native = []
        page_blocks = by_page.get(page, [])
        candidates[page] = await asyncio.to_thread(check_final_source_page, page, page_blocks, native)
        native_by_page[page] = native
        if executor is None:
            return
        context = {"scope": "document", "markdown": full_draft} if full_draft is not None else {
            "scope": "page_with_adjacent_context",
            "page_markdown": render_document(page_blocks),
            "previous_end": render_document(by_page.get(page - 1, []))[-900:],
            "next_start": render_document(by_page.get(page + 1, []))[:900],
            "headings": headings if len(headings) <= 100 else [item for item in headings if abs(item["page"] - page) <= 2],
        }
        joins = {}
        for block in page_blocks:
            if (join := block.get("recognition_join")) and (previous := blocks.get(join["block_id"])):
                joins[block["id"]] = (join, previous)

        async def confirm() -> int:
            """仅保存通过协议校验的结果，异常时保留既有候选。"""
            outcomes[page] = await review_recognition_final(
                file_path, page, page_blocks, context, candidates[page], joins, executor, native=native,
            )
            return 0

        await check_review(f"final-{page}", confirm())

    await run_pdf_workers(pages, review_page, executor.concurrency if executor else 1)
    seam_rows = check_final_page_joins(result.blocks)
    unverified_pages = [page for page in pages if page not in outcomes or outcomes[page][2]]
    pending = [row for row in result.reviews if row["status"] == "unresolved"]
    seen = defaultdict(list)
    pending_by_block = defaultdict(list)
    for row in pending:
        seen[_final_review_identity(row)].append(row)
        pending_by_block[row.get("block_id")].append(row)
    added, corrected = 0, 0
    for page in pages:
        decisions, model_rows, _ = outcomes.get(page, ({}, [], True))
        model_seams = {row["block_id"] for row in model_rows if row.get("recognition_split")}
        manual = model_rows + [
            row
            for row in seam_rows
            if row["page"] == page
            and row["block_id"] not in model_seams
            and not _join_backed_by_text_layer(row, blocks, native_by_page)
        ]
        for row in manual:
            pending_by_block[row["block_id"]].append(row)
        for row in candidates[page] + manual:
            text_layer_backed = _finding_backed_by_text_layer(row, native_by_page.get(page, ()))
            row.pop("final_source_details", None)
            identity = _final_review_identity(row)
            existing = seen.get(identity, [])
            decision = decisions.get(row["id"])
            if decision == "keep" and not text_layer_backed:
                for receipt in existing:
                    receipt.update(status="checked", source="model", reason="成稿终审已对照原图确认当前文字")
                continue
            # 同块的接续核对（model_recognition_seam）与文字替换互不影响，
            # 不作为阻断文字层铁证自动修正的其他待确认。
            other_pending = any(
                item["status"] == "unresolved" and item.get("kind") != "model_recognition_seam"
                and _final_review_identity(item) != identity
                for item in pending_by_block[row["block_id"]]
            )
            if not other_pending and (decision == "adopt" or text_layer_backed):
                block = blocks[row["block_id"]]
                after = row["candidates"]["native"]
                block["content"] = after
                if text_layer_backed and decision != "adopt":
                    # 文字层双条件铁证（候选在文字层出现、成稿写法无依据）：
                    # 模型未采纳（keep/uncertain/缺裁决）也强制修正，不给造字留正文。
                    for receipt in existing or [row]:
                        receipt.update(
                            status="machine_corrected", source="system", after=after,
                            reason="程序按 PDF 文字层自动修正：候选写法在文字层中出现，成稿写法无文字层依据",
                        )
                else:
                    for receipt in existing or [row]:
                        receipt.update(
                            status="checked", source="model", after=after,
                            reason="成稿终审已对照原图修正这处文字",
                        )
                corrected += 1
                if not existing:
                    result.reviews.append(row)
                continue
            if decision == "adopt":
                for receipt in existing or [row]:
                    receipt["reason"] += "本段还有其他待确认内容，请一并核对。"
            if existing:
                continue
            added += 1
            seen[identity].append(row)
            result.reviews.append(row)
    if corrected:
        result.markdown = render_document(result.blocks)
    result.metadata["final_source_check"] = {
        "pages": len(pages), "findings": added, "corrected": corrected,
        "checked_pages": [page for page in pages if page not in unverified_pages],
        "unverified_pages": unverified_pages, "failed_pages": sorted(native_failed_pages),
    }
    logger.info(f"{prefix} final_source_check={result.metadata['final_source_check']}")
    return corrected


def _finding_backed_by_text_layer(row, native) -> bool:
    """文字层双条件铁证：候选窗口在文字层出现、成稿窗口不在。

    仅限单差异、非引文类文字候选；文字层不可用时不启用，
    该场景回退为模型裁决或人工待确认。
    """
    details = row.get("final_source_details") or []
    if len(details) != 1 or details[0].get("citation") or not native:
        return False

    def norm(value) -> str:
        return unicodedata.normalize("NFKC", "".join(str(value).split()))

    detail = details[0]
    left_tail = norm(detail.get("left"))[-8:]
    right_head = norm(detail.get("right"))[:8]
    original = norm(detail.get("original"))
    current = norm(detail.get("current"))
    native_key = norm("".join(str(item.get("content", "")) for item in native))
    if not native_key or (not left_tail and not right_head):
        return False
    # 长窗口会跨过成稿与文字层的行聚合边界（公式编号、行序差异），
    # 改用前后短窗口与差异片段的三段拼接对齐验证。
    backed = (left_tail + original + right_head) in native_key
    contradicted = (left_tail + current + right_head) not in native_key
    return backed and contradicted


def _text_backed_in_native(content: str, native_key: str) -> bool:
    """块文字在其页文字层有依据：头/中/尾 12 字窗口滑 6 字任一命中。"""
    if not native_key:
        return False
    text = unicodedata.normalize("NFKC", "".join(str(content).split()))
    if not text:
        return False
    if len(text) <= 12:
        return text in native_key
    probes = (text[:12], text[len(text) // 2 - 6 : len(text) // 2 + 6], text[-12:])
    return any(probe[i:i + 6] in native_key for probe in probes for i in range(max(1, len(probe) - 5)))


def _text_backed_with_split_tolerance(content: str, native_key: str) -> bool:
    """带跨页拆词容错的文字层核验：识别补全/缺字时去头去尾变体再试。

    原文跨页处专挑词中拆（“有限元”拆成“的有”+“限元”），识别会把
    前页残词补全，导致块首尾与文字层差 1-2 字；直接滑窗会误判“无依据”。
    """
    if _text_backed_in_native(content, native_key):
        return True
    text = unicodedata.normalize("NFKC", "".join(str(content).split()))
    for start in (0, 1, 2):
        for end in (0, 1, 2):
            variant = text[start : len(text) - end if end else None]
            if len(variant) >= 12 and _text_backed_in_native(variant, native_key):
                return True
    return False


def _join_backed_by_text_layer(row, blocks, native_by_page) -> bool:
    """接缝两侧块文字在其页文字层可寻址（含跨页拆词容错）时，视为有依据的接续。

    用于豁免仅因位置启发式（接续块离页首远）登记的核对项；
    文字层缺失或含变体仍不命中时保守登记，交人工核对。
    """
    block = blocks.get(row.get("block_id"))
    join = (block or {}).get("recognition_join") or {}
    previous = blocks.get(join.get("block_id"))
    if block is None or previous is None:
        return False
    cur_native_key = unicodedata.normalize(
        "NFKC", "".join(str(item.get("content", "")) for item in native_by_page.get(block.get("page"), ()))
    )
    prev_native_key = unicodedata.normalize(
        "NFKC", "".join(str(item.get("content", "")) for item in native_by_page.get(previous.get("page"), ()))
    )
    return _text_backed_with_split_tolerance(previous.get("content") or "", prev_native_key) and _text_backed_with_split_tolerance(
        block.get("content") or "", cur_native_key
    )


def _final_review_identity(row: dict) -> tuple:
    """同一段落的相同候选和跨页决定只展示一次。"""
    join = row.get("recognition_join") or row.get("recognition_split")
    if join:
        return row["page"], row.get("block_id"), "join", (
            join["block_id"], join["separator"], bool(row.get("recognition_split")),
        )
    candidate = row.get("candidates", {}).get("native", row.get("suggested_content"))
    location = row.get("block_id") or tuple(row.get("bbox") or ())
    return row["page"], location, row.get("before"), candidate if candidate is not None else row["id"]


def _review_failure_detail(failed_checks: list[str]) -> str:
    """把失败的校对标签汇总成页码清单，文件列表据此提示可继续解析。"""
    names = {"page": "逐页校对", "seam": "跨页接续", "final": "成稿终审"}
    groups = defaultdict(set)
    for label in failed_checks:
        if match := re.fullmatch(r"(page|seam|final)-(\d+)(?:-unverified)?", label):
            groups[names[match[1]]].add(int(match[2]))
        else:
            groups["校对模型初始化"].add(0)
    parts = [
        f"{name}第 {'、'.join(map(str, sorted(pages)))} 页" if pages != {0} else f"{name}失败"
        for name, pages in groups.items()
    ]
    return "、".join(parts)


def _recognition_usage(usage: dict | None) -> dict:
    """避开凭据过滤关键字，未知计量保留为空且不伪造零消耗。"""
    source = usage or {}
    names = {
        "input": "input_tokens",
        "output": "output_tokens",
        "total": "total_tokens",
        "reasoning": "reasoning_tokens",
        "cached_input": "provider_cached_input_tokens",
    }
    return {
        **{key: source.get(name) for key, name in names.items()},
        "unit": "token",
        "status": source.get("status", "unknown"),
        "source": source.get("source", "none"),
    }


def _recognition_failure(exc: Exception) -> tuple[str, bool]:
    """仅暂时连接、供应商超时和页协议错误允许一次重试。"""
    if isinstance(exc, InvalidRecognitionResponse):
        return exc.reason, True
    if isinstance(exc, InvalidPdfModelResponse):
        return "invalid_response_content", True
    if isinstance(exc, ModelRequestError):
        return exc.reason, exc.reason in {"provider_timeout", "connection_failed", "provider_unavailable"}
    if isinstance(exc, PdfModelUnavailable):
        return "shared_model_unavailable", False
    if isinstance(exc, TimeoutError):
        return "task_deadline_exceeded", False
    return "recognition_failed", False
