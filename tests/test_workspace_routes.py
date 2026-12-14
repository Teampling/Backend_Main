from app.main import app


def test_workspace_api_contracts_are_mounted():
    paths = app.openapi()["paths"]
    root = "/project/{project_id}/"
    expected = {
        "submission": {"get", "put"},
        "submission/report": {"post"},
        "submission/files.zip": {"get"},
        "coordination": {"get"},
        "work/{work_id}/revisions": {"get", "post"},
        "work-files": {"get"},
        "work/{work_id}/attachments/{attachment_id}/thumbnail": {"get"},
    }
    for path, methods in expected.items():
        assert methods <= set(paths.get(root + path, {})), path


def test_support_contact_only_uses_the_configured_public_address(monkeypatch):
    from fastapi.testclient import TestClient
    from app.core.config import settings
    client = TestClient(app)
    monkeypatch.setattr(settings, "PUBLIC_CONTACT_EMAIL", "help@example.org")
    assert client.get("/public/contact").json()["data"] == {"email": "help@example.org"}
    monkeypatch.setattr(settings, "PUBLIC_CONTACT_EMAIL", None)
    assert client.get("/public/contact").json()["data"] == {"email": None}
