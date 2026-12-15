import pytest
from sqlalchemy import select

from app.modules.notification.models import OutboxEvent
from .test_api import request_input, team  # noqa: F401

pytestmark = pytest.mark.asyncio


async def send(team, role="worker", kind="help", **values):
    result = await team.call(role, "POST", "/requests", json={**request_input(team, kind), **values})
    assert result.status_code == 201, result.text
    return result.json()["data"]


async def decide(team, request_id, action, role="peer"):
    result = await team.call(role, "PATCH", f"/requests/{request_id}", json={"action": action})
    assert result.status_code == 200, result.text


async def events(session, team):
    return (await session.scalars(select(OutboxEvent.payload).where(
        OutboxEvent.payload["project_id"].astext == str(team.project.id),
    ).order_by(OutboxEvent.created_at))).all()


@pytest.mark.parametrize("kind", ["help", "transfer"])
@pytest.mark.parametrize("action,status", [("accept", "accepted"), ("decline", "declined"), ("cancel", "cancelled")])
async def test_only_other_party_notified_once(team, session, kind, action, status):
    request_id = await send(team, kind=kind)
    actor = "worker" if action == "cancel" else "peer"
    target = "peer" if action == "cancel" else "worker"
    await decide(team, request_id, action, actor)
    duplicate = await team.call(actor, "PATCH", f"/requests/{request_id}", json={"action": action})
    assert duplicate.status_code == 409
    rows = await events(session, team)
    assert [row["action_type"] for row in rows] == [kind + "_requested", "coordination_" + status]
    assert [row["recipient_ids"] for row in rows] == [[str(team.members[r].id)] for r in ("peer", target)]
    assert all(row["target_id"] == request_id and row["title"] == "Alpha" for row in rows)
    assert "private" not in str(rows)


async def test_offline_review_and_resubmission_notify_the_correct_party(team, session):
    data = {"title": "현장 조사", "summary": "private", "reviewer_id": str(team.members["peer"].id)}
    response = await team.call("worker", "POST", "/offline", json=data)
    item = response.json()["data"]
    path = f"/offline/{item}"
    assert (await team.call("peer", "PATCH", path + "/review",
                            json={"action": "correct", "version": 1, "correction": "private"})).status_code == 200
    assert (await team.call("worker", "PUT", path,
                            json={**data, "version": 2, "reviewer_id": str(team.members["other"].id)})).status_code == 200
    assert (await team.call("other", "PATCH", path + "/review", json={"action": "confirm", "version": 3})).status_code == 200
    rows = await events(session, team)
    assert [row["action_type"] for row in rows] == ["contribution_requested", "contribution_correction",
                                                    "contribution_requested", "contribution_confirmed"]
    assert [row["recipient_ids"] for row in rows] == [[str(team.members[r].id)] for r in ("peer", "worker", "other", "worker")]
    assert all(row["target_id"] == item and row["title"] == data["title"] for row in rows)
    assert "private" not in str(rows)


async def test_dependency_events_are_idempotent_and_link_the_downstream_work(team, session):
    alpha, beta, _ = team.works
    path = f"/dependencies/{alpha.id}/{beta.id}"
    for method in ("PUT", "PUT", "DELETE", "DELETE"):
        assert (await team.call("worker", method, path)).status_code == 200
    rows = await events(session, team)
    assert [row["action_type"] for row in rows] == ["dependency_added", "dependency_removed"]
    assert all(row["target_id"] == str(alpha.id) and row["title"] == "Alpha" for row in rows)
    assert all(set(row["recipient_ids"]) == {str(team.members[r].id) for r in ("author", "other")} for row in rows)