import pytest
from sqlalchemy import event, select

from app.modules.project.models import Project, ProjectMember
from app.modules.work.models import Work, WorkAssignee
from app.shared.enums import WorkState
from .test_api import request_input, team  # noqa: F401

pytestmark = pytest.mark.asyncio


async def inbox(team, role="peer"):
    response = await team.client.get("/coordination/inbox", headers={"role": role})
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def send(team, role="worker", kind="help", **values):
    result = await team.call(role, "POST", "/requests", json={**request_input(team, kind), **values})
    assert result.status_code == 201, result.text
    return result.json()["data"]


async def decide(team, request_id, action, role="peer"):
    result = await team.call(role, "PATCH", f"/requests/{request_id}", json={"action": action})
    assert result.status_code == 200, result.text


async def test_personal_inbox_across_projects_without_project_fanout(team, session, engine):
    help_id = await send(team)
    transfer_id = await send(team, kind="transfer")
    peer, author = team.members["peer"].id, team.members["author"].id
    now = team.project.start_date
    second = Project(name="Second", leader_id=peer, start_date=now, end_date=now)
    session.add(second)
    await session.flush()
    session.add(ProjectMember(project_id=second.id, member_id=author))
    work = Work(title="Second work", detail="private", author_id=author, project_id=second.id,
                start_date=now, end_date=now)
    session.add(work)
    await session.commit()
    response = await team.client.post(f"/project/{second.id}/coordination/requests", headers={"role": "author"},
                                      json={**request_input(team, "help"), "work_id": str(work.id)})
    assert response.status_code == 201
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        rows = await inbox(team)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert len(statements) <= 2
    assert [row["id"] for row in rows] == [response.json()["data"], transfer_id, help_id]
    assert rows[0]["project_name"] == "Second"
    assert rows[1]["kind"] == "transfer" and rows[1]["status"] == "pending"
    assert rows[2]["work_title"] == "Alpha" and rows[2]["sender_name"] == "worker"
    assert set(rows[2]["assignee_names"]) == {"worker", "other"}
    assert "private" not in str(rows)
    for role in ("author", "worker", "other", "outsider"):
        assert await inbox(team, role) == []
    second.is_deleted = True
    team.works[0].title = "Edited"
    await session.commit()
    assert [row["id"] for row in await inbox(team)] == [help_id]
    team.works[0].is_deleted = True
    await session.commit()
    assert await inbox(team) == []


async def test_inbox_help_does_not_reassign_and_ends_on_completion(team, session):
    help_id = await send(team, "author")
    await decide(team, help_id, "accept")
    rows = await inbox(team)
    assert [(row["id"], row["status"]) for row in rows] == [(help_id, "accepted")]
    assignees = await session.scalars(select(WorkAssignee.member_id).where(WorkAssignee.work_id == team.works[0].id))
    assert set(assignees) == {team.members[role].id for role in ("worker", "other")}
    transfer_id = await send(team, kind="transfer")
    await decide(team, transfer_id, "accept")
    assert [row["id"] for row in await inbox(team)] == [help_id]
    await send(team)
    team.works[0].state = WorkState.DONE
    await session.commit()
    assert await inbox(team) == []


@pytest.mark.parametrize("role", ["worker", "peer"])
async def test_leaving_or_rejoining_hides_previous_requests(team, session, role):
    await decide(team, await send(team), "accept")
    await send(team, kind="transfer")
    assert len(await inbox(team)) == 2
    key = team.project.id, team.members[role].id
    await session.delete(await session.get(ProjectMember, key))
    await session.commit()
    assert await inbox(team) == []
    session.add(ProjectMember(project_id=key[0], member_id=key[1]))
    await session.commit()
    assert await inbox(team) == []
    assert not any(item["status"] in {"accepted", "pending"} for item in
                   (await team.call("peer")).json()["data"]["requests"])


async def test_cancel_and_decline_remove_from_waiting(team):
    await decide(team, await send(team), "cancel", "worker")
    await decide(team, await send(team), "decline")
    assert await inbox(team) == []

async def test_inbox_redacts_notes_and_chat_derived_work_title(team):
    request_id = await send(team, "author", work_id=str(team.works[2].id),
                            remaining="private note: https://private.test", progress="not for help")
    [row] = await inbox(team)
    assert row == {
        "id": request_id, "kind": "help", "status": "pending", "sender_name": "author",
        "project_id": str(team.project.id), "project_name": "Release", "work_id": str(team.works[2].id),
        "work_title": "대화에서 만든 작업", "assignee_names": [],
    }
    [private_row] = (await team.call("peer")).json()["data"]["requests"]
    assert private_row["remaining"] == "private note: https://private.test"
    assert private_row["progress"] == ""
