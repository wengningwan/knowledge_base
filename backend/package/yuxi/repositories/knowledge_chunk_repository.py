from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_knowledge import KnowledgeChunk
from yuxi.utils.datetime_utils import utc_isoformat

SQL_IN_BATCH_SIZE = 10_000


class KnowledgeChunkRepository:
    _writable_fields = {
        "chunk_id",
        "file_id",
        "kb_id",
        "chunk_index",
        "content",
        "source_metadata",
        "start_char_pos",
        "end_char_pos",
        "start_token_pos",
        "end_token_pos",
        "graph_indexed",
        "graph_extraction_details",
        "ent_ids",
        "tags",
        "extraction_result",
    }

    @staticmethod
    def _iter_batches(items: list[str], batch_size: int = SQL_IN_BATCH_SIZE) -> Iterator[list[str]]:
        for index in range(0, len(items), batch_size):
            yield items[index : index + batch_size]

    async def get_by_chunk_id(self, chunk_id: str) -> KnowledgeChunk | None:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(select(KnowledgeChunk).where(KnowledgeChunk.chunk_id == chunk_id))
            return result.scalar_one_or_none()

    async def list_by_file_id(self, file_id: str) -> list[KnowledgeChunk]:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(KnowledgeChunk)
                .where(KnowledgeChunk.file_id == file_id)
                .order_by(KnowledgeChunk.chunk_index.asc())
            )
            return list(result.scalars().all())

    async def list_by_file_ids(self, file_ids: list[str]) -> list[KnowledgeChunk]:
        if not file_ids:
            return []

        chunks: list[KnowledgeChunk] = []
        async with pg_manager.get_async_session_context() as session:
            for batch in self._iter_batches(file_ids):
                result = await session.execute(
                    select(KnowledgeChunk)
                    .where(KnowledgeChunk.file_id.in_(batch))
                    .order_by(KnowledgeChunk.file_id.asc(), KnowledgeChunk.chunk_index.asc())
                )
                chunks.extend(result.scalars().all())
        return sorted(chunks, key=lambda chunk: (chunk.file_id, chunk.chunk_index))

    async def count_by_file_ids(self, file_ids: list[str]) -> dict[str, int]:
        if not file_ids:
            return {}

        counts: dict[str, int] = {}
        async with pg_manager.get_async_session_context() as session:
            for batch in self._iter_batches(file_ids):
                result = await session.execute(
                    select(KnowledgeChunk.file_id, func.count())
                    .where(KnowledgeChunk.file_id.in_(batch))
                    .group_by(KnowledgeChunk.file_id)
                )
                counts.update({str(file_id): int(count or 0) for file_id, count in result.all()})
        return counts

    async def list_by_kb_id(self, kb_id: str) -> list[KnowledgeChunk]:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(KnowledgeChunk).where(KnowledgeChunk.kb_id == kb_id).order_by(KnowledgeChunk.id.asc())
            )
            return list(result.scalars().all())

    async def list_by_chunk_ids(self, chunk_ids: list[str]) -> list[KnowledgeChunk]:
        if not chunk_ids:
            return []
        chunks_by_id: dict[str, KnowledgeChunk] = {}
        async with pg_manager.get_async_session_context() as session:
            for batch in self._iter_batches(chunk_ids):
                result = await session.execute(select(KnowledgeChunk).where(KnowledgeChunk.chunk_id.in_(batch)))
                chunks_by_id.update({chunk.chunk_id: chunk for chunk in result.scalars().all()})
        return [chunks_by_id[chunk_id] for chunk_id in chunk_ids if chunk_id in chunks_by_id]

    async def batch_upsert(self, chunks: list[dict[str, Any]]) -> list[KnowledgeChunk]:
        if not chunks:
            return []

        sanitized_chunks = [
            {key: value for key, value in chunk.items() if key in self._writable_fields} for chunk in chunks
        ]
        chunk_ids = [chunk["chunk_id"] for chunk in sanitized_chunks]

        async with pg_manager.get_async_session_context() as session:
            existing_by_chunk_id: dict[str, KnowledgeChunk] = {}
            for batch in self._iter_batches(chunk_ids):
                result = await session.execute(select(KnowledgeChunk).where(KnowledgeChunk.chunk_id.in_(batch)))
                existing_by_chunk_id.update({chunk.chunk_id: chunk for chunk in result.scalars().all()})

            records: list[KnowledgeChunk] = []
            for chunk_data in sanitized_chunks:
                chunk_id = chunk_data["chunk_id"]
                record = existing_by_chunk_id.get(chunk_id)
                if record is None:
                    record = KnowledgeChunk(**chunk_data)
                    session.add(record)
                else:
                    for key, value in chunk_data.items():
                        setattr(record, key, value)
                records.append(record)

            return records

    @classmethod
    async def delete_by_file_id_in_session(cls, session: AsyncSession, file_id: str) -> int:
        """在调用方的事务里删除文件的分块，供需要与其它写入一起提交的路径使用。"""
        result = await session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.file_id == file_id))
        return int(result.rowcount or 0)

    async def delete_by_kb_id(self, kb_id: str) -> int:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.kb_id == kb_id))
            return int(result.rowcount or 0)

    async def count_by_kb_id(self, kb_id: str, *, file_id: str | None = None) -> int:
        return await self._count_by_kb_id(kb_id, file_id=file_id)

    async def count_graph_indexed_by_kb_id(self, kb_id: str, *, file_id: str | None = None) -> int:
        return await self._count_by_kb_id(kb_id, KnowledgeChunk.graph_indexed.is_(True), file_id=file_id)

    async def count_graph_structure_indexed_by_kb_id(self, kb_id: str, *, file_id: str | None = None) -> int:
        return await self._count_by_kb_id(kb_id, KnowledgeChunk.graph_structure_indexed.is_(True), file_id=file_id)

    async def count_graph_extraction_statuses_by_kb_id(
        self, kb_id: str, *, file_id: str | None = None
    ) -> dict[str, int]:
        counts = {"pending": 0, "succeeded": 0, "failed": 0}
        status = func.coalesce(KnowledgeChunk.graph_extraction_details["status"].as_string(), "pending")
        async with pg_manager.get_async_session_context() as session:
            rows = (
                await session.execute(
                    select(status, func.count()).where(*self._graph_scope(kb_id, file_id)).group_by(status)
                )
            ).all()
        for value, count in rows:
            counts[str(value)] = int(count or 0)
        return counts

    async def list_graph_extraction_failed_samples(
        self, kb_id: str, limit: int = 10, *, file_id: str | None = None
    ) -> list[dict[str, Any]]:
        status = KnowledgeChunk.graph_extraction_details["status"].as_string()
        async with pg_manager.get_async_session_context() as session:
            chunks = list(
                (
                    await session.execute(
                        select(KnowledgeChunk)
                        .where(*self._graph_scope(kb_id, file_id), status == "failed")
                        .order_by(KnowledgeChunk.id.desc())
                        .limit(max(1, min(limit, 10)))
                    )
                )
                .scalars()
                .all()
            )
        return [
            {
                "chunk_id": chunk.chunk_id,
                "file_id": chunk.file_id,
                "chunk_index": chunk.chunk_index,
                "content": chunk.content,
                "details": chunk.graph_extraction_details or {},
            }
            for chunk in chunks
        ]

    async def has_graph_data_by_file_id(self, file_id: str) -> bool:
        """抽取成功后可能已有外部图写入，文件变更时一并清理。"""
        from sqlalchemy import or_
        from yuxi.storage.postgres.models_knowledge import KnowledgeGraphEntityMention, KnowledgeGraphTripleMention

        async with pg_manager.get_async_session_context() as session:
            for model in (KnowledgeGraphEntityMention, KnowledgeGraphTripleMention):
                if await session.scalar(select(model.id).where(model.file_id == file_id).limit(1)) is not None:
                    return True
            return await session.scalar(select(KnowledgeChunk.id).where(
                KnowledgeChunk.file_id == file_id,
                or_(
                    KnowledgeChunk.graph_indexed.is_(True),
                    KnowledgeChunk.graph_structure_indexed.is_(True),
                    KnowledgeChunk.graph_extraction_details["status"].as_string() == "succeeded",
                ),
            ).limit(1)) is not None

    async def count_graph_indexed_by_file_id(self, file_id: str) -> int:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(func.count())
                .select_from(KnowledgeChunk)
                .where(KnowledgeChunk.file_id == file_id, KnowledgeChunk.graph_indexed.is_(True))
            )
            return int(result.scalar() or 0)

    async def count_graph_pending_by_kb_id(self, kb_id: str, *, file_id: str | None = None) -> int:
        return await self._count_by_kb_id(kb_id, KnowledgeChunk.graph_indexed.is_not(True), file_id=file_id)

    async def _count_by_kb_id(self, kb_id: str, *conditions: Any, file_id: str | None = None) -> int:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(func.count()).select_from(KnowledgeChunk).where(*self._graph_scope(kb_id, file_id), *conditions)
            )
            return int(result.scalar() or 0)

    @staticmethod
    def _graph_scope(kb_id: str, file_id: str | None) -> tuple:
        """生成当前知识库及可选文件的分块条件。"""
        if file_id is None:
            return (KnowledgeChunk.kb_id == kb_id,)
        return KnowledgeChunk.kb_id == kb_id, KnowledgeChunk.file_id == file_id

    async def list_graph_pending_by_kb_id(
        self,
        kb_id: str,
        limit: int,
        *,
        after_id: int = 0,
        file_id: str | None = None,
    ) -> list[KnowledgeChunk]:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(KnowledgeChunk)
                .where(
                    *self._graph_scope(kb_id, file_id),
                    KnowledgeChunk.graph_indexed.is_not(True),
                    KnowledgeChunk.id > after_id,
                )
                .order_by(KnowledgeChunk.id.asc())
                .limit(max(limit, 1))
            )
            return list(result.scalars().all())

    async def update_extraction_result(
        self,
        chunk_id: str,
        extraction_result: dict[str, Any],
        attempt_count: int = 1,
        usage: dict[str, Any] | None = None,
    ) -> None:
        details = {"status": "succeeded", "attempt_count": attempt_count}
        if usage is not None:
            details["usage"] = usage
        async with pg_manager.get_async_session_context() as session:
            await session.execute(
                update(KnowledgeChunk)
                .where(KnowledgeChunk.chunk_id == chunk_id)
                .values(extraction_result=extraction_result, graph_extraction_details=details)
            )

    async def mark_graph_extraction_pending(self, chunk_id: str) -> None:
        """失败块重试前回到待处理；累计的用量随之保留，体现“自上次重置以来”。"""
        async with pg_manager.get_async_session_context() as session:
            record, current = await self._lock_details(session, chunk_id)
            if record is None:
                return
            pending = {"status": "pending", "attempt_count": 0}
            if current.get("usage") is not None:
                pending["usage"] = current["usage"]
            record.graph_extraction_details = pending
            await session.flush()

    async def mark_graph_extraction_failed(
        self, chunk_id: str, attempt_count: int, error: str, usage: dict[str, Any] | None = None
    ) -> None:
        details = {"status": "failed", "attempt_count": attempt_count, "last_error": error[:4000], "last_attempt_at": utc_isoformat()}
        if usage is not None:
            details["usage"] = usage
        async with pg_manager.get_async_session_context() as session:
            await session.execute(
                update(KnowledgeChunk).where(KnowledgeChunk.chunk_id == chunk_id).values(graph_extraction_details=details)
            )

    async def add_graph_extraction_usage(self, chunk_id: str, usage: dict[str, Any]) -> bool:
        """非终次的失败尝试之后落一次用量，进程被强制终止时已发生的消耗仍有记录。"""
        async with pg_manager.get_async_session_context() as session:
            return await self.add_graph_extraction_usage_in_session(session, chunk_id=chunk_id, usage=usage)

    @classmethod
    async def add_graph_extraction_usage_in_session(cls, session: AsyncSession, *, chunk_id: str, usage: dict[str, Any]) -> bool:
        """在调用方的事务里合并块级用量，供已持有 Task 行锁的取消路径使用。"""
        record, details = await cls._lock_details(session, chunk_id)
        if record is None:
            return False
        details["usage"] = usage
        record.graph_extraction_details = details
        await session.flush()
        return True

    @staticmethod
    async def _lock_details(session: AsyncSession, chunk_id: str):
        """锁定块行并取出当前的图谱状态；块不存在时返回 (None, {})。"""
        record = await session.scalar(select(KnowledgeChunk).where(KnowledgeChunk.chunk_id == chunk_id).with_for_update())
        if record is None:
            return None, {}
        return record, dict(record.graph_extraction_details or {})

    async def list_graph_usage_by_file_id(self, file_id: str) -> list[dict[str, Any]]:
        """只读取图谱状态列，不加载分块正文。"""
        async with pg_manager.get_async_session_context() as session:
            rows = await session.execute(
                select(KnowledgeChunk.chunk_id, KnowledgeChunk.graph_extraction_details)
                .where(KnowledgeChunk.file_id == file_id)
                .order_by(KnowledgeChunk.chunk_index.asc())
            )
            return [{"chunk_id": chunk_id, "details": details or {}} for chunk_id, details in rows.all()]

    async def list_graph_usage_by_kb_id(self, kb_id: str) -> list[dict[str, Any]]:
        """整库范围只读取分块的归属与图谱状态列，不加载分块正文，供重置前归档各文件的用量。"""
        async with pg_manager.get_async_session_context() as session:
            rows = await session.execute(
                select(KnowledgeChunk.file_id, KnowledgeChunk.graph_extraction_details)
                .where(KnowledgeChunk.kb_id == kb_id)
                .order_by(KnowledgeChunk.file_id.asc(), KnowledgeChunk.chunk_index.asc())
            )
            return [{"file_id": file_id, "details": details or {}} for file_id, details in rows.all()]

    async def mark_graph_indexed(
        self,
        chunk_id: str,
        ent_ids: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> None:
        values: dict[str, Any] = {"graph_indexed": True}
        if ent_ids is not None:
            values["ent_ids"] = ent_ids
        if tags is not None:
            values["tags"] = tags

        async with pg_manager.get_async_session_context() as session:
            await session.execute(update(KnowledgeChunk).where(KnowledgeChunk.chunk_id == chunk_id).values(**values))

    async def mark_graph_structure_indexed(self, chunk_id: str, ent_ids: list[str]) -> None:
        async with pg_manager.get_async_session_context() as session:
            await session.execute(
                update(KnowledgeChunk)
                .where(KnowledgeChunk.chunk_id == chunk_id)
                .values(graph_structure_indexed=True, ent_ids=ent_ids)
            )

    async def reset_graph_state_in_session(
        self, session: AsyncSession, kb_id: str, clear_extraction_result: bool, *, file_id: str | None = None
    ) -> int:
        """在图谱清理事务中重置所选分块的构建状态。"""
        values: dict[str, Any] = {"graph_structure_indexed": False, "graph_indexed": False, "ent_ids": None}
        if clear_extraction_result:
            values.update(
                {
                    "extraction_result": None,
                    "graph_extraction_details": {"status": "pending", "attempt_count": 0},
                    "tags": None,
                }
            )

        result = await session.execute(
            update(KnowledgeChunk).where(*self._graph_scope(kb_id, file_id)).values(**values)
        )
        return int(result.rowcount or 0)
