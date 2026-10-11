"""The API installs the Main Sequence request identity and admits only authenticated callers.

The platform launcher (PodDeploymentOrchestrator) serves a FastAPI app only when
``app.state.mainsequence_request_identity`` declares the SDK integration installed, in the mode
the deployment requires (``assertion`` when hosted, ``local`` otherwise) and with the deployment's
exact public ingress. The release declares no public ingress, so every route requires a caller.
No route needs the caller's identity today; a handler that does calls ``User.get_logged_user()``.

The platform-signed assertion also states the caller's facts: its sorted active Team UIDs
(``team_uids``) and whether it is an admin of the application's Organization
(``is_organization_admin``). A requester-bound call carries the same facts for the person it works
for in ``requester``. Since mainsequence 9.0.18 an assertion without the facts, or with any other
claim, is rejected, so the simulated platform below signs them.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import Mock

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api.app import main as api_main
from mainsequence.client import RequestIdentityError, User
from mainsequence.server.caller_assertions import (
    ASSERTION_HEADER,
    ASSERTION_TYPE,
    CallerAssertionVerifier,
)
from mainsequence.server.fastapi import install_request_identity

RELEASE_UID = str(uuid.uuid4())
ENVIRONMENT_UID = str(uuid.uuid4())
OTHER_UID = str(uuid.uuid4())
ISSUER = "https://platform.example.test"
KEY_ID = "caller-key-1"
# What Django projects into the deployed pod. The release declares no public ingress.
HOSTED_ENVIRONMENT = {
    "APP_NAME": RELEASE_UID,
    "FASTAPI_PUBLIC_BASE_URL": f"https://{RELEASE_UID}.fapi-dev.main-sequence.app",
    "MAINSEQUENCE_CALLER_AUTH_MODE": "assertion",
    "MAINSEQUENCE_CALLER_ASSERTION_ISSUER": ISSUER,
    "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL": f"{ISSUER}/fastapi/caller-keys/",
    "MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID": ENVIRONMENT_UID,
    "FASTAPI_PUBLIC_INGRESS": "[]",
}


def _team_uids(count: int = 2) -> list[str]:
    return sorted(str(uuid.uuid4()) for _ in range(count))


@dataclass
class HostedDeployment:
    """The platform's caller-signing key, the user it vouches for and the facts it signs."""

    key: ed25519.Ed25519PrivateKey
    key_discovery: Mock
    caller_uid: str
    # What the platform states about the caller: its active Team UIDs, sorted, and whether it is
    # an admin of the application's Organization.
    team_uids: list[str] = field(default_factory=_team_uids)
    is_organization_admin: bool = False

    def assertion(
        self,
        *,
        key: ed25519.Ed25519PrivateKey | None = None,
        without: tuple[str, ...] = (),
        **claims,
    ) -> str:
        now = int(time.time())
        payload = {
            "iss": ISSUER,
            "aud": f"urn:mainsequence:fapi:{RELEASE_UID}",
            "sub": self.caller_uid,
            "resource_release_uid": RELEASE_UID,
            "organization_environment_uid": ENVIRONMENT_UID,
            "team_uids": self.team_uids,
            "is_organization_admin": self.is_organization_admin,
            "iat": now,
            "nbf": now,
            "exp": now + 120,
            **claims,
        }
        for name in without:
            del payload[name]
        return jwt.encode(
            payload,
            key or self.key,
            algorithm="EdDSA",
            headers={"kid": KEY_ID, "typ": ASSERTION_TYPE},
        )

    def headers(self, **claims) -> dict[str, str]:
        return {ASSERTION_HEADER: self.assertion(**claims)}


def requester(user_uid: str, *, team_uids: list[str] | None = None) -> dict[str, Any]:
    """The person a requester-bound call works for, with the facts the platform signs for them."""

    return {"sub": user_uid, "team_uids": team_uids or [], "is_organization_admin": False}


@pytest.fixture
def hosted(monkeypatch) -> HostedDeployment:
    """Simulate the deployed pod: Django's trust configuration and the platform's caller key."""

    for name, value in HOSTED_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    key = ed25519.Ed25519PrivateKey.generate()
    public = jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key(), as_dict=True)
    key_discovery = Mock(
        return_value={
            "keys": [
                {
                    "kid": KEY_ID,
                    "alg": "EdDSA",
                    "use": "sig",
                    **{name: public[name] for name in ("kty", "crv", "x")},
                }
            ]
        }
    )
    from_environment = CallerAssertionVerifier.from_environment.__func__
    # The verifier keeps reading its trust configuration from the environment; only the key
    # discovery request is answered in-process.
    monkeypatch.setattr(
        CallerAssertionVerifier,
        "from_environment",
        classmethod(lambda cls, **_: from_environment(cls, fetch_jwks=key_discovery)),
    )
    return HostedDeployment(key=key, key_discovery=key_discovery, caller_uid=str(uuid.uuid4()))


def _deployment_public_ingress() -> tuple[tuple[str, str], ...]:
    routes = json.loads(os.environ.get("FASTAPI_PUBLIC_INGRESS", "[]"))
    return tuple((route["method"], route["path"]) for route in routes)


def _app_with_caller_probe() -> tuple[FastAPI, list[str]]:
    """Build the real app and mount a test-only route that reports the resolved caller."""

    app = api_main.create_app()
    reached: list[str] = []

    @app.get("/test-only/caller")
    def caller(request: Request) -> dict[str, Any]:
        user = User.get_logged_user()
        requester = User.get_requester()
        reached.append(user.uid)
        return {
            "uid": user.uid,
            "username": user.username,
            "team_uids": list(user.team_uids),
            "is_organization_admin": user.is_organization_admin,
            "requester": None if requester is None else requester.model_dump(mode="json"),
            "state_uid": request.state.user_uid,
            "authorization": request.headers.get("authorization"),
        }

    return app, reached


def test_the_served_module_app_declares_the_request_identity() -> None:
    # The release serves `app` from api/app/main.py; the suite imports it in local mode.
    assert isinstance(api_main.app, FastAPI)
    assert api_main.app.state.mainsequence_request_identity == {
        "installed": True,
        "mode": "local",
        "public_ingress": (),
    }


def test_without_hosted_markers_the_declaration_is_local() -> None:
    app = api_main.create_app()

    assert app.state.mainsequence_request_identity == {
        "installed": True,
        "mode": "local",
        "public_ingress": (),
    }


@pytest.mark.parametrize("explicit_mode", [True, False], ids=["django-mode", "markers-only"])
def test_hosted_declaration_matches_the_deployment(hosted, monkeypatch, explicit_mode) -> None:
    if not explicit_mode:
        monkeypatch.delenv("MAINSEQUENCE_CALLER_AUTH_MODE")

    app = api_main.create_app()

    assert _deployment_public_ingress() == ()
    assert app.state.mainsequence_request_identity == {
        "installed": True,
        "mode": "assertion",
        "public_ingress": _deployment_public_ingress(),
    }


@pytest.mark.parametrize(
    "marker",
    [
        "APP_NAME",
        "FASTAPI_PUBLIC_BASE_URL",
        "MAINSEQUENCE_CALLER_ASSERTION_ISSUER",
        "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL",
    ],
)
def test_a_hosted_marker_without_trust_configuration_fails_startup(monkeypatch, marker) -> None:
    # Any hosted marker selects signed assertions. Without the rest of the trust configuration
    # the app does not start, instead of serving in local mode or without authentication.
    monkeypatch.setenv(marker, HOSTED_ENVIRONMENT[marker])

    with pytest.raises(RuntimeError):
        api_main.create_app()


def test_a_hosted_deployment_cannot_select_local_mode(hosted, monkeypatch) -> None:
    monkeypatch.setenv("MAINSEQUENCE_CALLER_AUTH_MODE", "local")

    with pytest.raises(RuntimeError, match="mode"):
        api_main.create_app()


def test_each_app_installs_the_request_identity_exactly_once() -> None:
    first, second = api_main.create_app(), api_main.create_app()

    assert first is not second
    for app in (first, second, api_main.app):
        assert [middleware.cls.__module__ for middleware in app.user_middleware] == [
            "mainsequence.server.fastapi"
        ]
        with pytest.raises(RuntimeError, match="already installed"):
            install_request_identity(app)


def test_a_signed_caller_is_the_logged_user(hosted) -> None:
    app, reached = _app_with_caller_probe()
    spoofed = {"X-User-UID": OTHER_UID, "X-Username": "someone-else"}

    with TestClient(app) as client:
        response = client.get("/test-only/caller", headers={**hosted.headers(), **spoofed})
        health = client.get("/health", headers=hosted.headers())

    # Signed assertions carry no username, and identity headers never override the proof.
    assert response.status_code == 200
    assert response.json() == {
        "uid": hosted.caller_uid,
        "username": None,
        "team_uids": hosted.team_uids,
        "is_organization_admin": False,
        "requester": None,
        "state_uid": hosted.caller_uid,
        "authorization": None,
    }
    assert reached == [hosted.caller_uid]
    assert health.status_code == 200
    assert health.json()["service"] == "markets-analytics-api"
    with pytest.raises(RequestIdentityError):
        User.get_logged_user()


def test_a_requester_bound_call_is_served_as_its_caller(hosted) -> None:
    # An application calling for a person stays the logged user. The person, with the person's
    # own facts, is only the requester; no route reads it today.
    app, reached = _app_with_caller_probe()
    person = requester(OTHER_UID, team_uids=_team_uids(1))

    response = TestClient(app).get("/test-only/caller", headers=hosted.headers(requester=person))

    assert response.status_code == 200
    assert response.json()["uid"] == hosted.caller_uid
    assert response.json()["team_uids"] == hosted.team_uids
    assert response.json()["requester"] == {
        "uid": OTHER_UID,
        "username": None,
        "team_uids": person["team_uids"],
        "is_organization_admin": False,
    }
    assert reached == [hosted.caller_uid]


def _expired(deployment: HostedDeployment) -> dict[str, str]:
    issued = int(time.time()) - 600
    return deployment.headers(iat=issued, nbf=issued, exp=issued + 120)


REJECTED_HOSTED_REQUESTS = {
    "missing assertion": lambda deployment: {},
    "malformed assertion": lambda deployment: {ASSERTION_HEADER: "not-a-jwt"},
    "expired assertion": _expired,
    "assertion for another release": lambda deployment: deployment.headers(
        aud=f"urn:mainsequence:fapi:{OTHER_UID}", resource_release_uid=OTHER_UID
    ),
    "assertion for another environment": lambda deployment: deployment.headers(
        organization_environment_uid=OTHER_UID
    ),
    "assertion from another issuer": lambda deployment: deployment.headers(
        iss="https://issuer.example.test"
    ),
    "forged signature": lambda deployment: deployment.headers(
        key=ed25519.Ed25519PrivateKey.generate()
    ),
    "lifetime over five minutes": lambda deployment: deployment.headers(exp=int(time.time()) + 600),
    "assertion without the caller's facts": lambda deployment: deployment.headers(
        without=("team_uids", "is_organization_admin")
    ),
    "team uids that are not a list": lambda deployment: deployment.headers(
        team_uids=deployment.team_uids[0]
    ),
    "unsorted team uids": lambda deployment: deployment.headers(
        team_uids=sorted(deployment.team_uids, reverse=True)
    ),
    "non-boolean admin flag": lambda deployment: deployment.headers(is_organization_admin="false"),
    "requester without the person's facts": lambda deployment: deployment.headers(
        requester={"sub": OTHER_UID}
    ),
    "assertion with an unexpected claim": lambda deployment: deployment.headers(scope="admin"),
    "duplicated assertion": lambda deployment: [
        (ASSERTION_HEADER, deployment.assertion()),
        (ASSERTION_HEADER, deployment.assertion()),
    ],
    "user uid header only": lambda deployment: {
        "X-User-UID": deployment.caller_uid,
        "X-Username": "analyst",
    },
    "numeric user id header": lambda deployment: {**deployment.headers(), "X-User-ID": "42"},
    "public ingress marker": lambda deployment: {
        "X-Public-Ingress": "1",
        "X-User-UID": deployment.caller_uid,
    },
}


@pytest.mark.parametrize("case", REJECTED_HOSTED_REQUESTS)
def test_hosted_requests_without_a_valid_assertion_are_rejected(hosted, case) -> None:
    app, reached = _app_with_caller_probe()

    response = TestClient(app).get(
        "/test-only/caller", headers=REJECTED_HOSTED_REQUESTS[case](hosted)
    )

    assert response.status_code == 401
    assert reached == []


def test_unavailable_caller_keys_fail_closed(hosted) -> None:
    hosted.key_discovery.side_effect = requests.ConnectionError("caller key host is down")
    app, reached = _app_with_caller_probe()

    response = TestClient(app).get("/test-only/caller", headers=hosted.headers())

    assert response.status_code == 503
    assert "key host" not in response.text
    assert reached == []


def test_a_local_bearer_caller_is_the_logged_user(local_caller) -> None:
    app, reached = _app_with_caller_probe()

    response = TestClient(app).get("/test-only/caller", headers=local_caller.headers)

    # The handler sees the caller, not the credential. Local mode carries no caller facts.
    assert response.status_code == 200
    assert response.json() == {
        "uid": local_caller.uid,
        "username": local_caller.username,
        "team_uids": [],
        "is_organization_admin": False,
        "requester": None,
        "state_uid": local_caller.uid,
        "authorization": None,
    }
    assert reached == [local_caller.uid]
    assert local_caller.lookups == [
        {
            "url": f"{local_caller.endpoint}/api/v1/users/me/",
            "Authorization": f"Bearer {local_caller.token}",
        }
    ]


REJECTED_LOCAL_REQUESTS = {
    "no authorization": lambda caller: {},
    "user uid header only": lambda caller: {"X-User-UID": caller.uid},
    "basic authorization": lambda caller: {"Authorization": f"Basic {caller.token}"},
    "token the backend rejects": lambda caller: {"Authorization": "Bearer expired-token"},
    "bearer with another user's uid header": lambda caller: {
        **caller.headers,
        "X-User-UID": OTHER_UID,
    },
    "numeric user id header": lambda caller: {**caller.headers, "X-User-ID": "42"},
}


@pytest.mark.parametrize("case", REJECTED_LOCAL_REQUESTS)
def test_local_requests_without_a_valid_bearer_token_are_rejected(
    local_caller, monkeypatch, case
) -> None:
    # The process's own SDK session is never the caller.
    monkeypatch.setenv("MAINSEQUENCE_ACCESS_TOKEN", "process-workload-token")
    app, reached = _app_with_caller_probe()

    response = TestClient(app).get(
        "/test-only/caller", headers=REJECTED_LOCAL_REQUESTS[case](local_caller)
    )

    assert response.status_code == 401
    assert reached == []


@pytest.mark.parametrize("failure", ["backend unreachable", "backend error", "no endpoint"])
def test_unavailable_local_authentication_fails_closed(local_caller, monkeypatch, failure) -> None:
    if failure == "backend unreachable":
        local_caller.backend_error = requests.ConnectionError("connection refused")
    elif failure == "backend error":
        local_caller.backend_status = 502
    else:
        monkeypatch.delenv("MAINSEQUENCE_ENDPOINT")
    app, reached = _app_with_caller_probe()

    response = TestClient(app).get("/test-only/caller", headers=local_caller.headers)

    assert response.status_code == 503
    assert reached == []


def _operations(app: FastAPI) -> list[tuple[str, str]]:
    """Every mounted operation with its path parameters filled in, plus FastAPI's own pages."""

    parameter = re.compile(r"\{[^}]+\}")
    operations = [
        (method.upper(), parameter.sub(OTHER_UID, path))
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    ]
    pages = (app.openapi_url, app.docs_url, app.swagger_ui_oauth2_redirect_url, app.redoc_url)
    return operations + [("GET", page) for page in pages]


@pytest.mark.parametrize("deployment", ["hosted", "local_caller"])
def test_every_route_rejects_requests_without_a_caller(request, deployment) -> None:
    request.getfixturevalue(deployment)
    app = api_main.create_app()
    assert app.state.mainsequence_request_identity["installed"] is True
    operations = _operations(app)
    assert len(operations) > 60

    with TestClient(app) as client:
        for method, path in operations:
            for headers in ({}, {"X-User-UID": OTHER_UID, "X-Username": "spoofed"}):
                response = client.request(
                    method, path, headers=headers, json={} if method == "POST" else None
                )
                assert response.status_code == 401, (method, path, headers)


def test_the_platform_launcher_accepts_the_app(hosted) -> None:
    """Run PodDeploymentOrchestrator's own startup check when it is importable.

    Include it with ``PYTHONPATH=<PodDeploymentOrchestrator checkout>/src``.
    """

    launcher = pytest.importorskip("pod_orchestrator.fastapi_auth")

    launcher.require_request_identity(
        api_main.create_app(), public_ingress=_deployment_public_ingress()
    )
    # The same check refuses an app built without the integration, as this one was before.
    with pytest.raises(RuntimeError, match="not installed"):
        launcher.require_request_identity(FastAPI(), public_ingress=_deployment_public_ingress())
