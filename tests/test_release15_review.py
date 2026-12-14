from datetime import datetime, timezone
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import AppError
from app.modules.coordination.router import write_service
from app.modules.coordination.rules import stale_transfer
from app.modules.favorite.models import Favorite  # noqa: F401
from app.modules.notice.models import Notice  # noqa: F401
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.revisions.models import RevisionIssue
from app.modules.submission import service as submission_service
from app.modules.work.schemas import ActivityIn, ChecklistIn
from app.modules.work.service import WorkService


@pytest.mark.asyncio
@pytest.mark.parametrize("leader", [True, False])
@pytest.mark.parametrize("active", [True, False])
async def test_coordination_writes_lock_active_actor(leader, active):
    project_id, actor, other = (uuid4() for _ in range(3))
    project = SimpleNamespace(id=project_id, leader_id=actor if leader else other)
    session = AsyncMock()
    actor_row = actor if active else None
    session.scalar.side_effect = [project, actor_row] if leader else [project, actor, actor_row]

    if active:
        service = await write_service(project_id, SimpleNamespace(id=actor), session)
        assert service.actor == actor
    else:
        with pytest.raises(AppError) as error:
            await write_service(project_id, SimpleNamespace(id=actor), session)
        assert error.value.status_code == 401

    assert session.scalar.await_count == (2 if leader else 3)
    query = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "members.is_deleted IS false FOR SHARE" in str(query)
    assert actor in query.params.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("rename", [True, False])
async def test_checklist_rename_stales_transfer_with_unchanged_counts(rename):
    before = datetime(2099, 1, 1, tzinfo=timezone.utc)
    actor, recipient, work_id, project_id = (uuid4() for _ in range(4))
    work = SimpleNamespace(
        author_id=actor, updated_at=before, state="doing", review_status="none", checklist_total=1, checklist_done=1,
    )
    offer = SimpleNamespace(sender_id=actor, recipient_id=recipient, work_updated_at=before, sender_assigned_at=before)
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(items=[{"id": str(uuid4()), "text": "Original", "done": True}])
    service = WorkService(session, Mock())
    service.get = AsyncMock(return_value=work)
    data = ChecklistIn(items=[{"text": "Renamed" if rename else "Original", "done": True}])

    await service.checklist(project_id, work_id, actor, data)

    assert (work.checklist_total, work.checklist_done, work.review_status) == (1, 1, "none")
    assert stale_transfer(offer, work, {actor: before}) is rename
    if rename:
        assert work.updated_at > before
        session.commit.assert_awaited_once()
    else:
        assert work.updated_at == before
        session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("leader_active", [True, False])
async def test_submission_uses_locked_active_members(monkeypatch, leader_active):
    project_id, participant, leader = (UUID(int=value) for value in (1, 2, 3))
    joined = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(id=project_id, leader_id=leader)
    session.get.return_value = None
    active_ids = [participant, leader] if leader_active else [participant]
    session.execute.side_effect = [
        Mock(all=Mock(return_value=[(participant, joined)])),
        Mock(scalars=Mock(return_value=active_ids)),
    ]
    monkeypatch.setattr(submission_service, "load_evidence", AsyncMock(return_value={}))

    submission = await submission_service.Submission(session, project_id, participant).load()

    expected = [(str(participant), joined.isoformat())]
    if leader_active:
        expected.append((str(leader), "leader"))
    assert list(submission.members.items()) == expected
    membership_query, member_query = (call.args[0] for call in session.execute.await_args_list)
    membership_sql = str(membership_query.compile(dialect=postgresql.dialect()))
    assert "ORDER BY project_members.member_id FOR SHARE" in membership_sql
    compiled = member_query.compile(dialect=postgresql.dialect())
    assert "members.is_deleted IS false" in str(compiled)
    assert "ORDER BY members.id FOR SHARE" in str(compiled)
    assert [participant, leader] in compiled.params.values()


@pytest.mark.asyncio
async def test_posting_result_without_review_stales_transfer():
    before = datetime(2026, 1, 1, tzinfo=timezone.utc)
    actor, recipient, work_id, project_id = (uuid4() for _ in range(4))
    work = SimpleNamespace(id=work_id, author_id=actor, updated_at=before, review_status="none", state="doing")
    offer = SimpleNamespace(sender_id=actor, recipient_id=recipient, work_updated_at=before, sender_assigned_at=before)
    service = WorkService(AsyncMock(), Mock())
    service.get = AsyncMock(return_value=work)
    service.result_version = AsyncMock(return_value=1)

    async def record(event):
        assert stale_transfer(offer, work, {actor: before})
        assert work.updated_at > before
        assert work.review_status == "none"
        return event

    service.record = record
    event = await service.post_activity(project_id, work_id, actor, ActivityIn(kind="result", body="Updated result"))
    assert event.version == 2


def test_revision_page_checks_explicitly_allow_absent_response(monkeypatch):
    migration = run_path(str(Path(__file__).resolve().parents[1] / "alembic/versions/71c0a1100007_revisions.py"))
    create_table = Mock()
    monkeypatch.setitem(migration["upgrade"].__globals__, "op", SimpleNamespace(create_table=create_table, create_index=Mock()))
    migration["upgrade"]()

    def page_check(items):
        return next(str(item.sqltext) for item in items if getattr(item, "name", None) == "ck_revision_issues_pages")

    expected = "page BETWEEN 1 AND 100000 AND (response_page IS NULL OR response_page BETWEEN 1 AND 100000)"
    assert page_check(RevisionIssue.__table__.constraints) == expected
    assert page_check(create_table.call_args.args) == expected
