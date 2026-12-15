import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from app.modules.notification.models import OutboxEvent
from app.modules.project.models import ProjectMember
from app.modules.work.models import WorkEvent
from app.shared.enums import NotificationTargetType
from tests.work.test_collaboration import event, team

pytestmark = pytest.mark.asyncio
PRIVATE = "private activity text"
LINK = "https://example.test/private"


async def test_activity_routes_notify_only_relevant_teammates(team, session):
    peer, author, worker = (team.ids[role] for role in ("peer", "author", "worker"))
    assert (await team.call("author", "PATCH", json={"assignee_ids": [author, worker]})).is_success
    assert (await event(team, "worker", "result", url=LINK)).is_success
    first = (await event(team, "worker", "request", PRIVATE, reviewer_id=peer, url=LINK)).json()["data"]
    assert (await event(team, "worker", "comment", PRIVATE, url=LINK)).is_success
    await session.delete(await session.get(ProjectMember, (team.p.id, team.members["author"].id)))
    await session.commit()
    assert (await event(team, "peer", "changes", PRIVATE, review_request_id=first["id"])).is_success
    second = (await event(team, "worker", "request", PRIVATE, reviewer_id=peer)).json()["data"]
    assert (await event(team, "peer", "approve", PRIVATE, review_request_id=first["id"])).status_code == 409
    assert (await event(team, "peer", "approve", PRIVATE, review_request_id=second["id"])).is_success
    payload = col(OutboxEvent.payload)
    payloads = (await session.scalars(select(payload).where(
        payload["target_id"].astext == str(team.task.id),
        payload["action_type"].astext.in_(
            ["work_comment", "review_requested", "review_approved", "review_changes"],
        ),
    ).order_by(col(OutboxEvent.created_at)))).all()
    assert [(p["action_type"], set(p["recipient_ids"])) for p in payloads] == [
        ("review_requested", {peer}), ("work_comment", {author, peer}),
        ("review_changes", {worker}), ("review_requested", {peer}), ("review_approved", {worker}),
    ]
    for payload in payloads:
        assert len(payload["recipient_ids"]) == len(set(payload["recipient_ids"]))
        assert payload["project_id"] == str(team.p.id)
        assert payload["target_type"] == NotificationTargetType.WORK.value and payload["title"] == team.task.title
        assert payload["detail"] and PRIVATE not in payload["detail"] and LINK not in payload["detail"]


async def test_comment_and_outbox_roll_back_together(team, session, monkeypatch):
    payload = col(OutboxEvent.payload)
    notification = select(OutboxEvent).where(payload["target_id"].astext == str(team.task.id))
    comment = select(WorkEvent).where(WorkEvent.work_id == team.task.id, WorkEvent.kind == "comment")

    async def fail_commit(transaction):
        # Verify both inserts exist on this request's transaction, then fail after flush.
        assert (await transaction.scalar(notification)).payload["action_type"] == "work_comment"
        assert (await transaction.scalar(comment)).body == PRIVATE
        raise RuntimeError("simulated commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            await event(team, "worker", "comment", PRIVATE)

    assert await session.scalar(notification) is None
    assert await session.scalar(comment) is None
    assert (await team.call("author")).json()["data"]["comment_count"] == 0