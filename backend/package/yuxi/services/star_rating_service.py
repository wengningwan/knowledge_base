"""消息星级评价服务层：提交、回显与 Langfuse 上报编排。"""

import asyncio

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from yuxi.services.langfuse_service import submit_star_rating_score
from yuxi.storage.postgres.models_business import (
    AUDIT_MESSAGE_TYPES,
    Conversation,
    Message,
    MessageStarRating,
)
from yuxi.repositories.star_rating_repository import StarRatingRepository
from yuxi.utils.logging_config import logger

INVALID_RATING_TARGET_DETAIL = "Message not found"
DENIED_RATING_TARGET_DETAIL = "Access denied"


async def _load_ratable_message_or_raise(*, message_id: int, db: AsyncSession) -> Message:
    """加载可评价消息：不存在、非 assistant 或 audit 类型均视同不存在。"""
    message_result = await db.execute(select(Message).filter_by(id=message_id))
    message = message_result.scalar_one_or_none()
    if (
        not message
        or message.role != "assistant"
        or (message.message_type or "") in AUDIT_MESSAGE_TYPES
    ):
        raise HTTPException(status_code=404, detail=INVALID_RATING_TARGET_DETAIL)
    return message


async def _load_ratable_conversation_or_raise(
    *, message: Message, current_uid: str, db: AsyncSession
) -> Conversation:
    """加载可评价会话：仅会话主人可评价，子会话与已删除会话拒绝。"""
    conversation_result = await db.execute(select(Conversation).filter_by(id=message.conversation_id))
    conversation = conversation_result.scalar_one_or_none()
    if (
        not conversation
        or conversation.uid != str(current_uid)
        or conversation.status in ("subagent", "deleted")
    ):
        raise HTTPException(status_code=403, detail=DENIED_RATING_TARGET_DETAIL)
    return conversation


def _serialize_star_rating(rating: MessageStarRating, *, updated: bool) -> dict:
    """序列化提交/回显响应。"""
    return {
        "id": rating.id,
        "message_id": rating.message_id,
        "stars": rating.stars,
        "comment": rating.comment,
        "updated": updated,
        "updated_at": rating.updated_at.isoformat() if rating.updated_at else None,
        "created_at": rating.created_at.isoformat() if rating.created_at else None,
    }


async def submit_star_rating_view(
    *,
    message_id: int,
    stars: int,
    comment: str | None,
    db: AsyncSession,
    current_uid: str,
) -> dict:
    """提交或覆盖星级评价；成功后异步上报 Langfuse，失败不阻塞本地落库。"""
    try:
        message = await _load_ratable_message_or_raise(message_id=message_id, db=db)
        conversation = await _load_ratable_conversation_or_raise(
            message=message, current_uid=current_uid, db=db
        )

        rating, updated = await StarRatingRepository(db).upsert(
            message_id=message_id,
            uid=str(current_uid),
            stars=stars,
            comment=comment,
        )
        await db.commit()
        await db.refresh(rating)

        trace_id = (message.extra_metadata or {}).get("langfuse_trace_id")
        if trace_id:
            # create_score 内部同步调用 client.flush() 发起阻塞网络请求，
            # 放到线程池执行避免阻塞事件循环；本地评分已落库，上传失败不影响主流程。
            await asyncio.to_thread(
                submit_star_rating_score,
                trace_id=trace_id,
                rating_id=rating.id,
                message_id=rating.message_id,
                conversation_id=conversation.id,
                uid=str(current_uid),
                stars=stars,
                comment=comment,
            )

        logger.info(
            f"User {current_uid} submitted {stars}-star rating for message {message_id} "
            f"(updated={updated})"
        )
        return _serialize_star_rating(rating, updated=updated)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error submitting star rating: {e}")
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to submit star rating: {str(e)}")


async def get_star_rating_view(
    *,
    message_id: int,
    db: AsyncSession,
    current_uid: str,
) -> dict:
    """读取当前用户对指定消息的星级评价。"""
    try:
        rating = await StarRatingRepository(db).get_by_message_and_uid(
            message_id=message_id, uid=str(current_uid)
        )
        if not rating:
            return {"has_rating": False, "rating": None}
        return {"has_rating": True, "rating": _serialize_star_rating(rating, updated=False)}
    except Exception as e:
        logger.exception(f"Error getting star rating: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get star rating: {str(e)}")
