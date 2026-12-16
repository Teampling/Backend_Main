from collections import defaultdict
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, raiseload

from app.modules.coordination.models import OPEN_INBOX_PREDICATE, CoordinationRequest as Request
from app.modules.coordination.rules import stale_transfer
from app.modules.coordination.service import work_title
from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectMember
from app.modules.work.models import Work, WorkAssignee
from app.shared.enums import WorkState


async def member_inbox(session: AsyncSession, actor: UUID):
    """Read open requests and active help in two queries regardless of project count."""
    sender = aliased(ProjectMember)
    recipient = aliased(ProjectMember)
    account = aliased(Member)
    query = (
        select(Request, Work, Project.name, Member.username)
        .select_from(Request)
        .join(Work, Work.id == Request.work_id)
        .join(Project, Project.id == Work.project_id)
        .join(Member, Member.id == Request.sender_id)
        .join(account, account.id == Request.recipient_id)
        .outerjoin(sender, and_(sender.project_id == Project.id, sender.member_id == Request.sender_id))
        .outerjoin(recipient, and_(recipient.project_id == Project.id, recipient.member_id == actor))
        .where(
            Request.recipient_id == actor,
            text(f"({OPEN_INBOX_PREDICATE})"),
            Work.is_deleted.is_(False), Project.is_deleted.is_(False), Work.state != WorkState.DONE,
            Member.is_deleted.is_(False), account.is_deleted.is_(False),
            # A leader without a ProjectMember row carries their epoch on the project.
            or_(Project.leader_id == Request.sender_id, sender.member_id.is_not(None)),
            or_(Project.leader_id == actor, recipient.member_id.is_not(None)),
            Request.sender_membership == func.coalesce(sender.joined_at, Project.leader_membership_epoch),
            Request.recipient_membership == func.coalesce(recipient.joined_at, Project.leader_membership_epoch),
        )
        .options(raiseload("*"), load_only(Work.id, Work.project_id, Work.title, Work.state, Work.updated_at, Work.source_message_id),
                 load_only(Request.id, Request.kind, Request.status, Request.sender_id, Request.recipient_id,
                           Request.sender_assigned_at, Request.work_updated_at))
        .order_by(Request.created_at.desc(), Request.id)
    )
    rows = (await session.execute(query)).all()
    if not rows:
        return []

    work_ids = {work.id for _, work, _, _ in rows}
    assignments = defaultdict(dict)
    names = defaultdict(list)
    for work_id, member_id, created_at, username in await session.execute(
        select(WorkAssignee.work_id, WorkAssignee.member_id, WorkAssignee.created_at, Member.username)
        .join(Member, Member.id == WorkAssignee.member_id)
        .join(Work, Work.id == WorkAssignee.work_id)
        .join(Project, Project.id == Work.project_id)
        .outerjoin(ProjectMember, and_(ProjectMember.project_id == Project.id, ProjectMember.member_id == Member.id))
        .where(WorkAssignee.work_id.in_(work_ids), WorkAssignee.is_deleted.is_(False), Member.is_deleted.is_(False),
               or_(Project.leader_id == Member.id, ProjectMember.member_id.is_not(None)))
        .order_by(Member.username, Member.id)
    ):
        assignments[work_id][member_id] = created_at
        names[work_id].append(username or "팀원")

    return [{
        "id": item.id, "kind": item.kind, "status": item.status, "sender_name": sender_name or "팀원",
        "project_id": work.project_id, "project_name": project_name, "work_id": work.id,
        "work_title": work_title(work), "assignee_names": names[work.id],
    } for item, work, project_name, sender_name in rows
        if item.kind != "transfer" or not stale_transfer(item, work, assignments[work.id])]