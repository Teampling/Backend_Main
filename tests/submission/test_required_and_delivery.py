import asyncio
from uuid import UUID

import pytest
from sqlmodel import col, select

from app.modules.notification.models import OutboxEvent
from app.modules.revisions import router as revisions
from app.modules.revisions.models import RevisionIssue
from app.modules.submission.service import Submission
from app.modules.work.models import Work, WorkAssignee, WorkAttachment, WorkEvent
from app.modules.work.repository import WorkRepository
from app.shared.enums import NotificationTargetType
from tests.submission.test_submission import condition, config, result, team
from tests.work.test_collaboration import blank_pdf

pytestmark = pytest.mark.asyncio


async def approved_file(team):
    review = await team.work("owner", "request", reviewer_id=team.ids["peer"])
    await team.work("peer", "approve", review_request_id=review["id"])
    return condition("file", work_id=str(team.task.id), event_id=str(team.file_event.id))


def legacy(team, required=True):
    return RevisionIssue(work_id=team.task.id, source_event_id=team.file_event.id,
                         reviewer_id=UUID(team.ids["peer"]), owner_id=UUID(team.ids["owner"]),
                         page=1, region="표", requested_change="단위", required=required)


async def test_approved_flag_alone_does_not_override_unresolved_changes(team, session):
    file = await approved_file(team)
    session.add(legacy(team, required=False))
    await session.commit()
    original = result(await team.call("lead", "PUT", json=config(team, [file])))
    assert original["ready"] and original["can_download"] and original["can_report"]
    session.add(legacy(team))
    await session.commit()
    status = result(await team.call("owner"))
    assert not status["ready"] and not status["can_download"] and not status["can_report"]
    assert status["checks"][0]["issue"] == "review"
    assert not (await WorkRepository(session).files(team.task.project_id, 1, 10))[0].approved
    for snapshot in [original["snapshot"], status["snapshot"]]:
        download = await team.call("owner", suffix="/files.zip", params={"snapshot": snapshot})
        assert download.status_code == 409
        report = await team.call("owner", "POST", "/report", json={"token": snapshot, "note": "제출"})
        assert report.status_code == 409


async def test_required_on_link_also_blocks_an_otherwise_valid_file_zip(team, session):
    link = await team.work("owner", "result", url="https://example.test/link")
    await approved_file(team)
    linked = condition("link", work_id=str(team.task.id), event_id=link["id"])
    other = Work(project_id=team.task.project_id, author_id=team.task.author_id, title="첨부", detail="",
                 start_date=team.task.start_date, end_date=team.task.end_date, review_status="approved",
                 reviewer_id=UUID(team.ids["peer"]))
    session.add(other)
    await session.flush()
    file = WorkAttachment(work_id=other.id, data=b"document")
    uploaded = WorkEvent(work_id=other.id, actor_id=other.author_id, kind="attachment", body="",
                         attachment_id=file.id, filename="document.pdf", content_type="application/pdf")
    session.add_all([file, uploaded,
                     WorkEvent(work_id=other.id, actor_id=other.author_id, kind="request", body="검토",
                               attachment_id=file.id, reviewer_id=other.reviewer_id),
                     WorkEvent(work_id=other.id, actor_id=other.reviewer_id, kind="approve", body="",
                               reviewer_id=other.reviewer_id)])
    await session.commit()
    doc = condition("file", work_id=str(other.id), event_id=str(uploaded.id))
    initial = result(await team.call("lead", "PUT", json=config(team, [doc, linked])))
    assert initial["can_download"]
    session.add(legacy(team))
    await session.commit()
    status = result(await team.call("lead"))
    assert not status["can_download"]


async def test_required_revision_serializes_with_stale_zip_and_report(team, session, monkeypatch):
    session.add(WorkAssignee(work_id=team.task.id, member_id=team.task.author_id))
    await session.commit()
    file = await approved_file(team)
    original = result(await team.call("lead", "PUT", json=config(team, [file])))
    assert original["can_download"]
    assert result(await team.call("owner"))["can_report"]
    path = f"/project/{team.task.project_id}/work/{team.task.id}/revisions"
    latest = result(await team.client.get(path.removesuffix("/revisions") + "/activity", headers={"role": "peer"}))
    request = next(e for e in latest["events"] if e["kind"] == "request")
    issue = dict(source_event_id=str(team.file_event.id), expected_head_id=request["id"], owner_id=team.ids["owner"],
                 page=1, region="표", requested_change="필수 수정")

    locked, release, loading = (asyncio.Event() for _ in range(3))
    invalidated, load = revisions.notify_evidence_invalidated, Submission.load
    load_count = 0

    async def pause(*args):
        locked.set()  # The revision owns the project share and work update locks at this point.
        await release.wait()
        await invalidated(*args)

    async def observe_load(self, *args, **kwargs):
        nonlocal load_count
        load_count += 1
        if load_count == 2:
            loading.set()
        return await load(self, *args, **kwargs)

    monkeypatch.setattr(revisions, "notify_evidence_invalidated", pause)
    monkeypatch.setattr(Submission, "load", observe_load)
    async with asyncio.TaskGroup() as tasks:
        mutation = tasks.create_task(team.client.post(path, headers={"role": "peer"}, json=issue))
        try:
            await asyncio.wait_for(locked.wait(), 5)
            zip_request = tasks.create_task(team.call("owner", suffix="/files.zip", params={"snapshot": original["snapshot"]}))
            report = tasks.create_task(team.call("owner", "POST", "/report", json={"token": original["snapshot"], "note": "제출"}))
            await asyncio.wait_for(loading.wait(), 5)
            assert not zip_request.done() and not report.done()
        finally:
            release.set()

    assert mutation.result().status_code == 201
    assert zip_request.result().status_code == report.result().status_code == 409
    state = result(await team.call("owner"))
    assert not state["ready"] and not state["can_download"] and state["report"] is None
    payload = col(OutboxEvent.payload)
    notice = await session.scalar(select(payload).where(
        payload["target_id"].astext == str(team.task.project_id), payload["action_type"].astext == "submission_invalidated",
    ))
    assert set(notice["recipient_ids"]) == {team.ids["lead"], team.ids["owner"]}


@pytest.mark.parametrize("replacement", ["result", "attachment"])
async def test_linked_replacement_invalidates_review_and_submission_until_fresh_approval(team, session, replacement):
    original_file = await approved_file(team)
    original = result(await team.call("lead", "PUT", json=config(team, [original_file])))
    submission = {"token": original["snapshot"], "note": "기존 접수"}
    assert result(await team.call("owner", "POST", "/report", json=submission))["report"]["current"]
    work_path = f"/project/{team.task.project_id}/work/{team.task.id}"
    selection = original_file
    if replacement == "attachment":
        uploaded = result(await team.client.post(work_path + "/attachments", headers={"role": "owner"},
                                files={"file": ("private-new.pdf", blank_pdf(), "application/pdf")}))
        selection = original_file | {"event_id": uploaded["id"]}
    else:
        await team.work("owner", "result", url="https://example.test/private-result")
    await team.work("owner", "result")  # More mutations while invalidated should not send another invalidation.
    status = result(await team.call("lead"))
    assert not status["ready"] and not status["can_download"] and not status["report"]["current"]
    assert (await team.call("lead", suffix="/files.zip", params={"snapshot": original["snapshot"]})).status_code == 409
    assert (await team.call("owner", "POST", "/report", json=submission)).status_code == 409
    activity = result(await team.client.get(work_path + "/activity", headers={"role": "peer"}))
    assert not any(row["kind"] == "changes" for row in activity["events"])

    payload = col(OutboxEvent.payload)
    events = (await session.scalars(select(payload).where(
        payload["project_id"].astext == str(team.task.project_id),
        payload["action_type"].astext.in_(["review_invalidated", "submission_invalidated"]),
    ).order_by(col(OutboxEvent.created_at)))).all()
    assert [(e["action_type"], e["target_id"], e["target_type"], e["recipient_ids"]) for e in events] == [
        ("review_invalidated", str(team.task.id), NotificationTargetType.WORK.value, [team.ids["peer"]]),
        ("submission_invalidated", str(team.task.project_id), NotificationTargetType.PROJECT.value, [team.ids["lead"]]),
    ]
    assert all(e["title"] == team.task.title and "private" not in e["detail"] for e in events)

    fresh = await team.work("owner", "request", reviewer_id=team.ids["peer"])
    await team.work("peer", "approve", review_request_id=fresh["id"])
    if selection != original_file:
        assert not result(await team.call("lead"))["can_download"]
        result(await team.call("lead", "PUT", json=config(team, [selection], revision=original["revision"])))
    recovered = result(await team.call("owner"))
    assert recovered["ready"] and recovered["can_download"] and recovered["can_report"]
    assert not recovered["report"]["current"] and recovered["snapshot"] != original["snapshot"]
    assert (await team.call("owner", suffix="/files.zip", params={"snapshot": recovered["snapshot"]})).is_success
    report = await team.call("owner", "POST", "/report", json={"token": recovered["snapshot"], "note": "다시 제출"})
    assert result(report)["report"]["current"]
