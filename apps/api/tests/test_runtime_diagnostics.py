import importlib
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError

from app.auth.email import EmailDeliveryError, EmailProviderConfigurationError
from app.auth.rate_limit import RateLimitConfigurationError, RateLimitDecision
from app.database import get_db
from app.diagnostics import log_failure
from app.main import app


@pytest.mark.parametrize("stage", ["rate_limit", "provider_configuration", "email_delivery"])
def test_authentication_failure_stage_logged_without_secrets(monkeypatch, caplog, stage):
    router = importlib.import_module("app.auth.router")

    def counters(*args, **kwargs):
        if stage == "rate_limit":
            raise RateLimitConfigurationError("private-configuration-marker")
        return RateLimitDecision(email_count=1, ip_count=1)

    class Provider:
        def send_magic_link(self, *args):
            raise EmailDeliveryError("private-provider-marker")

    def provider():
        if stage == "provider_configuration":
            raise EmailProviderConfigurationError("private-configuration-marker")
        return Provider()

    monkeypatch.setattr(router, "increment_request_counters", counters)
    monkeypatch.setattr(router, "generate_magic_link_token", lambda *args: "private-token-marker")
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[router.get_email_provider_factory] = lambda: provider
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.post(
                "/api/v1/auth/request-link", json={"email": "offline@example.org"}
            )
        assert response.status_code == 503
        assert f"operation=auth_{stage}" in caplog.text
        for value in (
            "private-configuration-marker",
            "private-provider-marker",
            "private-token-marker",
            "offline@example.org",
        ):
            assert value not in caplog.text + response.text
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


class DriverFailure(Exception):
    sqlstate = "42703"


def failure():
    return ProgrammingError(
        "private SQL", {"password": "secret-marker"}, DriverFailure("private URL")
    )


def test_diagnostics_never_render_exception_or_parameters(caplog):
    with caplog.at_level(logging.WARNING, logger="fynd.failures"):
        log_failure("catalog_list", failure())
    assert "exception=ProgrammingError sqlstate=42703" in caplog.text
    for secret in ("private SQL", "secret-marker", "private URL", "Traceback"):
        assert secret not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize(
    "path,operation",
    [
        ("/competitions", "catalog_list"),
        ("/categories", "catalog_categories"),
    ],
)
def test_catalog_failure_is_sanitized_and_identifiable(path, operation, caplog):
    class BrokenSession:
        def scalar(self, *args, **kwargs):
            raise failure()

        execute = scalar

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: BrokenSession()
    try:
        with TestClient(app) as client:
            response = client.get(path)
        assert response.status_code == 503
        assert response.json() == {"detail": {"status": "unavailable"}}
        assert f"operation={operation}" in caplog.text
        assert "sqlstate=42703" in caplog.text
        assert "secret-marker" not in caplog.text
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
