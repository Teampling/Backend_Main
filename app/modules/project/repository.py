from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.modules.favorite.models import Favorite
from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectCover, ProjectInvitation, ProjectMember
from app.modules.work.models import Work
from app.shared.enums import InvitationStatus, WorkState


class ProjectRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, project_id: UUID, *, include_deleted: bool = False) -> Project | None:
        query = select(Project).where(Project.id == project_id)
        if not include_deleted:
            query = query.where(Project.is_deleted == False)
        result = await self.session.execute(query)
        return result.scalar()

    async def lock(self, project_id: UUID) -> Project | None:
        # Serialize role changes, membership, invitations, pins and deletion per project.
        return await self.session.scalar(select(Project).where(Project.id == project_id)
                                         .with_for_update().execution_options(populate_existing=True))

    async def delete_cover(self, project_id: UUID) -> None:
        await self.session.execute(delete(ProjectCover).where(ProjectCover.project_id == project_id))

    @staticmethod
    def _visible_cover(member_id: UUID):
        # Authorize in the same snapshot as the cover read, even during a removal.
        joined = select(ProjectMember.project_id).where(
            ProjectMember.project_id == Project.id, ProjectMember.member_id == member_id,
        ).exists()
        return select(Project.id).where(
            Project.id == ProjectCover.project_id, Project.is_deleted == False,
            (Project.leader_id == member_id) | joined,
        ).exists()

    async def cover_ids(self, project_ids: list[UUID], member_id: UUID) -> dict[UUID, UUID]:
        if not project_ids:
            return {}
        stmt = select(ProjectCover.project_id, ProjectCover.id).where(
            ProjectCover.project_id.in_(project_ids), self._visible_cover(member_id),
        )
        return dict((await self.session.execute(stmt)).all())

    async def cover_data(self, project_id: UUID, member_id: UUID) -> bytes | None:
        stmt = select(ProjectCover.data).where(
            ProjectCover.project_id == project_id, self._visible_cover(member_id),
        )
        return await self.session.scalar(stmt)

    async def next_deadlines(self, project_ids: list[UUID]) -> dict[UUID, datetime]:
        if not project_ids:
            return {}
        stmt = select(Work.project_id, func.min(Work.end_date)).where(
            Work.project_id.in_(project_ids), Work.is_deleted == False, Work.state != WorkState.DONE,
        ).group_by(Work.project_id)
        return dict((await self.session.execute(stmt)).all())

    async def member_flags(self, project_ids: list[UUID], member_id: UUID):
        membership = select(ProjectMember.project_id).where(
            ProjectMember.member_id == member_id, ProjectMember.project_id.in_(project_ids),
        )
        pins = select(Favorite.project_id).where(
            Favorite.member_id == member_id, Favorite.project_id.in_(project_ids), Favorite.is_deleted == False,
        )
        return set(await self.session.scalars(membership)), set(await self.session.scalars(pins))

    async def list(
            self,
            *,
            member_id: UUID | None = None,
            keyword: str | None = None,
            start_after: datetime | None = None,
            end_before: datetime | None = None,
            offset: int = 0,
            limit: int = 100,
            include_deleted: bool = False,
    ) -> list[Project]:
        stmt = select(Project)

        if member_id:
            stmt = stmt.join(ProjectMember, Project.id == ProjectMember.project_id, isouter=True).where(
                (Project.leader_id == member_id) | (ProjectMember.member_id == member_id)
            )

        if keyword:
            stmt = stmt.where(
                (Project.name.ilike(f"%{keyword}%")) |
                (Project.detail.ilike(f"%{keyword}%"))
            )

        if start_after:
            stmt = stmt.where(Project.start_date >= start_after)

        if end_before:
            stmt = stmt.where(Project.end_date <= end_before)

        if not include_deleted:
            stmt = stmt.where(Project.is_deleted == False)

        stmt = stmt.group_by(Project.id).order_by(Project.created_at.desc()).offset(offset).limit(limit)
        return (await self.session.scalars(stmt)).all()

    async def count(
            self,
            *,
            member_id: UUID | None = None,
            keyword: str | None = None,
            start_after: datetime | None = None,
            end_before: datetime | None = None,
            include_deleted: bool = False) -> int:
        stmt = select(func.count(func.distinct(Project.id))).select_from(Project)

        if member_id:
            stmt = stmt.join(ProjectMember, Project.id == ProjectMember.project_id, isouter=True).where(
                (Project.leader_id == member_id) | (ProjectMember.member_id == member_id)
            )

        if keyword:
            stmt = stmt.where(
                (Project.name.ilike(f"%{keyword}%")) |
                (Project.detail.ilike(f"%{keyword}%"))
            )

        if start_after:
            stmt = stmt.where(Project.start_date >= start_after)

        if end_before:
            stmt = stmt.where(Project.end_date <= end_before)

        if not include_deleted:
            stmt = stmt.where(Project.is_deleted == False)

        return int(await self.session.scalar(stmt) or 0)

    async def save(self, project: Project) -> Project:
        self.session.add(project)
        await self.session.flush()
        return project

    async def get_members_with_info(self, project_id: UUID) -> "list[tuple[Member, datetime]]":
        """
        프로젝트 멤버 정보와 합류일을 함께 조회해요.
        탈퇴한 회원(is_deleted=True)은 활성 팀원으로 보이지 않게 제외해요.
        """
        stmt = (
            select(Member, ProjectMember.joined_at)
            .join(ProjectMember, Member.id == ProjectMember.member_id)
            .where(ProjectMember.project_id == project_id, Member.is_deleted == False)
            .order_by(ProjectMember.joined_at.asc())
        )
        result = await self.session.execute(stmt)
        return result.all()

    async def get_member_ids(self, project_id: UUID, include_leader: bool = False) -> "list[UUID]":
        """
        프로젝트의 활성 멤버 ID 목록을 조회해요.
        탈퇴한 회원은 제외하고, 탈퇴한 팀장도 포함하지 않아요.
        """
        project = await self.get_by_id(project_id)
        if not project:
            return []

        stmt = (
            select(ProjectMember.member_id)
            .join(Member, Member.id == ProjectMember.member_id)
            .where(ProjectMember.project_id == project_id, Member.is_deleted == False)
        )
        result = await self.session.execute(stmt)
        member_ids = [row[0] for row in result.fetchall()]
        if include_leader:
            leader_active = await self.session.scalar(select(Member.id).where(
                Member.id == project.leader_id, Member.is_deleted == False,
            ))
            if leader_active and project.leader_id not in member_ids:
                member_ids.append(project.leader_id)
        return member_ids

    async def delete_member(self, project_id: UUID, member_id: UUID) -> None:
        """
        프로젝트에서 멤버를 제거해요.
        """
        stmt = select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.member_id == member_id
        )
        result = await self.session.execute(stmt)
        project_member = result.scalar()
        if project_member:
            await self.session.delete(project_member)

    async def save_invitation(self, invitation: ProjectInvitation) -> ProjectInvitation:
        self.session.add(invitation)
        await self.session.flush()
        return invitation

    async def cancel_pending(self, project_id: UUID, member_id: UUID | None = None, *, except_id: UUID | None = None):
        stmt = update(ProjectInvitation).where(ProjectInvitation.project_id == project_id,
                                               ProjectInvitation.status == InvitationStatus.PENDING)
        if member_id is not None:
            stmt = stmt.where(ProjectInvitation.member_id == member_id)
        if except_id is not None:
            stmt = stmt.where(ProjectInvitation.id != except_id)
        await self.session.execute(stmt.values(status=InvitationStatus.CANCELLED))

    async def recipient_invitation(self, token: str, member_id: UUID) -> ProjectInvitation | None:
        stmt = select(ProjectInvitation).where(
            ProjectInvitation.member_id == member_id, ProjectInvitation.is_deleted == False,
            ProjectInvitation.token == token,
        ).execution_options(populate_existing=True)
        return await self.session.scalar(stmt)

    async def invitation_history(self, project_id: UUID, member_id: UUID | None = None):
        stmt = (select(ProjectInvitation, Member.email, Member.username)
                .join(Member, Member.id == ProjectInvitation.member_id)
                .where(ProjectInvitation.project_id == project_id, ProjectInvitation.is_deleted == False,
                       Member.is_deleted == False)
                .order_by(func.coalesce(ProjectInvitation.sent_at, ProjectInvitation.created_at).desc()))
        if member_id:
            stmt = stmt.where(ProjectInvitation.member_id == member_id)
        return (await self.session.execute(stmt)).all()

    async def invitation(self, project_id: UUID, invitation_id: UUID) -> ProjectInvitation | None:
        return await self.session.scalar(select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id, ProjectInvitation.project_id == project_id,
            ProjectInvitation.is_deleted == False,
        ))

    async def get_member_count(self, project_id: UUID) -> int:
        """
        프로젝트에 남은 활성 팀원 수를 세요. 탈퇴한 회원은 프로젝트 삭제를 막지 않아요.
        """
        stmt = (
            select(func.count())
            .select_from(ProjectMember)
            .join(Member, Member.id == ProjectMember.member_id)
            .where(ProjectMember.project_id == project_id, Member.is_deleted == False)
        )
        return int(await self.session.scalar(stmt) or 0)

    async def is_member(self, project_id: UUID, member_id: UUID) -> bool:
        """
        사용자가 프로젝트의 리더이거나 멤버인지 확인해요.
        """
        # 리더인지 확인
        project_stmt = select(Project).where(Project.id == project_id, Project.leader_id == member_id)
        result = await self.session.execute(project_stmt)
        if result.scalar():
            return True

        # 멤버인지 확인
        member_stmt = select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.member_id == member_id
        )
        result = await self.session.execute(member_stmt)
        if result.scalar():
            return True

        return False

    async def soft_delete(self, project: Project) -> Project:
        """
        프로젝트를 소프트 삭제하고 연관된 하위 리소스(공지, 할일 등)도 함께 소프트 삭제해요.
        """
        from sqlalchemy import update, inspect
        
        now = datetime.now(timezone.utc)
        project.is_deleted = True
        project.deleted_at = now
        await self.session.execute(update(ProjectInvitation).where(
            ProjectInvitation.project_id == project.id,
            ProjectInvitation.status == InvitationStatus.PENDING,
        ).values(status=InvitationStatus.CANCELLED))

        # 프로젝트와 연관된 모든 관계(Relationship)를 찾아서 자동으로 소프트 삭제 처리
        mapper = inspect(Project)
        for rel in mapper.relationships:
            # 연관된 모델 클래스 (Notice, Work, Resource 등)
            related_model = rel.mapper.class_
            
            # 모델에 is_deleted와 project_id 컬럼이 모두 있는지 확인 (하위 리소스인지 확인)
            if hasattr(related_model, "is_deleted") and hasattr(related_model, "project_id"):
                # 해당 프로젝트의 하위 데이터들을 일괄 업데이트
                stmt = (
                    update(related_model)
                    .where(related_model.project_id == project.id)
                    .where(related_model.is_deleted == False)
                    .values(is_deleted=True, deleted_at=now)
                )
                await self.session.execute(stmt)

        await self.session.flush()
        await self.session.refresh(project)
        return project

    async def hard_delete(self, project: Project) -> None:
        await self.session.delete(project)
        await self.session.flush()