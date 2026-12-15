import asyncio
from uuid import uuid4

import pytest
from sqlmodel import select

from app.modules.notification.models import OutboxEvent
from app.modules.work.service import WorkService
from tests.work.test_collaboration import event, team, tiny_png

pytestmark = pytest.mark.asyncio


async def attach(team):
    return await team.call("worker", "POST", "/attachments", files={"file": ("result.png", tiny_png(), "image/png")})


@pytest.mark.parametrize("kind", ["result", "attachment"])
async def test_review_request_rejects_precommit_material_snapshot(team, session, monkeypatch, kind):
    initial = await event(team, "worker", "result", "visible result")
    assert initial.is_success, initial.text
    file = await attach(team)
    assert file.is_success, file.text
    activity = (await team.call("worker", suffix="/activity")).json()["data"]
    result, attachment = activity["events"]
    assert (result["kind"], attachment["kind"]) == ("result", "attachment")
    heads = {"result_event_id": result["id"], "attachment_event_id": attachment["id"]}

    writing, requester_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, get = WorkService.record, WorkService.get

    async def pause_before_record(self, row):
        if row.kind == kind:
            writing.set()
            await release.wait()
        return await record(self, row)

    async def observe_lock(self, *args, **kwargs):
        if writing.is_set() and kwargs.get("lock"):
            requester_entered.set()
        return await get(self, *args, **kwargs)

    monkeypatch.setattr(WorkService, "record", pause_before_record)
    monkeypatch.setattr(WorkService, "get", observe_lock)
    mutation = asyncio.create_task(event(team, "worker", "result", "unseen result") if kind == "result" else attach(team))
    request = None
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        request = asyncio.create_task(event(team, "worker", "request", reviewer_id=team.ids["peer"],
                                            expected_material=heads))
        # On an early response (e.g., the old API's 422), assert it instead of timing out.
        request.add_done_callback(lambda _: requester_entered.set())
        await asyncio.wait_for(requester_entered.wait(), timeout=5)
    finally:
        release.set()
        await asyncio.gather(mutation, *([request] if request is not None else []))
    changed, stale = mutation.result(), request.result()
    assert changed.is_success, changed.text
    assert stale.status_code == 409, stale.text
    assert stale.json()["code"] == "STALE_REVIEW_MATERIAL" and stale.json()["data"] is None
    latest = changed.json()["data"]
    assert latest["id"] not in stale.text

    activity = (await team.call("worker", suffix="/activity")).json()["data"]
    assert [row["kind"] for row in activity["events"]] == ["result", "attachment", kind]
    assert activity["review_request_id"] is None
    assert (await team.call("worker")).json()["data"]["review_status"] == "none"
    assert not (await session.scalars(select(OutboxEvent.id).where(
        OutboxEvent.payload["target_id"].astext == str(team.task.id),
    ))).all()

    fresh = await event(team, "worker", "request", reviewer_id=team.ids["peer"],
                        expected_material=heads | {f"{kind}_event_id": latest["id"]})
    assert fresh.is_success, fresh.text
    pinned = fresh.json()["data"]
    assert pinned["version"] == (2 if kind == "result" else 1)
    assert pinned["attachment_id"] == (latest if kind == "attachment" else attachment)["attachment_id"]


async def test_review_material_contract(team):
    empty_heads = {"result_event_id": None, "attachment_event_id": None}
    for value in (empty_heads, None):
        assert (await event(team, "worker", "result", expected_material=value)).status_code == 422
    for value in (None, {}, {"result_event_id": None}, empty_heads | {"extra": None}):
        assert (await event(team, "worker", "request", reviewer_id=team.ids["peer"],
                            expected_material=value)).status_code == 422
    unknown = str(uuid4())
    payload = dict(reviewer_id=team.ids["peer"], url="https://example.org/link")
    stale = await event(team, "worker", "request", **payload, expected_material=empty_heads | {"result_event_id": unknown})
    assert stale.status_code == 409 and unknown not in stale.text
    assert (await event(team, "worker", "request", **payload, expected_material=empty_heads)).is_success
    assert (await event(team, "worker", "request", **payload)).is_success