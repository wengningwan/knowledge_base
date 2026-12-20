"""PostgreSQL 知识库模型 - KnowledgeBase、KnowledgeFile、评估相关表"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base
from yuxi.utils.datetime_utils import utc_now

Base = declarative_base()
JSON_VALUE = JSON().with_variant(JSONB, "postgresql")


class KnowledgeBase(Base):
    """知识库模型"""

    __tablename__ = "knowledge_bases"
    __table_args__ = (UniqueConstraint("kb_id", name="uq_knowledge_bases_kb_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    kb_id = Column(String(80), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False, index=True)
    description = Column(Text)
    kb_type = Column(String(32), nullable=False, index=True)
    embedding_model_spec = Column(String(512))
    llm_model_spec = Column(String(512))
    query_params = Column(JSON_VALUE)
    additional_params = Column(JSON_VALUE)
    share_config = Column(JSON_VALUE)
    mindmap = Column(JSON_VALUE)
    mindmap_file_ids = Column(JSON_VALUE)
    mindmap_metadata = Column(JSON_VALUE)
    sample_questions = Column(JSON_VALUE)
    created_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KnowledgeFile(Base):
    """知识文件模型"""

    __tablename__ = "knowledge_files"
    __table_args__ = (
        UniqueConstraint("file_id", name="uq_knowledge_files_file_id"),
        UniqueConstraint("kb_id", "file_id", name="uq_knowledge_file_graph_scope"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    file_id = Column(String(64), unique=True, nullable=False, index=True)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False, index=True)
    parent_id = Column(String(64), ForeignKey("knowledge_files.file_id", ondelete="SET NULL"), index=True)
    filename = Column(String(512), nullable=False)
    original_filename = Column(String(512))
    file_type = Column(String(64))
    path = Column(String(1024))
    minio_url = Column(String(1024))
    markdown_file = Column(String(1024))
    parse_assets_file = Column(String(1024))
    parse_runtime = Column(JSON_VALUE)
    model_usage = Column(JSON_VALUE)
    status = Column(String(32), default="uploaded", index=True)
    content_hash = Column(String(128), index=True)
    file_size = Column(BigInteger)
    chunk_count = Column(Integer, default=0)
    token_count = Column(BigInteger, default=0)
    content_type = Column(String(64))
    processing_params = Column(JSON_VALUE)
    is_folder = Column(Boolean, default=False)
    error_message = Column(Text)
    processing_task_id = Column(String(64), index=True)
    processing_owner = Column(String(128))
    created_by = Column(String(64))
    updated_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KnowledgeParseCheckpoint(Base):
    """同一文件未发布的解析回执，按阶段和单元独立提交。"""

    __tablename__ = "knowledge_parse_checkpoints"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kb_id", "file_id"], ["knowledge_files.kb_id", "knowledge_files.file_id"], ondelete="CASCADE",
        ),
    )

    kb_id = Column(String(80), primary_key=True)
    file_id = Column(String(64), primary_key=True)
    stage = Column(String(32), primary_key=True)
    # 页任务使用物理页（接续取左页），OXR 疑点和公式簇使用冻结清单中的序号。
    page = Column(Integer, primary_key=True)
    input_hash = Column(String(64), nullable=False)
    response_hash = Column(String(64), nullable=False)
    response_text = Column(Text, nullable=False)
    task_id = Column(String(64), nullable=False)
    attempt_id = Column(String(64), nullable=False)


class KnowledgeChunk(Base):
    """知识库 Chunk 模型"""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("chunk_id", name="uq_knowledge_chunks_chunk_id"),
        UniqueConstraint("kb_id", "file_id", "chunk_id", name="uq_knowledge_chunk_graph_scope"),
        Index("ix_knowledge_chunks_file_id", "file_id"),
        Index("ix_knowledge_chunks_kb_id", "kb_id"),
        Index("ix_knowledge_chunks_graph_indexed", "graph_indexed"),
        Index("ix_knowledge_chunks_graph_structure_indexed", "graph_structure_indexed"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    chunk_id = Column(String(128), nullable=False)
    file_id = Column(String(64), ForeignKey("knowledge_files.file_id", ondelete="CASCADE"), nullable=False)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    source_metadata = Column(JSON_VALUE)
    start_char_pos = Column(Integer)
    end_char_pos = Column(Integer)
    start_token_pos = Column(Integer)
    end_token_pos = Column(Integer)
    graph_structure_indexed = Column(Boolean, default=False, nullable=False)
    graph_indexed = Column(Boolean, default=False)
    graph_extraction_details = Column(
        JSON_VALUE,
        default=lambda: {"status": "pending", "attempt_count": 0},
        nullable=False,
    )
    ent_ids = Column(JSON_VALUE)
    tags = Column(JSON_VALUE)
    extraction_result = Column(JSON_VALUE)
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KnowledgeStructureRevision(Base):
    """记录绑定不可变正文的实验卡片抽取版本。"""

    __tablename__ = "knowledge_structure_revisions"

    revision_id = Column(String(64), primary_key=True)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(String(64), ForeignKey("knowledge_files.file_id", ondelete="CASCADE"), nullable=False, index=True)
    task_id = Column(String(64), nullable=False, unique=True)
    markdown_file = Column(String(1024), nullable=False)
    parse_assets_file = Column(String(1024))
    source_sha256 = Column(String(64), nullable=False)
    model_spec = Column(String(512))
    operator_id = Column(String(64))
    schema_version = Column(Integer, nullable=False, default=1)
    prompt_version = Column(String(64), nullable=False, default="chemical-draft-v1")
    status = Column(String(32), nullable=False, default="pending")
    coverage = Column(JSON_VALUE)
    model_usage = Column(JSON_VALUE)
    error_message = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class KnowledgeStructureEvidence(Base):
    """保存结构化字段的逐字原文依据，不依赖分块身份。"""

    __tablename__ = "knowledge_structure_evidence"

    revision_id = Column(
        String(64), ForeignKey("knowledge_structure_revisions.revision_id", ondelete="CASCADE"), primary_key=True,
    )
    evidence_id = Column(String(64), primary_key=True)
    source = Column(JSON_VALUE, nullable=False)


class KnowledgeExperimentCard(Base):
    """保存尚未经人工确认的样品实验卡片。"""

    __tablename__ = "knowledge_experiment_cards"

    revision_id = Column(
        String(64), ForeignKey("knowledge_structure_revisions.revision_id", ondelete="CASCADE"), primary_key=True,
    )
    card_index = Column(Integer, primary_key=True)
    content = Column(JSON_VALUE, nullable=False)


class KnowledgeGraphEntity(Base):
    """知识图谱实体"""

    __tablename__ = "knowledge_graph_entities"
    __table_args__ = (
        UniqueConstraint("entity_id", name="uq_knowledge_graph_entities_entity_id"),
        UniqueConstraint("kb_id", "file_id", "normalized_name", "label", name="uq_graph_entity_identity_scope"),
        UniqueConstraint("kb_id", "file_id", "entity_id", name="uq_graph_entity_scope"),
        ForeignKeyConstraint(
            ["kb_id", "file_id"],
            ["knowledge_files.kb_id", "knowledge_files.file_id"],
            name="fk_graph_entity_file_scope",
            ondelete="CASCADE",
        ),
        Index("ix_knowledge_graph_entities_kb_id", "kb_id"),
        Index("ix_knowledge_graph_entities_vector_pending", "kb_id", "vector_status", "vector_next_retry_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_id = Column(String(64), nullable=False)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False)
    file_id = Column(String(64), nullable=False)
    normalized_name = Column(String(512), nullable=False)
    label = Column(String(128), nullable=False)
    name = Column(String(512), nullable=False)
    attributes = Column(JSON_VALUE)
    vector_status = Column(String(16), nullable=False, default="pending")
    vector_attempt_count = Column(Integer, nullable=False, default=0)
    vector_last_error = Column(Text)
    vector_next_retry_at = Column(DateTime(timezone=True))
    vector_locked_until = Column(DateTime(timezone=True))
    vector_lock_token = Column(String(32))
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KnowledgeGraphEntityMention(Base):
    """知识图谱实体在 chunk 中的引用"""

    __tablename__ = "knowledge_graph_entity_mentions"
    __table_args__ = (
        UniqueConstraint("entity_id", "chunk_id", name="uq_knowledge_graph_entity_mentions_entity_chunk"),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "entity_id"],
            ["knowledge_graph_entities.kb_id", "knowledge_graph_entities.file_id", "knowledge_graph_entities.entity_id"],
            name="fk_graph_entity_mention_record_scope",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "chunk_id"],
            ["knowledge_chunks.kb_id", "knowledge_chunks.file_id", "knowledge_chunks.chunk_id"],
            name="fk_graph_entity_mention_chunk_scope",
            ondelete="CASCADE",
        ),
        Index("ix_knowledge_graph_entity_mentions_kb_id", "kb_id"),
        Index("ix_knowledge_graph_entity_mentions_file_id", "file_id"),
        Index("ix_knowledge_graph_entity_mentions_chunk_id", "chunk_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_id = Column(String(64), nullable=False)
    kb_id = Column(String(80), nullable=False)
    file_id = Column(String(64), nullable=False)
    chunk_id = Column(String(128), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now)


class KnowledgeGraphTriple(Base):
    """知识图谱三元组"""

    __tablename__ = "knowledge_graph_triples"
    __table_args__ = (
        UniqueConstraint("triple_id", name="uq_knowledge_graph_triples_triple_id"),
        UniqueConstraint("kb_id", "file_id", "triple_id", name="uq_graph_triple_scope"),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "source_entity_id"],
            ["knowledge_graph_entities.kb_id", "knowledge_graph_entities.file_id", "knowledge_graph_entities.entity_id"],
            name="fk_graph_triple_source_scope",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "target_entity_id"],
            ["knowledge_graph_entities.kb_id", "knowledge_graph_entities.file_id", "knowledge_graph_entities.entity_id"],
            name="fk_graph_triple_target_scope",
            ondelete="CASCADE",
        ),
        Index("ix_knowledge_graph_triples_kb_id", "kb_id"),
        Index("ix_knowledge_graph_triples_vector_pending", "kb_id", "vector_status", "vector_next_retry_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    triple_id = Column(String(64), nullable=False)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False)
    file_id = Column(String(64), nullable=False)
    source_entity_id = Column(String(64), nullable=False)
    target_entity_id = Column(String(64), nullable=False)
    relation_type = Column(String(256), nullable=False)
    content = Column(Text, nullable=False)
    vector_status = Column(String(16), nullable=False, default="pending")
    vector_attempt_count = Column(Integer, nullable=False, default=0)
    vector_last_error = Column(Text)
    vector_next_retry_at = Column(DateTime(timezone=True))
    vector_locked_until = Column(DateTime(timezone=True))
    vector_lock_token = Column(String(32))
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KnowledgeGraphTripleMention(Base):
    """知识图谱三元组在 chunk 中的引用"""

    __tablename__ = "knowledge_graph_triple_mentions"
    __table_args__ = (
        UniqueConstraint("triple_id", "chunk_id", name="uq_knowledge_graph_triple_mentions_triple_chunk"),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "triple_id"],
            ["knowledge_graph_triples.kb_id", "knowledge_graph_triples.file_id", "knowledge_graph_triples.triple_id"],
            name="fk_graph_triple_mention_record_scope",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["kb_id", "file_id", "chunk_id"],
            ["knowledge_chunks.kb_id", "knowledge_chunks.file_id", "knowledge_chunks.chunk_id"],
            name="fk_graph_triple_mention_chunk_scope",
            ondelete="CASCADE",
        ),
        Index("ix_knowledge_graph_triple_mentions_kb_id", "kb_id"),
        Index("ix_knowledge_graph_triple_mentions_file_id", "file_id"),
        Index("ix_knowledge_graph_triple_mentions_chunk_id", "chunk_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    triple_id = Column(String(64), nullable=False)
    kb_id = Column(String(80), nullable=False)
    file_id = Column(String(64), nullable=False)
    chunk_id = Column(String(128), nullable=False)
    text = Column(Text)
    extractor_type = Column(String(128))
    created_at = Column(DateTime(timezone=True), default=utc_now)


class EvaluationDataset(Base):
    """评估数据集模型"""

    __tablename__ = "evaluation_datasets"
    __table_args__ = (UniqueConstraint("dataset_id", name="uq_evaluation_datasets_dataset_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    dataset_id = Column(String(64), unique=True, nullable=False, index=True)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    item_count = Column(Integer, default=0)
    has_gold_chunks = Column(Boolean, default=False)
    has_gold_answers = Column(Boolean, default=False)
    build_metadata = Column(JSON_VALUE)
    created_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class EvaluationDatasetItem(Base):
    """评估数据集题目模型"""

    __tablename__ = "evaluation_dataset_items"
    __table_args__ = (
        UniqueConstraint("item_id", name="uq_evaluation_dataset_items_item_id"),
        UniqueConstraint("dataset_id", "item_index", name="uq_evaluation_dataset_items_dataset_index"),
        Index("ix_evaluation_dataset_items_dataset_index", "dataset_id", "item_index"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(String(64), unique=True, nullable=False, index=True)
    dataset_id = Column(
        String(64),
        ForeignKey("evaluation_datasets.dataset_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False, index=True)
    item_index = Column(Integer, nullable=False)
    query_text = Column(Text, nullable=False)
    gold_chunk_ids = Column(JSON_VALUE)
    gold_answer = Column(Text)
    created_at = Column(DateTime(timezone=True), default=utc_now)


class EvaluationRun(Base):
    """评估运行模型"""

    __tablename__ = "evaluation_runs"
    __table_args__ = (UniqueConstraint("run_id", name="uq_evaluation_runs_run_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    kb_id = Column(String(80), ForeignKey("knowledge_bases.kb_id", ondelete="CASCADE"), nullable=False, index=True)
    dataset_id = Column(
        String(64),
        ForeignKey("evaluation_datasets.dataset_id", ondelete="SET NULL"),
        index=True,
    )
    status = Column(String(32), default="running", index=True)
    retrieval_config = Column(JSON_VALUE)
    metrics = Column(JSON_VALUE)
    overall_score = Column(Float)
    total_items = Column(Integer, default=0)
    completed_items = Column(Integer, default=0)
    started_at = Column(DateTime(timezone=True), default=utc_now, index=True)
    completed_at = Column(DateTime(timezone=True))
    created_by = Column(String(64))


class EvaluationRunItem(Base):
    """评估逐题结果模型"""

    __tablename__ = "evaluation_run_items"
    __table_args__ = (
        UniqueConstraint("run_id", "item_index", name="uq_evaluation_run_items_run_index"),
        Index("ix_evaluation_run_items_run_index", "run_id", "item_index"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(
        String(64),
        ForeignKey("evaluation_runs.run_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    dataset_item_id = Column(
        String(64), ForeignKey("evaluation_dataset_items.item_id", ondelete="SET NULL"), index=True
    )
    item_index = Column(Integer, nullable=False)
    query_text = Column(Text, nullable=False)
    gold_chunk_ids = Column(JSON_VALUE)
    gold_answer = Column(Text)
    generated_answer = Column(Text)
    retrieved_chunks = Column(JSON_VALUE)
    metrics = Column(JSON_VALUE)
    created_at = Column(DateTime(timezone=True), default=utc_now)
