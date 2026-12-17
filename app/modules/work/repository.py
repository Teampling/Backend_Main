from datetime import datetime, time, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, delete, func, or_, true, tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from app.core.exceptions import AppError
from app.modules.chat.models import ChatRoom, ChatMessage, ChatRoomMember
from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectMember
from app.modules.revisions.models import pending_required
from app.modules.work.models import Work, WorkAssignee, WorkAttachment, WorkEvent
from app.modules.work.schemas import WorkFileOut
from app.shared.enums import ChatRoomType, WorkState


KST = ZoneInfo("Asia/Seoul")


class WorkRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def participants(self, project_id: UUID) -> set[UUID]:
        members = select(ProjectMember.member_id).where(ProjectMember.project_id == project_id)
        leader = select(Project.leader_id).where(Project.id == project_id)
        query = select(Member.id).where(Member.id.in_(members.union(leader)), Member.is_deleted.is_(False))
        return set(await self.session.scalars(query))

    async def from_message(self, project_id: UUID, message_id: UUID, actor_id: UUID) -> Work | None:
        # Serialize concurrent conversions without copying any message text.
        room_id = await self.session.scalar(
            select(ChatMessage.chat_room_id).join(ChatRoom, ChatRoom.id == ChatMessage.chat_room_id)
            .where(ChatMessage.id == message_id, ChatMessage.is_deleted.is_(False),
                   ChatRoom.type == ChatRoomType.GROUP, ChatRoom.project_id == project_id,
                   ChatRoom.is_deleted.is_(False)).with_for_update(of=ChatMessage)
        )
        if not room_id:
            raise AppError.not_found("메시지")
        readers = set(await self.session.scalars(select(ChatRoomMember.member_id).where(
            ChatRoomMember.chat_room_id == room_id
        ).with_for_update(read=True)))
        if actor_id not in readers or not (await self.participants(project_id)) <= readers:
            raise AppError.not_found("메시지")
        existing = await self.session.scalar(select(Work).where(
            Work.project_id == project_id, Work.source_message_id == message_id
        ).with_for_update())
        if existing and existing.is_deleted:
            raise AppError(409, "WORK_DELETED", "휴지통에 있는 작업이에요.")
        return existing

    async def set_assignees(self, work_id: UUID, member_ids: list[UUID]) -> None:
        """작업 담당자를 전달된 목록으로 교체한다 (기존 전부 삭제 후 삽입)."""
        await self.session.execute(delete(WorkAssignee).where(WorkAssignee.work_id == work_id))
        for member_id in dict.fromkeys(member_ids):
            self.session.add(WorkAssignee(work_id=work_id, member_id=member_id))

    async def get_assignee_ids(self, work_id: UUID) -> list[UUID]:
        stmt = select(WorkAssignee.member_id).where(WorkAssignee.work_id == work_id, WorkAssignee.is_deleted.is_(False))
        result = await self.session.execute(stmt)
        return [row[0] for row in result.fetchall()]

    async def get_by_id(
        self, work_id: UUID, *, project_id: UUID, include_deleted: bool = False, lock: bool = False,
    ) -> Work | None:
        query = select(Work).where(Work.id == work_id, Work.project_id == project_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        if not include_deleted:
            query = query.where(Work.is_deleted == False)
        return await self.session.scalar(query)

    async def page(
        self, *, keyword, author_id, project_id, states, offset, limit, include_deleted,
        viewer_id, relation, due_after, due_before,
    ):
        filters = []
        if viewer_id:
            membership = select(ProjectMember.member_id).where(
                ProjectMember.project_id == Project.id, ProjectMember.member_id == viewer_id
            ).exists()
            filters.append(Work.project_id.in_(select(Project.id).where(
                Project.is_deleted.is_(False), or_(Project.leader_id == viewer_id, membership)
            )))
            authored = Work.author_id == viewer_id
            assigned = select(WorkAssignee.member_id).where(
                WorkAssignee.work_id == Work.id, WorkAssignee.member_id == viewer_id,
                WorkAssignee.is_deleted.is_(False),
            ).exists()
            pending_review = (Work.reviewer_id == viewer_id) & (Work.review_status == "requested")
            filters.append({
                "authored": authored,
                "assigned": assigned,
                "all": or_(authored, assigned, pending_review),
            }[relation])
        if keyword:
            filters.append(or_(Work.title.icontains(keyword, autoescape=True),
                               Work.detail.icontains(keyword, autoescape=True)))
        if author_id:
            filters.append(Work.author_id == author_id)
        if project_id:
            filters.append(Work.project_id == project_id)
        if states:
            filters.append(Work.state.in_(states))
        if due_after:
            filters.append(Work.end_date >= datetime.combine(due_after, time.min, KST))
        if due_before:
            filters.append(Work.end_date <= datetime.combine(due_before, time.max, KST))
        if not include_deleted:
            filters.append(Work.is_deleted.is_(False))
        stmt = select(Work).where(*filters).order_by(Work.created_at.desc(), Work.id.desc())
        items = (await self.session.scalars(stmt.offset(offset).limit(limit))).all()
        total = await self.session.scalar(select(func.count()).select_from(Work).where(*filters))
        return items, total

    async def get_stats_by_project(self, project_id: UUID) -> dict[str, int]:
        stmt = (
            select(Work.state, func.count(Work.id))
            .where(Work.project_id == project_id)
            .where(Work.is_deleted == False)
            .group_by(Work.state)
        )
        results = await self.session.execute(stmt)
        stats = {state.value: count for state, count in results.all()}
        
        # 모든 상태에 대해 기본값 0 설정
        for state in WorkState:
            if state.value not in stats:
                stats[state.value] = 0
                
        return stats

    async def save(self, work: Work) -> Work:
        self.session.add(work)
        await self.session.flush()
        await self.session.refresh(work)
        return work

    async def soft_delete(self, work: Work) -> Work:
        work.is_deleted = True
        work.deleted_at = datetime.now(timezone.utc)

        await self.session.flush()
        await self.session.refresh(work)
        return work

    async def hard_delete(self, work: Work) -> None:
        # The relationship only cascades visible assignment links.
        await self.session.execute(delete(WorkAssignee).where(
            WorkAssignee.work_id == work.id, WorkAssignee.is_deleted.is_(True)
        ))
        await self.session.delete(work)
        await self.session.flush()

    async def files(self, project_id: UUID, page: int, size: int) -> list[WorkFileOut]:
        attachment = aliased(WorkEvent)
        request = aliased(WorkEvent)
        decision = aliased(WorkEvent)
        latest_request = (
            select(request.id, request.attachment_id, request.version, request.reviewer_id, request.created_at)
            .where(request.work_id == Work.id, request.kind == "request")
            .order_by(request.created_at.desc(), request.id.desc())
            .limit(1)
            .correlate(Work)
            .lateral()
        )
        bound_version = (
            select(request.version)
            .where(request.work_id == attachment.work_id, request.kind == "request",
                   request.attachment_id == attachment.attachment_id)
            .order_by(request.created_at.desc(), request.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        # The workflow locks the work and accepts decisions only for the current request.
        latest_decision = (
            select(decision.kind)
            .where(decision.work_id == Work.id, col(decision.kind).in_(("approve", "changes")),
                   decision.actor_id == latest_request.c.reviewer_id,
                   decision.reviewer_id == latest_request.c.reviewer_id,
                   decision.version.is_not_distinct_from(latest_request.c.version),
                   tuple_(decision.created_at, decision.id) >
                   tuple_(latest_request.c.created_at, latest_request.c.id))
            .correlate(Work, latest_request)
            .order_by(col(decision.created_at).desc(), col(decision.id).desc())
            .limit(1)
            .lateral()
        )
        upload_order = (col(attachment.created_at), col(attachment.id))
        files = (
            select(
                attachment.work_id, col(Work.title).label("work_title"), attachment.attachment_id,
                col(attachment.id).label("event_id"), attachment.filename, attachment.content_type,
                func.octet_length(WorkAttachment.data).label("size_bytes"), attachment.created_at,
                func.coalesce(bound_version, attachment.version).label("version"),
                Work.review_status,
                and_(latest_request.c.attachment_id == attachment.attachment_id,
                     latest_request.c.reviewer_id == Work.reviewer_id).label("review_binding"),
                latest_decision.c.kind.label("decision"),
                (~pending_required(Work.id)).label("no_pending_revision"),
                func.row_number().over(
                    partition_by=attachment.work_id,
                    order_by=upload_order,
                ).label("upload_ordinal"),
                func.count().over(partition_by=attachment.work_id).label("upload_count"),
            )
            .select_from(Work)
            .join(attachment, and_(attachment.work_id == Work.id, attachment.kind == "attachment"))
            .join(WorkAttachment, and_(WorkAttachment.id == attachment.attachment_id,
                                       WorkAttachment.work_id == Work.id))
            .outerjoin(latest_request, true())
            .outerjoin(latest_decision, true())
            .where(Work.project_id == project_id, Work.is_deleted.is_(False))
            .subquery()
        )
        latest = files.c.upload_ordinal == files.c.upload_count
        approved = and_(latest, files.c.review_status == "approved", files.c.review_binding,
                        files.c.decision == "approve", files.c.no_pending_revision)
        review_status = case(
            (approved, "approved"),
            (and_(files.c.review_binding, latest, files.c.review_status == "requested"), "requested"),
            (and_(files.c.review_binding, files.c.decision == "changes"), "changes"),
            (and_(files.c.review_binding, files.c.decision == "approve"), "invalidated"),
            else_="unreviewed",
        )
        query = (
            select(files.c.work_id, files.c.work_title, files.c.attachment_id, files.c.event_id,
                   files.c.upload_ordinal, files.c.filename, files.c.content_type,
                   files.c.size_bytes, files.c.version, files.c.created_at,
                   func.coalesce(approved, False).label("approved"), latest.label("latest"),
                   review_status.label("review_status"))
            .order_by(files.c.created_at.desc(), files.c.event_id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
        rows = (await self.session.execute(query)).mappings()
        return [WorkFileOut.model_validate(row) for row in rows]
