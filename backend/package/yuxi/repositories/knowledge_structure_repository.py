"""实验草稿的归属、版本与持久化边界。"""

from __future__ import annotations

import asyncio

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from yuxi.knowledge.adsorption_contract import STRUCTURE_PROMPT_VERSION, STRUCTURE_VERSION
from yuxi.permissions import ResourcePermission, ResourcePermissionDenied, require_knowledge_base_permission
from yuxi.repositories.knowledge_file_repository import merge_usage_envelope
from yuxi.storage.postgres.models_business import User
from yuxi.storage.postgres.models_knowledge import (
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeExperimentCard,
    KnowledgeFile,
    KnowledgeStructureEvidence,
    KnowledgeStructureRevision,
)
from yuxi.utils import logger
from yuxi.utils.datetime_utils import utc_now


class StructureNotFoundError(ValueError):
    """目标文档或实验草稿不存在。"""


class StructureConflictError(ValueError):
    """正文或任务版本变化，需要重新读取。"""


# 结构化失败写入文件行的错误前缀：续跑入口用它区分「纯结构化失败」与「入库环节失败」。
STRUCTURE_FAILURE_MESSAGE_PREFIXES = ("结构化失败：", "结构化已取消：")


def is_structure_failure_message(message: str | None) -> bool:
    """判断文件错误信息是否来自结构化失败或取消（分块与向量完好，可只重跑抽取）。"""
    return bool(message) and str(message).startswith(STRUCTURE_FAILURE_MESSAGE_PREFIXES)


def _index_pending_structure(record) -> bool:
    """入库已完成、结构化尚未收敛的 indexing 文件：终态由结构化任务成功或失败写入。

    processing 身份仍被入库任务持有时不算（入库还在跑），避免入库期间旧结构化任务终态抢写文件状态。
    """
    return (
        record.status == "indexing"
        and record.processing_task_id is None
        and record.processing_owner is None
    )


class KnowledgeStructureRepository:
    """只在调用者拥有的事务内读写实验记录。"""

    async def require_file(self, session, *, kb_id, file_id, uid, permission, lock=False):
        """同时校验当前身份、知识库权限和文件归属。"""
        user = await session.scalar(select(User).where(User.uid == uid, User.is_deleted == 0))
        kb = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
        if user is None or kb is None:
            raise StructureNotFoundError("用户或知识库不存在")
        if permission == ResourcePermission.MANAGE and (not user.department_id or user.role not in {"admin", "superadmin"}):
            raise ResourcePermissionDenied("无权管理该知识库")
        require_knowledge_base_permission(user, kb, permission)
        statement = select(KnowledgeFile).where(
            KnowledgeFile.kb_id == kb_id, KnowledgeFile.file_id == file_id, KnowledgeFile.is_folder.is_(False),
        )
        if lock:
            statement = statement.with_for_update()
        record = await session.scalar(statement)
        if record is None:
            raise StructureNotFoundError("文档不存在或不属于当前知识库")
        return record, kb

    async def finish_index(
        self, session, *, kb_id, file_id, uid, markdown_file, data, task_id, owner, usage_patch=None
    ):
        """在入库任务的 lease 事务中发布原文索引状态；入库向量化的用量补丁在同一事务合并。"""
        record, kb = await self.require_file(
            session, kb_id=kb_id, file_id=file_id, uid=uid, permission=ResourcePermission.MANAGE, lock=True,
        )
        if (
            record.status != "indexing" or record.markdown_file != markdown_file
            or record.processing_task_id != task_id or record.processing_owner != owner
        ):
            raise asyncio.CancelledError("原文入库执行权或正文版本已变化")
        for name in ("status", "error_message", "processing_task_id", "processing_owner", "chunk_count", "token_count"):
            if name in data:
                setattr(record, name, data[name])
        if usage_patch:
            merged = merge_usage_envelope(record.model_usage, usage_patch)
            if merged is None:
                logger.error(f"[model_usage] file_id={file_id} stage=embedding stored_envelope_corrupt merge_skipped")
            else:
                record.model_usage = merged
        record.updated_by = uid
        record.updated_at = utc_now()
        await session.flush()
        return record, kb

    async def mark_model_usage_in_session(self, session, *, task_id, model_usage, only_pending=True) -> bool:
        """在任务租约事务内写入版本行的用量；按任务标识定位，不经过 require_input，旧任务迟到写入也能落行。"""
        revision = await session.get(KnowledgeStructureRevision, task_id, with_for_update=True)
        if revision is None or (only_pending and revision.status != "pending"):
            return False
        revision.model_usage = model_usage
        await session.flush()
        return True

    async def latest(self, session, *, kb_id, file_id):
        """按文档归属读取最新尝试，不跨文件猜测结果。"""
        return await session.scalar(select(KnowledgeStructureRevision).where(
            KnowledgeStructureRevision.kb_id == kb_id, KnowledgeStructureRevision.file_id == file_id,
        ).order_by(KnowledgeStructureRevision.created_at.desc(), KnowledgeStructureRevision.revision_id.desc()).limit(1))

    async def list_by_file(self, session, *, kb_id, file_id):
        """按文档归属读取全部尝试，旧的在前；每个版本行是一次真实发生的结构化调用。"""
        return list((await session.scalars(select(KnowledgeStructureRevision).where(
            KnowledgeStructureRevision.kb_id == kb_id, KnowledgeStructureRevision.file_id == file_id,
        ).order_by(KnowledgeStructureRevision.created_at.asc(), KnowledgeStructureRevision.revision_id.asc()))).all())

    async def has_paper_chunks(self, session, *, kb_id, file_id, source_sha256) -> bool:
        """核对当前正文版本存在论文分块位置，结构化质量依赖该输入。"""
        source = KnowledgeChunk.source_metadata
        statement = select(KnowledgeChunk.id).where(
            KnowledgeChunk.kb_id == kb_id,
            KnowledgeChunk.file_id == file_id,
            func.jsonb_typeof(source) == "object",
            source.op("->>")("chunk_preset_id") == "paper",
            source.op("->>")("source_sha256") == source_sha256,
        ).limit(1)
        return (await session.scalar(statement)) is not None

    async def create_revision(self, session, *, task_id, file, model_spec, source_sha256, operator_id):
        """与 Task 意图同事务保存冻结输入。"""
        record = KnowledgeStructureRevision(
            revision_id=task_id, task_id=task_id, kb_id=file.kb_id, file_id=file.file_id,
            markdown_file=file.markdown_file, parse_assets_file=file.parse_assets_file,
            source_sha256=source_sha256, model_spec=model_spec, operator_id=operator_id,
            status="pending", schema_version=STRUCTURE_VERSION, prompt_version=STRUCTURE_PROMPT_VERSION,
        )
        session.add(record)
        await session.flush()
        return record

    async def require_input(self, session, *, task_id, uid, lock=False):
        """核对任务身份和当前正文；取消、重解析或撤权不能写回。"""
        revision = await session.get(KnowledgeStructureRevision, task_id)
        if revision is None:
            raise StructureNotFoundError("实验草稿已删除")
        if revision.operator_id != uid:
            raise StructureConflictError("实验任务身份不匹配")
        record, _kb = await self.require_file(
            session, kb_id=revision.kb_id, file_id=revision.file_id, uid=uid,
            permission=ResourcePermission.MANAGE, lock=lock,
        )
        # 入库完成后的结构化期间文件停在 indexing；结构化失败落库的 error_indexing（错误带前缀）
        # 说明分块与向量完好，允许只重跑抽取。
        status_ok = (
            record.status in {"indexed", "done"}
            or _index_pending_structure(record)
            or (record.status == "error_indexing" and is_structure_failure_message(record.error_message))
        )
        if not status_ok or record.markdown_file != revision.markdown_file:
            raise StructureConflictError("正文已变化，本次实验抽取已失效")
        latest = await self.latest(session, kb_id=revision.kb_id, file_id=revision.file_id)
        if latest.revision_id != revision.revision_id:
            raise StructureConflictError("已有更新的实验抽取版本")
        return revision, record

    async def flush_extraction(self, session):
        """在含有模型回执的写入边界隔离数据库错误参数。"""
        try:
            await session.flush()
        except SQLAlchemyError as exc:
            raise RuntimeError(f"实验抽取结果保存失败（{type(exc).__name__}）") from None

    async def save_result(self, session, *, task_id, uid, result, model_usage=None):
        """只在有效 Task lease 内保存完整草稿，等待任务终态提交；用量记录与草稿同一事务写入。"""
        revision, _file = await self.require_input(session, task_id=task_id, uid=uid, lock=True)
        if revision.status != "pending":
            raise StructureConflictError("实验草稿已结束")
        evidence_ids = {item["evidence_id"] for item in result["evidence"]}
        if len(evidence_ids) != len(result["evidence"]):
            raise ValueError("实验原文证据标识重复")
        for card in result["cards"]:
            self._check_evidence_refs(card, evidence_ids)
        for candidate in result["coverage"].get("review_candidates", []):
            self._check_evidence_refs(candidate, evidence_ids)
        session.add_all(KnowledgeStructureEvidence(
            revision_id=task_id, evidence_id=item["evidence_id"], source=item,
        ) for item in result["evidence"])
        session.add_all(KnowledgeExperimentCard(
            revision_id=task_id, card_index=index, content=card,
        ) for index, card in enumerate(result["cards"]))
        # 保存候选和任务成功分属两个事务，终态落定前仍可能被取消。
        revision.coverage = {
            **result["coverage"], "canonical": result["canonical"],
            **{k: v for k, v in (revision.coverage or {}).items() if k in {"resume_input", "stage_results"}},
        }
        if model_usage is not None:
            revision.model_usage = model_usage
        revision.schema_version = result["schema_version"]
        revision.prompt_version = result["prompt_version"]
        revision.updated_at = utc_now()
        await self.flush_extraction(session)

    async def save_extraction_progress(
        self, session, *, task_id, uid, inventory=None, checkpoint=None, resume_input=None,
    ):
        """在当前 Task lease 内保存清单或一份通过验证的请求结果。"""
        revision, _file = await self.require_input(session, task_id=task_id, uid=uid, lock=True)
        if revision.status != "pending":
            raise StructureConflictError("实验草稿已结束")
        coverage = dict(revision.coverage or {})
        if resume_input is not None:
            coverage.pop("stage_results", None)
            coverage["resume_input"] = resume_input
        if inventory is not None:
            coverage["experiment_inventory"] = inventory
        if checkpoint is not None:
            key, value = checkpoint
            coverage["stage_results"] = {**coverage.get("stage_results", {}), key: value}
        revision.coverage = coverage
        revision.updated_at = utc_now()
        await self.flush_extraction(session)

    async def finish_success(self, session, task, result):
        """与 Task success 同事务把已保存候选标记为机器草稿，并把结构化失败文件恢复为已入库。"""
        revision, file = await self.require_input(
            session, task_id=task.id, uid=task.payload["operator_id"], lock=True,
        )
        if (
            result.get("revision_id") != revision.revision_id
            or revision.schema_version != STRUCTURE_VERSION
            or not (revision.coverage or {}).get("canonical")
        ):
            raise ValueError("实验任务没有保存完整抽取结果")
        revision.coverage = {
            key: value for key, value in revision.coverage.items() if key not in {"stage_results", "resume_input"}
        }
        revision.status = "draft"
        revision.updated_at = utc_now()
        # require_input 已持文件行锁：入库后结构化期间的 indexing 由成功置为已入库，结构化失败
        # 落库的 error_indexing 恢复为已入库；入库仍在跑或已是终态（手动重跑）的文件不动。
        if _index_pending_structure(file) or (
            file.status == "error_indexing" and is_structure_failure_message(file.error_message)
        ):
            file.status = "indexed"
            file.error_message = None
            file.updated_by = revision.operator_id
            file.updated_at = utc_now()
        await self.flush_extraction(session)

    async def finish_failure(self, session, task, error):
        """随 Task 终态收敛失败或取消，并把结构化失败同步到文件行；状态原因一律不抛出。"""
        revision = await session.get(KnowledgeStructureRevision, task.id)
        if revision is None or revision.status != "pending":
            return
        cancelled = bool(task.cancel_requested)
        revision.status = "cancelled" if cancelled else "failed"
        revision.error_message = error
        revision.updated_at = utc_now()
        # 调用方已持 Task 行锁，这里再取文件行锁（与 finish_index 同序），排除并发的意图创建与重新入库。
        record = await session.scalar(
            select(KnowledgeFile).where(
                KnowledgeFile.kb_id == revision.kb_id, KnowledgeFile.file_id == revision.file_id,
            ).with_for_update()
        )
        if record is None or record.markdown_file != revision.markdown_file:
            return
        # indexed/done 的失败照常落状态；入库后结构化期间的 indexing 与结构化失败续跑的再次失败也允许刷新错误信息。
        status_updatable = (
            record.status in {"indexed", "done"}
            or _index_pending_structure(record)
            or (record.status == "error_indexing" and is_structure_failure_message(record.error_message))
        )
        if not status_updatable:
            return
        latest = await self.latest(session, kb_id=revision.kb_id, file_id=revision.file_id)
        if latest is None or latest.revision_id != revision.revision_id:
            return  # 已有更新版本，旧任务的迟到失败不改写文件状态
        record.status = "error_indexing"
        record.error_message = f"结构化{'已取消' if cancelled else '失败'}：{error}"
        record.updated_by = revision.operator_id
        record.updated_at = utc_now()

    async def read_result(self, session, revision):
        """只返回指定版本的卡片和证据。"""
        cards = (await session.scalars(select(KnowledgeExperimentCard).where(
            KnowledgeExperimentCard.revision_id == revision.revision_id,
        ).order_by(KnowledgeExperimentCard.card_index))).all()
        evidence = (await session.scalars(select(KnowledgeStructureEvidence).where(
            KnowledgeStructureEvidence.revision_id == revision.revision_id,
        ))).all()
        return [card.content for card in cards], [item.source for item in evidence]

    async def save_review(self, session, revision, review):
        """在调用者持有文档锁的事务内保存人工记录。"""
        revision.coverage = {**(revision.coverage or {}), "manual_review": review}
        revision.updated_at = utc_now()
        await session.flush()

    async def save_parameter_edits(self, session, revision, edits):
        """在同一文档事务内提交参数编辑。"""
        revision.coverage = {**(revision.coverage or {}), "parameter_edits": edits}
        revision.updated_at = utc_now()
        await session.flush()

    def _check_evidence_refs(self, value, evidence_ids):
        """拒绝 JSON 中跨版本或不存在的字段引用。"""
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"evidence_ids", "assignment_evidence_ids"}:
                    if not isinstance(item, list) or not item or any(ref not in evidence_ids for ref in item):
                        raise ValueError("实验字段缺少同版本原文证据")
                else:
                    self._check_evidence_refs(item, evidence_ids)
        elif isinstance(value, list):
            for item in value:
                self._check_evidence_refs(item, evidence_ids)
