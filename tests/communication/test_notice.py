import pytest
from sqlalchemy import select

from app.modules.notification.models import OutboxEvent


async def create_notice(team):
    path = f"/project/{team.project.id}/notice"
    response = await team.client.post(path, json={
        "project_id": str(team.project.id), "title": "Schedule", "detail": "Noon",
        "pinned": True, "requires_ack": True,
    })
    assert response.status_code == 201
    return path, response.json()["data"]


@pytest.mark.asyncio
async def test_notice_receipt_per_member_and_targeted_reminder(team, session):
    api = team.client
    path, notice = await create_notice(team)
    assert notice["pinned"] and notice["requires_ack"]
    assert notice["content_revision"] == 1
    item = f'{path}/{notice["id"]}'
    revision = {"content_revision": notice["content_revision"]}
    team.user = team.outsider
    assert (await api.post(item + "/ack", params=revision)).status_code == 403
    team.user = team.reader
    assert (await api.post(item + "/remind")).status_code == 403
    assert (await api.post(item + "/ack")).status_code == 422
    assert (await api.post(item + "/ack", params={"content_revision": 0})).status_code == 422
    for _ in range(2):
        assert (await api.post(item + "/ack", params=revision)).json()["data"]["acknowledged"]
    assert (await api.get(path)).json()["data"]["items"][0]["acknowledged"]
    team.user = team.leader
    assert not (await api.get(item)).json()["data"]["acknowledged"]
    assert (await api.post(item + "/remind")).json()["data"] == {"count": 1}
    assert (await api.patch(item, json={"detail": "Tomorrow"})).is_success
    payloads = (await session.scalars(select(OutboxEvent.payload).where(
        OutboxEvent.payload["target_id"].astext == notice["id"]
    ).order_by(OutboxEvent.created_at))).all()
    assert [p.get("action_type", p["event_type"]) for p in payloads] == ["notice_created", "notice_reminder", "notice_updated"]
    others = {str(team.reader.id), str(team.other.id)}
    assert [set(p["recipient_ids"]) for p in payloads] == [others, {str(team.other.id)}, others]


@pytest.mark.asyncio
async def test_notice_revision_preserves_pin_receipts_and_rejects_stale_edits(team, session):
    api = team.client
    path, notice = await create_notice(team)
    item = f'{path}/{notice["id"]}'
    ack = item + "/ack"
    revision = {"content_revision": notice["content_revision"]}
    team.user = team.reader
    assert (await api.post(ack, params=revision)).status_code == 200
    team.user = team.leader
    before = (await session.scalars(select(OutboxEvent.id))).all()
    pinned = (await api.patch(item, json={"pinned": False, "title": notice["title"]})).json()["data"]
    assert not pinned["pinned"]
    assert pinned["content_revision"] == notice["content_revision"]
    assert set((await session.scalars(select(OutboxEvent.id))).all()) == set(before)
    team.user = team.reader
    assert (await api.get(item)).json()["data"]["acknowledged"]
    team.user = team.other
    assert (await api.post(ack, params=revision)).status_code == 200
    team.user = team.leader
    new = (await api.patch(item, json={"detail": "Tomorrow"})).json()["data"]
    assert new["content_revision"] == notice["content_revision"] + 1
    assert len((await session.scalars(select(OutboxEvent.id))).all()) == len(before) + 1
    for member in (team.reader, team.other):
        team.user = member
        stale = await api.post(ack, params=revision)
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "NOTICE_CHANGED"
        assert not (await api.get(item)).json()["data"]["acknowledged"]
    current = {"content_revision": new["content_revision"]}
    assert (await api.post(ack, params=current)).status_code == 200
    team.user = team.leader
    disabled = (await api.patch(item, json={"requires_ack": False})).json()["data"]
    assert disabled["content_revision"] == new["content_revision"] + 1
    assert (await api.post(ack, params=current)).status_code == 409
    assert (await api.post(ack, params={"content_revision": disabled["content_revision"]})).status_code == 400
    assert (await api.post(item + "/remind")).status_code == 400