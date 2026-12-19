from __future__ import annotations

import asyncio
import json
import time
import weakref
from typing import Any

from yuxi.knowledge.graphs.extractors import GraphExtractor, GraphExtractorFactory, normalize_extraction_result
from yuxi.knowledge.graphs.graph_utils import (
    build_graph_payload,
    compute_entity_id,
    compute_triple_id,
    cypher_merge_chunk,
    cypher_merge_entity_mention,
    cypher_merge_relation,
    normalize_entity_name,
)
from yuxi.knowledge.graphs.milvus_graph_vector_store import MilvusGraphVectorStore
from yuxi.repositories.knowledge_base_repository import KnowledgeBaseRepository
from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.knowledge_graph_repository import KnowledgeGraphRepository
from yuxi.storage.neo4j import (
    Neo4jConnectionManager,
    get_shared_neo4j_connection,
    neo4j_read,
    neo4j_write,
    safe_neo4j_label,
)
from yuxi.storage.postgres.manager import pg_manager
from yuxi.services.model_usage import UsageAccount, account_record, accumulate_record, chunk_usage_record
from yuxi.utils import logger
from yuxi.utils.datetime_utils import utc_isoformat

GRAPH_CONFIG_KEY = "graph_build_config"
GRAPH_TASK_TYPE = "knowledge_graph_index"
NEO4J_QUERY_OFFLOAD_LIMIT = 8
# 数据库游标每次预取的 chunk 数量边界，只控制查询频率和单页内存，不限制 LLM 并发。
# 实际 LLM 并发只由 extractor_options.concurrency_count 决定；预取量会按其两倍动态计算后落在此范围内。
GRAPH_BUILD_FETCH_MIN_SIZE = 100
GRAPH_BUILD_FETCH_MAX_SIZE = 1000
# 构建任务 INFO 汇总日志与前端进度更新间隔；单个 chunk 的耗时明细使用 DEBUG 日志。
GRAPH_BUILD_LOG_INTERVAL_SECONDS = 5.0
GRAPH_VECTOR_BATCH_SIZE = 100
GRAPH_VECTOR_LEASE_SECONDS = 300
GRAPH_VECTOR_FLUSH_INTERVAL_SECONDS = 0.2
GRAPH_EXTRACTION_MAX_ATTEMPTS = 3
GRAPH_EXTRACTION_RETRY_DELAYS_SECONDS = (2.0, 10.0)
_neo4j_query_offload_semaphore_refs: dict[
    int,
    tuple[weakref.ReferenceType[asyncio.AbstractEventLoop], weakref.ReferenceType[asyncio.Semaphore]],
] = {}


def _get_neo4j_query_offload_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    entry = _neo4j_query_offload_semaphore_refs.get(loop_id)
    if entry is not None:
        loop_ref, semaphore_ref = entry
        semaphore = semaphore_ref()
        if loop_ref() is loop and semaphore is not None:
            return semaphore

    semaphore = asyncio.Semaphore(NEO4J_QUERY_OFFLOAD_LIMIT)

    def cleanup(ref, stale_loop_id=loop_id):
        current_entry = _neo4j_query_offload_semaphore_refs.get(stale_loop_id)
        if current_entry is not None and current_entry[1] is ref:
            _neo4j_query_offload_semaphore_refs.pop(stale_loop_id, None)

    _neo4j_query_offload_semaphore_refs[loop_id] = (weakref.ref(loop), weakref.ref(semaphore, cleanup))
    return semaphore


async def _run_neo4j_query_io(func, /, *args, **kwargs):
    semaphore = _get_neo4j_query_offload_semaphore()
    await semaphore.acquire()
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))

    def release_capacity(completed_task: asyncio.Task):
        semaphore.release()
        if completed_task.cancelled():
            return
        completed_task.exception()

    task.add_done_callback(release_capacity)
    return await asyncio.shield(task)


class GraphFileNotFoundError(LookupError):
    """图谱文件在所选知识库中不可见。"""


class MilvusGraphService:
    def __init__(
        self,
        *,
        kb_id: str | None = None,
        kb_repo: KnowledgeBaseRepository | None = None,
        chunk_repo: KnowledgeChunkRepository | None = None,
        graph_repo: KnowledgeGraphRepository | None = None,
        graph_vector_store: MilvusGraphVectorStore | None = None,
        neo4j_connection: Neo4jConnectionManager | None = None,
    ):
        self.kb_id = kb_id
        self.kb_repo = kb_repo or KnowledgeBaseRepository()
        self.chunk_repo = chunk_repo or KnowledgeChunkRepository()
        self.graph_repo = graph_repo or KnowledgeGraphRepository()
        self._graph_vector_store = graph_vector_store
        self._graph_vector_store_lock = asyncio.Lock()
        self._connection = neo4j_connection

    @property
    def connection(self) -> Neo4jConnectionManager:
        if self._connection is None:
            self._connection = get_shared_neo4j_connection()
        return self._connection

    @property
    def graph_vector_store(self) -> MilvusGraphVectorStore:
        if self._graph_vector_store is None:
            self._graph_vector_store = MilvusGraphVectorStore()
        return self._graph_vector_store

    async def get_graph_vector_store(self) -> MilvusGraphVectorStore:
        if self._graph_vector_store is not None:
            return self._graph_vector_store
        async with self._graph_vector_store_lock:
            if self._graph_vector_store is None:
                self._graph_vector_store = await asyncio.to_thread(MilvusGraphVectorStore)
        return self._graph_vector_store

    @property
    def driver(self):
        return self.connection.driver

    async def require_file_scope(self, kb_id: str, file_id: str | None) -> None:
        """确认指定文件属于当前知识库，目录不能拥有图谱。"""
        if file_id is None:
            return
        file = await KnowledgeFileRepository().get_by_file_id(file_id, kb_id=kb_id)
        if file is None or file.is_folder:
            raise GraphFileNotFoundError("图谱文件不存在或不属于该知识库")

    async def get_status(self, kb_id: str, *, file_id: str | None = None, tasker: Any = None) -> dict[str, Any]:
        kb = await self._get_milvus_kb(kb_id)
        await self.require_file_scope(kb_id, file_id)
        params = dict(kb.additional_params or {})
        config = params.get(GRAPH_CONFIG_KEY) or {}
        status_values = await asyncio.gather(
            self.chunk_repo.count_by_kb_id(kb_id, file_id=file_id),
            self.chunk_repo.count_graph_pending_by_kb_id(kb_id, file_id=file_id),
            self.chunk_repo.count_graph_indexed_by_kb_id(kb_id, file_id=file_id),
            self.chunk_repo.count_graph_structure_indexed_by_kb_id(kb_id, file_id=file_id),
            self.chunk_repo.count_graph_extraction_statuses_by_kb_id(kb_id, file_id=file_id),
            self.graph_repo.count_by_kb_id(kb_id, file_id=file_id),
            self.graph_repo.count_vector_statuses_by_kb_id(kb_id, file_id=file_id),
        )
        (
            total_chunks,
            pending_chunks,
            indexed_chunks,
            structured_chunks,
            extraction_counts,
            graph_counts,
            vector_counts,
        ) = status_values
        entity_count, relationship_count = graph_counts

        build_task_status = None
        build_task_progress = 0
        kb_busy = False
        if tasker is not None:
            latest_task, active_task = await asyncio.gather(
                tasker.find_task_by_payload(
                    task_type=GRAPH_TASK_TYPE,
                    payload_match={"kb_id": kb_id, "file_id": file_id},
                ),
                tasker.find_task_by_payload(
                    task_type=GRAPH_TASK_TYPE,
                    payload_match={"kb_id": kb_id},
                    statuses={"pending", "running"},
                ),
            )
            kb_busy = active_task is not None
            if latest_task and latest_task.status in {"pending", "running"}:
                build_task_status = latest_task.status
                build_task_progress = round(latest_task.progress)
            elif latest_task and latest_task.status == "success":
                build_task_status = "completed"
                build_task_progress = 100
            elif latest_task and latest_task.status in {"failed", "cancelled"}:
                build_task_status = "failed"

        return {
            "kb_id": kb_id,
            "file_id": file_id,
            "kb_busy": kb_busy,
            "kb_type": kb.kb_type,
            "configured": bool(config),
            "locked": bool(config.get("locked")),
            "config": self._public_config(config),
            "total_chunks": total_chunks,
            "pending_chunks": pending_chunks,
            "indexed_chunks": indexed_chunks,
            "structured_chunks": structured_chunks,
            "extraction_counts": extraction_counts,
            "vector_counts": vector_counts,
            "entity_count": entity_count,
            "relationship_count": relationship_count,
            "build_task_status": build_task_status,
            "build_task_progress": build_task_progress,
        }

    async def configure(
        self,
        kb_id: str,
        extractor_type: str,
        extractor_options: dict[str, Any],
        created_by: str,
    ) -> dict:
        kb = await self._get_milvus_kb(kb_id)
        additional_params = dict(kb.additional_params or {})
        existing_config = additional_params.get(GRAPH_CONFIG_KEY) or {}
        normalized_extractor_type = (extractor_type or "").lower()
        if existing_config.get("locked"):
            existing_extractor_type = (existing_config.get("extractor_type") or "").lower()
            if normalized_extractor_type != existing_extractor_type:
                raise ValueError("图谱抽取器类型已锁定，只能修改模型、Schema 等抽取参数")

        extractor_options = extractor_options or {}
        if normalized_extractor_type == "llm" and extractor_options.get("prompt"):
            raise ValueError("LLM 图谱抽取器不支持自定义完整 Prompt，请使用 schema 配置抽取约束")
        GraphExtractorFactory.create(
            normalized_extractor_type,
            await self._resolve_extractor_options(normalized_extractor_type, extractor_options),
        )
        config = {
            "locked": True,
            "extractor_type": normalized_extractor_type,
            "extractor_options": extractor_options or {},
            "created_at": existing_config.get("created_at") or utc_isoformat(),
            "created_by": existing_config.get("created_by") or created_by,
        }
        if existing_config.get("locked"):
            config["updated_at"] = utc_isoformat()
            config["updated_by"] = created_by
        additional_params[GRAPH_CONFIG_KEY] = config
        await self.kb_repo.update(kb_id, {"additional_params": additional_params})
        return config

    async def get_build_target(self, kb_id: str, file_id: str | None) -> str:
        """校验构建范围和抽取配置，返回任务使用的知识库名称。"""
        kb = await self._get_milvus_kb(kb_id)
        await self.require_file_scope(kb_id, file_id)
        self._get_locked_config(kb.additional_params or {})
        return kb.name

    async def get_failed_chunk_samples(
        self, kb_id: str, limit: int = 10, *, file_id: str | None = None
    ) -> dict[str, Any]:
        await self._get_milvus_kb(kb_id)
        await self.require_file_scope(kb_id, file_id)
        samples = await self.chunk_repo.list_graph_extraction_failed_samples(kb_id, limit, file_id=file_id)
        return {"kb_id": kb_id, "file_id": file_id, "samples": samples}

    async def build_pending_chunks(
        self, kb_id: str, *, file_id: str | None = None, reconcile_mode: str | None = None, context=None
    ) -> dict[str, Any]:
        """在同一知识库写锁内处理构建和可选向量修复。"""
        from yuxi.services.knowledge_parse_service import complete_storage_mutation

        async with KnowledgeFileRepository().lock_database_maintenance(kb_id):
            if context is not None:
                await context.raise_if_cancelled()
            kb = await self._get_milvus_kb(kb_id)
            await self.require_file_scope(kb_id, file_id)
            config = self._get_locked_config(kb.additional_params or {})
            reconcile_result = None
            if reconcile_mode is not None:
                reconcile_result = await complete_storage_mutation(
                    self._reconcile_vectors_owned(kb_id, file_id, all_vectors=reconcile_mode == "all_vectors")
                )
            result = await self._build_pending_chunks_owned(kb, config, file_id=file_id, context=context)
            if reconcile_result is not None:
                result["reconcile"] = reconcile_result
            return result

    async def _build_pending_chunks_owned(
        self, kb, config: dict[str, Any], *, file_id: str | None, context=None
    ) -> dict[str, Any]:
        from yuxi.services.knowledge_parse_service import complete_storage_mutation

        kb_id = kb.kb_id
        extractor = GraphExtractorFactory.create(
            config["extractor_type"],
            await self._resolve_extractor_options(
                config.get("extractor_type"), self.runtime_extractor_options(config)
            ),
        )
        worker_count = self._get_worker_count(config)
        total_pending = await self.chunk_repo.count_graph_pending_by_kb_id(kb_id, file_id=file_id)
        initially_indexed = await self.chunk_repo.count_graph_indexed_by_kb_id(kb_id, file_id=file_id)
        if total_pending:
            await complete_storage_mutation(asyncio.to_thread(self._ensure_graph_index))
        processed = 0
        extraction_failed = 0
        write_failed = 0
        extraction_completed = 0
        write_completed = 0
        active_extractions = 0
        fetch_size = max(GRAPH_BUILD_FETCH_MIN_SIZE, min(worker_count * 2, GRAPH_BUILD_FETCH_MAX_SIZE))
        extraction_queue: asyncio.Queue[Any | None] = asyncio.Queue(maxsize=max(worker_count * 2, 1))
        write_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=max(worker_count * 2, 1))
        reporter_stop = asyncio.Event()
        structure_done = asyncio.Event()
        vector_wakeup = asyncio.Event()
        started_at = time.monotonic()

        logger.info(
            f"图谱构建开始 kb_id={kb_id} pending={total_pending} "
            f"extraction_concurrency={worker_count} fetch_size={fetch_size}"
        )

        async def put_queue_item(queue: asyncio.Queue, item) -> None:
            while True:
                if context is not None:
                    await context.raise_if_cancelled()
                try:
                    await asyncio.wait_for(queue.put(item), timeout=0.5)
                    return
                except TimeoutError:
                    continue

        async def extraction_worker(worker_index: int) -> None:
            nonlocal active_extractions, extraction_completed, extraction_failed
            while True:
                chunk = await extraction_queue.get()
                try:
                    if chunk is None:
                        return
                    if context is not None:
                        await context.raise_if_cancelled()
                    active_extractions += 1
                    extraction_started_at = time.monotonic()
                    try:
                        await self._get_chunk_extraction_result(kb_id, chunk, extractor, context)
                        await put_queue_item(write_queue, chunk.chunk_id)
                    except Exception as exc:
                        extraction_failed += 1
                        logger.error(
                            f"Chunk 图谱抽取失败 kb_id={kb_id} chunk_id={chunk.chunk_id} worker={worker_index}: {exc}"
                        )
                    finally:
                        active_extractions -= 1
                        extraction_completed += 1
                        logger.debug(
                            f"Chunk 图谱抽取结束 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                            f"worker={worker_index} duration={time.monotonic() - extraction_started_at:.2f}s"
                        )
                finally:
                    extraction_queue.task_done()

        async def write_worker() -> None:
            nonlocal processed, write_failed, write_completed
            while True:
                chunk_id = await write_queue.get()
                try:
                    if chunk_id is None:
                        return
                    if context is not None:
                        await context.raise_if_cancelled()
                    chunk = await self.chunk_repo.get_by_chunk_id(chunk_id)
                    if chunk is None or chunk.kb_id != kb_id or (file_id is not None and chunk.file_id != file_id):
                        raise ValueError(f"图谱写入找不到范围内的 chunk: {chunk_id}")
                    extraction_result = await self._get_chunk_extraction_result(kb_id, chunk, extractor, context)
                    write_started_at = time.monotonic()
                    entities, triples = await complete_storage_mutation(
                        asyncio.to_thread(self.write_chunk_graph, kb_id, chunk, extraction_result)
                    )
                    await self.graph_repo.upsert_chunk_graph(
                        kb_id=kb_id,
                        file_id=chunk.file_id,
                        chunk_id=chunk.chunk_id,
                        entities=entities,
                        triples=triples,
                    )
                    await self.chunk_repo.mark_graph_structure_indexed(
                        chunk.chunk_id,
                        ent_ids=[entity["entity_id"] for entity in entities],
                    )
                    vector_wakeup.set()
                    processed += 1
                    logger.debug(
                        f"Chunk 图谱写入结束 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                        f"entities={len(entities)} triples={len(triples)} "
                        f"duration={time.monotonic() - write_started_at:.2f}s"
                    )
                except Exception as exc:
                    write_failed += 1
                    logger.error(f"Chunk 图谱写入失败 kb_id={kb_id} chunk_id={chunk_id}: {exc}")
                finally:
                    if chunk_id is not None:
                        write_completed += 1
                    write_queue.task_done()

        async def vector_worker() -> None:
            while True:
                if context is not None:
                    await context.raise_if_cancelled()
                async with asyncio.TaskGroup() as batch:
                    entities = batch.create_task(
                        self._index_vector_batch(kb.kb_id, kb.embedding_model_spec, "entity", file_id=file_id)
                    )
                    triples = batch.create_task(
                        self._index_vector_batch(kb.kb_id, kb.embedding_model_spec, "triple", file_id=file_id)
                    )
                if entities.result() or triples.result():
                    await self.graph_repo.finalize_graph_indexed_chunks(kb_id, file_id=file_id)
                    continue

                vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id, file_id=file_id)
                if structure_done.is_set() and not vector_counts["pending"] and not vector_counts["processing"]:
                    await self.graph_repo.finalize_graph_indexed_chunks(kb_id, file_id=file_id)
                    return
                vector_wakeup.clear()
                try:
                    await asyncio.wait_for(vector_wakeup.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                if vector_wakeup.is_set():
                    await asyncio.sleep(GRAPH_VECTOR_FLUSH_INTERVAL_SECONDS)

        async def report_progress() -> None:
            while True:
                try:
                    await asyncio.wait_for(reporter_stop.wait(), timeout=GRAPH_BUILD_LOG_INTERVAL_SECONDS)
                except TimeoutError:
                    pass

                elapsed = max(time.monotonic() - started_at, 0.001)
                extraction_rate = extraction_completed / elapsed
                vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id, file_id=file_id)
                message = (
                    f"图谱构建：抽取 {extraction_completed}/{total_pending} "
                    f"(活跃 {active_extractions}/{worker_count})，写入 {write_completed}/{total_pending}，"
                    f"向量待处理 {vector_counts['pending'] + vector_counts['processing']}，"
                    f"向量失败 {vector_counts['failed']}，抽取失败 {extraction_failed}，"
                    f"写入失败 {write_failed}，抽取吞吐 {extraction_rate:.2f} chunk/s"
                )
                logger.info(f"kb_id={kb_id} {message}")
                if context is not None:
                    extraction_progress = extraction_completed / max(total_pending, 1) * 40.0
                    structure_progress = write_completed / max(total_pending, 1) * 20.0
                    indexed_chunks = await self.chunk_repo.count_graph_indexed_by_kb_id(kb_id, file_id=file_id)
                    newly_indexed = max(indexed_chunks - initially_indexed, 0)
                    vector_progress = newly_indexed / max(total_pending, 1) * 35.0
                    await context.set_progress(
                        5.0 + min(extraction_progress + structure_progress + vector_progress, 95.0), message
                    )
                if reporter_stop.is_set():
                    return

        extraction_workers = [
            asyncio.create_task(extraction_worker(index + 1), name=f"graph-extractor-{index + 1}")
            for index in range(worker_count)
        ]
        writer_task = asyncio.create_task(write_worker(), name="graph-writer")
        vector_task = asyncio.create_task(vector_worker(), name="graph-vector-indexer")
        reporter_task = asyncio.create_task(report_progress(), name="graph-progress-reporter")

        try:
            after_id = 0
            while True:
                if context is not None:
                    await context.raise_if_cancelled()
                chunks = await self.chunk_repo.list_graph_pending_by_kb_id(
                    kb_id,
                    fetch_size,
                    after_id=after_id,
                    file_id=file_id,
                )
                if not chunks:
                    break
                for chunk in chunks:
                    after_id = chunk.id
                    if getattr(chunk, "graph_structure_indexed", False):
                        extraction_completed += 1
                        write_completed += 1
                        vector_wakeup.set()
                    elif chunk.extraction_result:
                        extraction_completed += 1
                        await put_queue_item(write_queue, chunk.chunk_id)
                    else:
                        await put_queue_item(extraction_queue, chunk)

            for _ in extraction_workers:
                await put_queue_item(extraction_queue, None)
            await asyncio.gather(*extraction_workers)
            await put_queue_item(write_queue, None)
            await writer_task
            structure_done.set()
            vector_wakeup.set()
            await vector_task
        except BaseException:
            for task in [*extraction_workers, writer_task, vector_task]:
                task.cancel()
            await asyncio.gather(*extraction_workers, writer_task, vector_task, return_exceptions=True)
            raise
        finally:
            reporter_stop.set()
            await asyncio.gather(reporter_task, return_exceptions=True)

        remaining = await self.chunk_repo.count_graph_pending_by_kb_id(kb_id, file_id=file_id)
        extraction_counts = await self.chunk_repo.count_graph_extraction_statuses_by_kb_id(kb_id, file_id=file_id)
        vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id, file_id=file_id)
        logger.info(
            f"图谱构建结束 kb_id={kb_id} success={processed} extraction_failed={extraction_failed} "
            f"write_failed={write_failed} remaining={remaining} "
            f"duration={time.monotonic() - started_at:.2f}s"
        )
        incomplete = max(remaining - extraction_counts["failed"], 0)
        result = {
            "kb_id": kb_id,
            "file_id": file_id,
            "success": max(total_pending - remaining, 0),
            "failed": extraction_failed + write_failed,
            "extraction_failed": extraction_failed,
            "write_failed": write_failed,
            "remaining": remaining,
            "vector_failed": vector_counts["failed"],
        }
        if incomplete or write_failed or vector_counts["failed"]:
            raise RuntimeError(
                f"图谱构建执行异常：chunk_incomplete={incomplete}, "
                f"write_failed={write_failed}, vector_failed={vector_counts['failed']}"
            )
        return result

    def _ensure_graph_index(self) -> None:
        """首次构建时建立文件图谱查询索引。"""
        with self.driver.session() as session:
            session.run("CREATE INDEX milvus_kb_file IF NOT EXISTS FOR (n:MilvusKB) ON (n.kb_id, n.file_id)").consume()

    @staticmethod
    def _get_worker_count(config: dict[str, Any]) -> int:
        if (config.get("extractor_type") or "").lower() != "llm":
            return 1
        try:
            worker_count = int((config.get("extractor_options") or {}).get("concurrency_count") or 1)
        except (TypeError, ValueError):
            return 1
        return max(1, min(worker_count, 1000))

    @staticmethod
    def runtime_extractor_options(config: dict[str, Any]) -> dict[str, Any]:
        options = dict(config.get("extractor_options") or {})
        options.pop("prompt", None)
        return options

    async def _resolve_extractor_options(self, extractor_type: str, options: dict[str, Any]) -> dict[str, Any]:
        """抽取选项解析：LLM 抽取器缺 model_spec 时回落系统默认，皆空维持显式报错。

        回落在配置校验与构建时实时解析，已显式配置的库不受系统默认变化影响；返回副本，不修改入参。
        """
        resolved = dict(options or {})
        if (extractor_type or "").lower() == "llm" and not str(resolved.get("model_spec") or "").strip():
            from yuxi.config.options import system_options

            fallback = str((await system_options.get())["default_graph_extraction_model"] or "").strip()
            if fallback:
                resolved["model_spec"] = fallback
        return resolved

    async def _get_chunk_extraction_result(
        self, kb_id: str, chunk, extractor: GraphExtractor, context=None
    ) -> dict[str, Any]:
        """逐块抽取：每次尝试的用量都并入块行，取消时把在途请求记为失败与未知后再抛出。"""
        extractor_type = extractor.extractor_type
        # 块行用量带上实际使用的模型，读取方不必依赖知识库当前的配置。
        model_spec = extractor.options.get("model_spec")
        if chunk.extraction_result:
            return normalize_extraction_result(chunk.extraction_result, extractor_type)

        details = getattr(chunk, "graph_extraction_details", None) or {}
        if details.get("status") == "failed":
            await self.chunk_repo.mark_graph_extraction_pending(chunk.chunk_id)

        metadata = {
            "kb_id": kb_id,
            "chunk_id": chunk.chunk_id,
            "file_id": chunk.file_id,
            "chunk_index": chunk.chunk_index,
        }
        # 用量在块行上累计：先取回已有的记录，没有或已损坏时从空开始。
        account = UsageAccount.restore(details.get("usage")) or UsageAccount()
        for attempt in range(1, GRAPH_EXTRACTION_MAX_ATTEMPTS + 1):
            try:
                extraction_result = await extractor.extract(chunk.content, chunk_metadata=metadata, account=account)
                try:
                    normalized_result = normalize_extraction_result(extraction_result, extractor_type)
                except (ValueError, TypeError, KeyError) as exc:
                    # 模型回了内容但结果不合约束：计为未通过校验，再走同一次重试。
                    if not account.last_response_truncated:
                        account.record_rejection()
                    raise exc
                await self.chunk_repo.update_extraction_result(
                    chunk.chunk_id, normalized_result, attempt, usage=chunk_usage_record(account, model_spec)
                )
                return normalized_result
            except asyncio.CancelledError:
                # 在途请求的失败已由抽取器记录；这里只把已有用量落库。
                await self._record_chunk_usage_on_cancel(context, chunk.chunk_id, chunk_usage_record(account, model_spec))
                raise
            except Exception as exc:
                if attempt >= GRAPH_EXTRACTION_MAX_ATTEMPTS:
                    await self.chunk_repo.mark_graph_extraction_failed(
                        chunk.chunk_id, attempt, str(exc), usage=chunk_usage_record(account, model_spec)
                    )
                    raise
                try:
                    await self.chunk_repo.add_graph_extraction_usage(chunk.chunk_id, chunk_usage_record(account, model_spec))
                except Exception as usage_exc:
                    logger.error(f"[model_usage] chunk_id={chunk.chunk_id} stage=graph_extraction usage_write_failed error={type(usage_exc).__name__}")
                delay = GRAPH_EXTRACTION_RETRY_DELAYS_SECONDS[attempt - 1]
                logger.warning(
                    f"Chunk 图谱抽取重试 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                    f"attempt={attempt}/{GRAPH_EXTRACTION_MAX_ATTEMPTS} delay={delay:.1f}s: {exc}"
                )
                await asyncio.sleep(delay)

        raise RuntimeError(f"Chunk 图谱抽取未返回结果: {chunk.chunk_id}")

    async def _record_chunk_usage_on_cancel(self, context, chunk_id: str, usage: dict[str, Any]) -> None:
        """取消路径在任务租约事务内落用量；租约已失效时写不进去，块保持待处理。"""
        if context is None:
            await self.chunk_repo.add_graph_extraction_usage(chunk_id, usage)
            return

        async def write(session, task):
            await self.chunk_repo.add_graph_extraction_usage_in_session(session, chunk_id=chunk_id, usage=usage)

        try:
            await context.run_owned_transaction(write)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[model_usage] chunk_id={chunk_id} usage_write_failed error={type(exc).__name__}")

    async def _index_vector_batch(
        self, kb_id: str, embedding_model_spec: str, record_type: str, *, file_id: str | None
    ) -> int:
        """认领一批实体或三元组并逐篇文档向量化，返回本次认领的记录数。

        向量化按文档分开发请求：一次请求只含一篇文档的文本，用量才能按文档精确记入。每篇文档独立处理并立刻落定
        自己的记录：成功的标已索引，失败的按重试规则标回待处理或失败，一篇出错不影响其余篇已经写完的结果。
        还没发出请求的记录在流程中断时退回这次认领，不消耗尝试次数；向量库本身不可用时整批按失败处理并沿用
        重试上限，向量库长期不可用时构建能有界结束。落定失败会让整个构建任务失败，由任务重试重新领取。
        """
        lock_token, records = await self.graph_repo.claim_vector_records(
            kb_id=kb_id,
            record_type=record_type,
            limit=GRAPH_VECTOR_BATCH_SIZE,
            lease_seconds=GRAPH_VECTOR_LEASE_SECONDS,
            file_id=file_id,
        )
        if not records:
            return 0
        record_ids = [record["id"] for record in records]
        try:
            graph_vector_store = await self.get_graph_vector_store()
        except asyncio.CancelledError:
            # 还没有发出任何请求：退回这次认领，不消耗尝试次数。
            await self._release_vector_records(record_type, record_ids, lock_token)
            raise
        except Exception as exc:
            # 还没有发出任何请求，但向量库不可用：整批按失败处理并沿用重试上限，构建能有界结束。
            await self._settle_vector_records(record_type, record_ids, lock_token, error=str(exc))
            logger.error(
                f"图谱向量索引失败 kb_id={kb_id} type={record_type} count={len(records)} error={type(exc).__name__}"
            )
            return len(records)
        groups: dict[str, list] = {}
        for record in records:
            groups.setdefault(record["file_id"], []).append(record)
        pending = list(groups.items())
        try:
            while pending:
                owner_file_id, group = pending.pop(0)
                await self._vectorize_one_file(
                    kb_id, embedding_model_spec, record_type, graph_vector_store, owner_file_id, group, lock_token
                )
        except BaseException:
            # 落定出错或任务被取消：余下的文档还没有发出请求，退回这次认领后再把原因传出去。
            await self._release_vector_records(
                record_type, [record["id"] for _, group in pending for record in group], lock_token
            )
            raise
        return len(records)

    async def _release_vector_records(self, record_type: str, record_ids: list[str], lock_token: str) -> None:
        """把认领后还没有发出请求的记录退回待处理；退不回去的记录由租约过期后重新领取，只是多计一次尝试。"""
        if not record_ids:
            return
        try:
            await self.graph_repo.release_vector_records(
                record_type=record_type, record_ids=record_ids, lock_token=lock_token
            )
        except Exception as exc:
            logger.warning(f"[model_usage] type={record_type} vector_release_failed error={type(exc).__name__}")

    async def _vectorize_one_file(
        self, kb_id, embedding_model_spec, record_type, graph_vector_store, file_id, group, lock_token
    ) -> None:
        """向量化一篇文档的一组记录并立刻落定；这一组进行中被取消时，按它是否已经写完来落定。"""
        from yuxi.services.knowledge_parse_service import complete_storage_mutation

        record_ids = [record["id"] for record in group]
        account = UsageAccount(output_applicable=False)
        outcome = {"done": False, "error": None, "error_type": None}

        async def upsert() -> None:
            try:
                await graph_vector_store.upsert_graph_records(
                    kb_id=kb_id,
                    embedding_model_spec=embedding_model_spec,
                    record_type=record_type,
                    records=group,
                    account=account,
                )
                outcome["done"] = True
            except Exception as exc:
                outcome["error"] = str(exc)
                outcome["error_type"] = type(exc).__name__
                raise

        cancelled = False
        try:
            # 调用被取消时这里会等已经启动的外部写入结束再传播取消，所以离开这一段时本组的结局已经确定。
            await complete_storage_mutation(upsert())
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            pass
        if not outcome["done"]:
            # 异常文本可能带出请求内容，这里只记类型；失败原因全文写进向量记录自己的错误列。
            logger.error(
                f"图谱向量索引失败 kb_id={kb_id} file_id={file_id} type={record_type} "
                f"count={len(group)} error={outcome['error_type']}"
            )
        # 取消只影响还没写完的那一组：已经写完的照常标已索引，不让成功的向量化被当成失败重做。
        # 没写完的一组是它自己的请求失败（外部写入不会被取消打断），落定写它自己的失败原因。
        error = None if outcome["done"] else (outcome["error"] or "cancelled")

        async def finish() -> None:
            # 成功与否都已占用模型；用量写不进去只记日志，不影响图谱构建。落定失败要上抛，让整个构建任务失败。
            try:
                if account.calls:
                    await self._record_vector_usage(
                        kb_id, file_id, account, embedding_model_spec, len(group),
                        status="completed" if outcome["done"] else "failed",
                    )
                await self._settle_vector_records(record_type, record_ids, lock_token, error=error)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 外层在取消到达时会把异常转成取消，落定失败只能在这里留下痕迹。
                logger.warning(
                    f"[model_usage] file_id={file_id} type={record_type} vector_settle_failed "
                    f"error={type(exc).__name__}"
                )
                raise

        if cancelled:
            # 再来一次取消也等这一组写完用量并落定：记录不停在处理中，这次调用的用量也不丢。
            try:
                await complete_storage_mutation(finish())
            except asyncio.CancelledError:
                pass
            raise asyncio.CancelledError
        # 取消落在收尾阶段时，等用量写入与落定跑完再传播取消：本组不停在处理中，这次调用的用量也不丢。
        await complete_storage_mutation(finish())

    async def _settle_vector_records(
        self, record_type: str, record_ids: list[str], lock_token: str, *, error: str | None
    ) -> None:
        """落定这次认领的一组记录：error 为空标已索引，否则按重试规则标回待处理或失败。

        写不进去时异常上抛，整个构建任务随之失败：不在落不了定的情况下继续消耗向量模型，记录由租约过期后重新领取。
        """
        if error is None:
            await self.graph_repo.mark_vector_records_indexed(
                record_type=record_type, record_ids=record_ids, lock_token=lock_token,
            )
        else:
            await self.graph_repo.mark_vector_records_failed(
                record_type=record_type, record_ids=record_ids, lock_token=lock_token, error=error,
            )

    async def _record_vector_usage(
        self, kb_id, file_id, account: UsageAccount, model_spec: str, count: int, *, status: str
    ) -> None:
        """把一篇文档一批实体或关系的向量化用量累加到文件行；并发批次在文件行锁下依次相加。

        请求成功记 completed，失败记 failed；累计记录之后是否已经追平，由读取方按向量记录的实况判断。
        """
        record = account_record(
            account, status=status, model=model_spec, items_total=count, finished_at=utc_isoformat()
        )
        try:
            await KnowledgeFileRepository().merge_model_usage(
                kb_id=kb_id,
                file_id=file_id,
                patch={"graph_vector": lambda current: accumulate_record(
                    current.get("graph_vector") if isinstance(current, dict) else None, record
                )},
            )
        except Exception as exc:
            logger.error(
                f"[model_usage] file_id={file_id} stage=graph_vector usage_write_failed error={type(exc).__name__}"
            )

    def write_chunk_graph(
        self,
        kb_id: str,
        chunk,
        normalized_result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """将单个 chunk 的抽取结果写入 Neo4j。"""
        label = safe_neo4j_label(kb_id)
        graph_payload = build_graph_payload(normalized_result)
        relation_extractor_type = graph_payload["metadata"].get("extractor_type", "unknown")
        entities = graph_payload["entities"]
        relations = graph_payload["relations"]
        entity_records = self._build_entity_records(kb_id, chunk.file_id, entities)
        entity_record_by_local_id = {
            entity["id"]: record for entity, record in zip(entities, entity_records, strict=True)
        }
        triple_records = self._build_triple_records(
            kb_id, chunk.file_id, relations, entity_record_by_local_id, graph_payload
        )
        content_preview = (chunk.content or "")[:300]

        # 预构建 Cypher 模板（同一 chunk 内复用）
        merge_chunk_cypher = cypher_merge_chunk(label)
        merge_entity_cypher = cypher_merge_entity_mention(label)
        merge_relation_cypher = cypher_merge_relation(label)

        def query(tx):
            # 1. MERGE Chunk 节点
            tx.run(
                merge_chunk_cypher,
                chunk_id=chunk.chunk_id,
                file_id=chunk.file_id,
                kb_id=kb_id,
                chunk_index=chunk.chunk_index,
                content_preview=content_preview,
                start_char_pos=chunk.start_char_pos,
                end_char_pos=chunk.end_char_pos,
            )

            # 2. MERGE Entity 节点 + Chunk→Entity (MENTIONS)
            for entity in entities:
                entity_record = entity_record_by_local_id[entity["id"]]
                tx.run(
                    merge_entity_cypher,
                    chunk_id=chunk.chunk_id,
                    file_id=chunk.file_id,
                    kb_id=kb_id,
                    entity_id=entity_record["entity_id"],
                    normalized_name=normalize_entity_name(entity["text"]),
                    entity_label=entity.get("label") or "Entity",
                    name=entity["text"],
                    attributes=json.dumps(entity.get("attributes") or [], ensure_ascii=False),
                )

            # 3. MERGE Entity→Entity (RELATION) 边
            for relation in relations:
                source_record = entity_record_by_local_id[relation["source"]]
                target_record = entity_record_by_local_id[relation["target"]]
                relation_type = relation.get("label") or "RELATED_TO"
                triple_id = compute_triple_id(
                    kb_id,
                    chunk.file_id,
                    source_record["entity_id"],
                    relation_type,
                    target_record["entity_id"],
                )
                tx.run(
                    merge_relation_cypher,
                    kb_id=kb_id,
                    chunk_id=chunk.chunk_id,
                    file_id=chunk.file_id,
                    source_id=source_record["entity_id"],
                    target_id=target_record["entity_id"],
                    relation_type=relation_type,
                    triple_id=triple_id,
                    text=relation["text"],
                    extractor_type=relation_extractor_type,
                )

        neo4j_write(self.driver, query)
        return entity_records, triple_records

    def _build_entity_records(self, kb_id: str, file_id: str, entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
        records = []
        for entity in entities:
            label = entity.get("label") or "Entity"
            normalized_name = normalize_entity_name(entity["text"])
            entity_id = compute_entity_id(kb_id, file_id, normalized_name, label)
            records.append(
                {
                    "entity_id": entity_id,
                    "kb_id": kb_id,
                    "file_id": file_id,
                    "normalized_name": normalized_name,
                    "label": label,
                    "name": entity["text"],
                    "attributes": entity.get("attributes") or [],
                    "content": normalized_name,
                }
            )
        return records

    def _build_triple_records(
        self,
        kb_id: str,
        file_id: str,
        relations: list[dict[str, Any]],
        entity_record_by_local_id: dict[str, dict[str, Any]],
        graph_payload: dict[str, Any],
    ) -> list[dict[str, Any]]:
        records = []
        seen_triple_ids: set[str] = set()
        extractor_type = graph_payload["metadata"].get("extractor_type", "unknown")
        for relation in relations:
            source_record = entity_record_by_local_id[relation["source"]]
            target_record = entity_record_by_local_id[relation["target"]]
            relation_type = relation.get("label") or "RELATED_TO"
            triple_id = compute_triple_id(
                kb_id,
                file_id,
                source_record["entity_id"],
                relation_type,
                target_record["entity_id"],
            )
            if triple_id in seen_triple_ids:
                continue
            seen_triple_ids.add(triple_id)
            content = f"{source_record['normalized_name']} → {relation_type} → {target_record['normalized_name']}"
            records.append(
                {
                    "triple_id": triple_id,
                    "kb_id": kb_id,
                    "file_id": file_id,
                    "source_entity_id": source_record["entity_id"],
                    "target_entity_id": target_record["entity_id"],
                    "relation_type": relation_type,
                    "content": content,
                    "text": relation["text"],
                    "extractor_type": extractor_type,
                }
            )
        return records

    async def reset(
        self, kb_id: str, *, clear_extraction_result: bool, clear_config: bool, file_id: str | None = None
    ) -> dict[str, Any]:
        """在现有写锁下重置所选图谱范围。"""
        from yuxi.services.knowledge_parse_service import complete_storage_mutation

        if file_id is not None and clear_config:
            raise ValueError("重置单篇论文时不能清除知识库图谱配置")
        async with KnowledgeFileRepository().lock_database_maintenance(kb_id):
            return await complete_storage_mutation(
                self._reset_owned(
                    kb_id, file_id, clear_extraction_result=clear_extraction_result, clear_config=clear_config
                )
            )

    async def _reset_owned(
        self, kb_id: str, file_id: str | None, *, clear_extraction_result: bool, clear_config: bool
    ) -> dict[str, Any]:
        kb = await self._get_milvus_kb(kb_id)
        # 图谱数据即将被清除：抽取与向量化的用量转入各文件行的历史，合计不因重置而消失。条目在任何数据被清除之前算出，
        # 写入历史与清除在同一条事务里提交，清除失败时历史里不会多出条目。
        from yuxi.services.model_usage_archive import commit_graph_archive, plan_graph_archive

        archive = await plan_graph_archive(kb_id, file_id=file_id, archive_extraction=clear_extraction_result)
        if file_id is None:
            await asyncio.to_thread(self.delete_graph, kb_id)
            async with pg_manager.get_async_session_context() as session:
                await commit_graph_archive(session, kb_id, archive)
                await self.graph_repo.delete_by_kb_id(session, kb_id)
                reset_chunks = await self.chunk_repo.reset_graph_state_in_session(session, kb_id, clear_extraction_result)
        else:
            reset_chunks = await self._delete_file_graph(
                kb_id, file_id, clear_extraction_result=clear_extraction_result, archive=archive
            )
        if clear_config:
            additional_params = dict(kb.additional_params or {})
            additional_params.pop(GRAPH_CONFIG_KEY, None)
            await self.kb_repo.update(kb_id, {"additional_params": additional_params})
        return {
            "file_id": file_id,
            "message": "图谱构建状态已重置",
            "status": "success",
            "reset_chunks": reset_chunks,
            "clear_extraction_result": clear_extraction_result,
            "clear_config": clear_config,
        }

    async def _reconcile_vectors_owned(self, kb_id: str, file_id: str | None, *, all_vectors: bool) -> dict[str, Any]:
        reset_records = await self.graph_repo.reconcile_vector_records(kb_id, all_vectors=all_vectors, file_id=file_id)
        # 单篇修复通过业务 ID 重写向量，不影响同集合内其他论文。
        if all_vectors and file_id is None:
            graph_vector_store = await self.get_graph_vector_store()
            await asyncio.to_thread(graph_vector_store.drop_graph_collections, kb_id)
        return {
            "kb_id": kb_id,
            "file_id": file_id,
            "mode": "all_vectors" if all_vectors else "failed",
            "reset_records": reset_records,
        }

    def delete_graph(self, kb_id: str) -> None:
        label = safe_neo4j_label(kb_id)

        def query(tx):
            tx.run(f"MATCH (n:MilvusKB:`{label}`) DETACH DELETE n")

        neo4j_write(self.driver, query)
        self.graph_vector_store.drop_graph_collections(kb_id)

    async def delete_file_graph(self, kb_id: str, file_id: str) -> None:
        """清理文件的图与向量，外部清理失败时保留 PG 归属。"""
        from yuxi.services.knowledge_parse_service import complete_storage_mutation

        await complete_storage_mutation(self._delete_file_graph(kb_id, file_id))

    async def _delete_file_graph(
        self, kb_id: str, file_id: str, *, clear_extraction_result: bool | None = None, archive: dict | None = None
    ) -> int:
        """在文件操作锁下清理外部图谱，再提交图记录及可选的分块重置。

        archive 是重置前算出的用量归档条目，随图记录的删除在同一事务里写入；分块随后才会被删除的路径不传。
        """
        await self.require_file_scope(kb_id, file_id)
        from yuxi.services.model_usage_archive import commit_graph_archive

        async with pg_manager.get_async_session_context() as session:
            if archive:
                await commit_graph_archive(session, kb_id, archive)
            entity_ids, triple_ids = await self.graph_repo.delete_file_references(session, kb_id, file_id)
            reset_chunks = 0
            if clear_extraction_result is not None:
                reset_chunks = await self.chunk_repo.reset_graph_state_in_session(
                    session, kb_id, clear_extraction_result, file_id=file_id
                )
            if entity_ids or triple_ids:
                vector_store = await self.get_graph_vector_store()
                await vector_store.delete_graph_records(kb_id, entity_ids=entity_ids, triple_ids=triple_ids)
            await asyncio.to_thread(self._delete_file_graph_from_neo4j, kb_id, file_id)
            return reset_chunks

    def _delete_file_graph_from_neo4j(self, kb_id: str, file_id: str) -> None:
        label = safe_neo4j_label(kb_id)

        def query(tx):
            tx.run(
                f"MATCH (n:MilvusKB:`{label}` {{kb_id: $kb_id, file_id: $file_id}}) DETACH DELETE n",
                kb_id=kb_id,
                file_id=file_id,
            )

        neo4j_write(self.driver, query)

    async def query_nodes(
        self,
        kb_id: str | None = None,
        *,
        keyword: str = "",
        max_depth: int = 1,
        max_nodes: int = 50,
        exclude_chunk: bool = False,
        file_id: str | None = None,
    ) -> dict[str, Any]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return {"nodes": [], "edges": []}

        await self.require_file_scope(effective_kb_id, file_id)
        label = safe_neo4j_label(effective_kb_id)
        limit = max_nodes
        try:
            return await _run_neo4j_query_io(
                self._query_nodes_sync,
                effective_kb_id,
                label,
                keyword,
                limit,
                max_depth,
                exclude_chunk,
                file_id,
            )
        except Exception as e:
            logger.error(f"Milvus graph query failed: {e}")
            return {"nodes": [], "edges": []}

    def _query_nodes_sync(
        self,
        kb_id: str,
        label: str,
        keyword: str,
        limit: int,
        max_depth: int,
        exclude_chunk: bool,
        file_id: str | None,
    ) -> dict[str, Any]:
        with self.driver.session() as session:
            query_params: dict[str, Any] = {
                "keyword": keyword,
                "limit": limit,
                "kb_id": kb_id,
                "file_id": file_id,
            }
            if max_depth > 0:
                max_depth = min(max_depth, 3)
                query_params["path_limit"] = max(limit, 1) * 10
            result = session.run(
                self._build_query(label, keyword, max_depth, exclude_chunk),
                **query_params,
            )
            if max_depth <= 0:
                return self._process_query_result(result, limit, kb_id, exclude_chunk)
            record = result.single()
            if not record:
                return {"nodes": [], "edges": []}
            return self._process_subgraph_record(record, limit, kb_id)

    async def query_seed_subgraph(
        self,
        kb_id: str,
        *,
        entity_ids: list[str],
        max_nodes: int,
    ) -> dict[str, Any]:
        if not entity_ids:
            return {"nodes": [], "edges": []}
        seed_entity_ids = list(dict.fromkeys(entity_ids))
        label = safe_neo4j_label(kb_id)
        cypher = f"""
        MATCH (seed:Entity:MilvusKB:`{label}`)
        WHERE seed.kb_id = $kb_id AND seed.entity_id IN $entity_ids
        MATCH p = (seed)-[*1..2]-(n:MilvusKB:`{label}`)
        WHERE all(node IN nodes(p) WHERE node:MilvusKB AND node.kb_id = $kb_id AND node.file_id = seed.file_id)
          AND all(rel IN relationships(p) WHERE rel.kb_id = $kb_id AND rel.file_id = seed.file_id)
        WITH p LIMIT $path_limit
        WITH collect(p) AS paths
        UNWIND paths AS node_path
        UNWIND nodes(node_path) AS node
        WITH paths, collect(DISTINCT node) AS graph_nodes
        UNWIND paths AS rel_path
        UNWIND relationships(rel_path) AS rel
        RETURN graph_nodes AS nodes, collect(DISTINCT rel) AS edges
        """
        try:
            return await _run_neo4j_query_io(
                self._query_seed_subgraph_sync,
                kb_id,
                cypher,
                seed_entity_ids,
                max_nodes,
            )
        except Exception as e:
            logger.error(f"Milvus seed subgraph query failed: {e}")
            return {"nodes": [], "edges": []}

    def _query_seed_subgraph_sync(
        self,
        kb_id: str,
        cypher: str,
        entity_ids: list[str],
        max_nodes: int,
    ) -> dict[str, Any]:
        with self.driver.session() as session:
            record = session.run(
                cypher,
                kb_id=kb_id,
                entity_ids=entity_ids,
                path_limit=max(max_nodes, 1) * 4,
            ).single()
            if not record:
                return {"nodes": [], "edges": []}
            return self._process_subgraph_record(record, max_nodes, kb_id)

    async def query_and_rank_chunks_by_ppr(
        self,
        kb_id: str,
        seed_weights: dict[str, float],
        *,
        max_nodes: int,
        top_k: int,
        damping: float,
    ) -> list[tuple[str, float]]:
        if not seed_weights:
            return []
        subgraph = await self.query_seed_subgraph(
            kb_id,
            entity_ids=list(seed_weights.keys()),
            max_nodes=max_nodes,
        )
        return self.rank_chunks_by_ppr(subgraph, seed_weights, top_k=top_k, damping=damping)

    @staticmethod
    def rank_chunks_by_ppr(
        subgraph: dict[str, Any],
        seed_weights: dict[str, float],
        *,
        top_k: int,
        damping: float,
    ) -> list[tuple[str, float]]:
        nodes = subgraph.get("nodes") or []
        edges = subgraph.get("edges") or []
        if not nodes:
            return []

        import networkx as nx

        node_ids = [node["id"] for node in nodes]
        index_by_id = {node_id: index for index, node_id in enumerate(node_ids)}
        edge_indices = [
            (index_by_id[edge["source_id"]], index_by_id[edge["target_id"]])
            for edge in edges
            if edge.get("source_id") in index_by_id and edge.get("target_id") in index_by_id
        ]
        if not edge_indices:
            return []

        # networkx 节点 id 直接用节点索引（与 igraph 的 reset 向量语义对齐）。
        graph = nx.Graph()
        graph.add_nodes_from(range(len(nodes)))
        graph.add_edges_from(edge_indices)
        reset = [0.0] * len(nodes)
        chunk_node_indexes: list[tuple[int, str]] = []
        for index, node in enumerate(nodes):
            properties = node.get("properties") or {}
            if node.get("type") == "Chunk" and properties.get("chunk_id"):
                chunk_node_indexes.append((index, properties["chunk_id"]))
                continue
            entity_id = properties.get("entity_id")
            if entity_id in seed_weights:
                reset[index] = seed_weights[entity_id]

        reset_total = sum(reset)
        if reset_total <= 0 or not chunk_node_indexes:
            return []
        reset = [value / reset_total for value in reset]
        # networkx 的 personalization 必须覆盖全部节点（缺节点会抛错），0 值节点贡献为 0；
        # 默认 dangling=None 时跳转分布使用 personalization，与 igraph 的 reset 语义一致。
        personalization = {index: value for index, value in enumerate(reset)}
        scores = nx.pagerank(graph, alpha=min(max(damping, 0.1), 0.99), personalization=personalization)
        ranked = sorted(
            ((chunk_id, float(scores[index])) for index, chunk_id in chunk_node_indexes),
            key=lambda item: item[1],
            reverse=True,
        )
        return ranked[:top_k]

    async def get_labels(self, kb_id: str | None = None, *, file_id: str | None = None) -> list[str]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return []
        await self.require_file_scope(effective_kb_id, file_id)
        label = safe_neo4j_label(effective_kb_id)

        cypher = f"""
        MATCH (n:MilvusKB:`{label}`)
        WHERE n.kb_id = $kb_id AND ($file_id IS NULL OR n.file_id = $file_id)
        UNWIND labels(n) AS node_label
        WITH DISTINCT node_label
        WHERE node_label <> 'MilvusKB' AND node_label <> $db_label
        RETURN node_label
        ORDER BY node_label
        """
        try:
            records = await _run_neo4j_query_io(self._get_labels_sync, cypher, effective_kb_id, file_id, label)
            return [record["node_label"] for record in records]
        except Exception as e:
            logger.error(f"Failed to get Milvus graph labels: {e}")
            return []

    def _get_labels_sync(self, cypher: str, kb_id: str, file_id: str | None, db_label: str) -> list[Any]:
        return neo4j_read(self.driver, cypher, kb_id=kb_id, file_id=file_id, db_label=db_label)

    async def get_stats(self, kb_id: str | None = None, *, file_id: str | None = None) -> dict[str, Any]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return {"total_nodes": 0, "total_edges": 0, "entity_types": []}
        await self.require_file_scope(effective_kb_id, file_id)
        label = safe_neo4j_label(effective_kb_id)

        stats_cypher = f"""
        MATCH (n:MilvusKB:`{label}`)
        WHERE n.kb_id = $kb_id AND ($file_id IS NULL OR n.file_id = $file_id)
        WITH count(n) AS node_count
        OPTIONAL MATCH (source:MilvusKB:`{label}`)-[r]->(target:MilvusKB:`{label}`)
        WHERE r.kb_id = $kb_id AND source.kb_id = $kb_id AND target.kb_id = $kb_id
          AND source.file_id = r.file_id AND target.file_id = r.file_id
          AND ($file_id IS NULL OR r.file_id = $file_id)
        RETURN node_count, count(r) AS edge_count
        """
        label_cypher = f"""
        MATCH (n:Entity:MilvusKB:`{label}`)
        WHERE n.kb_id = $kb_id AND ($file_id IS NULL OR n.file_id = $file_id)
        WITH n.label AS entity_label, count(*) AS count
        RETURN entity_label, count
        ORDER BY count DESC
        """
        try:
            return await _run_neo4j_query_io(
                self._get_stats_sync, stats_cypher, label_cypher, effective_kb_id, file_id
            )
        except Exception as e:
            logger.error(f"Failed to get Milvus graph stats: {e}")
            return {"total_nodes": 0, "total_edges": 0, "entity_types": []}

    def _get_stats_sync(
        self, stats_cypher: str, label_cypher: str, kb_id: str, file_id: str | None
    ) -> dict[str, Any]:
        with self.driver.session() as session:
            stats = session.run(stats_cypher, kb_id=kb_id, file_id=file_id).single()
            label_stats = session.run(label_cypher, kb_id=kb_id, file_id=file_id)
            return {
                "total_nodes": stats["node_count"] if stats else 0,
                "total_edges": stats["edge_count"] if stats else 0,
                "entity_types": [{"type": row["entity_label"], "count": row["count"]} for row in label_stats],
            }

    async def _get_milvus_kb(self, kb_id: str):
        kb = await self.kb_repo.get_by_kb_id(kb_id)
        if kb is None:
            raise ValueError(f"知识库 {kb_id} 不存在")
        if (kb.kb_type or "").lower() != "milvus":
            raise ValueError("仅 Milvus 知识库支持独立图谱构建")
        return kb

    def _get_locked_config(self, additional_params: dict[str, Any]) -> dict[str, Any]:
        config = additional_params.get(GRAPH_CONFIG_KEY) or {}
        if not config.get("locked"):
            raise ValueError("请先确认并锁定图谱抽取配置")
        if not config.get("extractor_type"):
            raise ValueError("图谱抽取配置缺少 extractor_type")
        return config

    def _public_config(self, config: dict[str, Any]) -> dict[str, Any] | None:
        if not config:
            return None
        return {
            "locked": bool(config.get("locked")),
            "extractor_type": config.get("extractor_type"),
            "extractor_options": self.runtime_extractor_options(config),
            "created_at": config.get("created_at"),
            "created_by": config.get("created_by"),
            "updated_at": config.get("updated_at"),
            "updated_by": config.get("updated_by"),
        }

    @staticmethod
    def _build_where(exclude_chunk: bool, keyword: str) -> str:
        clauses = ["n.kb_id = $kb_id", "($file_id IS NULL OR n.file_id = $file_id)"]
        if exclude_chunk:
            clauses.append("NOT n:Chunk")
        if keyword and keyword != "*":
            clauses.append(
                "(toLower(coalesce(n.name, '')) CONTAINS toLower($keyword)"
                " OR toLower(coalesce(n.content_preview, '')) CONTAINS toLower($keyword)"
                " OR toLower(coalesce(n.chunk_id, '')) CONTAINS toLower($keyword))"
            )
        return "WHERE " + " AND ".join(clauses)

    def _build_query(self, label: str, keyword: str, max_depth: int, exclude_chunk: bool = False) -> str:
        where = self._build_where(exclude_chunk, keyword)

        if max_depth <= 0:
            return f"""
            MATCH (n:MilvusKB:`{label}`)
            {where}
            RETURN n AS h, null AS r, null AS t
            LIMIT $limit
            """

        path_node_filter = "path_node:MilvusKB AND path_node.kb_id = $kb_id AND path_node.file_id = seed.file_id"
        if exclude_chunk:
            path_node_filter += " AND NOT path_node:Chunk"

        return f"""
        MATCH (n:MilvusKB:`{label}`)
        {where}
        WITH n LIMIT $limit
        WITH collect(n) AS seeds
        UNWIND seeds AS seed
        OPTIONAL MATCH p = (seed)-[*1..{max_depth}]-(m:MilvusKB:`{label}`)
        WHERE all(path_node IN nodes(p) WHERE {path_node_filter})
          AND all(rel IN relationships(p) WHERE rel.kb_id = $kb_id AND rel.file_id = seed.file_id)
        WITH seeds, p
        LIMIT $path_limit
        WITH seeds, collect(p) AS paths
        RETURN reduce(path_nodes = [], path IN paths | path_nodes + nodes(path)) + seeds AS nodes,
               reduce(path_edges = [], path IN paths | path_edges + relationships(path)) AS edges
        """

    def _process_query_result(self, result, limit: int, kb_id: str, exclude_chunk: bool = False) -> dict[str, Any]:
        nodes = []
        edges = []
        node_ids = set()
        edge_ids = set()

        for record in result:
            for key in ("h", "t"):
                raw_node = record.get(key)
                if raw_node is None:
                    continue
                node = self._normalize_node(raw_node, kb_id)
                if not node or node["id"] in node_ids:
                    continue
                if exclude_chunk and node.get("type") == "Chunk":
                    continue
                nodes.append(node)
                node_ids.add(node["id"])
            raw_edge = record.get("r")
            if raw_edge is not None:
                edge = self._normalize_edge(raw_edge)
                if edge and edge["id"] not in edge_ids:
                    edges.append(edge)
                    edge_ids.add(edge["id"])
            if len(nodes) >= limit:
                break

        return self._finalize_subgraph_result(nodes, edges, limit)

    def _process_subgraph_record(self, record: Any, limit: int, kb_id: str) -> dict[str, Any]:
        nodes = []
        edges = []
        node_ids = set()
        edge_ids = set()

        for raw_node in record.get("nodes") or []:
            node = self._normalize_node(raw_node, kb_id)
            if not node or node["id"] in node_ids:
                continue
            nodes.append(node)
            node_ids.add(node["id"])
            if len(nodes) >= limit:
                break

        for raw_edge in record.get("edges") or []:
            edge = self._normalize_edge(raw_edge)
            if not edge or edge["id"] in edge_ids:
                continue
            if edge["source_id"] not in node_ids or edge["target_id"] not in node_ids:
                continue
            edges.append(edge)
            edge_ids.add(edge["id"])

        return self._finalize_subgraph_result(nodes, edges, limit)

    @staticmethod
    def _finalize_subgraph_result(
        nodes: list[dict[str, Any]], edges: list[dict[str, Any]], limit: int
    ) -> dict[str, Any]:
        limit = max(0, limit)
        final_nodes = nodes[:limit]
        node_ids = {node["id"] for node in final_nodes}
        final_edges = [
            edge for edge in edges if edge.get("source_id") in node_ids and edge.get("target_id") in node_ids
        ]
        return {"nodes": final_nodes, "edges": final_edges[: limit * 2]}

    def _normalize_node(self, raw_node: Any, kb_id: str | None = None) -> dict[str, Any]:
        if hasattr(raw_node, "element_id"):
            node_id = raw_node.element_id
            labels = list(raw_node.labels)
            properties = dict(raw_node.items())
        elif isinstance(raw_node, dict):
            node_id = raw_node.get("id") or raw_node.get("element_id")
            labels = raw_node.get("labels", [])
            properties = raw_node.get("properties") or {k: v for k, v in raw_node.items() if k not in {"id", "labels"}}
        else:
            return {}

        effective_kb_id = kb_id or self.kb_id
        db_label = properties.get("kb_id") or effective_kb_id
        filtered_labels = [label for label in labels if label not in {"MilvusKB", db_label}]
        entity_type = "Chunk" if "Chunk" in labels else properties.get("label", "Entity")
        name = properties.get("name") or properties.get("content_preview") or properties.get("chunk_id") or "Unknown"
        return {
            "id": node_id,
            "name": name,
            "original_id": node_id,
            "type": entity_type,
            "labels": filtered_labels,
            "properties": properties,
            "normalized": {
                "name": name,
                "type": entity_type,
                "source": "milvus",
            },
            "graph_type": "milvus",
        }

    def _normalize_edge(self, raw_edge: Any) -> dict[str, Any]:
        if hasattr(raw_edge, "element_id"):
            edge_id = raw_edge.element_id
            edge_type = raw_edge.type
            source_id = raw_edge.start_node.element_id
            target_id = raw_edge.end_node.element_id
            properties = dict(raw_edge.items())
            edge_type = properties.get("type") or edge_type
        elif isinstance(raw_edge, dict):
            edge_id = raw_edge.get("id")
            edge_type = raw_edge.get("type")
            source_id = raw_edge.get("source_id")
            target_id = raw_edge.get("target_id")
            properties = raw_edge.get("properties", {})
        else:
            return {}

        return {
            "id": edge_id,
            "source_id": source_id,
            "target_id": target_id,
            "type": edge_type,
            "properties": properties,
            "normalized": {
                "type": edge_type,
                "direction": "directed",
            },
        }
