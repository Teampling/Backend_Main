from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.core.database import DbSessionDep
from app.core.exceptions import AppError
from app.modules.member.dependencies import CurrentMemberDep
from app.modules.member.models import Member
from app.modules.project.models import ProjectMember
from app.modules.revisions.models import RevisionIssue
from app.modules.revisions.rules import REVIEWABLE_KINDS, TRANSITIONS, validate_evidence, validate_transition
from app.modules.revisions.schemas import CreateIssue, IssueOut, Respond, UpdateIssue
from app.modules.work.dependencies import ProjectParticipantDep, WorkServiceDep
from app.modules.work.models import WorkEvent
from app.modules.work.schemas import EventOut
from app.shared.schemas import ApiResponse

router = APIRouter(prefix="/project/{project_id}/work/{work_id}/revisions", tags=["Work revisions"])
ISSUE_LIMIT = 200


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
        raise AppError.forbidden("지정된 검토자만 수정 지적을 등록할 수 있습니다.")
    head = await session.scalar(select(WorkEvent.id).where(
        WorkEvent.work_id == work_id, WorkEvent.kind.in_(REVIEWABLE_KINDS)
    ).order_by(WorkEvent.created_at.desc(), WorkEvent.id.desc()).limit(1))
    if data.expected_head_id != head:
        raise AppError(409, "STALE_REVISION_SOURCE", "새 작업 활동이 있습니다. 버전을 다시 확인하세요.")
    source = await work_event(session, work_id, data.source_event_id)
    if source.kind not in REVIEWABLE_KINDS or (source.kind == "request" and source.reviewer_id != current_member.id):
        raise AppError.bad_request("검토할 결과, 첨부파일 또는 본인에게 지정된 검토 요청을 선택하세요.")
    if data.owner_id not in work.assignee_ids:
        raise AppError.bad_request("프로젝트에 참여 중인 작업 담당자를 선택하세요.")
    owner = select(Member.id).where(Member.id == data.owner_id, Member.is_deleted.is_(False))
    if data.owner_id != project.leader_id:
        owner = owner.join(ProjectMember, ProjectMember.member_id == Member.id).where(
            ProjectMember.project_id == project.id)
    if not await session.scalar(owner.with_for_update(read=True)):
        raise AppError.bad_request("프로젝트에 참여 중인 작업 담당자를 선택하세요.")

    existing_issues = select(RevisionIssue).where(RevisionIssue.work_id == work_id)
    duplicate = await session.scalar(existing_issues.with_only_columns(RevisionIssue.id).where(
        RevisionIssue.source_event_id == data.source_event_id, RevisionIssue.reviewer_id == current_member.id,
        RevisionIssue.owner_id == data.owner_id, RevisionIssue.page == data.page,
        RevisionIssue.region == data.region, RevisionIssue.requested_change == data.requested_change,
    ).limit(1))
    if duplicate:
        raise AppError(409, "DUPLICATE_REVISION_ISSUE", "같은 수정 지적이 이미 등록되어 있습니다.")
    if await session.scalar(existing_issues.with_only_columns(func.count(RevisionIssue.id))) >= ISSUE_LIMIT:
        raise AppError(409, "REVISION_ISSUE_LIMIT", "작업당 수정 지적은 최대 200개까지 등록할 수 있습니다.")

    issue = RevisionIssue(work_id=work_id, reviewer_id=current_member.id,
                          **data.model_dump(exclude={"expected_head_id"}))
    session.add(issue)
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
        raise AppError.not_found("수정 지적")
    validate_transition(issue, current_member.id, data.action, data.revision)
    source = await work_event(session, work_id, issue.source_event_id)
    response = await work_event(session, work_id, issue.response_event_id) if issue.response_event_id else None
    if isinstance(data, Respond):
        if current_member.id not in work.assignee_ids:
            raise AppError.forbidden("현재 작업 담당자만 수정 결과를 등록할 수 있습니다.")
        evidence = await work_event(session, work_id, data.response_event_id)
        validate_evidence(response or source, evidence, issue.owner_id)
        response = evidence
        issue.response_event_id = evidence.id
        issue.response_page = data.response_page
        issue.changed_location = data.changed_location

    issue.status = TRANSITIONS[data.action][1]
    issue.revision += 1
    result = issue_output(issue, source, response)
    await session.commit()
    return ApiResponse.success(result)
