"""Shared test setup for the request identity the API installs.

``api.app.main`` builds the application when it is imported, and the Main Sequence request
identity installed there picks its mode from the environment: any hosted deployment marker
selects signed caller assertions. The markers are removed before a test module imports the app,
so the suite always builds the local-mode app. Tests that need the hosted mode build their own
app with ``create_app()`` under a simulated deployment environment.

``create_app()`` also selects the Markets API as the backend of ``msm.api`` row calls; every
test runs with an offline stand-in instead, so no test can reach a Markets API.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import requests

HOSTED_IDENTITY_VARIABLES = (
    "APP_NAME",
    "FASTAPI_PUBLIC_BASE_URL",
    "FASTAPI_PUBLIC_INGRESS",
    "MAINSEQUENCE_CALLER_AUTH_MODE",
    "MAINSEQUENCE_CALLER_ASSERTION_ISSUER",
    "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL",
    "MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID",
)
for _name in HOSTED_IDENTITY_VARIABLES:
    os.environ.pop(_name, None)


@dataclass(frozen=True)
class _UsersMeResponse:
    status_code: int
    payload: dict[str, str]

    def json(self) -> dict[str, str]:
        return self.payload


@dataclass
class LocalCaller:
    """A platform user whose Bearer token the stand-in local backend accepts."""

    endpoint: str = "https://backend.example.test"
    uid: str = field(default_factory=lambda: str(uuid.uuid4()))
    username: str = "analyst"
    token: str = "local-session-token"
    backend_status: int = 200
    backend_error: Exception | None = None
    lookups: list[dict[str, str]] = field(default_factory=list)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def users_me(self, url, *, headers, timeout, allow_redirects) -> _UsersMeResponse:
        """Answer ``GET {MAINSEQUENCE_ENDPOINT}/api/v1/users/me/`` without a network."""

        self.lookups.append({"url": url, **headers})
        if self.backend_error is not None:
            raise self.backend_error
        if self.backend_status != 200:
            return _UsersMeResponse(self.backend_status, {"detail": "Backend error."})
        if url != f"{self.endpoint}/api/v1/users/me/" or headers != self.headers:
            return _UsersMeResponse(401, {"detail": "Invalid token."})
        return _UsersMeResponse(200, {"uid": self.uid, "username": self.username})


@pytest.fixture
def local_caller(monkeypatch) -> LocalCaller:
    """Authenticate local-mode requests against a stand-in for ``MAINSEQUENCE_ENDPOINT``."""

    caller = LocalCaller()
    monkeypatch.setenv("MAINSEQUENCE_ENDPOINT", caller.endpoint)
    monkeypatch.setattr(
        "mainsequence.server.fastapi.requests",
        SimpleNamespace(get=caller.users_me, RequestException=requests.RequestException),
    )
    return caller


class _OfflineMarketsApi:
    """The remote row backend while a test runs: the suite never calls the Markets API."""

    def call(self, resource, operation, arguments):
        raise AssertionError(
            f"A test reached the Markets API ({resource}.{operation}); patch the row call or "
            "use the FakeMarketsApi of tests/test_markets_api_boundary.py."
        )


@pytest.fixture(autouse=True)
def _offline_markets_api():
    """Replace the process's Markets API backend, which ``create_app()`` selects.

    Without this, a row call a test forgot to patch would discover and call the Markets API
    of the developer's signed-in Environment.
    """

    from msm.api import remote

    previous = remote.active_remote_backend()
    remote.use_remote_backend(_OfflineMarketsApi())
    yield
    if previous is None:
        remote.use_runtime_backend()
    else:
        remote.use_remote_backend(previous)
