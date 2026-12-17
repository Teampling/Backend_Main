from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import case, func, select
from sqlmodel import col
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.notification.activity import emit
from app.modules.notification.events import NotificationEvents
from app.modules.revisions.models import pending_required
from app.modules.submission.activity import notify_evidence_invalidated
from app.modules.work.attachments import IMAGE_FORMATS, make_thumbnail
from app.modules.work.models import Work, WorkAttachment, WorkChecklist, WorkEvent
from app.modules.work.repository import WorkRepository
from app.modules.work.schemas import (
    ActivityIn, ActivityOut, ChecklistIn, ChecklistOut, EventOut, WorkCreateIn, WorkFileOut, WorkUpdateIn, day_boundary,
)
from app.shared.enums import WorkState


class WorkService:
    def __init__(self, session: AsyncSession, repository: WorkRepository):
        self.session = session
        self.repository = repository

    async def get(self, work_id: UUID, *, project_id: UUID, include_deleted: bool = False, lock: bool = False) -> Work:
        work = await self.repository.get_by_id(
            work_id, project_id=project_id, include_deleted=include_deleted, lock=lock,
        )
        if not work:
            raise AppError.not_found("할 일")
        return work

    async def list(
            self,
            *,
            keyword: str | None = None,
            author_id: UUID | None = None,
            project_id: UUID | None = None,
            states: list[WorkState] | None = None,
            viewer_id: UUID | None = None,
            relation: str = "authored",
            due_after: date | None = None,
            due_before: date | None = None,
            page: int = 1,
            size: int = 50,
            include_deleted: bool = False,
    ) -> dict[str, Any]:
        items, total = await self.repository.page(
            keyword=keyword, author_id=author_id, project_id=project_id, states=states,
            offset=(page - 1) * size, limit=size, include_deleted=include_deleted,
            viewer_id=viewer_id, relation=relation, due_after=due_after, due_before=due_before,
        )
        return {
            "items": items,
            "total": total,
            "page": page,
            "size": size,
        }

    async def get_stats(self, project_id: UUID) -> dict[str, int]:
        return await self.repository.get_stats_by_project(project_id)

    async def validate_assignees(self, project_id: UUID, assignee_ids: list[UUID]) -> None:
        if not assignee_ids:
            return
        participants = await self.repository.participants(project_id)
        if not set(assignee_ids).issubset(participants):
            raise AppError.bad_request("프로젝트 참여자만 작업 담당자로 지정할 수 있어요.")

    async def create(self, actor_member_id: UUID, data: WorkCreateIn) -> Work:
        if data.source_message_id:
            existing = await self.repository.from_message(data.project_id, data.source_message_id, actor_member_id)
            if existing:
                return existing
        dump = data.model_dump()
        assignee_ids = dump.pop("assignee_ids", [])
        await self.validate_assignees(data.project_id, assignee_ids)
        work = Work(**dump, author_id=actor_member_id)

        try:
            saved = await self.repository.save(work)
            work_id = saved.id
            project_id = saved.project_id
            title = saved.title
            await self.repository.set_assignees(work_id, assignee_ids)
            NotificationEvents.work_assigned(
                self.session,
                work_id=work_id,
                project_id=project_id,
                title=title,
                recipient_ids=[member_id for member_id in assignee_ids if member_id != actor_member_id],
            )
            await self.session.commit()
            return await self.get(work_id, project_id=project_id)

        except IntegrityError as e:
            await self.session.rollback()
            raise AppError.bad_request("작업 생성 중 오류가 발생했어요.") from e

    async def update(self, project_id: UUID, target_work_id: UUID, actor_member_id: UUID, data: WorkUpdateIn) -> Work:
        work = await self.get(target_work_id, project_id=project_id, lock=True)

        self.require_contributor(work, actor_member_id)
        patch = data.calendar_patch(work.all_day)
        if actor_member_id != work.author_id and "assignee_ids" in patch:
            raise AppError.forbidden("담당자 배정은 작성자만 할 수 있어요.")
        new_assignee_ids = patch.pop("assignee_ids", None)
        if new_assignee_ids is not None:
            await self.validate_assignees(work.project_id, new_assignee_ids)
        if patch.get("all_day", work.all_day) and patch.keys() & {"all_day", "start_date", "end_date"}:
            for key in ("start_date", "end_date"):
                patch[key] = day_boundary(patch.get(key, getattr(work, key)), end=key == "end_date")
        if patch.get("start_date", work.start_date) > patch.get("end_date", work.end_date):
            raise AppError.bad_request("시작일은 종료일보다 빨라야 해요.")
        if any(k != "state" and getattr(work, k) != v for k, v in patch.items()) or (
            new_assignee_ids is not None and set(new_assignee_ids) != set(work.assignee_ids)
        ):
            await self.invalidate_review(work, actor_member_id)
        if patch.get("state") == WorkState.DONE:
            await self.require_resolved(work.id)
            if work.review_status not in ("none", "approved"):
                raise AppError(409, "REVIEW_REQUIRED", "검토 승인 후 완료할 수 있어요.")
        state_provided = "state" in patch
        prev_state = work.state

        for k, v in patch.items():
            setattr(work, k, v)

        try:
            updated = await self.repository.save(work)

            # 담당자 교체 + 새로 추가된 담당자에게 work_assigned
            if new_assignee_ids is not None:
                prev_assignees = set(await self.repository.get_assignee_ids(target_work_id))
                await self.repository.set_assignees(target_work_id, new_assignee_ids)
                newly_added = [
                    member_id for member_id in dict.fromkeys(new_assignee_ids)
                    if member_id not in prev_assignees and member_id != actor_member_id
                ]
                NotificationEvents.work_assigned(
                    self.session,
                    work_id=updated.id,
                    project_id=updated.project_id,
                    title=updated.title,
                    recipient_ids=newly_added,
                )

            # 상태 변경 시 담당자 + 작성자에게 work_status_changed
            if state_provided and updated.state != prev_state:
                if new_assignee_ids is not None:
                    assignee_ids = list(dict.fromkeys(new_assignee_ids))
                else:
                    assignee_ids = await self.repository.get_assignee_ids(target_work_id)
                participants = await self.repository.participants(project_id)
                recipients = [
                    member_id for member_id in dict.fromkeys([*assignee_ids, updated.author_id])
                    if member_id in participants and member_id != actor_member_id
                ]
                NotificationEvents.work_status_changed(
                    self.session,
                    work_id=updated.id,
                    project_id=updated.project_id,
                    title=updated.title,
                    recipient_ids=recipients,
                )

            await self.session.commit()
            return await self.get(target_work_id, project_id=project_id)

        except IntegrityError as e:
            await self.session.rollback()
            raise AppError.bad_request("작업 수정 중 오류가 발생했어요.") from e

    async def delete(self, project_id: UUID, target_work_id: UUID, actor_member_id: UUID, *, hard: bool = False) -> None:
        work = await self.get(target_work_id, project_id=project_id, include_deleted=hard, lock=True)

        if actor_member_id != work.author_id:
            raise AppError.forbidden("본인 작업만 삭제할 수 있어요.")

        try:
            if hard:
                if not work.is_deleted:
                    raise AppError.bad_request("삭제되지 않은 작업이에요.")
                await self.repository.hard_delete(work)
            else:
                if work.is_deleted:
                    raise AppError.bad_request("이미 삭제된 작업이에요.")
                await self.repository.soft_delete(work)
            await self.session.commit()

        except Exception:
            await self.session.rollback()
            raise

    async def restore(self, project_id: UUID, work_id: UUID, actor_member_id: UUID) -> Work:
        work = await self.get(work_id, project_id=project_id, include_deleted=True, lock=True)
        if actor_member_id != work.author_id:
            raise AppError.forbidden("본인 작업만 복구할 수 있어요.")
             
        if not work.is_deleted:
            raise AppError.bad_request("삭제된 상태가 아닌 할 일이에요.")

        try:
            work.is_deleted = False
            work.deleted_at = None

            restored = await self.repository.save(work)
            await self.session.commit()
            await self.session.refresh(restored)
            return restored

        except IntegrityError:
            await self.session.rollback()
            raise AppError.bad_request("할 일을 복구하지 못했어요. 잠시 후 다시 시도해 주세요.")

        except Exception:
            await self.session.rollback()
            raise

    @staticmethod
    def latest_event(work_id: UUID, kind: str):
        return select(WorkEvent).where(
            col(WorkEvent.work_id) == work_id, col(WorkEvent.kind) == kind,
        ).order_by(col(WorkEvent.created_at).desc(), col(WorkEvent.id).desc()).limit(1)

    def latest_review_request(self, work_id: UUID):
        return self.latest_event(work_id, "request")

    async def activity(self, project_id: UUID, work_id: UUID) -> ActivityOut:
        await self.get(work_id, project_id=project_id)
        request = await self.session.scalar(self.latest_review_request(work_id).join(
            Work, Work.id == WorkEvent.work_id,
        ).where(Work.review_status == "requested", Work.is_deleted == False))
        events = await self.session.scalars(select(WorkEvent).where(
            WorkEvent.work_id == work_id
        ).order_by(WorkEvent.created_at, WorkEvent.id))
        checklist = await self.session.get(WorkChecklist, work_id)
        return ActivityOut(events=[EventOut.model_validate(e) for e in events],
                           checklist=checklist.items if checklist else [],
                           review_request_id=request.id if request else None)

    async def record(self, event: WorkEvent) -> EventOut:
        self.session.add(event)
        await self.session.flush()
        result = EventOut.model_validate(event)
        await self.session.commit()
        return result

    async def post_activity(self, project_id: UUID, work_id: UUID, actor: UUID, data: ActivityIn) -> EventOut:
        work = await self.get(work_id, project_id=project_id, lock=True)
        event = WorkEvent(work_id=work.id, actor_id=actor, body=data.body, kind=data.kind,
                          url=str(data.url) if data.url else None)
        if data.kind == "comment":
            work.comment_count += 1
            recipients = [work.author_id, *work.assignee_ids]
            if work.reviewer_id is not None:
                recipients.append(work.reviewer_id)
            await emit(self.session, "work_comment", project_id=project_id, actor_id=actor,
                       recipients=recipients, title=work.title, detail="새 댓글을 확인해 주세요.", target_id=work.id)
            return await self.record(event)

        if data.kind in ("result", "request"):
            self.require_contributor(work, actor)
            if data.kind == "result":
                event.version = (await self.result_version(work.id) or 0) + 1
                self.advance_updated_at(work)
                await self.invalidate_review(work, actor, detail="새 결과가 등록되어 다시 검토해야 해요.")
            else:
                reviewer = data.reviewer_id
                if reviewer is None or reviewer == actor or reviewer not in await self.repository.participants(project_id):
                    raise AppError.bad_request("다른 프로젝트 참여자를 검토자로 지정해 주세요.")
                # All material mutations also hold the work lock. Compare the same events we pin.
                result = await self.session.scalar(self.latest_event(work.id, "result"))
                attachment = await self.session.scalar(self.latest_event(work.id, "attachment"))
                expected = data.expected_material
                if expected is not None and (
                    expected.result_event_id != (result.id if result else None)
                    or expected.attachment_event_id != (attachment.id if attachment else None)
                ):
                    raise AppError(409, "STALE_REVIEW_MATERIAL", "검토할 자료가 변경됐어요. 활동을 새로고침해 주세요.")
                # Open changes need an owner response before the UI switches to read-only.
                # Responded issues may be resolved during the new review, before approval.
                await self.require_resolved(work.id, open_only=True)
                if result is None and attachment is None and not event.url:
                    raise AppError(409, "REVIEW_RESULT_REQUIRED", "검토할 결과나 파일 또는 링크를 먼저 추가해 주세요.")
                event.version = result.version if result else None
                if attachment is not None:
                    event.attachment_id = attachment.attachment_id
                    event.filename = attachment.filename
                    event.content_type = attachment.content_type
                detail = ("작업 결과를 검토해 주세요." if work.review_status == "none"
                          else "작업 결과를 다시 검토해 주세요.")
                was_approved = work.review_status == "approved"
                work.reviewer_id = event.reviewer_id = reviewer
                work.review_status = "requested"
                if work.state == WorkState.DONE:
                    work.state = WorkState.DOING
                await emit(self.session, "review_requested", project_id=project_id, actor_id=actor,
                           recipients=[reviewer], title=work.title, detail=detail, target_id=work.id)
                if was_approved:
                    await notify_evidence_invalidated(self.session, work, actor)
        else:
            if work.reviewer_id != actor:
                raise AppError.forbidden("지정된 검토자만 처리할 수 있어요.")
            if work.review_status != "requested":
                raise AppError(409, "NO_PENDING_REVIEW", "대기 중인 검토 요청이 없어요.")
            request = await self.session.scalar(self.latest_review_request(work.id))
            if request is None or request.id != data.review_request_id:
                raise AppError(409, "STALE_REVIEW_REQUEST", "검토 요청이 변경됐어요. 활동을 새로고침해 주세요.")
            if data.kind == "approve":
                await self.require_resolved(work.id)
            event.version = request.version
            event.reviewer_id = actor
            work.review_status = "approved" if data.kind == "approve" else "changes"
            kind, detail = (("review_approved", "작업 결과가 승인됐어요.") if data.kind == "approve"
                            else ("review_changes", "검토자가 요청한 수정을 확인해 주세요."))
            await emit(self.session, kind, project_id=project_id, actor_id=actor,
                       recipients=[work.author_id, *work.assignee_ids, request.actor_id],
                       title=work.title, detail=detail, target_id=work.id)
        return await self.record(event)

    async def has_pending_required(self, work_id: UUID, *, open_only: bool = False) -> bool:
        return bool(await self.session.scalar(select(pending_required(work_id, open_only=open_only))))

    async def require_resolved(self, work_id: UUID, *, open_only: bool = False) -> None:
        if await self.has_pending_required(work_id, open_only=open_only):
            message = ("필수 수정에 새 결과나 첨부파일을 연결한 후 다시 검토를 요청해 주세요." if open_only
                       else "검토자가 남은 필수 수정을 해결한 후 진행해 주세요.")
            raise AppError(409, "REQUIRED_REVISION_PENDING", message)

    @staticmethod
    def advance_updated_at(work: Work) -> None:
        work.updated_at = max(datetime.now(timezone.utc), work.updated_at + timedelta(microseconds=1))

    async def invalidate_review(self, work: Work, actor: UUID,
                                *, detail: str = "작업이 변경되어 다시 검토해야 해요.") -> None:
        # Never reset a previously required review to 'none'.
        previous = work.review_status
        if previous == "none":
            return
        work.review_status = "changes"
        if work.state == WorkState.DONE:
            work.state = WorkState.DOING
        if previous in ("approved", "requested"):
            recipients = [work.author_id, *work.assignee_ids]
            if work.reviewer_id is not None:
                recipients.append(work.reviewer_id)
            await emit(self.session, "review_invalidated", project_id=work.project_id, actor_id=actor,
                       recipients=recipients, title=work.title, detail=detail, target_id=work.id)
        if previous == "approved":
            await notify_evidence_invalidated(self.session, work, actor)

    @staticmethod
    def require_contributor(work: Work, actor: UUID) -> None:
        if actor != work.author_id and actor not in work.assignee_ids:
            raise AppError.forbidden("작성자와 담당자만 변경할 수 있어요.")

    async def checklist(self, project_id: UUID, work_id: UUID, actor: UUID, data: ChecklistIn) -> list[ChecklistOut]:
        work = await self.get(work_id, project_id=project_id, lock=True)
        self.require_contributor(work, actor)
        row = await self.session.get(WorkChecklist, work_id)
        old = row.items if row else []
        # A different contributor may have saved after the client's preflight read.
        if data.expected_items is not None and [item.model_dump(mode="json") for item in data.expected_items] != old:
            raise AppError(409, "STALE_CHECKLIST", "체크리스트가 바뀌었어요. 최신 항목을 확인하세요.")
        items = []
        for idx, item in enumerate(data.items):
            same = idx < len(old) and old[idx]["text"] == item.text
            items.append({"id": old[idx]["id"] if same else str(uuid4()), **item.model_dump()})
        if items != old:
            self.advance_updated_at(work)
            await self.invalidate_review(work, actor)
            if not row:
                row = WorkChecklist(work_id=work_id)
                self.session.add(row)
            row.items = items
            work.checklist_total = len(items)
            work.checklist_done = sum(item.done for item in data.items)
            await self.session.commit()
        return [ChecklistOut.model_validate(item) for item in items]

    async def handover(self, project_id: UUID, work_id: UUID, actor: UUID, leader_id: UUID) -> Work:
        if actor != leader_id:
            raise AppError.forbidden("팀장만 인계받을 수 있어요.")
        work = await self.get(work_id, project_id=project_id, lock=True)
        if work.author_id in await self.repository.participants(project_id):
            raise AppError(409, "AUTHOR_PRESENT", "작성자가 아직 참여 중이에요.")
        self.session.add(WorkEvent(work_id=work_id, actor_id=actor, kind="handover",
                                   body=f"작성자 인계: {work.author_id}"))
        work.author_id = leader_id
        await self.session.commit()
        return await self.get(work_id, project_id=project_id)

    async def result_version(self, work_id: UUID) -> int | None:
        return await self.session.scalar(select(func.max(WorkEvent.version)).where(
            WorkEvent.work_id == work_id, WorkEvent.kind == "result",
        ))

    async def files(self, project_id: UUID, page: int, size: int) -> list[WorkFileOut]:
        return await self.repository.files(project_id, page, size)

    async def attach(self, project_id: UUID, work_id: UUID, actor: UUID,
                     filename: str, mime: str, data: bytes) -> EventOut:
        work = await self.get(work_id, project_id=project_id, lock=True)
        self.require_contributor(work, actor)
        if work.attachment_count >= 30:
            raise AppError(409, "ATTACHMENT_LIMIT", "한 작업에 최대 30개까지 첨부할 수 있어요.")
        thumbnail = None
        if mime in IMAGE_FORMATS:
            thumbnail = await run_in_threadpool(make_thumbnail, mime, data)
            if thumbnail is None:
                raise AppError(415, "UNSUPPORTED_FILE", "이미지 파일을 읽을 수 없어요.")
        file = WorkAttachment(work_id=work_id, data=data, thumbnail=thumbnail)
        self.session.add(file)
        work.attachment_count += 1
        if mime.startswith("image/"):
            work.preview_id = file.id
        await self.invalidate_review(work, actor, detail="새 파일이 등록되어 다시 검토해야 해요.")
        # The work lock serializes uploads. Preserve that order even if clocks tie or move back.
        kind = col(WorkEvent.kind)
        previous, version = (await self.session.execute(select(
            func.max(col(WorkEvent.created_at)).filter(kind == "attachment"),
            func.max(col(WorkEvent.version)).filter(kind == "result"),
        ).where(col(WorkEvent.work_id) == work_id, kind.in_(("attachment", "result"))))).one()
        uploaded_at = datetime.now(timezone.utc)
        if previous is not None:
            uploaded_at = max(uploaded_at, previous + timedelta(microseconds=1))
        return await self.record(WorkEvent(work_id=work_id, actor_id=actor, kind="attachment", body="",
                                           filename=filename, content_type=mime, attachment_id=file.id,
                                           version=version, created_at=uploaded_at))

    async def download(self, project_id: UUID, work_id: UUID, attachment_id: UUID) -> tuple[str, str, bytes]:
        row = await self.attachment_row(project_id, work_id, attachment_id, WorkAttachment.data)
        return row.filename, row.content_type, row.data

    async def thumbnail(self, project_id: UUID, work_id: UUID, attachment_id: UUID) -> tuple[str, str, bytes]:
        legacy_image = case(
            (WorkAttachment.thumbnail.is_(None) & WorkEvent.content_type.in_(tuple(IMAGE_FORMATS)),
             WorkAttachment.data),
        ).label("legacy_image")
        row = await self.attachment_row(project_id, work_id, attachment_id, WorkAttachment.thumbnail, legacy_image)
        thumbnail = row.thumbnail
        if thumbnail is None and row.legacy_image is not None:
            thumbnail = await run_in_threadpool(make_thumbnail, row.content_type, row.legacy_image)
        if thumbnail is None:
            raise AppError.not_found("첨부파일 미리보기")
        return f"{row.filename.rsplit('.', 1)[0]}.jpg", "image/jpeg", thumbnail

    async def attachment_row(self, project_id: UUID, work_id: UUID, attachment_id: UUID, *columns):
        query = (select(WorkEvent.filename, WorkEvent.content_type, *columns)
                 .join(WorkAttachment, WorkAttachment.id == WorkEvent.attachment_id)
                 .join(Work, Work.id == WorkAttachment.work_id)
                 .where(Work.project_id == project_id, Work.id == work_id, Work.is_deleted.is_(False),
                        WorkEvent.work_id == work_id, WorkEvent.kind == "attachment",
                        WorkAttachment.id == attachment_id))
        row = (await self.session.execute(query)).one_or_none()
        if not row:
            raise AppError.not_found("첨부파일")
        return row
