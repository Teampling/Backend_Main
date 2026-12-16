from __future__ import annotations

from datetime import datetime, timedelta, timezone
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from app.modules.notice.models import NoticeReceipt
from app.modules.notice.schemas import NoticeOut
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.notice.models import Notice
from app.modules.notice.repository import NoticeRepository
from app.modules.notice.schemas import NoticeCreateIn, NoticeUpdateIn
from app.modules.notification.events import NotificationEvents
from app.modules.notification.activity import emit
from app.modules.project.repository import ProjectRepository


class NoticeService:
    def __init__(self, session: AsyncSession, repository: NoticeRepository, project_repository: ProjectRepository):
        self.session = session
        self.repository = repository
        self.project_repository = project_repository

    async def get(self, notice_id: UUID, *, include_deleted: bool = False, lock: bool = False) -> Notice:
        notice = await self.repository.get_by_id(notice_id, include_deleted=include_deleted, lock=lock)
        if not notice:
            raise AppError.not_found("해당 공지")
        return notice

    async def list(
            self,
            *,
            keyword: str | None = None,
            project_id: UUID | None = None,
            page: int = 1,
            size: int = 50,
            include_deleted: bool = False,
    ) -> dict:
        offset = (page - 1) * size
        items = await self.repository.list(
            keyword=keyword,
            project_id=project_id,
            offset=offset,
            limit=size,
            include_deleted=include_deleted
        )
        total = await self.repository.count(
            keyword=keyword,
            project_id=project_id,
            include_deleted=include_deleted
        )

        return {
            "items": items,
            "total": total,
            "page": page,
            "size": size,
        }

    async def create(self, data: NoticeCreateIn, *, actor_id: UUID) -> Notice:
        notice = Notice(
            project_id=data.project_id,
            title=data.title,
            detail=data.detail,
            pinned=data.pinned,
            requires_ack=data.requires_ack,
        )
        try:
            saved = await self.repository.save(notice)
            recipient_ids = await self.project_repository.get_member_ids(saved.project_id, include_leader=True)
            NotificationEvents.notice_created(
                self.session,
                notice_id=saved.id,
                project_id=saved.project_id,
                title=saved.title,
                detail=saved.detail,
                recipient_ids=[member_id for member_id in recipient_ids if member_id != actor_id],
            )
            await self.session.commit()
            await self.session.refresh(saved)
            return saved
        except Exception:
            await self.session.rollback()
            raise

    async def update(self, target_notice_id: UUID, data: NoticeUpdateIn, *, actor_id: UUID) -> Notice:
        notice = await self.get(target_notice_id, lock=True)
        changed = {k: v for k, v in data.model_dump(exclude_none=True).items() if getattr(notice, k) != v}
        if not changed:
            return notice
        try:
            content_changed = bool(changed.keys() - {"pinned"})
            if content_changed:
                notice.content_revision += 1
                await self.session.execute(delete(NoticeReceipt).where(NoticeReceipt.notice_id == notice.id))
            for key, value in changed.items():
                setattr(notice, key, value)
            notice.updated_at = datetime.now(timezone.utc)
            updated = await self.repository.save(notice)
            if content_changed:
                recipient_ids = await self.project_repository.get_member_ids(notice.project_id, include_leader=True)
                NotificationEvents.notice_updated(
                    self.session,
                    notice_id=notice.id,
                    project_id=notice.project_id,
                    title=notice.title,
                    detail=notice.detail,
                    recipient_ids=[member_id for member_id in recipient_ids if member_id != actor_id],
                )
            await self.session.commit()
            await self.session.refresh(updated)
            return updated
        except Exception:
            await self.session.rollback()
            raise

    async def delete(self, target_notice_id: UUID, *, hard: bool = False) -> None:
        notice = await self.get(target_notice_id, include_deleted=True)

        try:
            if hard:
                if not notice.is_deleted:
                    raise AppError.bad_request("삭제되지 않은 공지입니다.")
                await self.repository.hard_delete(notice)
            else:
                if notice.is_deleted:
                    raise AppError.bad_request("이미 삭제된 공지입니다.")
                await self.repository.soft_delete(notice)
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    async def restore(self, target_notice_id: UUID) -> Notice:
        notice = await self.get(target_notice_id, include_deleted=True)

        if not notice.is_deleted:
            raise AppError.bad_request("삭제되지 않은 공지는 복구할 수 없습니다.")

        notice.is_deleted = False
        notice.deleted_at = None

        try:
            restored = await self.repository.save(notice)
            await self.session.commit()
            await self.session.refresh(restored)
            return restored
        except Exception:
            await self.session.rollback()
            raise
    async def present(self, notices: list[Notice], member_id: UUID) -> list[NoticeOut]:
        ids = [n.id for n in notices if n.requires_ack]
        receipts = {}
        if ids:
            rows = await self.session.execute(
                select(NoticeReceipt.notice_id, Notice.content_revision)
                .join(Notice, Notice.id == NoticeReceipt.notice_id)
                .where(NoticeReceipt.member_id == member_id, NoticeReceipt.notice_id.in_(ids))
            )
            receipts = dict(rows.all())
        return [
            NoticeOut.model_validate(n, update={"acknowledged": receipts.get(n.id) == n.content_revision})
            for n in notices
        ]

    async def lock_project_notice(self, project_id: UUID, notice_id: UUID) -> Notice:
        notice = await self.get(notice_id, lock=True)
        if notice.project_id != project_id:
            raise AppError.not_found("해당 공지")
        return notice

    async def acknowledge(self, project_id: UUID, notice_id: UUID, member_id: UUID, content_revision: int):
        notice = await self.lock_project_notice(project_id, notice_id)
        if content_revision != notice.content_revision:
            raise AppError(409, "NOTICE_CHANGED", "공지 내용이 바뀌었습니다. 다시 확인해 주세요.")
        if not notice.requires_ack:
            raise AppError.bad_request("확인이 필요한 공지가 아닙니다.")
        await self.session.execute(insert(NoticeReceipt).values(
            notice_id=notice_id, member_id=member_id, acknowledged_at=datetime.now(timezone.utc)
        ).on_conflict_do_nothing())
        result = NoticeOut.model_validate(notice, update={"acknowledged": True})
        await self.session.commit()
        return result

    async def remind(self, project_id: UUID, notice_id: UUID, leader_id: UUID) -> int:
        notice = await self.lock_project_notice(project_id, notice_id)
        if not notice.requires_ack:
            raise AppError.bad_request("확인이 필요한 공지가 아닙니다.")
        now = datetime.now(timezone.utc)
        if notice.reminded_at and now < notice.reminded_at + timedelta(minutes=10):
            raise AppError(429, "NOTICE_COOLDOWN", "다시 알리기는 10분에 한 번 가능합니다.")
        seen = set(await self.session.scalars(select(NoticeReceipt.member_id).where(
            NoticeReceipt.notice_id == notice_id
        )))
        recipients = set(await self.project_repository.get_member_ids(project_id, include_leader=False)) - seen - {leader_id}
        if recipients:
            # A reminder must not invalidate the content version the reader is viewing.
            await self.session.execute(Notice.__table__.update().where(Notice.id == notice_id).values(
                reminded_at=now, updated_at=Notice.updated_at
            ))
            await emit(self.session, "notice_reminder", target_id=notice_id, project_id=project_id,
                       actor_id=leader_id, title=notice.title, recipients=recipients,
                       detail="공지 내용을 읽고 확인을 눌러 주세요.")
        await self.session.commit()
        return len(recipients)