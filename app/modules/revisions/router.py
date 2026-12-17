from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import func, select
from sqlalchemy.orm import aliased
from sqlmodel import col

from app.core.database import DbSessionDep
from app.core.exceptions import AppError
from app.modules.member.dependencies import CurrentMemberDep
from app.modules.member.models import Member
from app.modules.notification.activity import emit
from app.modules.project.models import Project, ProjectMember
from app.modules.revisions.models import RevisionIssue
from app.modules.revisions.rules import REVIEWABLE_KINDS, TRANSITIONS, validate_evidence, validate_transition
from app.modules.revisions.schemas import CreateIssue, IssueOut, Respond, TransferOwner, UpdateIssue
from app.modules.submission.activity import notify_evidence_invalidated
from app.modules.work.dependencies import ProjectParticipantDep, WorkServiceDep
from app.modules.work.models import Work, WorkEvent
from app.modules.work.schemas import EventOut
from app.shared.enums import WorkState
from app.shared.schemas import ApiResponse

router = APIRouter(prefix="/project/{project_id}/work/{work_id}/revisions", tags=["Work revisions"])
ISSUE_LIMIT = 200


async def notify_request(session: DbSessionDep, work: Work, issue: RevisionIssue, actor_id: UUID) -> None:
    await emit(session, "revision_requested", project_id=work.project_id, actor_id=actor_id,
               recipients=[issue.owner_id], title=work.title, target_id=work.id,
               detail="필수 수정 요청을 확인해 주세요." if issue.required else "새 검토 의견을 확인해 주세요.")


async def return_to_owner(service: WorkServiceDep, work: Work, issue: RevisionIssue, *, first_pending: bool) -> None:
    # Called under the same work lock and transaction as creating/reopening the issue.
    work.review_status = "changes"
    if work.state == WorkState.DONE:
        work.state = WorkState.DOING
    service.advance_updated_at(work)
    service.session.add(WorkEvent(work_id=work.id, actor_id=issue.reviewer_id, reviewer_id=issue.reviewer_id,
                                  kind="changes", version=await service.result_version(work.id),
                                  body=issue.requested_change))
    if first_pending:
        await notify_evidence_invalidated(service.session, work, issue.reviewer_id)


def issue_output(issue: RevisionIssue, source: WorkEvent, response: WorkEvent | None = None) -> IssueOut:
    return IssueOut(
        **issue.model_dump(exclude={"work_id", "source_event_id", "response_event_id"}),
        source=EventOut.model_validate(source), response=EventOut.model_validate(response) if response else None,
    )


async def work_event(session: DbSessionDep, work_id: UUID, event_id: UUID) -> WorkEvent:
    event = await session.scalar(select(WorkEvent).where(
        WorkEvent.work_id == work_id, WorkEvent.id == event_id))
    if not event:
        raise AppError.not_found("작업 활동")
    return event


async def active_assignee(session: DbSessionDep, project: Project, work: Work, member_id: UUID) -> bool:
    if member_id not in work.assignee_ids:
        return False
    member = select(col(Member.id)).where(col(Member.id) == member_id, col(Member.is_deleted).is_(False))
    if member_id != project.leader_id:
        member = member.join(ProjectMember, col(ProjectMember.member_id) == col(Member.id)).where(
            col(ProjectMember.project_id) == project.id)
    return bool(await session.scalar(member.with_for_update(read=True)))


def resolution_binding(issue: RevisionIssue, request: WorkEvent | None) -> str:
    return f"{issue.id} {issue.revision} {request.id if request else '-'}"


async def guard_required_reopen(service: WorkServiceDep, work: Work, issue: RevisionIssue) -> None:
    if work.review_status != "approved":
        return
    # Without a binding (including legacy resolutions), we cannot prove the issue
    # was resolved during the request that produced the current approval.
    request = await service.session.scalar(service.latest_review_request(work.id))
    if request is None or not await service.session.scalar(select(col(WorkEvent.id)).where(
        col(WorkEvent.work_id) == work.id, col(WorkEvent.kind) == "revision_resolved",
        col(WorkEvent.body) == resolution_binding(issue, request),
    ).limit(1)):
        raise AppError(409, "STALE_REVISION_APPROVAL", "현재 승인에 대해서는 새 수정 요청을 등록해 주세요.")


@router.get("", response_model=ApiResponse[list[IssueOut]])
async def list_issues(project: ProjectParticipantDep, work_id: UUID, service: WorkServiceDep, session: DbSessionDep):
    await service.get(work_id, project_id=project.id)
    source = aliased(WorkEvent)
    response = aliased(WorkEvent)
    rows = await session.execute(
        select(RevisionIssue, source, response)
        .select_from(RevisionIssue)
        .join(source, (source.id == RevisionIssue.source_event_id) & (source.work_id == RevisionIssue.work_id))
        .outerjoin(response, (response.id == RevisionIssue.response_event_id) & (response.work_id == RevisionIssue.work_id))
        .where(RevisionIssue.work_id == work_id)
        .order_by(RevisionIssue.created_at.desc(), RevisionIssue.id.desc())
    )
    return ApiResponse.success([issue_output(issue, original, revised) for issue, original, revised in rows])


@router.post("", status_code=201, response_model=ApiResponse[IssueOut])
async def create_issue(project: ProjectParticipantDep, current_member: CurrentMemberDep, work_id: UUID,
                       service: WorkServiceDep, session: DbSessionDep, data: CreateIssue):
    work = await service.get(work_id, project_id=project.id, lock=True)
    if current_member.id != work.reviewer_id:
        raise AppError.forbidden("지정된 검토자만 수정 요청을 등록할 수 있어요.")
    head = await session.scalar(select(WorkEvent.id).where(
        WorkEvent.work_id == work_id, WorkEvent.kind.in_(REVIEWABLE_KINDS)
    ).order_by(WorkEvent.created_at.desc(), WorkEvent.id.desc()).limit(1))
    if data.expected_head_id != head:
        raise AppError(409, "STALE_REVISION_SOURCE", "새 작업 활동이 있어요. 버전을 다시 확인해 주세요.")
    source = await work_event(session, work_id, data.source_event_id)
    if source.kind not in REVIEWABLE_KINDS or (source.kind == "request" and source.reviewer_id != current_member.id):
        raise AppError.bad_request("검토할 결과, 첨부파일 또는 본인에게 지정된 검토 요청을 선택해 주세요.")
    if not await active_assignee(session, project, work, data.owner_id):
        raise AppError.bad_request("프로젝트에 참여 중인 작업 담당자를 선택해 주세요.")

    existing_issues = select(RevisionIssue).where(RevisionIssue.work_id == work_id)
    duplicate = await session.scalar(existing_issues.with_only_columns(RevisionIssue.id).where(
        RevisionIssue.source_event_id == data.source_event_id, RevisionIssue.reviewer_id == current_member.id,
        RevisionIssue.owner_id == data.owner_id, RevisionIssue.page == data.page,
        RevisionIssue.region == data.region, RevisionIssue.requested_change == data.requested_change,
    ).limit(1))
    if duplicate:
        raise AppError(409, "DUPLICATE_REVISION_ISSUE", "같은 수정 요청이 이미 등록되어 있어요.")
    if await session.scalar(existing_issues.with_only_columns(func.count(RevisionIssue.id))) >= ISSUE_LIMIT:
        raise AppError(409, "REVISION_ISSUE_LIMIT", "작업당 수정 요청은 최대 200개까지 등록할 수 있어요.")

    issue = RevisionIssue(work_id=work_id, reviewer_id=current_member.id,
                          **data.model_dump(exclude={"expected_head_id"}))
    if issue.required:
        await return_to_owner(service, work, issue, first_pending=not await service.has_pending_required(work.id))
    session.add(issue)
    await notify_request(session, work, issue, current_member.id)
    result = issue_output(issue, source)
    await session.commit()
    return ApiResponse.success(result)


@router.patch("/{issue_id}", response_model=ApiResponse[IssueOut])
async def update_issue(project: ProjectParticipantDep, current_member: CurrentMemberDep, work_id: UUID,
                       issue_id: UUID, service: WorkServiceDep, session: DbSessionDep, data: UpdateIssue):
    work = await service.get(work_id, project_id=project.id, lock=True)
    issue = await session.scalar(select(RevisionIssue).where(
        RevisionIssue.work_id == work_id, RevisionIssue.id == issue_id))
    if not issue:
        raise AppError.not_found("수정 요청")
    actor = current_member.id
    validate_transition(issue, actor, data.action, data.revision, current_reviewer=work.reviewer_id,
                        transfer_allowed=actor in (project.leader_id, work.author_id, work.reviewer_id))
    source = await work_event(session, work_id, issue.source_event_id)
    response = await work_event(session, work_id, issue.response_event_id) if issue.response_event_id else None
    if isinstance(data, Respond):
        if not await active_assignee(session, project, work, actor):
            raise AppError.forbidden("현재 작업 담당자만 수정 결과를 등록할 수 있어요.")
        evidence = await work_event(session, work_id, data.response_event_id)
        validate_evidence(response or source, evidence, issue.owner_id)
        response = evidence
        issue.response_event_id = evidence.id
        issue.response_page = data.response_page
        issue.changed_location = data.changed_location
    elif isinstance(data, TransferOwner):
        previous_owner = issue.owner_id
        if await active_assignee(session, project, work, previous_owner):
            raise AppError(409, "REVISION_OWNER_ACTIVE", "기존 담당자가 아직 작업을 담당하고 있어요.")
        if not await active_assignee(session, project, work, data.owner_id):
            raise AppError.bad_request("프로젝트에 참여 중인 작업 담당자를 선택해 주세요.")
        issue.owner_id = data.owner_id
        session.add(WorkEvent(work_id=work.id, actor_id=actor, kind="revision_owner_transferred",
                              body=f"{issue.id}: {previous_owner} → {issue.owner_id}"))

    if data.action == "reopen" and issue.required:
        if not await active_assignee(session, project, work, issue.owner_id):
            raise AppError(409, "REVISION_OWNER_INACTIVE", "현재 담당자에게 새 수정 요청을 등록해 주세요.")
        await guard_required_reopen(service, work, issue)
        await return_to_owner(service, work, issue, first_pending=not await service.has_pending_required(work.id))
    issue.status = TRANSITIONS[data.action][1]
    issue.revision += 1
    if data.action == "resolve":
        request = await session.scalar(service.latest_review_request(work.id))
        session.add(WorkEvent(work_id=work.id, actor_id=actor, kind="revision_resolved",
                              body=resolution_binding(issue, request)))
    if data.action in ("reopen", "transfer_owner"):
        await notify_request(session, work, issue, actor)
    else:
        kind, recipient, detail = (
            ("revision_responded", work.reviewer_id, "담당자가 등록한 수정 결과를 확인해 주세요.")
            if isinstance(data, Respond) else
            ("revision_resolved", issue.owner_id, "검토자가 수정 요청을 해결 처리했어요.")
        )
        if recipient is not None:
            await emit(session, kind, project_id=work.project_id, actor_id=actor,
                       recipients=[recipient], title=work.title, detail=detail, target_id=work.id)
    result = issue_output(issue, source, response)
    await session.commit()
    return ApiResponse.success(result)
