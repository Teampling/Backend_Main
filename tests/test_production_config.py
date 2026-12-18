"""Regression checks for the production settings contract validated at deploy time.

Teampling/Deploy's release preflight (production_settings.py) loads ``app.core.config.settings``
and requires APP_ENV=production, canonical HTTPS FRONTEND_URL/CORS_ORIGINS and the outgoing
mail / public contact settings. These tests keep the Settings model compatible with that gate.
"""
import pytest
from pydantic import ValidationError

from app.core.config import Settings

PUBLIC_URL = "https://app.teampling.com"

# Field names read by the deploy preflight; renaming or removing one breaks production release.
DEPLOY_REQUIRED_FIELDS = (
    "APP_ENV",
    "FRONTEND_URL",
    "CORS_ORIGINS",
    "EMAIL_FROM",
    "PUBLIC_CONTACT_EMAIL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
)

PRODUCTION_ENV = {
    "APP_ENV": "production",
    "APP_NAME": "teampling-main-server",
    "FRONTEND_URL": PUBLIC_URL,
    "CORS_ORIGINS": PUBLIC_URL,
    "POSTGRES_DB": "teampling",
    "POSTGRES_USER": "app",
    "POSTGRES_PASSWORD": "placeholder",
    "POSTGRES_HOST": "db",
    "POSTGRES_PORT": "5432",
    "JWT_SECRET": "placeholder-secret",
    "SMTP_HOST": "smtp.example.org",
    "SMTP_PORT": 587,
    "SMTP_USER": "sender@example.org",
    "SMTP_PASSWORD": "placeholder-app-password",
    "EMAIL_FROM": "sender@example.org",
    "PUBLIC_CONTACT_EMAIL": "help@example.org",
}


def make_production_settings(**overrides):
    return Settings(_env_file=None, **{**PRODUCTION_ENV, **overrides})


def test_production_settings_expose_fields_required_by_deploy_preflight():
    settings = make_production_settings()

    assert settings.APP_ENV == "production"
    for field in DEPLOY_REQUIRED_FIELDS:
        assert getattr(settings, field, None), field

    origins = [origin.strip() for origin in settings.CORS_ORIGINS.split(",")]
    assert settings.FRONTEND_URL in origins
    assert origins == [PUBLIC_URL]


def test_production_settings_accept_multiple_explicit_https_cors_origins():
    settings = make_production_settings(CORS_ORIGINS=f" {PUBLIC_URL}, https://admin.teampling.com ")

    assert [origin.strip() for origin in settings.CORS_ORIGINS.split(",")] == [
        PUBLIC_URL,
        "https://admin.teampling.com",
    ]


def test_production_settings_reject_invalid_public_contact_email():
    with pytest.raises(ValidationError):
        make_production_settings(PUBLIC_CONTACT_EMAIL="not-an-email")


def test_legacy_entry_paths_redirect_to_configured_frontend_url(monkeypatch):
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "FRONTEND_URL", PUBLIC_URL)
    client = TestClient(app)

    index = client.get("/", follow_redirects=False)
    assert index.status_code in (302, 307)
    assert index.headers["location"] == PUBLIC_URL + "/"

    invite = client.get("/project/invite/accept?token=abc123", follow_redirects=False)
    assert invite.status_code in (302, 307)
    assert invite.headers["location"] == PUBLIC_URL + "/#invite/abc123"
