"""图谱用量归档：分块或图谱数据被删除、重置之前，把块级抽取用量与累计的向量化用量转入各文件行的 graph_history。

归档分两步：先读取并算出每个文件的条目（只读，在任何数据被删除之前），再把条目写入历史。写入与删除或重置分块
在同一个事务里提交：删除失败或被取消时历史里不会多出条目，重试时块级用量还在、向量化键没有动，也不会重复计入。
调用方已经持有文件操作锁或知识库级维护锁，图谱构建拿不到这两把锁，读取与提交之间不会有用量写入。
读取或算不出条目时只记日志，删除照常进行。
"""

from yuxi.repositories.knowledge_chunk_repository import KnowledgeChunkRepository
from yuxi.repositories.knowledge_file_repository import KnowledgeFileRepository
from yuxi.repositories.knowledge_graph_repository import KnowledgeGraphRepository
from yuxi.services.model_usage import graph_history_entry, graph_usage_summary
from yuxi.storage.postgres.manager import pg_manager
from yuxi.utils import logger


async def plan_graph_archive(kb_id: str, *, file_id: str | None = None, archive_extraction: bool) -> dict[str, dict]:
    """读取即将被删除或重置的图谱用量，返回“文件编号到归档条目”；没有可归档内容的文件不在结果里。

    file_id 为空是整库范围。archive_extraction 为真表示块级抽取用量也将不复存在（分块被删除，或抽取结果被清除），
    为假表示只重建向量，块级用量留在原处。
    """
    chunk_repo, graph_repo = KnowledgeChunkRepository(), KnowledgeGraphRepository()
    try:
        if file_id is None:
            chunks_by_file: dict[str, list[dict]] = {}
            for row in await chunk_repo.list_graph_usage_by_kb_id(kb_id):
                chunks_by_file.setdefault(str(row["file_id"]), []).append(row)
            counts_by_file: dict[str, dict] = await graph_repo.count_vector_statuses_by_file(kb_id)
            file_ids = sorted(set(chunks_by_file) | set(counts_by_file))
            records = await KnowledgeFileRepository().list_by_file_ids(file_ids) if file_ids else []
            stored = {row.file_id: row.model_usage for row in records}
        else:
            chunks_by_file = {file_id: await chunk_repo.list_graph_usage_by_file_id(file_id)}
            counts_by_file = {file_id: await graph_repo.count_vector_statuses_by_kb_id(kb_id, file_id=file_id)}
            record = await KnowledgeFileRepository().get_by_file_id(file_id, kb_id=kb_id)
            stored = {file_id: record.model_usage if record is not None else None}
    except Exception as exc:
        logger.error(
            f"[model_usage] kb_id={kb_id} file_id={file_id} stage=graph archive_read_failed error={type(exc).__name__}"
        )
        return {}
    entries = {}
    for owner in sorted(set(chunks_by_file) | set(counts_by_file)):
        usage = stored.get(owner)
        try:
            entry = graph_history_entry(
                graph_usage_summary(chunks_by_file.get(owner) or []),
                counts_by_file.get(owner) or {},
                usage.get("graph_vector") if isinstance(usage, dict) else None,
                archive_extraction=archive_extraction,
            )
        except Exception as exc:
            logger.error(f"[model_usage] file_id={owner} stage=graph archive_entry_failed error={type(exc).__name__}")
            continue
        if entry:
            entries[owner] = entry
    return entries


async def commit_graph_archive(session, kb_id: str, entries: dict[str, dict]) -> None:
    """在删除或重置分块的同一事务里，把条目追加到各文件行的 graph_history，并移除已归档的向量化键。"""
    repo = KnowledgeFileRepository()
    for file_id, entry in entries.items():
        patch = {
            # 用量列可能还是空的（旧文档，或解析发布时用量构造失败）：没有历史就从空列表开始。
            "graph_history": lambda current, entry=entry: [
                *(
                    current.get("graph_history")
                    if isinstance(current, dict) and isinstance(current.get("graph_history"), list)
                    else []
                ),
                entry,
            ],
        }
        if "graph_vector" in entry:
            patch["graph_vector"] = None
        merged = await repo.merge_model_usage_in_session(session, kb_id=kb_id, file_id=file_id, patch=patch)
        if not merged:
            logger.error(
                f"[model_usage] file_id={file_id} stage=graph archive_not_written "
                f"extraction_calls={(entry.get('graph_extraction') or {}).get('calls')} "
                f"vector_calls={(entry.get('graph_vector') or {}).get('calls')}"
            )


async def delete_file_chunks(kb_id: str, file_id: str, entries: dict[str, dict]) -> None:
    """归档条目与“移除分块事实”在同一事务里提交；任一步失败都不生效，重试时块级用量还在，会重新归档。"""
    async with pg_manager.get_async_session_context() as session:
        await commit_graph_archive(session, kb_id, entries)
        await KnowledgeChunkRepository.delete_by_file_id_in_session(session, file_id)
