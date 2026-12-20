"""Dashboard 统计与监控业务用例服务。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from yuxi.repositories.conversation_repository import ConversationRepository
from yuxi.repositories.dashboard_repository import DashboardRepository
from yuxi.storage.minio.client import normalize_public_minio_url
from yuxi.utils.datetime_utils import format_utc_datetime, shanghai_now, utc_isoformat

STAR_LIST_WINDOW = 5000
EXPORT_MAX_RECORDS = 5000
KB_TOOL_NAMES = {"query_kb", "read_paper_experiments", "open_kb_document", "find_kb_document"}
WEB_TOOL_KEYWORDS = ("web_search", "tavily_search", "doubao_search")
MAX_CHUNKS_PER_RECORD = 10
MAX_CHUNK_CHARS = 2000
LIST_CONTENT_CHARS = 2000

EXPORT_EXCEED_LIMIT_DETAIL = (
    f"筛选结果超过 {EXPORT_MAX_RECORDS} 条，请缩小筛选范围后重试"
)


class DashboardService:
    """封装 Dashboard 统计读模型、会话查询、反馈列表与时间序列分析。"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = DashboardRepository(db)
        self.conv_repo = ConversationRepository(db)

    async def get_basic_stats(self) -> dict[str, Any]:
        """读取基础统计指标（会话数、消息数、用户数、满意度）。"""
        return await self.repo.get_basic_stats()

    async def get_user_activity_stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        """统计用户总量与活跃趋势。"""
        return await self.repo.get_user_activity_stats(now=now)

    async def get_tool_call_stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        """统计工具调用总量、成功率与分布。"""
        return await self.repo.get_tool_call_stats(now=now)

    async def get_agent_analytics(self) -> dict[str, Any]:
        """汇总智能体对话、满意度与工具使用情况。"""
        return await self.repo.get_agent_analytics()

    async def get_feedbacks(self, *, rating: str | None = None, agent_id: str | None = None) -> list[dict[str, Any]]:
        """按可选评分和智能体过滤并装配用户反馈列表。"""
        rows = await self.repo.list_feedbacks(rating=rating, agent_id=agent_id)
        return [
            {
                "id": feedback.id,
                "message_id": feedback.message_id,
                "uid": feedback.uid,
                "username": user.username if user else None,
                "avatar": normalize_public_minio_url(user.avatar) if user else None,
                "rating": feedback.rating,
                "reason": feedback.reason,
                "created_at": format_utc_datetime(feedback.created_at) or "",
                "message_content": message.content if message else "",
                "conversation_title": conversation.title if conversation else None,
                "agent_id": conversation.agent_id if conversation else "",
            }
            for feedback, message, conversation, user in rows
        ]

    async def get_star_ratings(self, *, stars: int | None = None) -> dict[str, Any]:
        """按可选星级装配评价列表（问/答对照与时间窗口信息）。"""
        rows = await self.repo.list_star_ratings(stars=stars, limit=STAR_LIST_WINDOW + 1)
        truncated = len(rows) > STAR_LIST_WINDOW
        rows = rows[:STAR_LIST_WINDOW]

        questions = await self.repo.find_questions_for_rated_messages(
            [rating.message_id for rating, _, _, _ in rows]
        )
        items = []
        star_values: list[int] = []
        for rating, message, conversation, user in rows:
            star_values.append(rating.stars)
            content = message.content or ""
            items.append(
                {
                    "id": rating.id,
                    "message_id": rating.message_id,
                    "uid": rating.uid,
                    "username": user.username if user else None,
                    "avatar": normalize_public_minio_url(user.avatar) if user else None,
                    "stars": rating.stars,
                    "comment": rating.comment,
                    "created_at": format_utc_datetime(rating.created_at) or "",
                    "updated_at": format_utc_datetime(rating.updated_at) or "",
                    "question": questions.get(rating.message_id),
                    "message_content": content[:LIST_CONTENT_CHARS],
                    "conversation_title": conversation.title if conversation else None,
                    "agent_id": conversation.agent_id if conversation else "",
                }
            )
        avg_stars = round(sum(star_values) / len(star_values), 2) if star_values else None
        return {"items": items, "truncated": truncated, "avg_stars": avg_stars}

    async def get_star_rating_stats(self) -> dict[str, Any]:
        """统计星级评价总数与平均星级（全量口径）。"""
        return await self.repo.get_star_rating_stats()

    async def export_star_ratings(self, *, stars: int | None = None) -> dict[str, Any]:
        """按筛选导出星级评价 JSON（含检索依据），超出上限时显式失败。"""
        rows = await self.repo.list_star_ratings(stars=stars, limit=EXPORT_MAX_RECORDS + 1)
        if len(rows) > EXPORT_MAX_RECORDS:
            raise HTTPException(status_code=400, detail=EXPORT_EXCEED_LIMIT_DETAIL)

        questions = await self.repo.find_questions_for_rated_messages(
            [rating.message_id for rating, _, _, _ in rows]
        )
        rated_message_ids = [rating.message_id for rating, _, _, _ in rows]
        rated_run_ids = [message.run_id for _, message, _, _ in rows if message.run_id]
        tool_call_rows = await self.repo.list_tool_calls_for_rated_messages(
            rated_message_ids=rated_message_ids, rated_run_ids=rated_run_ids
        )
        kb_id_names = dict(await self.repo.list_knowledge_base_id_names())
        # Run → 被评消息映射：ToolCall 挂在轮次中间行，证据按 Run 归属被打星消息
        run_to_rated: dict[str, int] = {}
        for rating, message, _, _ in rows:
            if message.run_id:
                run_to_rated.setdefault(message.run_id, rating.message_id)
        evidence_by_message = self._group_evidence_by_message(
            tool_call_rows, kb_id_names, run_to_rated
        )

        records = []
        for rating, message, conversation, user in rows:
            retrieved_context, web_sources = evidence_by_message.get(rating.message_id, ([], []))
            records.append(
                {
                    "record_id": f"sr_{rating.id}",
                    "message_id": rating.message_id,
                    "conversation_id": conversation.id if conversation else None,
                    "conversation_title": conversation.title if conversation else None,
                    "agent_id": conversation.agent_id if conversation else "",
                    "user": {"uid": rating.uid, "username": user.username if user else None},
                    "question": questions.get(rating.message_id),
                    "answer": message.content or "",
                    "stars": rating.stars,
                    "comment": rating.comment,
                    "created_at": format_utc_datetime(rating.created_at),
                    "updated_at": format_utc_datetime(rating.updated_at),
                    "retrieved_context": retrieved_context,
                    "web_sources": web_sources,
                }
            )

        export_info = {
            "exported_at": utc_isoformat(),
            "total_count": len(records),
            "filter": {"stars": stars},
            "version": "1.0",
        }
        filename = f"feedback_export_{shanghai_now().strftime('%Y%m%d_%H%M%S')}.json"
        body = json.dumps(
            {"export_info": export_info, "records": records},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        return {"filename": filename, "body": body}

    def _group_evidence_by_message(
        self,
        tool_call_rows: list[tuple[Any, str | None]],
        kb_id_names: dict[str, str],
        run_to_rated: dict[str, int],
    ) -> dict[int, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
        """把整轮工具调用解析归类回各被打星消息的检索依据。

        ToolCall 挂在发起调用的 AI 行（常规为 model_audit 行），归属规则：
        所在消息的 Run 内存在被评消息时归属该消息，否则回退到所在消息自身
        （仅当该消息正是被评消息时才生效）。口径对齐前端
        extractSourcesFromConversation：kb chunks 去重排序取 top10 并截断，
        web sources 按 url 去重。
        """
        rated_id_set = set(run_to_rated.values())
        evidence: dict[int, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
        for tool_call, run_id in tool_call_rows:
            target = run_to_rated.get(run_id) if run_id else None
            if target is None:
                target = tool_call.message_id if tool_call.message_id in rated_id_set else None
            if target is None:
                continue
            parsed = self._parse_tool_output(tool_call.tool_output)
            if parsed is None:
                continue
            tool_name = tool_call.tool_name or ""
            lower_name = tool_name.lower()
            chunks, web_sources = evidence.setdefault(target, ([], []))
            if any(keyword in lower_name for keyword in WEB_TOOL_KEYWORDS):
                self._collect_web_sources(parsed, tool_name, web_sources)
            elif tool_name in KB_TOOL_NAMES or tool_name in kb_id_names.values():
                kb_name = kb_id_names.get(tool_name, tool_name)
                self._collect_kb_chunks_common_tool(parsed, tool_name, kb_name, kb_id_names, chunks)
            else:
                self._collect_kb_chunks_wrapped(parsed, tool_name, chunks)
        result: dict[int, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
        for message_id, (chunks, web_sources) in evidence.items():
            chunks.sort(
                key=lambda item: item["score"] if item["score"] is not None else float("-inf"),
                reverse=True,
            )
            selected = chunks[:MAX_CHUNKS_PER_RECORD]
            for item in selected:
                item["content"] = item["content"][:MAX_CHUNK_CHARS]
                del item["dedup_key"]
            result[message_id] = (selected, web_sources)
        return result

    @staticmethod
    def _parse_tool_output(raw: Any) -> Any:
        """解析工具输出 JSON 文本；已为对象/数组时透传，失败返回 None。"""
        if isinstance(raw, (dict, list)):
            return raw
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                return None
        return None

    def _collect_web_sources(
        self, parsed: Any, tool_name: str, web_sources: list[dict[str, Any]]
    ) -> None:
        """从网络搜索工具输出提取来源，url 全局去重。"""
        results = parsed.get("results") if isinstance(parsed, dict) else None
        if not isinstance(results, list):
            return
        seen_urls = {item.get("url") for item in web_sources}
        for item in results:
            if not isinstance(item, dict):
                continue
            title = item.get("title").strip() if isinstance(item.get("title"), str) else ""
            url = item.get("url").strip() if isinstance(item.get("url"), str) else ""
            if not title or not url or url in seen_urls:
                continue
            seen_urls.add(url)
            web_sources.append(
                {
                    "tool_name": tool_name,
                    "title": title,
                    "url": url,
                    "score": item.get("score") if isinstance(item.get("score"), (int, float)) else None,
                    "content": item.get("content") if isinstance(item.get("content"), str) else "",
                    "published_date": item.get("published_date") if isinstance(item.get("published_date"), str) else "",
                }
            )

    def _collect_kb_chunks_common_tool(
        self,
        parsed: Any,
        tool_name: str,
        kb_name: str,
        kb_id_names: dict[str, str],
        chunks: list[dict[str, Any]],
    ) -> None:
        """提取通用知识库工具输出的检索片段（results/windows/单文档三形态）。"""
        if isinstance(parsed, list):
            for chunk in parsed:
                self._append_kb_chunk(chunk, tool_name, kb_name, "", "", chunks)
            return
        if not isinstance(parsed, dict):
            return
        parsed_kb_id = str(parsed.get("kb_id") or "")
        parsed_file_id = str(parsed.get("file_id") or "")
        resolved_kb_name = kb_id_names.get(parsed_kb_id, kb_name)
        results = parsed.get("results")
        if isinstance(results, list):
            for chunk in results:
                self._append_kb_chunk(chunk, tool_name, resolved_kb_name, parsed_kb_id, parsed_file_id, chunks)
            return
        windows = parsed.get("windows")
        if isinstance(windows, list):
            for window in windows:
                if isinstance(window, dict):
                    wrapped = {"content": window.get("content"), "metadata": window}
                    self._append_kb_chunk(wrapped, tool_name, resolved_kb_name, parsed_kb_id, parsed_file_id, chunks)
            return
        if parsed.get("content"):
            self._append_kb_chunk(parsed, tool_name, resolved_kb_name, parsed_kb_id, parsed_file_id, chunks)

    def _collect_kb_chunks_wrapped(
        self, parsed: Any, tool_name: str, chunks: list[dict[str, Any]]
    ) -> None:
        """提取 Milvus/Dify 直查工具输出的检索片段（数组或 data.chunks 包装）。"""
        if isinstance(parsed, list):
            for chunk in parsed:
                self._append_kb_chunk(chunk, tool_name, tool_name, "", "", chunks)
            return
        if isinstance(parsed, dict):
            wrapped = parsed.get("data")
            if isinstance(wrapped, dict) and isinstance(wrapped.get("chunks"), list):
                for chunk in wrapped["chunks"]:
                    self._append_kb_chunk(chunk, tool_name, tool_name, "", "", chunks)

    def _append_kb_chunk(
        self,
        chunk: Any,
        tool_name: str,
        kb_name: str,
        kb_id_outer: str,
        file_id_outer: str,
        chunks: list[dict[str, Any]],
    ) -> None:
        """按前端优先级链归一化片段并去重（kb_id::file_id::chunk_id）。"""
        if not isinstance(chunk, dict):
            return
        content = chunk.get("content")
        if not isinstance(content, str) or not content.strip():
            return
        metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
        kb_id = str(chunk.get("kb_id") or metadata.get("kb_id") or kb_id_outer or "")
        file_id = str(chunk.get("file_id") or metadata.get("file_id") or file_id_outer or "")
        chunk_id = str(chunk.get("id") or metadata.get("chunk_id") or content)
        dedup_key = f"{kb_id or kb_name or tool_name}::{file_id}::{chunk_id}"
        if any(item["dedup_key"] == dedup_key for item in chunks):
            return
        score = chunk.get("score")
        chunks.append(
            {
                "dedup_key": dedup_key,
                "kb_name": kb_name or kb_id or tool_name,
                "kb_id": kb_id,
                "file_id": file_id,
                "chunk_id": chunk_id,
                "score": score if isinstance(score, (int, float)) else None,
                "content": content.strip(),
            }
        )

    async def get_call_timeseries(self, *, metric_type: str, time_range: str = "14days") -> dict[str, Any]:
        """查询调用分析时间序列。"""
        return await self.repo.get_call_timeseries(
            metric_type=metric_type,
            time_range=time_range,
        )

    async def get_thread_analytics(
        self,
        *,
        time_range: str = "30days",
        agent_id: str | None = None,
        include_subagents: bool = False,
    ) -> dict[str, Any]:
        """汇总会话（Thread）多维分析统计。"""
        return await self.repo.get_thread_analytics(
            time_range=time_range,
            agent_id=agent_id,
            include_subagents=include_subagents,
        )

    async def get_conversation_filter_options(self) -> dict[str, list[dict[str, Any]]]:
        """读取会话审计用户与 Agent 筛选项。"""
        return await self.repo.get_conversation_filter_options()

    async def list_conversations(
        self,
        *,
        uid: str | None = None,
        agent_id: str | None = None,
        status: str = "all",
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """分页查询并组装 Dashboard 对话列表。"""
        return await self.repo.list_conversations(
            uid=uid,
            agent_id=agent_id,
            status=status,
            search=search,
            limit=limit,
            offset=offset,
        )

    async def get_conversation_detail(self, thread_id: str) -> dict[str, Any] | None:
        """获取指定会话完整消息流水与统计。"""
        conversation = await self.conv_repo.get_conversation_by_thread_id(thread_id)
        if not conversation:
            return None

        messages = await self.conv_repo.get_messages(conversation.id)
        stats = await self.conv_repo.get_stats(conversation.id)
        audit_metadata = await self.repo.get_conversation_audit_metadata(conversation)
        message_list = []
        for message in messages:
            message_data = {
                "id": message.id,
                "role": message.role,
                "content": message.content,
                "message_type": message.message_type,
                "created_at": format_utc_datetime(message.created_at) or "",
                "token_count": message.token_count,
            }
            if message.tool_calls:
                message_data["tool_calls"] = [
                    {
                        "id": tool_call.id,
                        "tool_name": tool_call.tool_name,
                        "tool_input": tool_call.tool_input,
                        "tool_output": tool_call.tool_output,
                        "status": tool_call.status,
                        "error_message": tool_call.error_message,
                    }
                    for tool_call in message.tool_calls
                ]
            message_list.append(message_data)

        return {
            "thread_id": conversation.thread_id,
            "uid": conversation.uid,
            "username": audit_metadata["username"],
            "user_avatar": audit_metadata["user_avatar"],
            "user_deleted": audit_metadata["user_deleted"],
            "agent_id": conversation.agent_id,
            "agent_name": audit_metadata["agent_name"],
            "agent_avatar": audit_metadata["agent_avatar"],
            "agent_deleted": audit_metadata["agent_deleted"],
            "title": conversation.title,
            "status": conversation.status,
            "is_pinned": bool(conversation.is_pinned),
            "message_count": stats.message_count if stats else len(message_list),
            "created_at": format_utc_datetime(conversation.created_at) or "",
            "updated_at": format_utc_datetime(conversation.updated_at) or "",
            **await self.repo.get_conversation_token_usage(conversation.id),
            "messages": message_list,
        }
