import asyncio
import json
import os
import time
import traceback
import weakref
from dataclasses import MISSING, dataclass, field, fields
from functools import partial
from typing import Any

from pymilvus import (
    AnnSearchRequest,
    Collection,
    CollectionSchema,
    DataType,
    FieldSchema,
    Function,
    FunctionType,
    WeightedRanker,
    connections,
    db,
    utility,
)

from yuxi.config.options import system_options
from yuxi.knowledge.base import FileStatus, KnowledgeBase
from yuxi.knowledge.chunking.ragflow_like.dispatcher import chunk_markdown
from yuxi.knowledge.chunking.ragflow_like.nlp import count_tokens
from yuxi.knowledge.chunking.source import source_sha256
from yuxi.knowledge.read_models import KnowledgeBaseConfig
from yuxi.knowledge.utils.kb_utils import resolve_processing_params
from yuxi.models.providers.cache import model_cache
from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.services.knowledge_parse_service import complete_storage_mutation
from yuxi.services.model_usage import UsageAccount, account_record, stats_record, superseded_index_history
from yuxi.utils import hashstr, logger
from yuxi.utils.datetime_utils import utc_isoformat

MILVUS_AVAILABLE = True
CONTENT_SPARSE_FIELD = "content_sparse"
CONTENT_ANALYZER_PARAMS = {"type": "chinese"}
VECTOR_METRIC_TYPE = "COSINE"
MILVUS_CHUNK_EMBED_BATCH_SIZE = 200
MILVUS_CONTENT_MAX_BYTES = 65535
MILVUS_QUERY_OFFLOAD_LIMIT = 8
# Milvus 为派生索引：PG 先行落库（权威源），Milvus upsert 失败有限次重试，
# 重试耗尽则抛错由上层标记文件状态；不回滚 PG（避免单边数据）。
# 重新索引时 PG batch_upsert 与 Milvus upsert 均按主键幂等，重跑即可收敛。
MILVUS_CHUNK_UPSERT_ATTEMPTS = 3
MILVUS_CHUNK_UPSERT_RETRY_DELAY_SECONDS = 1.0
_milvus_query_offload_semaphore_refs: dict[
    int,
    tuple[weakref.ReferenceType[asyncio.AbstractEventLoop], weakref.ReferenceType[asyncio.Semaphore]],
] = {}


def _get_milvus_query_offload_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    entry = _milvus_query_offload_semaphore_refs.get(loop_id)
    if entry is not None:
        loop_ref, semaphore_ref = entry
        semaphore = semaphore_ref()
        if loop_ref() is loop and semaphore is not None:
            return semaphore

    semaphore = asyncio.Semaphore(MILVUS_QUERY_OFFLOAD_LIMIT)

    def cleanup(ref, stale_loop_id=loop_id):
        current_entry = _milvus_query_offload_semaphore_refs.get(stale_loop_id)
        if current_entry is not None and current_entry[1] is ref:
            _milvus_query_offload_semaphore_refs.pop(stale_loop_id, None)

    _milvus_query_offload_semaphore_refs[loop_id] = (weakref.ref(loop), weakref.ref(semaphore, cleanup))
    return semaphore


async def _run_milvus_query_io(func, /, *args, **kwargs):
    semaphore = _get_milvus_query_offload_semaphore()
    await semaphore.acquire()
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))

    def release_capacity(completed_task: asyncio.Task):
        semaphore.release()
        if completed_task.cancelled():
            return
        completed_task.exception()

    task.add_done_callback(release_capacity)
    return await asyncio.shield(task)


@dataclass(kw_only=True)
class MilvusRetrievalConfig:
    search_mode: str = field(
        default="vector",
        metadata={
            "label": "检索模式",
            "type": "select",
            "options": [
                {"value": "vector", "label": "向量检索", "description": "仅使用向量相似度检索"},
                {"value": "keyword", "label": "BM25 全文检索", "description": "仅使用 Milvus BM25 检索"},
                {"value": "hybrid", "label": "混合检索", "description": "Milvus 向量检索与 BM25 融合检索"},
            ],
            "description": "选择检索模式",
        },
    )
    final_top_k: int = field(
        default=10,
        metadata={
            "label": "最终返回 Chunk 数",
            "type": "number",
            "min": 1,
            "max": 100,
            "description": "重排序后返回给前端的文档数量",
        },
    )
    similarity_threshold: float = field(
        default=0.0,
        metadata={
            "label": "相似度阈值（0-1）",
            "type": "number",
            "min": 0.0,
            "max": 1.0,
            "step": 0.1,
            "description": "过滤相似度低于此值的结果",
        },
    )
    bm25_top_k: int = field(
        default=50,
        metadata={
            "label": "BM25 召回数量",
            "type": "number",
            "min": 1,
            "max": 200,
            "description": "BM25 全文检索和混合检索中的 BM25 候选数量",
        },
    )
    vector_weight: float = field(
        default=0.7,
        metadata={
            "label": "向量检索权重",
            "type": "number",
            "min": 0.0,
            "max": 1.0,
            "step": 0.1,
            "description": "混合检索中向量召回结果的融合权重",
        },
    )
    bm25_weight: float = field(
        default=0.3,
        metadata={
            "label": "BM25 权重",
            "type": "number",
            "min": 0.0,
            "max": 1.0,
            "step": 0.1,
            "description": "混合检索中 BM25 召回结果的融合权重",
        },
    )
    bm25_drop_ratio_search: float = field(
        default=0.0,
        metadata={
            "label": "BM25 稀疏项丢弃比例",
            "type": "number",
            "min": 0.0,
            "max": 1.0,
            "step": 0.1,
            "description": "BM25 检索时丢弃低分稀疏项的比例，数值越大检索越快但可能降低召回",
        },
    )
    include_distances: bool = field(
        default=True,
        metadata={"label": "显示相似度", "type": "boolean", "description": "在结果中显示相似度分数"},
    )
    use_graph_retrieval: bool = field(
        default=False,
        metadata={"label": "启用图检索", "type": "boolean", "description": "是否启用实体和三元组扩散检索"},
    )
    graph_entity_top_k: int = field(
        default=10,
        metadata={
            "label": "图实体召回数量",
            "type": "number",
            "min": 1,
            "max": 100,
            "depend_on": ("use_graph_retrieval", True),
            "description": "通过 Query 召回的实体数量",
        },
    )
    graph_triple_top_k: int = field(
        default=10,
        metadata={
            "label": "图三元组召回数量",
            "type": "number",
            "min": 1,
            "max": 100,
            "depend_on": ("use_graph_retrieval", True),
            "description": "通过 Query 召回的三元组数量",
        },
    )
    graph_max_nodes: int = field(
        default=10000,
        metadata={
            "label": "图检索最大节点数",
            "type": "number",
            "min": 100,
            "max": 50000,
            "depend_on": ("use_graph_retrieval", True),
            "description": "2-hop 扩散子图最多读取的节点数量",
        },
    )
    graph_top_k: int = field(
        default=20,
        metadata={
            "label": "图召回 Chunk 数",
            "type": "number",
            "min": 1,
            "max": 200,
            "depend_on": ("use_graph_retrieval", True),
            "description": "PPR 后从图谱路径召回的 Chunk 数量",
        },
    )
    graph_weight: float = field(
        default=1.0,
        metadata={
            "label": "图检索融合权重",
            "type": "number",
            "min": 0.0,
            "max": 5.0,
            "step": 0.1,
            "depend_on": ("use_graph_retrieval", True),
            "description": "排名融合时图检索结果的权重",
        },
    )
    ppr_damping: float = field(
        default=0.85,
        metadata={
            "label": "PPR 阻尼系数",
            "type": "number",
            "min": 0.1,
            "max": 0.99,
            "step": 0.01,
            "depend_on": ("use_graph_retrieval", True),
            "description": "Personalized PageRank 的阻尼系数",
        },
    )
    use_reranker: bool = field(
        default=False,
        metadata={"label": "启用重排序", "type": "boolean", "description": "是否使用精排模型对检索结果进行重排序"},
    )
    reranker_model: str = field(
        default="",
        metadata={
            "label": "重排序模型",
            "type": "select",
            "depend_on": ("use_reranker", True),
            "description": "选择用于本次查询的重排序模型",
            "options_provider": "rerank_models",
        },
    )
    recall_top_k: int = field(
        default=50,
        metadata={
            "label": "召回数量",
            "type": "number",
            "min": 10,
            "max": 200,
            "depend_on": ("use_reranker", True),
            "description": "向量检索或混合检索保留的候选数量（启用重排序时有效）",
        },
    )


def _retrieval_config_options() -> list[dict[str, Any]]:
    options = []
    for config_field in fields(MilvusRetrievalConfig):
        metadata = dict(config_field.metadata)
        options_provider = metadata.pop("options_provider", None)
        default = None if config_field.default is MISSING else config_field.default
        option = {
            "key": config_field.name,
            "default": default,
            **metadata,
        }
        if options_provider == "rerank_models":
            option["options"] = [
                {"label": info.display_name, "value": info.spec} for info in model_cache.get_all_specs("rerank")
            ]
        options.append(option)
    return options


class MilvusKB(KnowledgeBase):
    """基于 Milvus 的生产级向量库"""

    kb_type = "milvus"
    name = "Milvus"
    description = "基于 Milvus 的生产级向量知识库，适合高性能部署"
    require_existing_index = False

    def __init__(self, work_dir: str, *, require_existing_index: bool = False, **kwargs):
        """
        初始化 Milvus 知识库

        Args:
            work_dir: 工作目录
            **kwargs: 其他配置参数
        """
        super().__init__(work_dir)
        self.require_existing_index = require_existing_index

        if not MILVUS_AVAILABLE:
            raise ImportError("pymilvus is not installed. Please install it with: pip install pymilvus")

        # Milvus 配置
        # self.milvus_host = kwargs.get('milvus_host', os.getenv('MILVUS_HOST', 'localhost'))
        # self.milvus_port = kwargs.get('milvus_port', int(os.getenv('MILVUS_PORT', '19530')))
        self.milvus_token = kwargs.get("milvus_token", os.getenv("MILVUS_TOKEN") or "")
        self.milvus_uri = kwargs.get("milvus_uri", os.getenv("MILVUS_URI") or "http://localhost:19530")
        self.milvus_db = kwargs.get("milvus_db") or "yuxi"

        # 连接名称
        self.connection_alias = f"milvus_{hashstr(work_dir, 6)}"

        # 存储集合映射 {kb_id: Collection}
        self.collections: dict[str, Any] = {}

        # 初始化连接
        self._init_connection()

        logger.info("MilvusKB initialized")

    def _init_connection(self):
        """初始化 Milvus 连接"""
        try:
            if self.require_existing_index:
                # 对照进程只连接明确选定的已有库，不进入创建或静默切库路径。
                connections.connect(
                    alias=self.connection_alias, uri=self.milvus_uri,
                    token=self.milvus_token, db_name=self.milvus_db,
                )
                return
            # 连接到 Milvus
            connections.connect(alias=self.connection_alias, uri=self.milvus_uri, token=self.milvus_token)

            # 创建数据库（如果不存在）
            try:
                if self.milvus_db not in db.list_database():
                    db.create_database(self.milvus_db)
                db.using_database(self.milvus_db)
            except Exception as e:
                logger.warning(f"Database operation failed, using default: {e}")

            logger.info(f"Connected to Milvus at {self.milvus_uri}")

        except Exception as e:
            logger.error(f"Failed to connect to Milvus: {e}")
            raise

    async def _create_kb_instance(self, kb_id: str, embedding_model_spec: str | None) -> Any:
        """在线程中创建或加载 Milvus 集合，避免阻塞 worker heartbeat。"""
        return await asyncio.to_thread(self._create_kb_instance_sync, kb_id, embedding_model_spec)

    def _create_kb_instance_sync(self, kb_id: str, embedding_model_spec: str | None) -> Any:
        """同步创建或加载 Milvus 集合。"""
        logger.info(f"Creating Milvus collection for {kb_id}")

        if not embedding_model_spec:
            raise ValueError(f"Embedding model spec not found for database {kb_id}")

        embedding_info = model_cache.get_model_info(embedding_model_spec)
        if not embedding_info or embedding_info.model_type != "embedding":
            raise ValueError(f"Unsupported embedding model: {embedding_model_spec}")

        collection_name = kb_id

        try:
            # 检查集合是否存在
            if utility.has_collection(collection_name, using=self.connection_alias):
                collection = Collection(name=collection_name, using=self.connection_alias)

                # 检查嵌入模型是否匹配
                description = collection.description
                expected_model = embedding_info.model_id

                if expected_model not in description:
                    logger.warning(
                        f"Collection {collection_name} model mismatch: "
                        f"expected='{expected_model}', found_in_description='{description}'"
                    )
                    utility.drop_collection(collection_name, using=self.connection_alias)
                    return self._create_new_collection(collection_name, embedding_info, kb_id)

                if not self._collection_supports_bm25(collection):
                    logger.warning(f"Collection {collection_name} schema does not support BM25, recreating")
                    utility.drop_collection(collection_name, using=self.connection_alias)
                    return self._create_new_collection(collection_name, embedding_info, kb_id)

                logger.info(f"Retrieved existing collection: {collection_name}")
                return collection
            else:
                logger.info(f"Collection {collection_name} not found, creating new one")
                return self._create_new_collection(collection_name, embedding_info, kb_id)

        except (connections.MilvusException, RuntimeError) as e:
            logger.error(f"Error checking collection {collection_name}: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error while managing collection {collection_name}: {e}")
            logger.debug(f"Traceback: {traceback.format_exc()}")
            raise

    def _create_new_collection(self, collection_name: str, embedding_info: Any, kb_id: str) -> Collection:
        """创建新的 Milvus 集合"""
        embedding_dim = embedding_info.dimension or 1024
        model_name = embedding_info.model_id

        # 定义集合Schema
        fields = [
            FieldSchema(name="id", dtype=DataType.VARCHAR, max_length=100, is_primary=True),
            FieldSchema(
                name="content",
                dtype=DataType.VARCHAR,
                max_length=MILVUS_CONTENT_MAX_BYTES,
                enable_analyzer=True,
                analyzer_params=CONTENT_ANALYZER_PARAMS,
            ),
            FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=100),
            FieldSchema(name="file_id", dtype=DataType.VARCHAR, max_length=100),
            FieldSchema(name="chunk_index", dtype=DataType.INT64),
            FieldSchema(name="embedding", dtype=DataType.FLOAT_VECTOR, dim=embedding_dim),
            FieldSchema(name=CONTENT_SPARSE_FIELD, dtype=DataType.SPARSE_FLOAT_VECTOR),
        ]
        bm25_function = Function(
            name="content_bm25",
            input_field_names=["content"],
            output_field_names=[CONTENT_SPARSE_FIELD],
            function_type=FunctionType.BM25,
        )

        schema = CollectionSchema(
            fields=fields,
            description=f"Knowledge base collection for {kb_id} using {model_name}",
            functions=[bm25_function],
        )

        # 创建集合
        collection = Collection(name=collection_name, schema=schema, using=self.connection_alias)

        # 创建索引
        index_params = {"metric_type": VECTOR_METRIC_TYPE, "index_type": "IVF_FLAT", "params": {"nlist": 1024}}
        collection.create_index("embedding", index_params)
        sparse_index_params = {
            "metric_type": "BM25",
            "index_type": "SPARSE_INVERTED_INDEX",
            "params": {"inverted_index_algo": "DAAT_MAXSCORE"},
        }
        collection.create_index(CONTENT_SPARSE_FIELD, sparse_index_params)

        logger.info(f"Created new Milvus collection: {collection_name} '{model_name=}', {embedding_dim=}")

        return collection

    def _collection_supports_bm25(self, collection: Collection) -> bool:
        """检查集合是否具备 Milvus 内置 BM25 所需的 schema。"""
        fields = {field.name: field for field in collection.schema.fields}
        content_field = fields.get("content")
        sparse_field = fields.get(CONTENT_SPARSE_FIELD)
        if not content_field or content_field.dtype != DataType.VARCHAR:
            return False
        if content_field.params.get("enable_analyzer") is not True:
            return False
        if not sparse_field or sparse_field.dtype != DataType.SPARSE_FLOAT_VECTOR:
            return False

        for function in collection.schema.functions:
            if (
                function.type == FunctionType.BM25
                and function.input_field_names == ["content"]
                and function.output_field_names == [CONTENT_SPARSE_FIELD]
            ):
                return True
        return False

    async def _initialize_kb_instance(self, instance: Any) -> None:
        """初始化 Milvus 集合（加载到内存）"""
        try:
            await asyncio.to_thread(instance.load)
            logger.info("Milvus collection loaded into memory")
        except Exception as e:
            logger.warning(f"Failed to load collection into memory: {e}")

    def _get_embedding_function(self, embedding_model_spec: str, *, sync: bool = False, account=None):
        """获取 embedding 编码函数。sync=True 返回同步版本，否则返回异步版本；传入记账对象时逐次记录用量。"""
        from yuxi.models.embed import select_embedding_model

        model = select_embedding_model(embedding_model_spec)
        batch_size = int(getattr(model, "batch_size", 40) or 40)
        method = model.batch_encode if sync else model.abatch_encode
        return partial(method, batch_size=batch_size, account=account)

    async def _get_or_create_milvus_collection(self, kb_id: str, embedding_model_spec: str | None):
        """获取或创建 Milvus 集合"""
        if kb_id in self.collections:
            return self.collections[kb_id]

        try:
            # 创建集合
            collection = await self._create_kb_instance(kb_id, embedding_model_spec)
            await self._initialize_kb_instance(collection)

            self.collections[kb_id] = collection
            return collection

        except Exception as e:
            logger.error(f"Failed to create Milvus collection for {kb_id}: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            return None

    async def _get_existing_milvus_collection(self, kb_id: str) -> Collection | None:
        """获取已存在的集合，不因删除操作创建新集合。"""
        collection = self.collections.get(kb_id)
        if collection is not None:
            return collection

        def load_existing_collection() -> Collection | None:
            if not utility.has_collection(kb_id, using=self.connection_alias):
                return None
            return Collection(name=kb_id, using=self.connection_alias)

        return await asyncio.to_thread(load_existing_collection)

    def _split_text_into_chunks(
        self, text: str, file_id: str, filename: str, params: dict, *, parse_assets: dict | None = None,
        embedding_account=None,
    ) -> list[dict]:
        """将文本分割成块；语义切分内部的向量调用经记账对象记录。"""
        return chunk_markdown(text, file_id, filename, params, parse_assets=parse_assets, embedding_account=embedding_account)

    @staticmethod
    async def _merge_usage(file_repo, kb_id, file_id, patch, processing_task_id, processing_owner) -> None:
        """写入用量的中间快照；带执行 owner 条件，失败只记日志，不影响入库。"""
        try:
            await file_repo.merge_model_usage(
                kb_id=kb_id, file_id=file_id, patch=patch, allowed_statuses={FileStatus.INDEXING},
                processing_task_id=processing_task_id, processing_owner=processing_owner,
            )
        except Exception as exc:
            logger.error(
                f"[model_usage] file_id={file_id} stages={','.join(patch)} usage_snapshot_failed error={type(exc).__name__}"
            )

    @staticmethod
    def _chunking_usage_record(chunking_account, chunk_parser_config, processing_task_id, status, finished_at) -> dict:
        """语义分块向量化的环节记录；模型取分块配置里的向量模型。"""
        return account_record(
            chunking_account, status=status, scope_id=processing_task_id,
            model=chunk_parser_config.get("embed_model_id"), finished_at=finished_at,
        )

    def _calculate_chunk_stats(self, chunks: list[dict]) -> dict[str, int]:
        return {
            "chunk_count": len(chunks),
            "token_count": sum(count_tokens(chunk["content"]) for chunk in chunks),
        }

    def _build_chunk_pg_records(self, kb_id: str, chunks: list[dict]) -> list[dict[str, Any]]:
        return [
            {
                "chunk_id": chunk["chunk_id"],
                "file_id": chunk["file_id"],
                "kb_id": kb_id,
                "chunk_index": chunk["chunk_index"],
                "content": chunk["content"],
                "source_metadata": chunk.get("source_metadata"),
                "start_char_pos": chunk.get("start_char_pos"),
                "end_char_pos": chunk.get("end_char_pos"),
                "start_token_pos": chunk.get("start_token_pos"),
                "end_token_pos": chunk.get("end_token_pos"),
                "graph_indexed": bool(chunk.get("graph_indexed", False)),
                "ent_ids": chunk.get("ent_ids"),
                "tags": chunk.get("tags"),
                "extraction_result": chunk.get("extraction_result"),
            }
            for chunk in chunks
        ]

    async def _insert_chunks_to_stores(
        self,
        kb_id: str,
        file_id: str,
        collection: Collection,
        chunks: list[dict],
        embeddings: list,
    ) -> None:
        if not chunks:
            return

        self._validate_chunk_capacity(chunks)

        entities = [
            [chunk["id"] for chunk in chunks],
            [chunk["content"] for chunk in chunks],
            [chunk["chunk_id"] for chunk in chunks],
            [chunk["file_id"] for chunk in chunks],
            [chunk["chunk_index"] for chunk in chunks],
            embeddings,
        ]
        chunk_repo = KnowledgeChunkRepository()

        def _upsert_milvus_records():
            collection.upsert(entities)

        # PG 为权威源，先落 chunk 事实；Milvus 只是派生索引，失败不回滚 PG。
        await chunk_repo.batch_upsert(self._build_chunk_pg_records(kb_id, chunks))

        last_error: Exception | None = None
        for attempt in range(MILVUS_CHUNK_UPSERT_ATTEMPTS):
            try:
                await complete_storage_mutation(asyncio.to_thread(_upsert_milvus_records))
                return
            except Exception as e:
                last_error = e
                logger.warning(
                    f"Milvus chunk upsert failed for file {file_id} "
                    f"(attempt {attempt + 1}/{MILVUS_CHUNK_UPSERT_ATTEMPTS}): {e}"
                )
                if attempt + 1 < MILVUS_CHUNK_UPSERT_ATTEMPTS:
                    await asyncio.sleep(MILVUS_CHUNK_UPSERT_RETRY_DELAY_SECONDS)

        assert last_error is not None
        raise last_error

    def _validate_chunk_capacity(self, chunks: list[dict]) -> None:
        """在写入和删除旧索引之前拒绝超过向量字段容量的完整证据。"""
        for chunk in chunks:
            size = len(chunk["content"].encode("utf-8"))
            if size > MILVUS_CONTENT_MAX_BYTES:
                raise ValueError(
                    f"分块 {chunk['chunk_id']} 的完整正文为 {size} UTF-8 字节，超过 Milvus "
                    f"content 字段容量 {MILVUS_CONTENT_MAX_BYTES}；请调整原文证据单元后重新索引"
                )

    async def _embed_and_store_chunks(
        self,
        kb_id: str,
        file_id: str,
        collection: Collection,
        chunks: list[dict],
        embedding_function,
        *,
        chunk_batch_size: int = MILVUS_CHUNK_EMBED_BATCH_SIZE,
        after_batch=None,
    ) -> None:
        """对 chunks 进行分批嵌入并存储到 Milvus 和 PostgreSQL；每个存储批结束后调用 after_batch 报告进度。"""
        if not chunks:
            return

        chunk_batch_size = max(int(chunk_batch_size), 1)
        stored = 0
        for start in range(0, len(chunks), chunk_batch_size):
            batch_chunks = chunks[start : start + chunk_batch_size]
            texts = [chunk["content"] for chunk in batch_chunks]
            embeddings = await embedding_function(texts)
            await self._insert_chunks_to_stores(
                kb_id,
                file_id,
                collection,
                batch_chunks,
                embeddings,
            )
            stored += len(batch_chunks)
            if after_batch is not None:
                await after_batch(stored)

    async def _delete_file_chunks_from_milvus(self, collection: Collection, file_id: str) -> None:
        expr = f'file_id == "{file_id}"'

        def delete_from_milvus() -> bool:
            results = collection.query(expr=expr, output_fields=["id"], limit=1)
            if not results:
                return False
            collection.delete(expr)
            return True

        if await complete_storage_mutation(asyncio.to_thread(delete_from_milvus)):
            logger.info(f"Deleted chunks for file {file_id} from Milvus")
        else:
            logger.info(f"File {file_id} not found in Milvus, skipping delete operation")

    async def _hydrate_chunk_sources(self, kb_id: str, chunks: list[dict]) -> list[dict]:
        """只给身份与正文均符合 PG 当前事实的命中附加来源。"""
        file_ids = sorted(
            {str(file_id) for chunk in chunks if (file_id := (chunk.get("metadata") or {}).get("file_id"))}
        )
        if not file_ids:
            return []

        sources = await KnowledgeFileRepository().get_chunk_sources_by_file_ids(kb_id=kb_id, file_ids=file_ids)
        records = await KnowledgeChunkRepository().list_by_chunk_ids([
            str(chunk_id) for chunk in chunks if (chunk_id := (chunk.get("metadata") or {}).get("chunk_id"))
        ])
        by_id = {record.chunk_id: record for record in records}
        live_chunks: list[dict] = []
        for chunk in chunks:
            metadata = chunk.get("metadata")
            if not isinstance(metadata, dict):
                continue
            file_id = str(metadata.get("file_id") or "")
            record = by_id.get(metadata.get("chunk_id"))
            if (
                file_id not in sources or record is None or record.kb_id != kb_id
                or record.file_id != file_id or record.content != chunk.get("content")
                or record.chunk_index != metadata.get("chunk_index")
            ):
                continue
            metadata.update(sources[file_id])
            metadata["source_metadata"] = record.source_metadata
            live_chunks.append(chunk)
        return live_chunks

    async def _build_file_name_expr(self, kb_id: str, file_name: str | None) -> str | None:
        if not file_name:
            return None

        matched_file_ids = await KnowledgeFileRepository().list_file_ids_by_filename_contains(
            kb_id=kb_id,
            filename_pattern=file_name,
        )
        if not matched_file_ids:
            return 'file_id == "__no_matching_file__"'
        escaped_ids = [file_id.replace('"', '\\"') for file_id in matched_file_ids]
        if len(escaped_ids) == 1:
            return f'file_id == "{escaped_ids[0]}"'
        joined_ids = '", "'.join(escaped_ids)
        return f'file_id in ["{joined_ids}"]'

    async def index_file(
        self, kb_id: str, file_id: str, operator_id: str | None = None,
        params: dict | None = None, *, embedding_model_spec: str | None,
        additional_params: dict[str, Any], processing_task_id: str | None = None,
        processing_owner: str | None = None,
    ) -> dict:
        """同文件发布、索引写入和删除共用操作锁。"""
        async with KnowledgeFileRepository().lock_file_operation(kb_id, file_id):
            return await self._index_file_owned(
                kb_id, file_id, operator_id, params,
                embedding_model_spec=embedding_model_spec, additional_params=additional_params,
                processing_task_id=processing_task_id, processing_owner=processing_owner,
            )

    async def _index_file_owned(
        self,
        kb_id: str,
        file_id: str,
        operator_id: str | None = None,
        params: dict | None = None,
        *,
        embedding_model_spec: str | None,
        additional_params: dict[str, Any],
        processing_task_id: str | None = None,
        processing_owner: str | None = None,
    ) -> dict:
        """
        Index parsed file (Status: INDEXING -> INDEXED/ERROR_INDEXING)

        Args:
            kb_id: Database ID
            file_id: File ID
            operator_id: ID of the user performing the operation
            params: Override processing params to apply during indexing (merged on top of stored params)

        Returns:
            Updated file metadata
        """
        file_meta = await self._load_file_meta(kb_id, file_id)
        allowed_statuses = {
            FileStatus.PARSED,
            FileStatus.ERROR_INDEXING,
            FileStatus.INDEXED,
            "done",
        }
        params = resolve_processing_params(
            kb_additional_params=additional_params,
            file_processing_params=file_meta.get("processing_params"),
            request_params=params,
        )
        file_repo = KnowledgeFileRepository()
        owner_filter = (
            {"processing_task_id": processing_task_id, "processing_owner": processing_owner}
            if processing_task_id is not None and processing_owner is not None
            else {}
        )

        claim_data = {
            "status": FileStatus.INDEXING,
            "processing_params": params,
            "error_message": None,
            "processing_task_id": processing_task_id,
            "processing_owner": processing_owner,
        }
        if operator_id:
            claim_data["updated_by"] = operator_id

        claimed_record = await file_repo.update_fields_if_status(
            kb_id=kb_id,
            file_id=file_id,
            allowed_statuses=allowed_statuses,
            data=claim_data,
            # 认领与进行中标记同一条语句；上一次入库留下的记录转入历史，合计才能算上历次入库。
            json_merge={"model_usage": {
                "schema_version": 1, "chunking_embedding": None,
                "embedding": stats_record(
                    {}, status="running", scope_id=processing_task_id, model=embedding_model_spec, output_applicable=False
                ),
                "index_history": superseded_index_history,
            }},
        )
        if claimed_record is None:
            current_meta = await self._load_file_meta(kb_id, file_id)
            current_status = current_meta.get("status")
            raise ValueError(
                f"Cannot index file with status '{current_status}'. "
                f"File must be parsed first (status should be one of: {', '.join(allowed_statuses)})"
            )

        file_meta = self._file_record_to_meta(claimed_record)
        if not file_meta.get("markdown_file"):
            reset_data = {
                "status": FileStatus.UPLOADED,
                "error_message": None,
                "processing_task_id": None,
                "processing_owner": None,
            }
            if operator_id:
                reset_data["updated_by"] = operator_id
            updated_record = await file_repo.update_fields_if_status(
                kb_id=kb_id,
                file_id=file_id,
                allowed_statuses={FileStatus.INDEXING},
                data=reset_data,
                **owner_filter,
            )
            if updated_record is None and processing_owner is not None:
                raise asyncio.CancelledError("File processing owner was lost")
            raise ValueError("File has not been parsed yet (no markdown_file)")

        logger.debug(f"[index_file] file_id={file_id}, processing_params={params}")

        # 记账对象贯穿整个入库；终态写入之前失败的路径也能拿到已发生的用量。
        embedding_account = UsageAccount(output_applicable=False)
        chunking_account = UsageAccount(output_applicable=False)
        embedding_items = {"items_total": None, "items_unit": None, "batch_size": None}
        embedding_done = chunking_written = None
        try:
            chunk_parser_config = dict(params.get("chunk_parser_config") or {})
            chunk_parser_config.setdefault("embed_model_id", (await system_options.get())["embed_model"])
            params["chunk_parser_config"] = chunk_parser_config

            # Read markdown
            markdown_content = await self._read_markdown_from_minio(file_meta["markdown_file"])
            filename = file_meta.get("filename")
            parse_assets = None
            pointer = file_meta.get("parse_assets_file")
            if pointer:
                parse_assets = json.loads((await self._read_minio_bytes(pointer)).decode("utf-8"))
                attempt_id = pointer.rsplit("/", 2)[-2]
                if (
                    not isinstance(parse_assets, dict) or parse_assets.get("schema_version") != 1
                    or parse_assets.get("kb_id") != kb_id or parse_assets.get("file_id") != file_id
                    or parse_assets.get("attempt_id") != attempt_id
                    or pointer.rsplit("/", 1)[0] != file_meta["markdown_file"].rsplit("/", 1)[0]
                ):
                    raise ValueError("解析附属数据与当前 Markdown 不属于同次解析，请重新解析")

            # Split
            chunks = self._split_text_into_chunks(
                markdown_content, file_id, filename, params, parse_assets=parse_assets, embedding_account=chunking_account,
            )
            if params.get("chunk_preset_id") == "semantic":
                # 语义切分只在入库内部调用向量模型，没有进行中标记：分块结束后写一次，零调用也写，
                # 否则短文档会被读成“未记录”。
                await self._merge_usage(file_repo, kb_id, file_id, {
                    "chunking_embedding": self._chunking_usage_record(
                        chunking_account, chunk_parser_config, processing_task_id, "completed", utc_isoformat()
                    ),
                }, processing_task_id, processing_owner)
                chunking_written = True
            self._validate_chunk_capacity(chunks)
            logger.info(
                f"Split {filename} into {len(chunks)} chunks with params: "
                f"chunk_preset_id={params.get('chunk_preset_id')}, "
                f"chunk_parser_config={params.get('chunk_parser_config')}"
            )

            chunk_stats = self._calculate_chunk_stats(chunks)

            # 集合管理可能重建旧集合，必须等来源和完整证据容量校验通过。
            collection = await self._get_or_create_milvus_collection(kb_id, embedding_model_spec)
            if not collection:
                raise ValueError(f"Failed to get Milvus collection for {kb_id}")
            embedding_function = self._get_embedding_function(embedding_model_spec, account=embedding_account)

            # Clean up existing chunks if any (for re-indexing)
            await self.delete_file_chunks_only(kb_id, file_id)

            embedding_items.update(
                items_total=len(chunks), items_unit="块",
                batch_size=int(embedding_function.keywords.get("batch_size") or 0) or None,
            )
            if chunks:

                async def snapshot_usage(stored: int) -> None:
                    """每个存储批后落一次中间快照；进程被强制终止时已落库的数值得以保留。"""
                    nonlocal embedding_done
                    embedding_done = stored
                    await self._merge_usage(file_repo, kb_id, file_id, {"embedding": account_record(
                        embedding_account, status="running", scope_id=processing_task_id,
                        model=embedding_model_spec, items_done=stored, **embedding_items,
                    )}, processing_task_id, processing_owner)

                await self._embed_and_store_chunks(
                    kb_id, file_id, collection, chunks, embedding_function, after_batch=snapshot_usage,
                )

            logger.info(f"Indexed file {file_id} into Milvus")

            # Update status
            update_data = {
                "status": FileStatus.INDEXED,
                "error_message": None,
                "processing_task_id": None,
                "processing_owner": None,
                **chunk_stats,
            }
            if operator_id:
                update_data["updated_by"] = operator_id
            # 终态用量与业务状态同一条语句或同一事务。
            usage_patch = {"embedding": account_record(
                embedding_account, status="completed", scope_id=processing_task_id,
                model=embedding_model_spec, finished_at=utc_isoformat(), items_done=len(chunks), **embedding_items,
            )}
            if params.get("chunk_preset_id") == "paper":
                from yuxi.services.knowledge_structure_service import finish_index_with_structure

                updated_record = await finish_index_with_structure(
                    kb_id=kb_id, file_id=file_id, operator_id=operator_id,
                    markdown_file=file_meta["markdown_file"], source_hash=source_sha256(markdown_content),
                    data=update_data, processing_task_id=processing_task_id, processing_owner=processing_owner,
                    usage_patch=usage_patch,
                )
            else:
                updated_record = await file_repo.update_fields_if_status(
                    file_id=file_id, kb_id=kb_id, allowed_statuses={FileStatus.INDEXING},
                    data=update_data, json_merge={"model_usage": usage_patch}, **owner_filter,
                )
            if updated_record is None:
                raise asyncio.CancelledError("File processing owner was lost")
            return self._file_record_to_meta(updated_record)

        except (Exception, asyncio.CancelledError) as e:
            if isinstance(e, asyncio.CancelledError):
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    current_task.uncancel()
            error_msg = "File indexing was cancelled" if isinstance(e, asyncio.CancelledError) else str(e)
            logger.error(f"Indexing failed for {file_id}: {error_msg}")
            update_data = {
                "status": FileStatus.ERROR_INDEXING,
                "error_message": error_msg,
                "processing_task_id": None,
                "processing_owner": None,
            }
            if operator_id:
                update_data["updated_by"] = operator_id
            cancelled = isinstance(e, asyncio.CancelledError)
            # 失败或取消也写入已发生的用量，与失败状态同一条语句；已入库块数取最后一次中间快照。
            usage_patch = {"embedding": account_record(
                embedding_account, status="cancelled" if cancelled else "failed",
                scope_id=processing_task_id, model=embedding_model_spec, finished_at=utc_isoformat(),
                items_done=embedding_done, **embedding_items,
            )}
            if chunking_account.calls and not chunking_written:
                # 分块中途失败时，语义切分已经发生的用量也随失败状态一起留下。
                usage_patch["chunking_embedding"] = self._chunking_usage_record(
                    chunking_account, dict(params.get("chunk_parser_config") or {}), processing_task_id,
                    "cancelled" if cancelled else "failed", utc_isoformat(),
                )
            updated_record = await file_repo.update_fields_if_status(
                file_id=file_id,
                kb_id=kb_id,
                allowed_statuses={FileStatus.INDEXING},
                data=update_data,
                json_merge={"model_usage": usage_patch},
                **owner_filter,
            )
            if updated_record is None and processing_owner is not None:
                raise asyncio.CancelledError("File processing owner was lost")
            raise

    def _build_chunk_from_hit(
        self,
        hit: Any,
        score: float,
        include_distances: bool,
        score_field: str | None = None,
    ) -> dict:
        """将 Milvus Hit 转成知识库统一返回的 Chunk 结构。"""
        entity = hit.entity
        file_id = entity.get("file_id")
        metadata = {
            "source": "未知来源",
            "chunk_id": entity.get("chunk_id"),
            "file_id": file_id,
            "chunk_index": entity.get("chunk_index"),
        }
        chunk = {"content": entity.get("content", ""), "metadata": metadata, "score": float(score or 0.0)}
        if score_field:
            chunk[score_field] = float(score or 0.0)
        if include_distances:
            chunk["distance"] = hit.distance
        return chunk

    async def aquery(
        self,
        query_text: str,
        kb_id: str,
        *,
        config: KnowledgeBaseConfig,
        agent_call: bool = False,
        **kwargs,
    ) -> list[dict]:
        """异步查询知识库"""
        embedding_model_spec = config.embedding_model_spec
        collection = await self._load_query_collection(kb_id, embedding_model_spec)
        if not collection:
            raise ValueError(f"Database {kb_id} not found")

        # 合并查询参数：kwargs（临时参数）优先级高于 query_params（持久化参数）
        # 这样允许用户在单次查询中临时覆盖持久化配置
        merged_kwargs = {**config.query_options, **kwargs}

        try:
            # 查询参数（从 merged_kwargs 读取）
            logger.debug(f"Query params: {merged_kwargs}")
            final_top_k = int(merged_kwargs.get("final_top_k", 10))
            final_top_k = max(final_top_k, 1)
            similarity_threshold = float(merged_kwargs.get("similarity_threshold", 0.2))
            metric_type = VECTOR_METRIC_TYPE
            include_distances = bool(merged_kwargs.get("include_distances", True))
            search_mode = str(merged_kwargs.get("search_mode", "vector")).lower()
            if search_mode not in {"vector", "keyword", "hybrid"}:
                search_mode = "vector"

            use_reranker = bool(merged_kwargs.get("use_reranker", False))
            use_graph_retrieval = bool(merged_kwargs.get("use_graph_retrieval", False))
            if use_reranker or use_graph_retrieval:
                recall_top_k = int(merged_kwargs.get("recall_top_k", 50))
                recall_top_k = max(recall_top_k, final_top_k)
            else:
                recall_top_k = final_top_k

            file_expr = await self._build_file_name_expr(kb_id, merged_kwargs.get("file_name"))
            if file_expr:
                logger.debug(f"Using filter expression: {file_expr}")

            output_fields = ["content", "chunk_id", "file_id", "chunk_index"]
            retrieved_chunks: list[dict] = []
            if search_mode == "vector":
                embedding_function = self._get_embedding_function(embedding_model_spec, sync=True)
                query_embedding = await _run_milvus_query_io(embedding_function, [query_text])

                search_params = {"metric_type": metric_type, "params": {"nprobe": 10}}

                results = await _run_milvus_query_io(
                    collection.search,
                    data=query_embedding,
                    anns_field="embedding",
                    param=search_params,
                    limit=recall_top_k,
                    expr=file_expr,
                    output_fields=output_fields,
                )

                if results and len(results) > 0 and len(results[0]) > 0:
                    for hit in results[0]:
                        similarity = hit.distance if metric_type == VECTOR_METRIC_TYPE else 1 / (1 + hit.distance)
                        if similarity < similarity_threshold:
                            continue

                        retrieved_chunks.append(self._build_chunk_from_hit(hit, similarity, include_distances))

                logger.debug(
                    f"Milvus vector query response: {len(retrieved_chunks)} chunks found (after similarity filtering)"
                )

            elif search_mode == "keyword":
                bm25_top_k = int(merged_kwargs.get("bm25_top_k", recall_top_k))
                bm25_top_k = max(bm25_top_k, 1)
                bm25_drop_ratio_search = float(merged_kwargs.get("bm25_drop_ratio_search", 0.0))
                bm25_search_params = {
                    "metric_type": "BM25",
                    "params": {"drop_ratio_search": bm25_drop_ratio_search},
                }

                results = await _run_milvus_query_io(
                    collection.search,
                    data=[query_text],
                    anns_field=CONTENT_SPARSE_FIELD,
                    param=bm25_search_params,
                    limit=bm25_top_k,
                    expr=file_expr,
                    output_fields=output_fields,
                )

                if results and len(results) > 0 and len(results[0]) > 0:
                    for hit in results[0]:
                        retrieved_chunks.append(
                            self._build_chunk_from_hit(hit, hit.distance, include_distances, score_field="bm25_score")
                        )

                logger.debug(f"Milvus BM25 query response: {len(retrieved_chunks)} chunks found")
            else:
                embedding_function = self._get_embedding_function(embedding_model_spec, sync=True)
                query_embedding = await _run_milvus_query_io(embedding_function, [query_text])
                bm25_top_k = int(merged_kwargs.get("bm25_top_k", recall_top_k))
                bm25_top_k = max(bm25_top_k, 1)
                bm25_drop_ratio_search = float(merged_kwargs.get("bm25_drop_ratio_search", 0.0))
                vector_weight = float(merged_kwargs.get("vector_weight", 0.7))
                bm25_weight = float(merged_kwargs.get("bm25_weight", 0.3))

                vector_request = AnnSearchRequest(
                    data=query_embedding,
                    anns_field="embedding",
                    param={"metric_type": metric_type, "params": {"nprobe": 10}},
                    limit=recall_top_k,
                    expr=file_expr,
                )
                bm25_request = AnnSearchRequest(
                    data=[query_text],
                    anns_field=CONTENT_SPARSE_FIELD,
                    param={
                        "metric_type": "BM25",
                        "params": {"drop_ratio_search": bm25_drop_ratio_search},
                    },
                    limit=bm25_top_k,
                    expr=file_expr,
                )
                results = await _run_milvus_query_io(
                    collection.hybrid_search,
                    reqs=[vector_request, bm25_request],
                    rerank=WeightedRanker(vector_weight, bm25_weight),
                    limit=recall_top_k,
                    output_fields=output_fields,
                )
                if results and len(results) > 0 and len(results[0]) > 0:
                    for hit in results[0]:
                        score = float(hit.distance or 0.0)
                        if score < similarity_threshold:
                            continue
                        retrieved_chunks.append(
                            self._build_chunk_from_hit(hit, score, include_distances, score_field="hybrid_score")
                        )

                logger.debug(f"Milvus hybrid query response: {len(retrieved_chunks)} chunks found")

            if use_graph_retrieval:
                graph_chunks = await self._retrieve_graph_chunks(
                    query_text,
                    kb_id,
                    retrieved_chunks,
                    merged_kwargs,
                    embedding_model_spec,
                )
                if graph_chunks:
                    graph_weight = float(merged_kwargs.get("graph_weight", 1.0))
                    retrieved_chunks = self._fuse_chunk_rankings(retrieved_chunks, graph_chunks, graph_weight)

            if not retrieved_chunks:
                return []

            retrieved_chunks = await self._hydrate_chunk_sources(kb_id, retrieved_chunks)

            if not use_reranker:
                return retrieved_chunks[:final_top_k]

            # 使用重排序模型
            reranker_model = merged_kwargs.get("reranker_model")
            if not reranker_model:
                # 未显式指定时实时回落系统默认 Re-Ranker；两者皆空维持显式报错，不静默跳过。
                reranker_model = str((await system_options.get())["reranker"] or "").strip()
                if not reranker_model:
                    raise ValueError(
                        "Reranker model must be specified when use_reranker=True. "
                        "Set the default Re-Ranker model in system settings or provide "
                        "reranker_model in query parameters."
                    )

            try:
                from yuxi.models.rerank import get_reranker

                reranker = get_reranker(reranker_model)
                try:
                    rerank_start = time.time()
                    documents_text = [chunk["content"] for chunk in retrieved_chunks]
                    rerank_scores = await reranker.acompute_score([query_text, documents_text], normalize=True)

                    for chunk, rerank_score in zip(retrieved_chunks, rerank_scores):
                        chunk["rerank_score"] = float(rerank_score)

                    retrieved_chunks.sort(
                        key=lambda item: item.get("rerank_score", item.get("score", 0.0)), reverse=True
                    )
                    elapsed = time.time() - rerank_start
                    logger.info(f"Reranking completed for {kb_id} in {elapsed:.3f}s with model {reranker_model}")
                finally:
                    await reranker.aclose()

            except Exception as exc:  # noqa: BLE001
                logger.error(f"Reranking failed: {exc}, falling back to vector scores")

            # 统一返回结果
            return retrieved_chunks[:final_top_k]

        except Exception as e:
            logger.error(f"Milvus query error: {e}, {traceback.format_exc()}")
            raise

    async def _load_query_collection(self, kb_id: str, embedding_model_spec: str | None) -> Collection:
        """对照只加载已有兼容索引，普通查询保持既有集合管理行为。"""
        if not self.require_existing_index:
            return await self._get_or_create_milvus_collection(kb_id, embedding_model_spec)
        collection = await self._get_existing_milvus_collection(kb_id)
        if collection is None:
            raise ValueError(f"对照知识库 {kb_id} 的 Milvus 索引不存在，请先完成入库")
        info = model_cache.get_model_info(embedding_model_spec)
        if info is None or info.model_type != "embedding":
            raise ValueError("对照知识库的 Embedding 模型未就绪")
        embedding = next((field for field in collection.schema.fields if field.name == "embedding"), None)
        expected_description = f"Knowledge base collection for {kb_id} using {info.model_id}"
        if (
            collection.description != expected_description or embedding is None
            or embedding.dtype != DataType.FLOAT_VECTOR
            or embedding.params.get("dim") != (info.dimension or 1024)
            or not self._collection_supports_bm25(collection)
        ):
            raise ValueError(f"对照知识库 {kb_id} 的模型或索引结构不兼容，请核对现有索引")
        await asyncio.to_thread(collection.load)
        return collection

    async def _retrieve_graph_chunks(
        self,
        query_text: str,
        kb_id: str,
        base_chunks: list[dict],
        query_params: dict[str, Any],
        embedding_model_spec: str | None,
    ) -> list[dict]:
        try:
            from yuxi.knowledge.graphs.milvus_graph_service import MilvusGraphService
            from yuxi.knowledge.graphs.milvus_graph_vector_store import MilvusGraphVectorStore

            if not embedding_model_spec:
                return []

            entity_top_k = max(int(query_params.get("graph_entity_top_k", 10)), 1)
            triple_top_k = max(int(query_params.get("graph_triple_top_k", 10)), 1)
            graph_top_k = max(int(query_params.get("graph_top_k", 20)), 1)
            graph_max_nodes = max(int(query_params.get("graph_max_nodes", 10000)), 1)

            vector_store = await _run_milvus_query_io(MilvusGraphVectorStore)
            entity_hits, triple_hits = await asyncio.gather(
                vector_store.search_entities(
                    kb_id=kb_id,
                    query_text=query_text,
                    embedding_model_spec=embedding_model_spec,
                    top_k=entity_top_k,
                ),
                vector_store.search_triples(
                    kb_id=kb_id,
                    query_text=query_text,
                    embedding_model_spec=embedding_model_spec,
                    top_k=triple_top_k,
                ),
            )
            seed_weights = await self._build_graph_seed_weights(kb_id, base_chunks, entity_hits, triple_hits)
            if not seed_weights:
                return []

            graph_service = MilvusGraphService()
            graph_scores = await graph_service.query_and_rank_chunks_by_ppr(
                kb_id,
                seed_weights,
                max_nodes=graph_max_nodes,
                top_k=graph_top_k,
                damping=float(query_params.get("ppr_damping", 0.85)),
            )
            if not graph_scores:
                return []

            chunks = await KnowledgeChunkRepository().list_by_chunk_ids([chunk_id for chunk_id, _ in graph_scores])
            score_by_chunk_id = dict(graph_scores)
            return [
                self._build_chunk_from_record(chunk, score_by_chunk_id[chunk.chunk_id], score_field="graph_score")
                for chunk in chunks
            ]
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Graph retrieval failed for {kb_id}: {exc}")
            return []

    async def _build_graph_seed_weights(
        self,
        kb_id: str,
        base_chunks: list[dict],
        entity_hits: list[dict[str, Any]],
        triple_hits: list[dict[str, Any]],
    ) -> dict[str, float]:
        seed_weights: dict[str, float] = {}

        def add_seed(entity_id: str | None, score: float, weight: float) -> None:
            if not entity_id:
                return
            seed_weights[entity_id] = seed_weights.get(entity_id, 0.0) + max(float(score or 0.0), 0.0) * weight

        for hit in entity_hits:
            add_seed(hit.get("id"), hit.get("score", 0.0), 1.0)

        for hit in triple_hits:
            score = float(hit.get("score") or 0.0)
            add_seed(hit.get("source_id"), score, 0.8)
            add_seed(hit.get("target_id"), score, 0.8)

        chunk_scores = {
            chunk.get("metadata", {}).get("chunk_id"): float(chunk.get("score") or 0.0)
            for chunk in base_chunks
            if chunk.get("metadata", {}).get("chunk_id")
        }
        if chunk_scores:
            chunks = await KnowledgeChunkRepository().list_by_chunk_ids(list(chunk_scores))
            for chunk in chunks:
                for entity_id in chunk.ent_ids or []:
                    add_seed(entity_id, chunk_scores.get(chunk.chunk_id, 0.0), 0.3)

        total = sum(seed_weights.values())
        if total <= 0:
            return {}
        return {entity_id: weight / total for entity_id, weight in seed_weights.items()}

    def _build_chunk_from_record(self, chunk: Any, score: float, score_field: str | None = None) -> dict:
        metadata = {
            "source": "未知来源",
            "chunk_id": chunk.chunk_id,
            "file_id": chunk.file_id,
            "chunk_index": chunk.chunk_index,
            "source_metadata": chunk.source_metadata,
        }
        result = {"content": chunk.content, "metadata": metadata, "score": float(score or 0.0)}
        if score_field:
            result[score_field] = float(score or 0.0)
        return result

    def _fuse_chunk_rankings(
        self,
        base_chunks: list[dict],
        graph_chunks: list[dict],
        graph_weight: float,
    ) -> list[dict]:
        fused: dict[str, dict[str, Any]] = {}
        rrf_k = 60.0

        def merge_chunk(chunk: dict, rank: int, weight: float, source: str) -> None:
            chunk_id = chunk.get("metadata", {}).get("chunk_id")
            if not chunk_id:
                return
            score = weight / (rrf_k + rank)
            existing = fused.get(chunk_id)
            if existing is None:
                existing = {**chunk, "fusion_score": 0.0, "fusion_sources": []}
                fused[chunk_id] = existing
            existing["fusion_score"] += score
            existing["score"] = existing["fusion_score"]
            existing["fusion_sources"].append(source)
            if source == "graph" and "graph_score" in chunk:
                existing["graph_score"] = chunk["graph_score"]

        for rank, chunk in enumerate(base_chunks, start=1):
            merge_chunk(chunk, rank, 1.0, "chunk")
        for rank, chunk in enumerate(graph_chunks, start=1):
            merge_chunk(chunk, rank, max(graph_weight, 0.0), "graph")

        return sorted(fused.values(), key=lambda item: item.get("fusion_score", 0.0), reverse=True)

    async def delete_file_chunks_only(self, kb_id: str, file_id: str, *, archive_usage: bool = True) -> None:
        """仅删除文件的chunks数据，保留元数据（用于更新操作）。

        块级的图谱抽取用量随分块一起消失，图谱向量也随之删除：这部分用量转入文件行的历史，文档的累计用量
        不因重新入库、重新解析或人工校对而减少。整篇文件马上要删除时调用方关闭归档。
        """
        from yuxi.services.model_usage_archive import delete_file_chunks, plan_graph_archive

        # 条目要在任何数据被删除之前算出：向量状态与块级用量读的是删除前的样子。
        entries = await plan_graph_archive(kb_id, file_id=file_id, archive_extraction=True) if archive_usage else {}
        chunk_repo = KnowledgeChunkRepository()
        if await chunk_repo.has_graph_data_by_file_id(file_id):
            from yuxi.knowledge.graphs.milvus_graph_service import MilvusGraphService

            try:
                await MilvusGraphService().delete_file_graph(kb_id, file_id)
            except Exception as e:
                logger.error(f"Failed to delete graph data for file {file_id}: {e}")
                raise
        collection = await self._get_existing_milvus_collection(kb_id)

        if collection:
            # 先查询文件是否存在，避免不必要的删除操作
            try:
                await self._delete_file_chunks_from_milvus(collection, file_id)
            except Exception as e:
                logger.error(f"Error checking file existence in Milvus: {e}")
                raise
        # 外部删除成功后，归档与移除 chunk 事实在同一事务里提交；失败时两者都不生效，保留可重试的元数据。
        await delete_file_chunks(kb_id, file_id, entries)
        await KnowledgeFileRepository().update_fields(
            file_id=file_id,
            kb_id=kb_id,
            data={"chunk_count": 0, "token_count": 0},
        )

    async def delete_file(self, kb_id: str, file_id: str) -> None:
        """在共用边界清理全部解析版本，成功后才删除元数据。"""
        from yuxi.services.knowledge_parse_service import delete_document_storage

        repo = KnowledgeFileRepository()
        async with repo.lock_file_operation(kb_id, file_id):
            meta = await self._load_file_meta(kb_id, file_id)
            if meta.get("status") in {"parsing", "indexing"}:
                raise ValueError("文件正在处理，请取消或等待处理完成后删除")
            await self.delete_file_chunks_only(kb_id, file_id, archive_usage=False)
            await complete_storage_mutation(delete_document_storage(kb_id, file_id, meta))
            await repo.delete(file_id)

    async def get_file_basic_info(self, kb_id: str, file_id: str) -> dict:
        """获取文件基本信息（仅元数据）"""
        return {"meta": await self._load_file_meta(kb_id, file_id)}

    async def _get_file_content_from_meta(self, file_id: str, file_meta: dict) -> dict:
        pointer = file_meta.get("parse_assets_file")
        content_info = {
            "lines": [], "content": "", "content_error": None,
            "source_sha256": None,
            "attempt_id": pointer.rsplit("/", 2)[-2] if pointer else None,
        }
        try:
            chunks = await KnowledgeChunkRepository().list_by_file_id(file_id)
            content_info["lines"] = [
                {
                    "id": chunk.chunk_id,
                    "content": chunk.content,
                    "source_metadata": chunk.source_metadata,
                    "chunk_order_index": chunk.chunk_index,
                    "start_char_pos": chunk.start_char_pos,
                    "end_char_pos": chunk.end_char_pos,
                    "start_token_pos": chunk.start_token_pos,
                    "end_token_pos": chunk.end_token_pos,
                    "graph_indexed": chunk.graph_indexed,
                    "ent_ids": chunk.ent_ids,
                    "tags": chunk.tags,
                    "extraction_result": chunk.extraction_result,
                }
                for chunk in chunks
            ]
        except Exception as e:
            logger.error(f"Failed to get file content from PostgreSQL: {e}")

        if not content_info["lines"]:
            logger.warning(f"No chunks found in PostgreSQL for file {file_id}, file may not have been indexed")

        # Try to read markdown content if available
        if file_meta.get("markdown_file"):
            try:
                content = await self._read_markdown_from_minio(file_meta["markdown_file"])
                content_info["content"] = content
                content_info["source_sha256"] = source_sha256(content)
            except Exception as e:
                logger.error(f"Failed to read markdown file for {file_id}: {e}")
                content_info["content_error"] = "论文正文读取失败，请重试"

        return content_info

    async def get_file_content(self, kb_id: str, file_id: str) -> dict:
        """获取文件内容信息（chunks和lines）"""
        file_meta = await self._load_file_meta(kb_id, file_id)
        return await self._get_file_content_from_meta(file_id, file_meta)

    async def get_file_info(self, kb_id: str, file_id: str) -> dict:
        """获取文件完整信息（基本信息+内容信息）"""
        file_meta = await self._load_file_meta(kb_id, file_id)
        content_info = await self._get_file_content_from_meta(file_id, file_meta)
        return {"meta": file_meta, **content_info}

    async def cleanup_database_resources(self, kb_id: str) -> dict:
        """清理知识库资源，同时删除 Milvus 集合。"""

        def delete_milvus_collections() -> None:
            try:
                if utility.has_collection(kb_id, using=self.connection_alias):
                    utility.drop_collection(kb_id, using=self.connection_alias)
                    logger.info(f"Dropped Milvus collection for {kb_id}")
                else:
                    logger.info(f"Milvus collection {kb_id} does not exist, skipping")
            except Exception as e:
                logger.error(f"Failed to drop Milvus collection {kb_id}: {e}")
                raise

            from yuxi.knowledge.graphs.milvus_graph_vector_store import MilvusGraphVectorStore

            MilvusGraphVectorStore().drop_graph_collections(kb_id)

        await asyncio.to_thread(delete_milvus_collections)

        return await super().cleanup_database_resources(kb_id)

    async def detect_data_inconsistencies(
        self,
        known_kb_ids: set[str],
        managed_kb_ids: set[str],
    ) -> dict[str, list[dict]]:
        """检测 Milvus 集合与知识库元数据之间的不一致。"""
        inconsistencies: dict[str, list[dict]] = {"missing_collections": [], "missing_files": []}
        try:
            collection_names = set(utility.list_collections(using=self.connection_alias))
            for collection_name in collection_names:
                if not collection_name.startswith("kb_") or collection_name in known_kb_ids:
                    continue

                collection_info = {"collection_name": collection_name, "detected_at": utc_isoformat()}
                try:
                    collection = Collection(name=collection_name, using=self.connection_alias)
                    collection_info["count"] = collection.num_entities
                    collection_info["description"] = collection.description
                except Exception as exc:
                    logger.warning(f"无法获取集合 {collection_name} 的详细信息: {exc}")
                    collection_info["count"] = "unknown"
                inconsistencies["missing_collections"].append(collection_info)

            file_repo = KnowledgeFileRepository()
            for kb_id in managed_kb_ids:
                try:
                    if not utility.has_collection(kb_id, using=self.connection_alias):
                        continue
                    collection = Collection(name=kb_id, using=self.connection_alias)
                    file_count = (await file_repo.get_kb_file_stats(kb_id))["file_count"]
                    if collection.num_entities > 0 and file_count == 0:
                        inconsistencies["missing_files"].append(
                            {
                                "kb_id": kb_id,
                                "vector_count": collection.num_entities,
                                "metadata_files_count": file_count,
                                "detected_at": utc_isoformat(),
                            }
                        )
                except Exception as exc:
                    logger.debug(f"检查数据库 {kb_id} 的文件一致性时出错: {exc}")
        except Exception as exc:
            logger.error(f"检测 Milvus 数据不一致时出错: {exc}")

        return inconsistencies

    def get_query_params_config(self, kb_id: str, **kwargs) -> dict:
        """获取 Milvus 知识库的查询参数配置"""
        return {"type": "milvus", "options": _retrieval_config_options()}

    def __del__(self):
        """清理连接"""
        try:
            if hasattr(self, "connection_alias"):
                connections.disconnect(self.connection_alias)
        except Exception:  # noqa: S110
            pass
