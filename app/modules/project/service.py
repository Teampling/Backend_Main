import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError
from app.modules.member.repository import MemberRepository
from app.modules.project.models import Project, ProjectCover, ProjectInvitation, ProjectMember, invitation_status
from app.modules.project.repository import ProjectRepository
from app.modules.project.schemas import InvitationPreview, InvitationRecord, ProjectCreateIn, ProjectOut, ProjectUpdateIn
from app.modules.notification.events import NotificationEvents
from app.shared.enums import InvitationStatus
from app.shared.utils.email import EmailDeliveryError, send_email


RESEND_INTERVAL = timedelta(minutes=1)


class ProjectService:
    def __init__(
            self,
            session: AsyncSession,
            repository: ProjectRepository,
            member_repository: MemberRepository
    ):
        self.session = session
        self.repository = repository
        self.member_repository = member_repository

    async def get(self, project_id: UUID, *, include_deleted: bool = False) -> Project:
        project = await self.repository.get_by_id(project_id, include_deleted=include_deleted)
        if not project:
            raise AppError.not_found("프로젝트")
        return project

    async def present(self, projects: list[Project], member_id: UUID | None) -> list[ProjectOut]:
        items = [ProjectOut.model_validate(project) for project in projects]
        if items and member_id:
            joined, pinned = await self.repository.member_flags([item.id for item in items], member_id)
            for item in items:
                item.is_leader = item.leader_id == member_id
                item.is_member = item.is_leader or item.id in joined
                item.favorite = item.is_member and item.id in pinned
            member_projects = [item.id for item in items if item.is_member]
            deadlines = await self.repository.next_deadlines(member_projects)
            covers = await self.repository.cover_ids(member_projects, member_id)
            for item in items:
                item.cover_id = covers.get(item.id)
                item.next_due = deadlines.get(item.id)
        return items

    async def locked_project(self, project_id: UUID, *, include_deleted: bool = False) -> Project:
        project = await self.repository.lock(project_id)
        if not project or (project.is_deleted and not include_deleted):
            raise AppError.not_found("프로젝트")
        return project

    async def get_cover(self, project_id: UUID, member_id: UUID) -> bytes:
        data = await self.repository.cover_data(project_id, member_id)
        if data is None:
            if not await self.is_member(project_id, member_id):
                raise AppError.forbidden("해당 프로젝트의 참여자가 아니에요.")
            raise AppError.not_found("프로젝트 커버")
        return data

    async def require_cover_leader(self, project_id: UUID, member_id: UUID, *, lock: bool) -> None:
        project = await self.locked_project(project_id) if lock else await self.get(project_id)
        if project.leader_id != member_id:
            raise AppError.forbidden("해당 프로젝트의 리더 권한이 필요해요.")

    async def set_cover(self, project_id: UUID, member_id: UUID, data: bytes | None) -> UUID | None:
        await self.require_cover_leader(project_id, member_id, lock=True)
        await self.repository.delete_cover(project_id)
        cover_id = None
        if data is not None:
            cover = ProjectCover(project_id=project_id, data=data)
            cover_id = cover.id
            self.session.add(cover)
        await self.session.commit()
        return cover_id

    async def create(self, actor_member_id: UUID, data: ProjectCreateIn) -> Project:
        project = Project(
            **data.model_dump(),
            leader_id=actor_member_id
        )

        try:
            saved = await self.repository.save(project)
            await self.session.commit()
            await self.session.refresh(saved)
            return saved

        except IntegrityError:
            await self.session.rollback()
            raise AppError.bad_request("이미 있는 프로젝트 이름이에요.")

    async def list(
        self,
        *,
        member_id: UUID | None = None,
        keyword: str | None = None,
        start_after: datetime | None = None,
        end_before: datetime | None = None,
        page: int = 1,
        size: int = 20,
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        if page < 1:
            page = 1
        if size < 1:
            size = 1
        if size > 100:
            size = 100

        offset = (page - 1) * size

        items = await self.repository.list(
            member_id=member_id,
            keyword=keyword,
            start_after=start_after,
            end_before=end_before,
            offset=offset,
            limit=size,
            include_deleted=include_deleted,
        )
        total = await self.repository.count(
            member_id=member_id,
            keyword=keyword,
            start_after=start_after,
            end_before=end_before,
            include_deleted=include_deleted,
        )

        return {"items": items, "page": page, "size": size, "total": total}

    async def is_member(self, project_id: UUID, member_id: UUID) -> bool:
        return await self.repository.is_member(project_id, member_id)

    async def update(self, project_id: UUID, data: ProjectUpdateIn) -> Project:
        project = await self.get(project_id, include_deleted=False)
        if not project:
            raise AppError.not_found("프로젝트")

        patch = data.model_dump(
            exclude_unset=True,
        )

        for k, v in patch.items():
            setattr(project, k, v)

        try:
            updated = await self.repository.save(project)
            await self.session.commit()
            await self.session.refresh(updated)
            return updated

        except IntegrityError:
            await self.session.rollback()
            raise AppError.bad_request("프로젝트를 수정하지 못했어요. 잠시 후 다시 시도해 주세요.")

    async def delete(self, project_id: UUID, *, hard: bool = False) -> None:
        project = await self.get(project_id, include_deleted=True)
        if not project:
            raise AppError.not_found("프로젝트")

        member_count = await self.repository.get_member_count(project_id)
        if member_count > 0:
            raise AppError.bad_request("나를 제외한 팀원이 남아있는 프로젝트는 삭제할 수 없어요. 모든 팀원을 내보낸 후 삭제해 주세요.")

        try:
            if hard:
                if not project.is_deleted:
                    raise AppError.bad_request("삭제되지 않은 프로젝트예요.")
                await self.repository.hard_delete(project)
            else:
                if project.is_deleted:
                    raise AppError.bad_request("이미 삭제된 프로젝트예요.")
                await self.repository.soft_delete(project)
            await self.session.commit()

        except Exception:
            await self.session.rollback()
            raise

    async def restore(self, project_id: UUID) -> Project:
        project = await self.repository.lock(project_id)
        if not project:
            raise AppError.not_found("프로젝트")
        if not project.is_deleted:
            raise AppError.bad_request("삭제된 상태가 아닌 프로젝트예요.")

        try:
            await self.repository.cancel_pending(project_id)
            project.is_deleted = False
            project.deleted_at = None

            restored = await self.repository.save(project)
            await self.session.commit()
            await self.session.refresh(restored)
            return restored

        except IntegrityError:
            await self.session.rollback()
            raise AppError.bad_request("프로젝트를 복구하지 못했어요. 잠시 후 다시 시도해 주세요.")

        except Exception:
            await self.session.rollback()
            raise

    async def list_members(self, project_id: UUID) -> "list[dict[str, Any]]":
        """
        프로젝트 멤버 목록을 조회해요.
        """
        project = await self.get(project_id)
        members_info = await self.repository.get_members_with_info(project_id)

        result = []
        # 리더 정보 추가
        leader = await self.member_repository.get_by_id(project.leader_id)
        if leader:
            result.append({
                "member": leader,
                "is_leader": True,
                "joined_at": project.created_at # 리더는 생성 시점부터 참여
            })

        # 나머지 멤버 정보 추가
        for member, joined_at in members_info:
            result.append({
                "member": member,
                "is_leader": False,
                "joined_at": joined_at
            })

        return result

    async def invitations(self, project_id: UUID) -> "list[InvitationRecord]":
        await self.get(project_id)
        now = datetime.now(timezone.utc)
        records = []
        for invitation, email, username in await self.repository.invitation_history(project_id):
            sent = invitation.sent_at or invitation.created_at
            records.append(InvitationRecord(
                id=invitation.id, project_id=project_id, member_id=invitation.member_id,
                email=email, username=username, status=invitation_status(invitation, now).value,
                sent_at=sent, expires_at=invitation.expires_at, resend_at=sent + RESEND_INTERVAL,
            ))
        return records

    async def manage_invitation(self, project_id: UUID, invitation_id: UUID, *, resend: bool) -> ProjectInvitation:
        await self.get(project_id)
        invitation = await self.repository.invitation(project_id, invitation_id)
        if not invitation:
            raise AppError.not_found("초대")
        status = invitation_status(invitation, datetime.now(timezone.utc))
        if status != InvitationStatus.PENDING and not (resend and status == InvitationStatus.EXPIRED):
            raise AppError(409, "INVITATION_CLOSED", "이미 처리된 초대예요.")
        if resend:
            return await self.invite_member(project_id, invitation.member_id, previous=invitation)
        invitation.status = InvitationStatus.CANCELLED
        await self.session.commit()
        await self.session.refresh(invitation)
        return invitation

    async def invite_member(
        self, project_id: UUID, member_id: UUID, *, previous: ProjectInvitation | None = None,
    ) -> ProjectInvitation:
        # ProjectLeaderDep holds the project lock until the outbox and invitation commit together.
        project = await self.get(project_id)
        invitee = await self.member_repository.get_by_id(member_id)
        if not invitee:
            raise AppError.not_found("회원")
        if await self.is_member(project_id, member_id):
            raise AppError.bad_request("이미 프로젝트의 멤버예요.")
        history = await self.repository.invitation_history(project_id, member_id)
        now = datetime.now(timezone.utc)
        if previous is None and any(
            invitation_status(item, now) == InvitationStatus.PENDING for item, _, _ in history
        ):
            raise AppError(409, "INVITATION_PENDING", "대기 중인 초대가 있어요. 초대 목록에서 재전송해 주세요.")
        if history:
            last = history[0][0]
            if (last.sent_at or last.created_at) + RESEND_INTERVAL > now:
                raise AppError(429, "INVITATION_THROTTLED", "마지막 초대에서 1분 후 다시 보낼 수 있어요.")

        if previous is not None:
            # Supersede legacy duplicates while the project lock is held.
            for item, _, _ in history:
                if item.id != previous.id and invitation_status(item, now) == InvitationStatus.PENDING:
                    item.status = InvitationStatus.CANCELLED

        invitation = previous or ProjectInvitation(project_id=project_id, member_id=member_id)
        invitation.token = secrets.token_urlsafe(32)
        invitation.inviter_id = project.leader_id
        invitation.sent_at = now
        invitation.expires_at = now + timedelta(days=7)
        invitation.status = InvitationStatus.PENDING
        await self.repository.save_invitation(invitation)
        recipient = invitee.email
        invite_url = f"{settings.FRONTEND_URL.rstrip('/')}/#invite/{invitation.token}"
        subject = f"[Teampling] {project.name} 프로젝트 초대"
        body = f"{project.name} 프로젝트에 초대됐어요. 7일 안에 초대를 확인해 주세요.\n{invite_url}"
        NotificationEvents.project_invited(
            self.session, invitation_id=invitation.id, project_id=project_id,
            sent_at=invitation.sent_at, project_name=project.name, recipient_ids=[member_id],
        )
        try:
            await send_email(subject, recipient, body)
        except EmailDeliveryError:
            # 초대 레코드·알림은 커밋하지 않고 되돌려, 메일을 못 받은 초대가 남지 않게 해요.
            await self.session.rollback()
            raise AppError(502, "INVITATION_EMAIL_FAILED", "초대 메일을 보내지 못했어요. 잠시 후 다시 시도해 주세요.")
        await self.session.commit()
        await self.session.refresh(invitation)
        return invitation

    async def _recipient(self, token: str, member_id: UUID, *, preview: bool = False):
        invitation = await self.repository.recipient_invitation(token, member_id)
        if not invitation:
            raise AppError.not_found("유효한 초대")
        if preview:
            project = await self.repository.get_by_id(invitation.project_id)
        else:
            project = await self.repository.lock(invitation.project_id)
            # Resend/cancel/delete may have won the project lock. Recheck the original token.
            invitation = await self.repository.recipient_invitation(token, member_id)
        if not invitation or not project or project.is_deleted:
            raise AppError.not_found("유효한 초대")
        if invitation_status(invitation, datetime.now(timezone.utc)) == InvitationStatus.EXPIRED:
            raise AppError(410, "INVITATION_EXPIRED", "만료된 초대예요. 팀장에게 다시 초대를 요청해 주세요.")
        joined = await self.is_member(project.id, member_id)
        if invitation.status != InvitationStatus.PENDING and not (
            preview and joined and invitation.status == InvitationStatus.ACCEPTED
        ):
            raise AppError.not_found("유효한 초대")
        return invitation, project, joined

    async def preview_invitation(self, token: str, member_id: UUID) -> InvitationPreview:
        invitation, project, joined = await self._recipient(token, member_id, preview=True)
        inviter = await self.member_repository.get_by_id(invitation.inviter_id) if invitation.inviter_id else None
        return InvitationPreview(
            project_id=project.id, project_name=project.name, is_member=joined,
            inviter_name=inviter.username if inviter else None, expires_at=invitation.expires_at,
        )

    async def answer_invitation(self, token: str, member_id: UUID, *, accept: bool) -> ProjectInvitation:
        invitation, project, joined = await self._recipient(token, member_id)
        if accept and not joined:
            self.session.add(ProjectMember(project_id=project.id, member_id=member_id))
        invitation.status = InvitationStatus.ACCEPTED if accept else InvitationStatus.DECLINED
        await self.repository.cancel_pending(project.id, member_id, except_id=invitation.id)
        notify = NotificationEvents.project_member_joined if accept else NotificationEvents.project_invitation_declined
        notify(self.session, project_id=project.id, project_name=project.name, recipient_ids=[project.leader_id])
        await self.session.commit()
        await self.session.refresh(invitation)
        return invitation

    async def remove_member(self, project_id: UUID, member_id: UUID) -> None:
        """
        멤버를 프로젝트에서 퇴출해요.
        """
        project = await self.locked_project(project_id)
        if member_id == project.leader_id:
            raise AppError.bad_request("리더는 자신을 퇴출할 수 없어요.")
        
        await self.repository.delete_member(project_id, member_id)
        await self.repository.cancel_pending(project_id, member_id)

        NotificationEvents.project_member_removed(
            self.session,
            project_id=project_id,
            project_name=project.name,
            recipient_ids=[member_id],
        )
        await self.session.commit()

    async def leave_project(self, project_id: UUID, member_id: UUID) -> None:
        """Leaving changes membership only; even a sole leader must explicitly delete."""
        project = await self.locked_project(project_id)
        if member_id == project.leader_id:
            raise AppError(409, "LEADER_CANNOT_LEAVE", "팀장을 위임하거나, 혼자 남았다면 설정에서 프로젝트를 삭제해 주세요.")
        await self.repository.delete_member(project_id, member_id)
        await self.repository.cancel_pending(project_id, member_id)
        await self.session.commit()

    async def transfer_leader(
            self,
            project_id: UUID,
            actor_member_id: UUID,
            new_leader_member_id: UUID,
    ) -> Project:
        project = await self.locked_project(project_id)
        if project.leader_id != actor_member_id:
            raise AppError.forbidden("해당 프로젝트의 리더 권한이 필요해요.")
        if actor_member_id == new_leader_member_id:
            raise AppError.bad_request("본인에게 리더 권한을 위임할 수 없어요.")

        new_leader = await self.member_repository.get_by_id(new_leader_member_id)
        if not new_leader:
            raise AppError.not_found("새 팀장 회원")

        incoming = await self.session.get(ProjectMember, (project_id, new_leader_member_id), populate_existing=True)
        if incoming is None:
            raise AppError.bad_request("새 리더는 현재 프로젝트 멤버여야 해요.")

        try:
            # Move the epochs with their owners, without changing the leader-only row layout.
            outgoing = await self.session.get(ProjectMember, (project_id, actor_member_id), populate_existing=True)
            if outgoing is None:
                self.session.add(ProjectMember(project_id=project_id, member_id=actor_member_id,
                                               joined_at=project.leader_membership_epoch))
            project.leader_id = new_leader_member_id
            project.leader_membership_epoch = incoming.joined_at
            await self.session.delete(incoming)
            updated = await self.repository.save(project)
            NotificationEvents.project_leadership_transferred(
                self.session,
                project_id=project_id,
                project_name=project.name,
                recipient_ids=[new_leader_member_id],
            )
            await self.session.commit()
            await self.session.refresh(updated)
            return updated

        except IntegrityError:
            await self.session.rollback()
            raise AppError.bad_request("리더 권한 위임 중 저장 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요.")

        except Exception:
            await self.session.rollback()
            raise
