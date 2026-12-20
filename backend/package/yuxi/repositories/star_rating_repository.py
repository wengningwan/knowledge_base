"""消息星级评价数据访问层。"""

from sqlalchemy import literal_column, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.storage.postgres.models_business import MessageStarRating
from yuxi.utils.datetime_utils import utc_now_naive


class StarRatingRepository:
    """封装消息星级评价的原子 upsert 与读取。"""

    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session

    async def upsert(
        self, *, message_id: int, uid: str, stars: int, comment: str | None
    ) -> tuple[MessageStarRating, bool]:
        """同一 (message_id, uid) 原子覆盖；返回记录与是否为本次新建。

        并发语义：on_conflict_do_update 在 PG 冲突路径按行锁串行化，
        并发 N 写收敛为一行且为最后提交值，任何一方都不产生 IntegrityError。
        """
        now = utc_now_naive()
        inserted = literal_column("xmax = 0").label("inserted")
        statement = (
            pg_insert(MessageStarRating)
            .values(
                message_id=message_id,
                uid=uid,
                stars=stars,
                comment=comment,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[MessageStarRating.message_id, MessageStarRating.uid],
                set_={"stars": stars, "comment": comment, "updated_at": now},
            )
            .returning(MessageStarRating, inserted)
        )
        row = (await self.db_session.execute(statement)).one()
        return row[0], bool(row[1])

    async def get_by_message_and_uid(self, message_id: int, uid: str) -> MessageStarRating | None:
        """读取指定用户对指定消息的星级评价。"""
        result = await self.db_session.execute(
            select(MessageStarRating).where(
                MessageStarRating.message_id == message_id,
                MessageStarRating.uid == uid,
            )
        )
        return result.scalar_one_or_none()
