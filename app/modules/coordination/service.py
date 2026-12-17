from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.coordination.models import CoordinationRequest, OfflineEvidence, WorkDependency, utc_now
from app.modules.coordination.rules import dependency_status, stale_membership, stale_transfer, would_cycle
from app.modules.member.models import Member
from app.modules.notification.activity import emit
from app.modules.project.models import Project, ProjectMember
from app.modules.work.models import Work, WorkAssignee, WorkEvent
from app.modules.work.repository import WorkRepository
from app.shared.enums import WorkState

EVENT_LABELS = {
    "result": "결과물 등록", "attachment": "작업 파일 첨부", "request": "검토 요청",
    "approve": "검토 승인", "changes": "수정 요청", "transfer_sent": "담당 업무 인계",
    "transfer_received": "담당 업무 인수",
}


def conflict(message: str):
    return AppError(409, "COORDINATION_CONFLICT", message)


def work_title(work: Work):
    return "대화에서 만든 작업" if work.source_message_id else work.title


async def lock_active_account(session: AsyncSession, member_id: UUID) -> UUID | None:
    return await session.scalar(select(Member.id).where(
        Member.id == member_id, Member.is_deleted.is_(False),
    ).with_for_update(read=True))


class CoordinationService:
    def __init__(self, session: AsyncSession, project: Project, actor: UUID):
        self.session = session
        self.project = project
        self.actor = actor
        self.work_repo = WorkRepository(session)

    async def participants(self):
        members = select(ProjectMember.member_id).where(ProjectMember.project_id == self.project.id)
        return (await self.session.execute(select(Member.id, Member.username).where(
            Member.is_deleted.is_(False),
            or_(Member.id == self.project.leader_id, Member.id.in_(members)),
        ).order_by(Member.username, Member.id))).all()

    async def memberships(self) -> dict[UUID, datetime]:
        rows = await self.session.execute(select(Member.id, ProjectMember.joined_at).outerjoin(
            ProjectMember, (ProjectMember.member_id == Member.id) & (ProjectMember.project_id == self.project.id),
        ).where(Member.is_deleted.is_(False),
                or_(Member.id == self.project.leader_id, ProjectMember.member_id.is_not(None))))
        return {member_id: joined_at if joined_at is not None else self.project.leader_membership_epoch
                for member_id, joined_at in rows}

    async def require_peer(self, peer: UUID):
        if peer == self.actor:
            raise AppError.bad_request("다른 팀원을 선택해 주세요.")
        # Keep membership valid through commit, including concurrent removals.
        if peer != self.project.leader_id:
            row = await self.session.scalar(select(ProjectMember.member_id).where(
                ProjectMember.project_id == self.project.id, ProjectMember.member_id == peer,
            ).with_for_update(read=True))
            if not row:
                raise AppError.not_found("프로젝트 팀원")
        if not await lock_active_account(self.session, peer):
            raise AppError.not_found("프로젝트 팀원")

    async def work(self, work_id: UUID):
        work = await self.work_repo.get_by_id(work_id, project_id=self.project.id, lock=True)
        if not work:
            raise AppError.not_found("작업")
        return work

    async def assignments(self, work_ids: list[UUID]):
        rows = await self.session.execute(select(
            WorkAssignee.work_id, WorkAssignee.member_id, WorkAssignee.created_at,
        ).where(WorkAssignee.work_id.in_(work_ids), WorkAssignee.is_deleted.is_(False)))
        result = {work_id: {} for work_id in work_ids}
        for work_id, member_id, created_at in rows:
            result[work_id][member_id] = created_at
        return result

    async def edges(self):
        return (await self.session.execute(select(WorkDependency.work_id, WorkDependency.upstream_id)
                     .join(Work, Work.id == WorkDependency.work_id)
                     .where(Work.project_id == self.project.id))).tuples().all()

    async def dependency(self, work_id: UUID, upstream_id: UUID, *, remove: bool):
        work = await self.work(work_id)
        if self.actor not in {self.project.leader_id, work.author_id, *work.assignee_ids}:
            raise AppError.forbidden("작업 작성자, 담당자 또는 프로젝트 리더만 먼저 끝낼 일을 변경할 수 있어요.")
        if remove:
            removed = await self.session.scalar(delete(WorkDependency).where(
                WorkDependency.work_id == work_id, WorkDependency.upstream_id == upstream_id,
            ).returning(WorkDependency.work_id))
            if not removed:
                return
            # A soft-deleted prerequisite can still be disconnected.
            upstream = await self.work_repo.get_by_id(upstream_id, project_id=self.project.id)
        else:
            upstream = await self.work(upstream_id)
            edges = await self.edges()
            if (work_id, upstream_id) in edges:
                return
            # Include soft-deleted works so restoring a work cannot introduce a cycle.
            if would_cycle(edges, work_id, upstream_id):
                raise conflict("이 선행 작업을 추가하면 작업 순서가 순환해요.")
            self.session.add(WorkDependency(work_id=work_id, upstream_id=upstream_id))
        recipients = {work.author_id, *work.assignee_ids}
        if upstream:
            recipients.update([upstream.author_id, *upstream.assignee_ids])
        label = work_title(upstream) if upstream else "삭제된 할 일"
        await emit(self.session, "dependency_removed" if remove else "dependency_added",
                   project_id=self.project.id, actor_id=self.actor, recipients=recipients,
                   title=work_title(work), target_id=work.id,
                   detail=f"먼저 끝낼 일에서 ‘{label}’ 연결을 해제했어요." if remove else f"먼저 끝낼 일: {label}")
        await self.session.commit()

    async def create_request(self, data):
        await self.require_peer(data.recipient_id)
        work = await self.work(data.work_id)
        assignments = (await self.assignments([work.id]))[work.id]
        if data.kind == "transfer":
            if self.actor not in assignments:
                raise AppError.forbidden("내가 담당하는 일만 인계를 제안할 수 있어요.")
            if data.recipient_id in assignments:
                raise conflict("이미 이 작업을 맡고 있는 팀원이에요.")
        if work.state == WorkState.DONE:
            raise conflict("완료한 작업에는 요청을 보낼 수 없어요.")
        memberships = await self.memberships()
        if self.actor not in memberships or data.recipient_id not in memberships:
            raise AppError.forbidden("요청은 프로젝트 팀원끼리만 보낼 수 있어요.")
        existing = await self.session.scalar(select(CoordinationRequest).where(
            CoordinationRequest.work_id == work.id, CoordinationRequest.sender_id == self.actor,
            CoordinationRequest.kind == data.kind, CoordinationRequest.status == "pending",
        ))
        if existing:
            expired = stale_membership(existing, memberships) or (
                existing.kind == "transfer" and stale_transfer(existing, work, assignments)
            )
            if not expired:
                raise conflict("처리 대기 중인 요청이 있어요.")
            existing.status = "stale"
            await self.session.flush()
        item = CoordinationRequest(
            **data.model_dump(exclude_none=True, exclude=(
                {"progress", "working_material", "next_availability"} if data.kind == "help" else set()
            )), sender_id=self.actor, work_updated_at=work.updated_at,
            sender_assigned_at=assignments.get(self.actor),
            sender_membership=memberships[self.actor], recipient_membership=memberships[data.recipient_id],
        )
        self.session.add(item)
        item_id = item.id
        await emit(self.session, f"{item.kind}_requested", project_id=self.project.id, actor_id=self.actor,
                   recipients=[item.recipient_id], title=work_title(work), target_id=item.id,
                   detail="도움 요청에 답해 주세요." if item.kind == "help" else "담당 변경 요청에 답해 주세요.")
        await self.session.commit()
        return item_id

    async def decide_request(self, request_id: UUID, action: str):
        item = await self.session.scalar(select(CoordinationRequest).join(Work, Work.id == CoordinationRequest.work_id)
            .where(CoordinationRequest.id == request_id, Work.project_id == self.project.id,
                   or_(CoordinationRequest.sender_id == self.actor, CoordinationRequest.recipient_id == self.actor)))
        if not item:
            raise AppError.not_found("요청")
        if (item.sender_id if action == "cancel" else item.recipient_id) != self.actor:
            raise AppError.forbidden("이 요청을 처리할 권한이 없어요.")
        if item.status != "pending":
            raise conflict("이미 처리한 요청이에요.")
        if stale_membership(item, await self.memberships()):
            item.status = "stale"
            await self.session.commit()
            raise conflict("팀원 구성이 바뀌었어요. 새 요청을 보내 주세요.")
        peer = item.recipient_id if action == "cancel" else item.sender_id
        await self.require_peer(peer)
        work = await self.work(item.work_id)
        if action == "accept":
            if item.kind == "transfer":
                assignments = (await self.assignments([work.id]))[work.id]
                if stale_transfer(item, work, assignments):
                    item.status = "stale"
                    await self.session.commit()
                    raise conflict("작업이나 담당자가 변경됐어요. 새 인계 제안을 보내 주세요.")
                await self.session.execute(delete(WorkAssignee).where(
                    WorkAssignee.work_id == work.id, WorkAssignee.member_id == item.sender_id,
                ))
                recipient = await self.session.get(WorkAssignee, (work.id, item.recipient_id))
                if recipient:
                    recipient.is_deleted = False
                    recipient.deleted_at = None
                    recipient.created_at = utc_now()
                else:
                    self.session.add(WorkAssignee(work_id=work.id, member_id=item.recipient_id))
                work.updated_at = utc_now()
                self.session.add_all([
                    WorkEvent(work_id=work.id, actor_id=item.sender_id, kind="transfer_sent", body="담당 업무를 인계했어요."),
                    WorkEvent(work_id=work.id, actor_id=item.recipient_id, kind="transfer_received", body="담당 업무를 인수했어요."),
                ])
            elif work.state == WorkState.DONE:
                raise conflict("이미 완료한 작업이에요.")
        item.status = {"accept": "accepted", "decline": "declined", "cancel": "cancelled"}[action]
        status = item.status
        label = "도움 요청" if item.kind == "help" else "담당 변경 요청"
        verb = {"accept": "수락", "decline": "거절", "cancel": "취소"}[action]
        await emit(self.session, f"coordination_{status}", project_id=self.project.id, actor_id=self.actor,
                   recipients=[peer], title=work_title(work), target_id=item.id, detail=f"{label}을 {verb}했어요.")
        await self.session.commit()
        return status

    async def snapshot(self):
        participants = dict(await self.participants())
        memberships = await self.memberships()
        works = {work.id: work for work in await self.session.scalars(select(Work).where(
            Work.project_id == self.project.id, Work.is_deleted.is_(False),
        ).order_by(Work.end_date, Work.id))}
        assignments = await self.assignments(list(works))
        edges = [(work, upstream) for work, upstream in await self.edges() if work in works and upstream in works]
        flags = dependency_status(edges, {key: (work.state, work.end_date) for key, work in works.items()}, utc_now())
        requests = await self.session.scalars(select(CoordinationRequest).where(
            CoordinationRequest.work_id.in_(works),
            or_(CoordinationRequest.sender_id == self.actor, CoordinationRequest.recipient_id == self.actor),
        ).order_by(CoordinationRequest.created_at.desc(), CoordinationRequest.id))
        request_rows = []
        for item in requests:
            work = works[item.work_id]
            status = item.status
            if stale_membership(item, memberships):
                continue
            if status == "pending" and (work.state == WorkState.DONE or (
                item.kind == "transfer" and stale_transfer(item, work, assignments[work.id])
            )):
                status = "stale"
            request_rows.append(item.model_dump(exclude={"work_updated_at", "sender_assigned_at", "sender_membership", "recipient_membership"}) | {"status": status})
        return {
            "people": [{"id": key, "name": name or "팀원"} for key, name in participants.items()],
            "works": [{
                "id": work.id, "title": work.title, "state": work.state, "end_date": work.end_date,
                "assignee_ids": list(assignments[work.id]),
                "can_edit_dependencies": self.actor in {self.project.leader_id, work.author_id, *assignments[work.id]},
                **flags.get(work.id, {"blocked": False, "overdue": False}),
            } for work in works.values()],
            "dependencies": [{"work_id": work, "upstream_id": upstream} for work, upstream in edges],
            "requests": request_rows,
            "evidence": await self.evidence(works, assignments),
            "offline": [item.model_dump() for item in await self.session.scalars(select(OfflineEvidence).where(
                OfflineEvidence.project_id == self.project.id,
                or_(OfflineEvidence.owner_id == self.actor, OfflineEvidence.reviewer_id == self.actor),
            ).order_by(OfflineEvidence.title, OfflineEvidence.id))],
        }

    async def evidence(self, works, assignments):
        rows = []
        for work in works.values():
            roles = []
            if work.author_id == self.actor:
                roles.append("작업 작성")
            if self.actor in assignments[work.id]:
                roles.append("작업 담당")
            if roles:
                rows.append({"id": f"work:{work.id}", "title": work_title(work), "summary": " · ".join(roles)})
        events = await self.session.execute(select(WorkEvent.id, WorkEvent.work_id, WorkEvent.kind).where(
            WorkEvent.work_id.in_(works), WorkEvent.actor_id == self.actor, WorkEvent.kind.in_(EVENT_LABELS),
        ).order_by(WorkEvent.created_at.desc(), WorkEvent.id))
        for event_id, work_id, kind in events:
            rows.append({"id": f"event:{event_id}", "title": work_title(works[work_id]), "summary": EVENT_LABELS[kind]})
        return rows

    async def notify_offline(self, item: OfflineEvidence):
        kind, recipient, detail = {
            "pending": ("contribution_requested", item.reviewer_id, "팀원이 남긴 활동 기록을 확인해 주세요."),
            "confirmed": ("contribution_confirmed", item.owner_id, "팀원이 활동 기록을 확인했어요."),
            "correction": ("contribution_correction", item.owner_id, "수정 요청을 확인하고 기록을 보완해 주세요."),
        }[item.status]
        await emit(self.session, kind, project_id=self.project.id, actor_id=self.actor,
                   recipients=[recipient], title=item.title, target_id=item.id, detail=detail)

    async def offline(self, item_id: UUID, *, reviewer: bool, version: int):
        item = await self.session.scalar(select(OfflineEvidence).where(
            OfflineEvidence.project_id == self.project.id, OfflineEvidence.id == item_id,
            (OfflineEvidence.reviewer_id if reviewer else OfflineEvidence.owner_id) == self.actor,
        ))
        if not item:
            raise AppError.not_found("기여 기록")
        if item.version != version:
            raise conflict("기여 기록이 변경됐어요. 새로고침 후 다시 시도해 주세요.")
        return item