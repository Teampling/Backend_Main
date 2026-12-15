from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.revisions.rules import validate_transition, validate_evidence


def event(seq, kind="result", actor=None, **fields):
    return SimpleNamespace(id=UUID(int=seq), kind=kind, actor_id=actor, body="결과",
                           created_at=datetime(2026, 12, 15, tzinfo=timezone.utc), **fields)


def test_actions_require_correct_role_state_and_revision():
    reviewer, owner = uuid4(), uuid4()
    issue = SimpleNamespace(reviewer_id=reviewer, owner_id=owner, revision=4, status="responded")
    validate_transition(issue, reviewer, "resolve", 4, current_reviewer=reviewer)
    for actor, action, revision, status in [
        (reviewer, "resolve", 3, 409), (owner, "resolve", 4, 403),
        (owner, "respond", 4, 409), (reviewer, "reopen", 4, 409),
    ]:
        with pytest.raises(AppError) as error:
            validate_transition(issue, actor, action, revision, current_reviewer=reviewer)
        assert error.value.status_code == status
    issue.status = "resolved"
    validate_transition(issue, reviewer, "reopen", 4, current_reviewer=reviewer)
    issue.status = "open"
    validate_transition(issue, owner, "respond", 4, current_reviewer=reviewer)


def test_successor_reviewer_cannot_resolve_own_correction():
    issue = SimpleNamespace(owner_id=uuid4(), reviewer_id=uuid4(), revision=2, status="responded")
    with pytest.raises(AppError) as denied:
        validate_transition(issue, issue.owner_id, "resolve", 2, current_reviewer=issue.owner_id)
    assert denied.value.status_code == 403


def test_response_must_reference_later_owner_material():
    owner = uuid4()
    original = event(2)
    validate_evidence(original, event(3, "attachment", owner, attachment_id=uuid4()), owner)
    for invalid in [event(2, actor=owner), event(1, actor=owner), event(3, "comment", owner),
                    event(3, actor=uuid4()), event(3, "attachment", owner, attachment_id=None)]:
        with pytest.raises(AppError):
            validate_evidence(original, invalid, owner)


def test_revision_api_declares_discriminated_actions_and_validates_payload():
    from fastapi import FastAPI
    from pydantic import TypeAdapter, ValidationError
    from app.modules.revisions.router import router
    from app.modules.revisions.schemas import CreateIssue, UpdateIssue

    app = FastAPI()
    app.include_router(router)
    contract = app.openapi()["paths"]["/project/{project_id}/work/{work_id}/revisions/{issue_id}"]["patch"]
    actions = contract["requestBody"]["content"]["application/json"]["schema"]["discriminator"]["mapping"]
    assert set(actions) == {"respond", "resolve", "reopen", "transfer_owner"}
    update = TypeAdapter(UpdateIssue)
    for invalid in [
        dict(action="resolve", revision=True),
        dict(action="reopen", revision=1, response_page=2),
        dict(action="transfer_owner", revision=1),
        dict(action="respond", revision=1, response_page=0, response_event_id=uuid4(), changed_location="영역"),
    ]:
        with pytest.raises(ValidationError):
            update.validate_python(invalid)

    data = dict(source_event_id=uuid4(), expected_head_id=uuid4(), owner_id=uuid4(),
                page=1, region="  하단  ", requested_change="행 추가\n형식 정리")
    assert CreateIssue.model_validate(data).region == "하단"
    with pytest.raises(ValidationError):
        CreateIssue.model_validate(data | {"requested_change": " \n "})


def test_migration_renders_postgresql_upgrade_and_downgrade():
    import importlib.util
    from io import StringIO
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    filename = Path(__file__).resolve().parents[2] / "alembic/versions/71c0a1100007_revisions.py"
    spec = importlib.util.spec_from_file_location("revision_migration", filename)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "71c0a1100006"

    output = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        migration.upgrade()
        migration.downgrade()
    ddl = output.getvalue()
    assert "CREATE TABLE revision_issues" in ddl
    assert "REFERENCES work_events (id) ON DELETE CASCADE" in ddl
    assert "CREATE INDEX ix_revision_issues_work_created" in ddl
    assert "DROP TABLE revision_issues" in ddl
