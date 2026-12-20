from sqlalchemy import and_, or_, tuple_
from sqlalchemy.orm import selectinload
from uuid import UUID
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select, func, update
from app.modules.chat.models import ChatRoom, ChatRoomMember, ChatMessage
from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectMember
from app.shared.enums import ChatRoomType

class ChatRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def lock_project(self, project_id: UUID):
        await self.session.execute(select(Project.id).where(Project.id == project_id).with_for_update())

    async def get_room_by_id(self, room_id: UUID) -> ChatRoom | None:
        stmt = (
            select(ChatRoom)
            .where(ChatRoom.id == room_id, ChatRoom.is_deleted == False)
            .options(selectinload(ChatRoom.members))
        )
        result = await self.session.execute(stmt)
        return result.scalar()

    async def get_rooms_by_project(self, project_id: UUID, member_id: UUID) -> list[ChatRoom]:
        """
        특정 프로젝트 내에서 해당 멤버가 속한 채팅방 목록을 조회해요.
        """
        stmt = (
            select(ChatRoom)
            .join(ChatRoomMember)
            .where(
                ChatRoom.project_id == project_id,
                ChatRoomMember.member_id == member_id,
                ChatRoom.is_deleted == False
            )
            .options(selectinload(ChatRoom.members))
            .execution_options(populate_existing=True)
            .order_by(ChatRoom.created_at.desc())
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_direct_room(self, project_id: UUID, member_a: UUID, member_b: UUID) -> ChatRoom | None:
        """
        프로젝트 내 두 멤버 간의 1:1 채팅방이 이미 존재하는지 확인해요.
        """
        # 두 멤버가 모두 포함된 1:1 채팅방 조회
        stmt = (
            select(ChatRoom)
            .where(
                ChatRoom.project_id == project_id,
                ChatRoom.type == ChatRoomType.DIRECT,
                ChatRoom.is_deleted == False
            )
            .join(ChatRoomMember)
            .where(ChatRoomMember.member_id.in_([member_a, member_b]))
            .options(selectinload(ChatRoom.members))
            .group_by(ChatRoom.id)
            .having(func.count(ChatRoomMember.member_id) == 2)
        )
        result = await self.session.execute(stmt)
        return result.scalar()

    async def get_group_room(self, project_id: UUID) -> ChatRoom | None:
        """
        프로젝트의 단체 채팅방을 조회해요.
        """
        stmt = (
            select(ChatRoom)
            .where(
                ChatRoom.project_id == project_id,
                ChatRoom.type == ChatRoomType.GROUP,
                ChatRoom.is_deleted == False
            )
            .options(selectinload(ChatRoom.members))
        )
        result = await self.session.execute(stmt)
        return result.scalar()

    async def save_room(self, room: ChatRoom) -> ChatRoom:
        self.session.add(room)
        await self.session.flush()
        return room

    async def add_member_to_room(self, room_id: UUID, member_id: UUID):
        member = ChatRoomMember(chat_room_id=room_id, member_id=member_id)
        self.session.add(member)
        await self.session.flush()

    async def save_message(self, message: ChatMessage) -> ChatMessage:
        self.session.add(message)
        await self.session.flush()
        await self.session.refresh(message, ["sender"])
        return message

    def _project_membership(self, member_id: UUID):
        return select(ProjectMember.project_id).where(ProjectMember.member_id == member_id)

    @staticmethod
    def _active_session(member_id: UUID, session_version: int):
        return and_(col(Member.id) == member_id, col(Member.is_deleted).is_(False),
                    col(Member.session_version) == session_version)

    async def is_project_participant(self, project_id: UUID, member_id: UUID, *, lock: bool = False,
                                     session_version: int | None = None) -> bool:
        project = select(Project.leader_id).where(Project.id == project_id, Project.is_deleted.is_(False))
        if session_version is not None:
            # FOR SHARE also holds the authenticated member row through the write.
            project = project.join(Member, self._active_session(member_id, session_version))
        if lock:
            project = project.with_for_update(read=True)
        leader_id = await self.session.scalar(project)
        if leader_id is None:
            return False
        if leader_id == member_id:
            return True
        membership = self._project_membership(member_id).where(ProjectMember.project_id == project_id)
        if lock:
            membership = membership.with_for_update(read=True)
        return await self.session.scalar(membership) is not None

    async def can_access_room(
            self, room_id: UUID, member_id: UUID, *,
            project_id: UUID | None = None, deleted: bool = False,
            session_version: int | None = None,
    ) -> bool:
        # Room memberships survive project removal and soft deletion.
        stmt = (select(ChatRoom.id).join(ChatRoomMember).join(Project, Project.id == ChatRoom.project_id)
                .where(ChatRoom.id == room_id, ChatRoomMember.member_id == member_id,
                       ChatRoom.is_deleted.is_(deleted), Project.is_deleted.is_(False),
                       or_(Project.leader_id == member_id, Project.id.in_(self._project_membership(member_id)))))
        if project_id is not None:
            stmt = stmt.where(ChatRoom.project_id == project_id)
        if session_version is not None:
            stmt = stmt.join(Member, self._active_session(member_id, session_version))
        return await self.session.scalar(stmt) is not None

    async def lock_room_for_member(self, room_id: UUID, member_id: UUID, *,
                                   session_version: int | None = None) -> ChatRoom | None:
        project_id = await self.session.scalar(select(ChatRoom.project_id).where(ChatRoom.id == room_id))
        if project_id is None or not await self.is_project_participant(
                project_id, member_id, lock=True, session_version=session_version):
            return None
        # Hold the authorization rows until the mutation commits.
        stmt = (select(ChatRoom).join(ChatRoomMember)
                .where(ChatRoom.id == room_id, ChatRoom.is_deleted.is_(False),
                       ChatRoomMember.member_id == member_id)
                .with_for_update(of=(ChatRoom, ChatRoomMember))
                .execution_options(populate_existing=True))
        return await self.session.scalar(stmt)

    async def message_context(self, room_id: UUID, message_id: UUID, limit: int) -> list[ChatMessage]:
        stmt = (select(ChatMessage).where(ChatMessage.chat_room_id == room_id, ChatMessage.is_deleted.is_(False))
                .options(selectinload(ChatMessage.sender)))
        anchor = await self.session.scalar(stmt.where(ChatMessage.id == message_id))
        if not anchor:
            return []
        position = tuple_(ChatMessage.created_at, ChatMessage.id)
        key = (anchor.created_at, anchor.id)
        after = stmt.where(position > key).order_by(ChatMessage.created_at, ChatMessage.id).limit(limit // 2)
        newer = list(await self.session.scalars(after))
        before = stmt.where(position < key).order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        older = await self.session.scalars(before.limit(limit - len(newer) - 1))
        return [*reversed(newer), anchor, *older]

    async def get_messages(self, room_id: UUID, limit: int = 50, offset: int = 0,
                           *, q: str | None = None) -> list[ChatMessage]:
        stmt = (
            select(ChatMessage)
            .where(ChatMessage.chat_room_id == room_id, ChatMessage.is_deleted == False)
            .options(selectinload(ChatMessage.sender))
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .offset(offset)
            .limit(limit)
        )
        if q:
            stmt = stmt.where(ChatMessage.content.icontains(q.strip(), autoescape=True))
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_message_by_id(self, message_id: UUID) -> ChatMessage | None:
        stmt = select(ChatMessage).where(ChatMessage.id == message_id, ChatMessage.is_deleted.is_(False))
        result = await self.session.execute(stmt)
        return result.scalar()

    async def get_last_messages(self, room_ids: list[UUID]) -> dict[UUID, ChatMessage]:
        """여러 방의 마지막 메시지를 DISTINCT ON으로 한 번에 조회해요."""
        if not room_ids:
            return {}
        # DISTINCT ON (chat_room_id) + created_at DESC → 방별 가장 최근 메시지 1건
        stmt = (
            select(ChatMessage)
            .where(ChatMessage.chat_room_id.in_(room_ids), ChatMessage.is_deleted == False)
            .options(selectinload(ChatMessage.sender))
            .distinct(ChatMessage.chat_room_id)
            .order_by(ChatMessage.chat_room_id, ChatMessage.created_at.desc())
        )
        result = await self.session.execute(stmt)
        return {message.chat_room_id: message for message in result.scalars().all()}

    async def is_room_member(self, room_id: UUID, member_id: UUID) -> bool:
        stmt = select(ChatRoomMember).where(
            ChatRoomMember.chat_room_id == room_id,
            ChatRoomMember.member_id == member_id
        )
        result = await self.session.execute(stmt)
        return result.scalar() is not None

    async def delete_room(self, room: ChatRoom) -> None:
        """채팅방을 소프트 삭제해요."""
        room.is_deleted = True
        room.deleted_at = datetime.now(timezone.utc)
        self.session.add(room)
        await self.session.flush()

    async def mark_as_read(self, room_id: UUID, member_id: UUID, message_id: UUID) -> None:
        await self.session.execute(
            update(ChatRoomMember)
            .where(
                ChatRoomMember.chat_room_id == room_id,
                ChatRoomMember.member_id == member_id,
            )
            .values(last_read_message_id = message_id)
        )

    async def get_unread_counts(self, room_ids: list[UUID], member_id: UUID) -> dict[UUID, int]:
        if not room_ids:
            return {}

        messages = ChatMessage.__table__
        membership = ChatRoomMember.__table__
        cursor = messages.alias("read_cursor")
        stmt = (
            select(messages.c.chat_room_id, func.count())
            .select_from(messages)
            .outerjoin(membership, and_(
                membership.c.chat_room_id == messages.c.chat_room_id,
                membership.c.member_id == member_id,
            ))
            .outerjoin(cursor, cursor.c.id == membership.c.last_read_message_id)
            .where(
                messages.c.chat_room_id.in_(room_ids),
                messages.c.is_deleted.is_(False),
                # Legacy cursors use a strict timestamp boundary, even for deleted markers.
                or_(membership.c.last_read_message_id.is_(None), messages.c.created_at > cursor.c.created_at),
            )
            .group_by(messages.c.chat_room_id)
        )
        result = await self.session.execute(stmt)
        return {room_id: count for room_id, count in result}
