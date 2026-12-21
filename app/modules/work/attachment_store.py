"""Private work files. The caller owns the work lock and transaction."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Row, SQLColumnExpression, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col
from starlette.concurrency import run_in_threadpool

from app.core.exceptions import AppError
from app.modules.work.attachments import IMAGE_FORMATS, make_thumbnail
from app.modules.work.models import Work, WorkAttachment, WorkEvent


async def stage_attachment(session: AsyncSession, work_id: UUID, mime: str, data: bytes) -> WorkAttachment:
    thumbnail = None
    if mime in IMAGE_FORMATS:
        thumbnail = await run_in_threadpool(make_thumbnail, mime, data)
        if thumbnail is None:
            raise AppError(415, "UNSUPPORTED_FILE", "이미지 파일을 읽을 수 없어요.")
    file = WorkAttachment(work_id=work_id, data=data, thumbnail=thumbnail)
    session.add(file)
    return file


async def upload_context(session: AsyncSession, work_id: UUID) -> tuple[datetime | None, int | None]:
    kind = col(WorkEvent.kind)
    query = select(
        func.max(col(WorkEvent.created_at)).filter(kind == "attachment"),
        func.max(col(WorkEvent.version)).filter(kind == "result"),
    ).where(col(WorkEvent.work_id) == work_id, kind.in_(("attachment", "result")))
    previous, version = (await session.execute(query)).one()
    return previous, version


async def attachment_row(
    session: AsyncSession, project_id: UUID, work_id: UUID, attachment_id: UUID,
    *columns: SQLColumnExpression[Any],
) -> Row[Any]:
    query = (
        select(col(WorkEvent.filename), col(WorkEvent.content_type), *columns)
        .join(WorkAttachment, col(WorkAttachment.id) == col(WorkEvent.attachment_id))
        .join(Work, col(Work.id) == col(WorkAttachment.work_id))
        .where(
            col(Work.project_id) == project_id, col(Work.id) == work_id, col(Work.is_deleted).is_(False),
            col(WorkEvent.work_id) == work_id, col(WorkEvent.kind) == "attachment",
            col(WorkAttachment.id) == attachment_id,
        )
    )
    row = (await session.execute(query)).one_or_none()
    if not row:
        raise AppError.not_found("첨부파일")
    return row


def thumbnail_columns() -> tuple[SQLColumnExpression[bytes | None], SQLColumnExpression[bytes | None]]:
    # Only fetch the original bytes for legacy images without a stored preview.
    thumbnail = col(WorkAttachment.thumbnail)
    legacy_image = case(
        (thumbnail.is_(None) & col(WorkEvent.content_type).in_(tuple(IMAGE_FORMATS)), col(WorkAttachment.data)),
    ).label("legacy_image")
    return thumbnail, legacy_image


async def render_thumbnail(row: Row[Any]) -> tuple[str, str, bytes]:
    thumbnail = row.thumbnail
    if thumbnail is None and row.legacy_image is not None:
        thumbnail = await run_in_threadpool(make_thumbnail, row.content_type, row.legacy_image)
    if thumbnail is None:
        raise AppError.not_found("첨부파일 미리보기")
    return f"{row.filename.rsplit('.', 1)[0]}.jpg", "image/jpeg", thumbnail
