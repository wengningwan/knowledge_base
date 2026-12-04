"""持久图片任务只发布同一正文版本的附属 JSON，正文可先下载和入库。"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from urllib.parse import unquote, urlsplit

from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.task_repository import TaskRepository
from yuxi.services.knowledge_parse_service import complete_storage_mutation
from yuxi.services.model_usage import stats_record
from yuxi.utils.datetime_utils import utc_isoformat
from yuxi.utils.logging_config import logger

TASK_TYPE = "knowledge_figure_analysis"


def figure_task_intent(job_id, *, kb_id, file_id, attempt_id, markdown_file, assets_file, model_spec, filename):
    """提供与正文指针在同事务提交的待投递任务，不自行投递。"""
    return {"id": job_id, "data": {
        "name": f"插图解析：{filename}", "type": TASK_TYPE, "status": "pending", "progress": 0,
        "message": "正文已生成，等待独立图片解析", "handler_version": 1,
        "cancel_requested": 0, "attempt_count": 0,
        "payload": {"kb_id": kb_id, "file_id": file_id, "attempt_id": attempt_id,
                    "markdown_file": markdown_file, "assets_file": assets_file, "model_spec": model_spec, "filename": filename},
    }}


def figure_image_object(url: str, *, kb_id, file_id, attempt_id) -> str:
    """只从本文件本次解析的鉴权图片 URL 还原对象名，禁止外链与串文件。"""
    parts = urlsplit(str(url))
    prefix = f"/api/knowledge/databases/{kb_id}/images/"
    if parts.scheme or parts.netloc or parts.query or parts.fragment or not parts.path.startswith(prefix):
        raise ValueError("图片引用不属于本地鉴权代理")
    relative = unquote(parts.path[len(prefix):])
    if not relative.startswith(f"kb-images/{file_id}/{attempt_id}/") or "\\" in relative or any(item in {"", ".", ".."} for item in relative.split("/")):
        raise ValueError("图片对象不属于当前文档版本")
    return f"{kb_id}/{relative}"


class FigureTaskControl:
    """图片任务拥有自己的 lease，不依赖已经结束的 parsing 文件状态。"""

    def __init__(self, context):
        self.context = context
        self.task_id = context.task_id
        self.payload = context.payload
        self.kb_id = self.payload["kb_id"]
        self.file_id = self.payload["file_id"]
        self.attempt_id = self.payload["attempt_id"]
        self.filename = self.payload.get("filename", "")
        from yuxi.services.task_service import TASKER_DEFAULT_TIMEOUT_SECONDS

        self.deadline = context.deadline or time.monotonic() + TASKER_DEFAULT_TIMEOUT_SECONDS

    def remaining_seconds(self):
        """为附属文件上传和 CAS 预留阶段以外的时间。"""
        return max(0, self.deadline - time.monotonic())

    async def check_cancelled(self):
        """取消、删除、重解析发布或失去 lease 后禁止继续发布。"""
        await self.context.raise_if_cancelled()
        record = await KnowledgeFileRepository().get_by_file_id(self.file_id)
        if (record is None or record.kb_id != self.kb_id or not record.parse_assets_file
                or record.parse_assets_file.rsplit("/", 2)[-2] != self.payload["attempt_id"]):
            raise asyncio.CancelledError("文档已删除或已发布另一正文版本")




async def run_knowledge_figure_analysis(context):
    """复用现有 durable worker；不写 markdown、blocks、reviews 或索引。"""
    from yuxi.knowledge.parser.result import ParsedDocument
    from yuxi.services.pdf_figure_analysis_service import analyze_document_figures
    from yuxi.storage.minio import get_minio_client

    payload = context.payload
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", str(payload.get(key, ""))) for key in ("kb_id", "file_id", "attempt_id")):
        raise ValueError("无效的图片任务文档归属")
    control = FigureTaskControl(context)
    client = get_minio_client()
    repo = KnowledgeFileRepository()
    # 终态写入覆盖整个任务：读取快照、开始标记、下载、解析、发布任何一段失败或被取消，
    # 都不让记录停在“等待开始”或“进行中”，否则界面会一直轮询到 7 小时后才判中断。
    stage = {}
    result = None
    published = False
    matched = False
    upload = None
    assets_name = None
    terminal = "failed"
    try:
        await control.check_cancelled()
        record = await repo.get_by_file_id(control.file_id)
        pointer = record.parse_assets_file
        sidecar = await _read_sidecar(client, pointer, payload)
        metadata = sidecar.get("metadata")
        stage = metadata.get("figure_analysis") if isinstance(metadata, dict) else None
        stage = stage if isinstance(stage, dict) else {}
        if stage.get("task_id") != context.task_id:
            raise ValueError("附属快照未登记当前图片任务")
        try:
            await _write_usage(context, repo, control, _usage_record(stage, control, status="running"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 开始标记写不进去不应让插图解析本身失败；终态写入还会再试一次。
            logger.warning(f"[model_usage] file_id={control.file_id} stage=figure_analysis start_usage_failed error={type(exc).__name__}")
        result = ParsedDocument(figures=copy.deepcopy(sidecar.get("figures", [])), metadata=copy.deepcopy(sidecar.get("metadata", {})))
        result.metadata["figure_analysis"]["status"] = "running"
        await context.set_progress(5, "读取本次解析的原图")
        for figure in result.figures:
            await control.check_cancelled()
            if figure.get("analysis_status") == "completed" and figure.get("model") == payload["model_spec"]:
                continue
            try:
                image_name = figure_image_object(figure.get("image_url", ""), kb_id=control.kb_id, file_id=control.file_id, attempt_id=payload["attempt_id"])
                data = await client.adownload_file(client.KB_BUCKETS["images"], image_name)
                result.assets[figure["asset_id"]] = {"data": data, "mime": "image/png"}
            except Exception as exc:
                figure.update(analysis_status="failed", analysis="本次解析的原图不可读取")
                logger.warning(f"[pdf_figures] 原图读取失败 task_id={context.task_id} file_id={control.file_id} figure_id={figure.get('id')} error={type(exc).__name__}")
        await context.set_progress(15, "正文已就绪，独立解析插图")
        await analyze_document_figures(result, {"image_analysis_model": payload["model_spec"], "_background_figures": True}, control)
        await control.check_cancelled()
        await context.set_progress(90, "发布同版本图片说明")
        revision = uuid.uuid4().hex
        result.metadata["figure_analysis"]["analysis_revision"] = revision
        assets_name = f"{control.kb_id}/parsed/{control.file_id}/{payload['attempt_id']}/assets.figures.{context.task_id}.{revision}.json"
        async with repo.lock_file_operation(control.kb_id, control.file_id, control):
            # 人工校对可在同 attempt 更新正文；仅把图片字段合并进锁内的最新快照。
            current = await repo.get_by_file_id(control.file_id)
            pointer = current.parse_assets_file
            sidecar = await _read_sidecar(client, pointer, payload)
            if sidecar.get("metadata", {}).get("figure_analysis", {}).get("task_id") != context.task_id:
                raise ValueError("附属快照未登记当前图片任务")
            analyzed = {figure["id"]: figure for figure in result.figures}
            for figure in sidecar["figures"]:
                updated = analyzed[figure["id"]]
                figure.update({key: updated[key] for key in ("analysis", "analysis_status", "model") if key in updated})
            sidecar.setdefault("metadata", {})["figure_analysis"] = result.metadata["figure_analysis"]
            upload = await complete_storage_mutation(client.aupload_file(
                client.KB_BUCKETS["parsed"], assets_name, json.dumps(sidecar, ensure_ascii=False, allow_nan=False).encode(),
            ))
            stage = result.metadata["figure_analysis"]
            usage_patch = {"figure_analysis": _usage_record(stage, control, status=stage["status"], finished_at=utc_isoformat())}
            async def publish(session, task):
                """Task 行锁先于文件行锁，取消与 CAS 在同一事务裁决。"""
                nonlocal matched
                if task.cancel_requested:
                    raise asyncio.CancelledError("图片任务已取消")
                matched = await repo.publish_parse_assets_in_session(
                    session, kb_id=control.kb_id, file_id=control.file_id,
                    markdown_file=current.markdown_file, previous_assets_file=pointer, assets_file=upload.url,
                    usage_patch=usage_patch,
                )
            await context.run_owned_transaction(publish)
            published = matched
        await context.set_result({"published": published, "attempt_id": payload["attempt_id"], "figure_status": result.metadata["figure_analysis"]["status"]})
        return {"published": published}
    except asyncio.CancelledError:
        # 下载、解析、发布任何一段被取消都走这里：下面的 finally 先落终态用量再抛出。
        terminal = "cancelled"
        raise
    finally:
        if not published:
            # 失败或取消也留下已发生的用量；租约失效或已换解析版本时写不进去，记录停留进行中。
            # 用量写入自身出错（含租约失效抛出的取消）不能遮蔽原始异常，也不能跳过下面既有的附属对象清理；
            # 正在传播的原始异常在本块结束后照常抛出，取消标志由任务框架在提交结果时裁决。
            try:
                # 快照还没读出来就失败时只有阶段元数据可用，调用数自然为 0。
                stage_for_usage = result.metadata.get("figure_analysis", {}) if result is not None else stage
                if result is None and "total" not in stage_for_usage:
                    # 排队中被取消的常见路径：图片数取解析发布时写下的同版本记录，卡片才说得出“N 张图片未完成”。
                    current = await repo.get_by_file_id(control.file_id)
                    usage = getattr(current, "model_usage", None) if current is not None else None
                    published_stage = usage.get("figure_analysis") if isinstance(usage, dict) else None
                    if isinstance(published_stage, dict) and published_stage.get("scope_id") == control.attempt_id:
                        stage_for_usage = {**stage_for_usage, "total": published_stage.get("items_total")}
                await _write_usage(
                    context, repo, control,
                    _usage_record(stage_for_usage, control, status=terminal, finished_at=utc_isoformat()),
                )
            except (Exception, asyncio.CancelledError) as usage_exc:
                logger.warning(f"[model_usage] file_id={control.file_id} stage=figure_analysis terminal_usage_failed error={type(usage_exc).__name__}")
            # commit 成功但 ACK/close 取消时，本地标志可能仍为 False；重读才能裁决删除。
            if assets_name is not None:
                try:
                    async with repo.lock_file_operation(control.kb_id, control.file_id):
                        current = await repo.get_by_file_id(control.file_id)
                        referenced = current is not None and (
                            current.kb_id != control.kb_id or (upload is not None and current.parse_assets_file == upload.url)
                        )
                        if not referenced:
                            await complete_storage_mutation(client.adelete_file(client.KB_BUCKETS["parsed"], assets_name))
                except Exception as exc:
                    logger.warning(f"[pdf_figures] 未确认的附属对象保留 task_id={context.task_id} error={type(exc).__name__}")


def _usage_record(stage, control, *, status, finished_at=None) -> dict:
    """由插图阶段的执行统计得到环节记录，模型取任务指定的那个。"""
    total = stage.get("total")
    return stats_record(
        stage.get("execution") or {}, status=status, scope_id=control.attempt_id,
        model=control.payload.get("model_spec"), finished_at=finished_at,
        items_total=total, items_done=stage.get("completed"), items_unit="张图片" if total is not None else None,
    )


async def _write_usage(context, repo, control, record) -> None:
    """在任务租约事务内合并插图用量；租约失效或文件已换解析版本时不写。"""
    async def write(session, task):
        """Task 行锁先于文件行锁，与其他发布路径的加锁顺序一致。"""
        await repo.merge_model_usage_in_session(
            session, kb_id=control.kb_id, file_id=control.file_id, patch={"figure_analysis": record},
            attempt_id=control.attempt_id,
        )

    await context.run_owned_transaction(write)


async def project_figure_task_status(data: dict, *, kb_id, file_id, assets_file) -> dict:
    """读取同版本已发布说明，或将图片任务状态投影到原快照。"""
    stage = data.get("metadata", {}).get("figure_analysis", {})
    if stage.get("status") not in {"pending", "running"} or not stage.get("task_id"):
        return data
    task = await TaskRepository().get_by_id(stage["task_id"])
    if task is None:
        stage["reason"] = "图片任务记录不可用"
        status = "failed"
    else:
        payload = task.payload or {}
        if task.type != TASK_TYPE or any(payload.get(key) != value for key, value in (("kb_id", kb_id), ("file_id", file_id), ("attempt_id", data.get("attempt_id")))):
            raise ValueError("图片任务与文档版本不匹配")
        status = {"pending": "pending", "running": "running", "failed": "failed", "cancelled": "cancelled", "success": "needs_review"}.get(task.status, "failed")
        if status not in {"pending", "running"}:
            from yuxi.storage.minio import get_minio_client

            # 旧快照可能在图片发布前读取，Task 终态则在图片发布后读取。
            current = await KnowledgeFileRepository().get_by_file_id(file_id)
            pointer = current.parse_assets_file if current is not None and current.kb_id == kb_id else None
            if pointer and pointer != assets_file and pointer.rsplit("/", 2)[-2] == payload["attempt_id"]:
                data = await _read_sidecar(get_minio_client(), pointer, payload)
                stage = data.get("metadata", {}).get("figure_analysis", {})
                if stage.get("task_id") != task.id or stage.get("status") not in {"pending", "running"}:
                    return data
    stage["status"] = status
    if status in {"failed", "cancelled", "needs_review"}:
        for figure in data.get("figures", []):
            if figure.get("analysis_status") in {"pending", "running"}:
                figure.update(analysis_status="not_checked", analysis="图片任务未发布解释，原图已保留")
    return data


async def _read_sidecar(client, pointer, payload):
    """校验真实对象位置和附属快照归属，主机 URL 不触发 HTTP 请求。"""
    from yuxi.knowledge.utils.kb_utils import parse_minio_url

    bucket, name = parse_minio_url(pointer)
    prefix = f"{payload['kb_id']}/parsed/{payload['file_id']}/{payload['attempt_id']}/"
    if bucket != client.KB_BUCKETS["parsed"] or not name.startswith(prefix) or "/" in name[len(prefix):] or not name.endswith(".json"):
        raise ValueError("附属对象不属于当前解析版本")
    data = json.loads((await client.adownload_file(bucket, name)).decode("utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1 or any(data.get(key) != payload[key] for key in ("kb_id", "file_id", "attempt_id")):
        raise ValueError("附属快照归属无效")
    return data
