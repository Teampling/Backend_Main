from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import update

from app.modules.coordination.models import CoordinationRequest
from app.modules.member.repository import MemberRepository
from app.modules.project.models import ProjectInvitation, ProjectMember
from app.modules.project.repository import ProjectRepository
from app.modules.project.service import ProjectService
from .test_api import team  # noqa: F401
from .test_inbox import decide, inbox, send

pytestmark = pytest.mark.asyncio


def project_service(session):
    return ProjectService(session, ProjectRepository(session), MemberRepository(session))


async def assert_requests(team, recipient, expected):
    response = await team.call(recipient)
    assert response.status_code == 200, response.text
    assert {row['id'] for row in response.json()['data']['requests']} == expected
    assert {row['id'] for row in await inbox(team, recipient)} == expected


@pytest.mark.parametrize('departure', ['leave', 'remove'])
async def test_leadership_preserves_requests_only_until_departure(team, session, departure):
    project = team.project.id
    author, peer = (team.members[role].id for role in ('author', 'peer'))
    service = project_service(session)
    incoming = await send(team, 'peer', recipient_id=str(author), remaining='private pending notes')
    outgoing = await send(team, 'author', remaining='private accepted notes')
    await decide(team, outgoing, 'accept')
    await service.transfer_leader(project, author, peer)
    await service.transfer_leader(project, peer, author)
    await service.transfer_leader(project, author, peer)
    # Each private request is visible to both endpoints in the project snapshot;
    # only the recipient sees it in the personal inbox.
    for role, received in [('author', incoming), ('peer', outgoing)]:
        response = await team.call(role)
        assert response.status_code == 200, response.text
        assert {row['id'] for row in response.json()['data']['requests']} == {incoming, outgoing}
        assert {row['id'] for row in await inbox(team, role)} == {received}

    if departure == 'leave':
        await service.leave_project(project, author)
    else:
        await service.remove_member(project, author)
    assert (await team.call('author')).status_code == 403
    assert await inbox(team, 'author') == []
    await assert_requests(team, 'peer', set())

    token = str(uuid4())
    session.add(ProjectInvitation(project_id=project, member_id=author, token=token,
                                  expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
    await session.commit()
    await service.answer_invitation(token, author, accept=True)
    await assert_requests(team, 'author', set())
    await service.transfer_leader(project, peer, author)
    await assert_requests(team, 'author', set())
    await assert_requests(team, 'peer', set())
    new = await send(team, recipient_id=str(author))
    await assert_requests(team, 'author', {new})
    response = await team.call('author', 'PATCH', f'/requests/{incoming}', json={'action': 'accept'})
    assert response.status_code == 409, response.text
    assert await session.get(ProjectMember, (project, author)) is None


async def test_request_does_not_reappear_when_returning_leader_is_promoted(team, session):
    project = team.project.id
    author, peer = (team.members[role].id for role in ('author', 'peer'))
    old = await send(team, recipient_id=str(author), remaining='private pending notes')
    await assert_requests(team, 'author', {old})
    service = project_service(session)
    await service.transfer_leader(project, author, peer)
    await service.leave_project(project, author)
    session.add(ProjectMember(project_id=project, member_id=author))
    await session.commit()
    await assert_requests(team, 'author', set())
    await service.transfer_leader(project, peer, author)
    await assert_requests(team, 'author', set())


@pytest.mark.parametrize('side', ['sender', 'recipient'])
async def test_ambiguous_legacy_leader_request_is_hidden_and_cannot_revive(team, session, side):
    project = team.project.id
    author, peer = (team.members[role].id for role in ('author', 'peer'))
    recipient = 'peer' if side == 'sender' else 'author'
    old = await (send(team, 'author') if side == 'sender' else send(team, recipient_id=str(author)))
    await session.execute(update(CoordinationRequest).where(CoordinationRequest.id == old)
                          .values({f'{side}_membership': None}))
    await session.commit()

    service = project_service(session)
    await assert_requests(team, recipient, set())
    await service.transfer_leader(project, author, peer)
    await service.transfer_leader(project, peer, author)
    await assert_requests(team, recipient, set())
    response = await team.call(recipient, 'PATCH', f'/requests/{old}', json={'action': 'accept'})
    assert response.status_code == 409, response.text
