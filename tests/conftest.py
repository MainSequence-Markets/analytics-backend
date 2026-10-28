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


FAKE_VALMER_DATA_API_URL = "https://valmer-data-api.test"


@dataclass(frozen=True)
class _JsonResponse:
    status_code: int
    payload: object

    def json(self) -> object:
        return self.payload


def tabular_frame(rows: list[dict], *, meta: dict | None = None) -> dict:
    """A ``core.tabular_frame@v1`` payload as the Valmer data API sends it."""

    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    frame: dict = {"status": "ready", "columns": columns, "rows": rows}
    if meta is not None:
        frame["meta"] = meta
    return frame


class FakeValmerDataApi:
    """Answers Valmer data API routes in tests; ``calls`` records every request sent.

    ``on(method, path, answer)`` registers a payload, or a callable taking the recorded request
    and returning a payload or a ``(status_code, payload)`` pair.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.handlers: dict[tuple[str, str], object] = {}

    def on(self, method: str, path: str, answer: object) -> None:
        self.handlers[(method, path)] = answer

    def requests_to(self, path: str) -> list[dict]:
        return [call for call in self.calls if call["path"] == path]

    def request(self, method, url, *, json=None, params=None, headers=None) -> _JsonResponse:
        path = url.removeprefix(FAKE_VALMER_DATA_API_URL)
        call = {"method": method, "path": path, "json": json, "params": params}
        self.calls.append(call)
        answer = self.handlers.get((method, path))
        if answer is None:
            raise AssertionError(f"unexpected Valmer data API call {method} {path} {json or params}")
        result = answer(call) if callable(answer) else answer
        if isinstance(result, tuple):
            return _JsonResponse(*result)
        return _JsonResponse(200, result)


class _OfflineValmerDataApi:
    def request(self, method, url, **_kwargs):
        raise AssertionError(
            f"A test reached the Valmer data API ({method} {url}); use the valmer_data_api "
            "fixture of tests/conftest.py."
        )


@pytest.fixture(autouse=True)
def _offline_valmer_data_api(monkeypatch):
    """Give every test an offline Valmer data API client, so none can discover the real one."""

    from src.marketsanalytics.platform import valmer_api

    monkeypatch.setattr(
        valmer_api,
        "_CLIENT",
        valmer_api.ValmerDataClient(FAKE_VALMER_DATA_API_URL, session=_OfflineValmerDataApi()),
    )


@pytest.fixture
def valmer_data_api(monkeypatch) -> FakeValmerDataApi:
    """Answer the process's Valmer data API client from a ``FakeValmerDataApi``."""

    from src.marketsanalytics.platform import valmer_api

    fake = FakeValmerDataApi()
    monkeypatch.setattr(
        valmer_api,
        "_CLIENT",
        valmer_api.ValmerDataClient(FAKE_VALMER_DATA_API_URL, session=fake),
    )
    return fake
