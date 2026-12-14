from uuid import UUID

from fastapi import APIRouter, Response
from starlette.concurrency import run_in_threadpool

from app.core.database import DbSessionDep
from app.modules.member.dependencies import CurrentMemberDep
from app.shared.schemas import ApiResponse

from .rules import zip_files
from .schemas import Confirmation, Plan, ReportIn, SavePlan, Status, Token
from .service import Submission

router = APIRouter(prefix="/project/{project_id}/submission", tags=["Submission"])


@router.get("", response_model=ApiResponse[Status])
async def get_submission(project_id: UUID, member: CurrentMemberDep, session: DbSessionDep, response: Response):
    submission = await Submission(session, project_id, member.id).load()
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse.success(submission.evaluate().status)


@router.put("", response_model=ApiResponse[Status])
async def save_submission(project_id: UUID, data: SavePlan, member: CurrentMemberDep, session: DbSessionDep):
    submission = await Submission(session, project_id, member.id).load(
        item.work_id for item in data.conditions if item.work_id
    )
    submission.save(Plan.model_validate(data.model_dump(exclude={"revision"})), data.revision)
    status = submission.evaluate().status
    await session.commit()
    return ApiResponse.success(status)


@router.put("/conditions/{condition_id}/confirmation", response_model=ApiResponse[Status])
async def confirm_condition(project_id: UUID, condition_id: UUID, data: Confirmation,
                            member: CurrentMemberDep, session: DbSessionDep):
    submission = await Submission(session, project_id, member.id).load()
    submission.confirm(condition_id, data.token, data.confirmed)
    status = submission.evaluate().status
    await session.commit()
    return ApiResponse.success(status)


@router.post("/report", response_model=ApiResponse[Status])
async def report_submission(project_id: UUID, data: ReportIn, member: CurrentMemberDep, session: DbSessionDep):
    submission = await Submission(session, project_id, member.id).load()
    submission.report(data.token, data.note)
    status = submission.evaluate().status
    await session.commit()
    return ApiResponse.success(status)


@router.get("/files.zip", response_class=Response)
async def download_submission(project_id: UUID, snapshot: Token, member: CurrentMemberDep, session: DbSessionDep):
    submission = await Submission(session, project_id, member.id).load()
    files = await submission.zip_inputs(snapshot)
    await session.rollback()
    content = await run_in_threadpool(zip_files, files)
    return Response(content, media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="teampling-submission.zip"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })
