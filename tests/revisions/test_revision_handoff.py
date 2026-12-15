import asyncio

import pytest

from app.modules.project.models import ProjectMember
from tests.revisions.test_required import mount_revisions, pending
from tests.work.test_collaboration import event, team

pytestmark = pytest.mark.asyncio


async def make_required(team):
    created = await team.call("peer", "POST", "/revisions", json=await pending(team))
    assert created.status_code == 201, created.text
    issue = created.json()["data"]
    return issue, f"/revisions/{issue['id']}"


async def respond(team, path, role, revision):
    evidence = (await event(team, role, "result")).json()["data"]
    return await team.call(role, "PATCH", path, json=dict(
        action="respond", revision=revision, response_event_id=evidence["id"], response_page=1,
        changed_location="고친 표",
    ))


@pytest.mark.parametrize("departed", [False, True], ids=["replaced", "departed"])
async def test_required_issue_can_be_transferred_to_active_replacement(team, session, departed):
    issue, path = await make_required(team)
    transfer = dict(action="transfer_owner", revision=1, owner_id=team.ids["lead"])
    assert (await team.call("author", "PATCH", path, json=transfer)).status_code == 409

    assignees = [team.ids["lead"]] + ([team.ids["worker"]] if departed else [])
    assert (await team.call("author", "PATCH", json={"assignee_ids": assignees})).is_success
    if departed:
        await session.delete(await session.get(ProjectMember, (team.p.id, team.members["worker"].id)))
        await session.commit()
    assert (await team.call("worker", "PATCH", path, json=transfer)).status_code == 403
    assert (await team.call("author", "PATCH", path, json=transfer | {"owner_id": team.ids["outsider"]})).status_code == 400
    attempts = await asyncio.gather(*(team.call("author", "PATCH", path, json=transfer) for _ in range(2)))
    assert sorted(reply.status_code for reply in attempts) == [200, 409]
    updated = next(reply.json()["data"] for reply in attempts if reply.is_success)
    assert (updated["status"], updated["revision"], updated["owner_id"]) == ("open", 2, team.ids["lead"])
    assert (await event(team, "lead", "request", reviewer_id=team.ids["peer"])).status_code == 409
    assert (await respond(team, path, "lead", 2)).is_success
    audit = (await team.call("author", suffix="/activity")).json()["data"]["events"]
    transfers = [row for row in audit if row["kind"] == "revision_owner_transferred"]
    assert len(transfers) == 1 and transfers[0]["actor_id"] == team.ids["author"]
    assert all(value in transfers[0]["body"] for value in (issue["id"], team.ids["worker"], team.ids["lead"]))


@pytest.mark.parametrize("departed", [False, True], ids=["replaced", "departed"])
async def test_current_reviewer_can_resolve_previous_reviewers_required_issue(team, session, departed):
    issue, path = await make_required(team)
    if departed:
        await session.delete(await session.get(ProjectMember, (team.p.id, team.members["peer"].id)))
        await session.commit()
    assert (await respond(team, path, "worker", 1)).is_success
    request = (await event(team, "worker", "request", reviewer_id=team.ids["lead"])).json()["data"]
    resolve = dict(action="resolve", revision=2)
    assert (await team.call("peer", "PATCH", path, json=resolve)).status_code == 403
    assert (await event(team, "lead", "approve", review_request_id=request["id"])).status_code == 409
    decision = await team.call("lead", "PATCH", path, json=resolve)
    assert decision.is_success, decision.text
    assert decision.json()["data"]["reviewer_id"] == team.ids["peer"]
    assert (await event(team, "lead", "approve", review_request_id=request["id"])).is_success
    audit = (await team.call("worker", suffix="/activity")).json()["data"]["events"]
    assert any(row["kind"] == "revision_resolved" and row["actor_id"] == team.ids["lead"]
               and row["body"].split() == [issue["id"], "3", request["id"]] for row in audit)


@pytest.mark.parametrize("next_reviewer", ["peer", "lead"], ids=["same-reviewer", "new-reviewer"])
async def test_historical_issue_cannot_reopen_after_newer_approval(team, next_reviewer):
    _, path = await make_required(team)
    assert (await respond(team, path, "worker", 1)).is_success
    assert (await team.call("peer", "PATCH", path, json=dict(action="resolve", revision=2))).is_success
    request = (await event(team, "worker", "request", reviewer_id=team.ids[next_reviewer])).json()["data"]
    assert (await event(team, next_reviewer, "approve", review_request_id=request["id"])).is_success
    assert (await team.call("worker", "PATCH", json={"state": "done"})).is_success

    reopened = await team.call("peer", "PATCH", path, json=dict(action="reopen", revision=3))
    assert reopened.status_code == (409 if next_reviewer == "peer" else 403), reopened.text
    current = (await team.call("worker")).json()["data"]
    assert (current["review_status"], current["state"]) == ("approved", "done")
    assert (await team.call("worker", suffix="/revisions")).json()["data"][0]["status"] == "resolved"


async def test_required_issue_cannot_reopen_for_former_assignee(team):
    _, path = await make_required(team)
    assert (await respond(team, path, "worker", 1)).is_success
    assert (await team.call("peer", "PATCH", path, json=dict(action="resolve", revision=2))).is_success
    assert (await team.call("author", "PATCH", json={"assignee_ids": [team.ids["lead"]]})).is_success
    reopened = await team.call("peer", "PATCH", path, json=dict(action="reopen", revision=3))
    assert reopened.status_code == 409, reopened.text
    assert (await event(team, "lead", "request", reviewer_id=team.ids["peer"])).is_success
