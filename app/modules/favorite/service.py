from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.favorite.models import Favorite
from app.modules.favorite.repository import FavoriteRepository
from app.modules.project.service import ProjectService


class FavoriteService:
    def __init__(
        self,
        session: AsyncSession,
        repository: FavoriteRepository,
        project_service: ProjectService,
    ):
        self.session = session
        self.repository = repository
        self.project_service = project_service

    async def favorite(self, project_id: UUID, member_id: UUID, desired: bool | None = None) -> bool:
        await self.project_service.locked_project(project_id)
        if not await self.project_service.is_member(project_id, member_id):
            raise AppError.forbidden("프로젝트 팀원만 고정할 수 있습니다.")
        current = await self.repository.get_by_project_member(project_id, member_id)
        # The legacy POST toggles; PUT explicitly sets a retry-safe value.
        enabled = current is None if desired is None else desired
        if enabled and not current:
            await self.repository.create_favorite(Favorite(project_id=project_id, member_id=member_id))
        elif not enabled and current:
            await self.repository.clear(project_id, member_id)
        await self.session.commit()
        return enabled
