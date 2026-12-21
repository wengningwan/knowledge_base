"""知识文件解析尝试的控制、不可变产物与对象归属。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository, ParseConflictError, check_parse_version


class ParseCheckpointError(RuntimeError):
    """恢复数据不可用时必须停止，禁止降级成可选校对失败。"""


# 继续解析允许显式替换的唯一参数：换正文校对模型时清除校对回执并按新模型重跑。
RESUME_PARSE_PARAM_KEYS = frozenset({"document_review_model"})


def _locked_pdf(snapshot):
    """识别锁定契约：除正文校对模型及其指纹外的全部恢复输入。"""
    params = {key: value for key, value in snapshot["params"].items() if key != "document_review_model"}
    return {**snapshot, "review": None, "params": params}


async def validate_parse_request(kb_id, file_ids, expected, *, reparse):
    """在任务提交前拦截错误归属或过期的解析请求。"""
    rows = await KnowledgeFileRepository().parse_versions(kb_id, file_ids)
    if len(rows) != len(set(file_ids)):
        raise ParseConflictError("解析文件已变化，请刷新后重试")
    for file_id, status, runtime in rows:
        check_parse_version(status, runtime, expected.get(file_id), reparse=reparse)


class FileParseControl:
    """把解析I/O连接到现有任务取消、截止时间和同事务checkpoint。"""

    def __init__(self, kb_id, file_id, attempt_id, task_context=None, runtime=None, task_id=None, owner=None):
        self.kb_id = kb_id
        self.file_id = file_id
        self.filename = ""
        self.attempt_id = attempt_id
        self.context = task_context
        self.task_id = task_id or getattr(task_context, "task_id", None)
        self.owner = owner or getattr(task_context, "worker_id", None)
        self.runtime = dict(runtime or {})
        self.file_claimed = False
        self.operator_id = task_context.payload["operator_id"] if task_context else None
        self.saved_pages = {}
        self.reused = dict.fromkeys(("recognition", "review", "seam", "location", "final", "issue", "formula"), 0)
        self.ocr_units = {}
        self.deadline = getattr(task_context, "deadline", None) or time.monotonic() + 1800
        self.executors: list = []

    async def claim(self, *, allowed, expected, reparse, data):
        """在文件操作锁内开始新尝试，保留续跑输入。"""
        from yuxi.storage.postgres.manager import pg_manager

        repo = KnowledgeFileRepository()
        record = None

        async def take(session, task):
            """先锁任务，再以版本条件锁定文件。"""
            nonlocal record
            if task is not None:
                if task.cancel_requested:
                    raise asyncio.CancelledError("解析任务已取消")
                await repo.require_parse_manager(session, self.kb_id, self.operator_id)
            record = await repo.claim_parse(
                session, kb_id=self.kb_id, file_id=self.file_id, allowed=allowed, expected=expected,
                reparse=reparse, attempt_id=self.attempt_id, data=data,
            )

        if self.context:
            await self.context.run_owned_transaction(take)
        else:
            if expected or self.task_id:
                raise ValueError("继续解析需要有效任务上下文")
            async with pg_manager.get_async_session_context() as session:
                await take(session, None)
        self.file_claimed = True
        self.runtime = dict(record.parse_runtime or {})
        return record

    async def prepare_pdf(self, snapshot):
        """识别契约完全一致才复用页回执；仅正文校对模型变化时清除校对回执。"""
        repo = KnowledgeFileRepository()
        if previous := self.runtime.get("pdf"):
            self.saved_pages = await repo.load_parse_pages(self.kb_id, self.file_id)
            stages = {stage for stage, _ in self.saved_pages}
            if "recognition" not in stages:
                raise ValueError("未找到已保存的识别页，请重新解析")
            # 首次校对服务不可用时没有任何校对成果，可以在原模型恢复后首次绑定。
            if previous.get("review") is None and "review" not in stages:
                previous = {**previous, "review": snapshot["review"]}
            if _locked_pdf(previous) != _locked_pdf(snapshot):
                raise ValueError("原件或识别模型已变化，请恢复原配置后继续，或重新解析")
            if previous != snapshot:
                # 仅正文校对模型或其配置变化：旧校对回执按指纹必然失效，清除并立即保存新契约。
                await self._replace_review_checkpoints(repo, snapshot)
        self.runtime = {"attempt_id": self.attempt_id, "pdf": snapshot}

    async def _replace_review_checkpoints(self, repo, snapshot):
        """清除旧校对回执，并把新校对契约与本次尝试号写入文件恢复输入。"""
        new_runtime = {"attempt_id": self.attempt_id, "pdf": snapshot}

        async def operation(session, task):
            """在任务租约事务内锁定文件、清除校对阶段并保存新契约。"""
            if task.cancel_requested:
                raise asyncio.CancelledError("解析任务已取消")
            await repo.require_parse_manager(session, self.kb_id, self.operator_id)
            record = await repo.update_parse_in_session(
                session, kb_id=self.kb_id, file_id=self.file_id, task_id=self.task_id, owner=self.owner, data={},
            )
            if record is None:
                raise asyncio.CancelledError("文件执行权已丢失")
            await repo.clear_parse_stages(session, record=record, stages=("review", "seam", "final"))
            if record.parse_runtime != new_runtime:
                record.parse_runtime = dict(new_runtime)

        try:
            await self.context.run_owned_transaction(operation)
        except Exception as exc:
            raise ParseCheckpointError(f"校对契约变更保存失败（{type(exc).__name__}）") from None
        self.saved_pages = await repo.load_parse_pages(self.kb_id, self.file_id)

    async def prepare_ocr_review(self, snapshot, issue_ids):
        """按同版疑点清单分配稳定序号，实际命中还要核对单条输入和回复。"""
        self.ocr_units = {key: index for index, key in enumerate(sorted(issue_ids), 1)}
        if len(self.ocr_units) != len(issue_ids):
            raise ParseCheckpointError("OXR 校对问题编号重复，无法安全恢复")
        if previous := self.runtime.get("ocr_review"):
            if previous != snapshot:
                raise ParseCheckpointError("OXR 校对模型、原文证据或规则已变化，请恢复原配置或重新解析")
            self.saved_pages = await KnowledgeFileRepository().load_parse_pages(self.kb_id, self.file_id)
            if not self.saved_pages:
                raise ParseCheckpointError("OXR 校对进度缺失，请重新解析")
        self.runtime = {**self.runtime, "ocr_review": snapshot}

    def read_page(self, stage, page, input_hash):
        """从已确认归属的同版回执中取出待重新校验的文本。"""
        row = self.saved_pages.pop((stage, page), None)
        if row and row.input_hash == input_hash and hashlib.sha256(row.response_text.encode()).hexdigest() == row.response_hash:
            return row.response_text
        return None

    async def save_page(self, stage, page, input_hash, text):
        """每个已验证的回执在独立的任务租约事务内提交。"""
        repo = KnowledgeFileRepository()

        async def save(session, task):
            """阻止已取消、失权或撤权任务覆盖新页面。"""
            if task.cancel_requested:
                raise asyncio.CancelledError("解析任务已取消")
            await repo.require_parse_manager(session, self.kb_id, self.operator_id)
            record = await repo.update_parse_in_session(
                session, kb_id=self.kb_id, file_id=self.file_id, task_id=self.task_id, owner=self.owner, data={},
            )
            if record is None:
                raise asyncio.CancelledError("文件执行权已丢失")
            await repo.save_parse_page(
                session, record=record, runtime=self.runtime, stage=stage, page=page, input_hash=input_hash, text=text,
            )

        try:
            await self.context.run_owned_transaction(save)
        except Exception as exc:
            raise ParseCheckpointError(f"解析进度保存失败（{type(exc).__name__}）") from None

    def register_executor(self, executor) -> None:
        """登记本次解析用到的模型执行器，失败路径据此取得已发生的用量。"""
        self.executors.append(executor)

    def usage_snapshot(self) -> dict:
        """按环节键汇总已登记执行器的统计，视觉链路的三次校对按分组各成一项。"""
        from yuxi.services.model_usage import REVIEW_GROUPS

        keys = {"recognition": "model_recognition", "review": "ocr_review", "figures": "figure_analysis"}
        snapshot = {}
        for executor in self.executors:
            stats = executor.stats()
            if executor.groups:
                for group, key in REVIEW_GROUPS:
                    snapshot[key] = {"model": executor.model_spec, "stats": stats["groups"].get(group) or {}}
            elif executor.stage in keys:
                snapshot[keys[executor.stage]] = {"model": executor.model_spec, "stats": stats}
        return snapshot

    async def check_cancelled(self) -> None:
        """所有网络、模型和发布动作前核查当前任务控制。"""
        if self.context is not None:
            await self.context.raise_if_cancelled()
        elif self.task_id and self.owner:
            from yuxi.repositories.task_repository import TaskRepository

            live, cancelled = await TaskRepository().check_control(self.task_id, worker_id=self.owner)
            if not live or cancelled:
                raise asyncio.CancelledError("Task was cancelled or lease lost")
        if self.file_claimed:
            record = await KnowledgeFileRepository().get_by_file_id(
                self.file_id, kb_id=self.kb_id, parse_operator=self.operator_id,
            )
            if (record is None or record.kb_id != self.kb_id or record.status != "parsing"
                    or record.processing_task_id != self.task_id or record.processing_owner != self.owner):
                raise asyncio.CancelledError("File processing owner was lost")
        if self.remaining_seconds() <= 0:
            raise TimeoutError("文档解析超过任务剩余时间")

    def remaining_seconds(self) -> float:
        """返回本次执行剩余的单调时钟时间。"""
        return max(0.0, self.deadline - time.monotonic())

    async def load_checkpoint(self) -> dict:
        """读取仅属于本文件的恢复点。"""
        await self.check_cancelled()
        return dict(self.runtime)

    async def save_checkpoint(self, data: dict, *, submitting=False) -> None:
        """在现有任务lease事务内持久化远程ID。"""
        # 只记录已发生的远端副作用，取消不能丢掉已知任务编号；lease仍需有效。
        repo = KnowledgeFileRepository()
        if self.context:
            data = {**data, "attempt_id": self.attempt_id}
        if self.task_id and self.owner:
            async def operation(session, task):
                """上传前检查取消，已取得的远端编号在有效租约内优先保留。"""
                if submitting and task.cancel_requested:
                    raise asyncio.CancelledError("解析任务已取消")
                if self.context:
                    await repo.require_parse_manager(session, self.kb_id, self.operator_id)
                record = await repo.update_parse_in_session(
                    session, kb_id=self.kb_id, file_id=self.file_id,
                    task_id=self.task_id, owner=self.owner, data={"parse_runtime": data},
                )
                if record is None:
                    raise asyncio.CancelledError("File processing owner was lost")
            if self.context is not None:
                await self.context.run_owned_transaction(operation)
            else:
                from yuxi.repositories.task_repository import TaskRepository
                if not await TaskRepository().run_owned_transaction(
                    self.task_id, worker_id=self.owner, operation=operation,
                ):
                    raise asyncio.CancelledError("Task lease was lost")
        else:
            await self.write_fields({"parse_runtime": data})
        self.runtime = dict(data)

    async def write_fields(self, data: dict, *, figure_task: dict | None = None) -> None:
        """原子校验取消、任务lease和文件owner后写入。"""
        await self.check_cancelled()
        repo = KnowledgeFileRepository()
        if self.context is None:
            if figure_task:
                raise ValueError("后台图片任务必须与持久解析任务一起提交")
            record = await repo.update_fields_if_status(
                kb_id=self.kb_id, file_id=self.file_id, allowed_statuses={"parsing"}, data=data,
                processing_task_id=self.task_id, processing_owner=self.owner,
            )
            if record is None:
                raise asyncio.CancelledError("File processing owner was lost")
            return

        async def operation(session, task):
            if task.cancel_requested:
                raise asyncio.CancelledError("Task was cancelled")
            await repo.require_parse_manager(session, self.kb_id, self.operator_id)
            record = await repo.update_parse_in_session(
                session, kb_id=self.kb_id, file_id=self.file_id,
                task_id=self.context.task_id, owner=self.context.worker_id, data=data,
            )
            if record is None:
                raise asyncio.CancelledError("File processing owner was lost")
            if data.get("status") == "parsed":
                await repo.clear_parse_pages(session, self.kb_id, self.file_id)
            if figure_task:
                from yuxi.repositories.task_repository import TaskRepository

                await TaskRepository.create_in_session(session, figure_task["id"], figure_task["data"])

        await self.context.run_owned_transaction(operation)


async def save_parse_bundle(kb_id: str, file_id: str, attempt_id: str, result, control) -> tuple[str, str]:
    """先写全同次解析对象，再把待发布指针交给数据库事务。"""
    from yuxi.knowledge.parser.pdf_structure import finalize_document
    from yuxi.knowledge.utils.kb_utils import build_kb_image_proxy_url
    from yuxi.storage.minio import get_minio_client

    _validate_scope(kb_id, file_id, attempt_id)
    client = get_minio_client()
    for name in ("images", "parsed"):
        await asyncio.to_thread(client.ensure_bucket_exists, client.KB_BUCKETS[name])
    urls = {}
    for asset_id, asset in result.assets.items():
        await control.check_cancelled()
        data = asset.get("data")
        if not isinstance(data, bytes) or not data:
            raise ValueError(f"原图资源不完整：{asset_id}")
        mime = asset.get("mime", "image/png")
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime)
        if extension is None:
            raise ValueError("不支持的解析图片格式")
        name = hashlib.sha256(str(asset_id).encode()).hexdigest()[:24]
        object_name = f"{kb_id}/kb-images/{file_id}/{attempt_id}/{name}.{extension}"
        await complete_storage_mutation(client.aupload_file(client.KB_BUCKETS["images"], object_name, data))
        urls[str(asset_id)] = build_kb_image_proxy_url(object_name)
    finalize_document(result, urls)
    result.metadata["attempt_id"] = attempt_id
    if "pdf_repair" in result.metadata:
        result.metadata["pdf_repair"]["final_markdown_hash"] = hashlib.sha256(result.markdown.encode("utf-8")).hexdigest()
        result.metadata["pdf_repair"]["publication_asset_map"] = urls
    await control.check_cancelled()
    prefix = f"{kb_id}/parsed/{file_id}/{attempt_id}"
    markdown = await complete_storage_mutation(client.aupload_file(
        client.KB_BUCKETS["parsed"], f"{prefix}/document.md", result.markdown.encode("utf-8")
    ))
    sidecar = result.sidecar()
    sidecar.update(attempt_id=attempt_id, kb_id=kb_id, file_id=file_id)
    assets = await complete_storage_mutation(client.aupload_file(
        client.KB_BUCKETS["parsed"], f"{prefix}/assets.json",
        json.dumps(sidecar, ensure_ascii=False, allow_nan=False).encode("utf-8"),
    ))
    return markdown.url, assets.url


async def cleanup_unpublished_attempt(kb_id: str, file_id: str, attempt_id: str) -> None:
    """确认未发布后只清理本次尝试，无法确认时保留到文档删除。"""
    from yuxi.storage.minio import get_minio_client
    from yuxi.utils import logger

    _validate_scope(kb_id, file_id, attempt_id)
    try:
        record = await KnowledgeFileRepository().get_by_file_id(file_id)
        if record is not None and record.kb_id != kb_id:
            return
        if record is not None and f"/{file_id}/{attempt_id}/" in str(record.markdown_file or ""):
            return
        client = get_minio_client()
        await client.adelete_objects_by_prefix(
            client.KB_BUCKETS["parsed"], f"{kb_id}/parsed/{file_id}/{attempt_id}/"
        )
        await client.adelete_objects_by_prefix(
            client.KB_BUCKETS["images"], f"{kb_id}/kb-images/{file_id}/{attempt_id}/"
        )
    except Exception as exc:
        logger.warning("未发布解析对象保留待清理（%s）", type(exc).__name__)


async def delete_document_storage(kb_id: str, file_id: str, meta: dict[str, Any]) -> None:
    """删除该文档全部新旧attempt，任一存储错误保留元数据供重试。"""
    from yuxi.knowledge.utils.kb_utils import is_minio_url, parse_minio_url
    from yuxi.storage.minio import get_minio_client

    _validate_scope(kb_id, file_id)
    if meta.get("is_folder"):
        return
    client = get_minio_client()
    await client.adelete_objects_by_prefix(client.KB_BUCKETS["parsed"], f"{kb_id}/parsed/{file_id}/")
    await client.adelete_objects_by_prefix(client.KB_BUCKETS["images"], f"{kb_id}/kb-images/{file_id}/")
    await client.adelete_file(client.KB_BUCKETS["parsed"], f"{kb_id}/parsed/{file_id}.md")
    await client.adelete_file(client.KB_BUCKETS["parsed"], f"{kb_id}/preview/{file_id}.pdf")
    original = meta.get("minio_url") or meta.get("path")
    if original and is_minio_url(original):
        bucket, name = parse_minio_url(original)
        await client.adelete_file(bucket, name)


async def complete_storage_mutation(awaitable):
    """取消调用者时等待已启动的外部副作用，随后传播取消。"""
    pending = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(pending)
            break
        except asyncio.CancelledError:
            if pending.cancelled():
                raise
            cancelled = True
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


def _validate_scope(*parts: str) -> None:
    """对象前缀仅接受服务生成的知识库、文件和attempt标识。"""
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", str(part)) for part in parts):
        raise ValueError("无效的解析产物归属标识")
