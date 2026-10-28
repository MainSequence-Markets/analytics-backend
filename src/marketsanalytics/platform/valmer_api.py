"""The Valmer data API as this application's only source of Valmer data (valmer-connectors ADR 0010).

Markets Analytics reads Valmer's vector, its asset details and the bond reads Valmer
composes over them through the Valmer data API, a FastAPI release of the
``valmer-connectors`` repository. It imports nothing from Valmer and holds no grant on
Valmer's tables. Valmer's curves, fixings and daily Index values come through Markets: the
pricing market-data set bindings and the Markets API's Index dataset routes.

The API is found on the first call, as the process's own identity, the way
``msm.client.discovery`` finds the Markets API: it is the FastAPI release
``valmer_data_api`` (from ``source_path: api/valmer_data_api/main.py``) of the
``valmer-connectors`` CodeRepository in the caller's Environment, which the deployed
workload User sees through ``reader`` on that repository's branch.
``ResourceRelease.resolve_runtime_access`` returns its URL and a short-lived token.
Overrides, for local development and pinned deployments:

- ``VALMER_DATA_API_URL`` (optionally with ``VALMER_DATA_API_TOKEN``): call this URL;
  without a token the caller's own platform session is sent.
- ``VALMER_DATA_API_RELEASE_UID``: use this release instead of searching for it.
- ``VALMER_DATA_API_RELEASE_NAME`` and ``VALMER_DATA_API_REPOSITORY_NAME``: the release
  name and repository name to search for.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import pandas as pd

VALMER_DATA_API_URL_ENV = "VALMER_DATA_API_URL"
VALMER_DATA_API_TOKEN_ENV = "VALMER_DATA_API_TOKEN"
VALMER_DATA_API_RELEASE_UID_ENV = "VALMER_DATA_API_RELEASE_UID"
VALMER_DATA_API_RELEASE_NAME_ENV = "VALMER_DATA_API_RELEASE_NAME"
VALMER_DATA_API_REPOSITORY_NAME_ENV = "VALMER_DATA_API_REPOSITORY_NAME"

DEFAULT_RELEASE_NAME = "valmer_data_api"
DEFAULT_REPOSITORY_NAME = "valmer-connectors"
API_PREFIX = "/api/v1"
DEFAULT_TIMEOUT = 60.0
DISCOVERY_TIMEOUT = 30.0
_RUNTIME_ACCESS_REQUEST_TIMEOUT = 20.0
MAX_IDENTIFIERS = 500
"""Most asset identifiers one Valmer data API request names."""
PAGE_SIZE = 25_000
"""Largest ``limit`` one paged Valmer data API request accepts."""
MAX_PAGES = 200
"""Safety bound on paging one read."""


class ValmerDataApiError(RuntimeError):
    """A Valmer data API call failed; ``status_code`` is ``None`` when no response came."""

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass(frozen=True)
class ValmerDataApiEndpoint:
    """Where the Valmer data API runs and how to authenticate to it."""

    url: str
    release_uid: str | None = None
    headers: Callable[[bool], dict[str, str]] | None = None
    """Return request headers; ``True`` asks for a fresh credential after a 401."""


def resolve_valmer_data_api_endpoint(
    *,
    timeout: float = DISCOVERY_TIMEOUT,
) -> ValmerDataApiEndpoint:
    """Select the Valmer data API from the overrides or by discovery in the caller's Environment."""

    explicit = os.environ.get(VALMER_DATA_API_URL_ENV, "").strip()
    if explicit:
        url = _validate_url(explicit)
        token = os.environ.get(VALMER_DATA_API_TOKEN_ENV, "").strip()
        if token:
            return ValmerDataApiEndpoint(
                url,
                headers=lambda _force: {"Authorization": f"Bearer {token}"},
            )
        return ValmerDataApiEndpoint(url, headers=_platform_session_headers)

    release_uid = os.environ.get(VALMER_DATA_API_RELEASE_UID_ENV, "").strip() or None
    if release_uid is None:
        release_uid = _discover_release_uid()
    return _release_endpoint(release_uid, timeout=timeout)


class ValmerDataClient:
    """Calls one Valmer data API deployment as the current process's identity.

    ``session`` is any object with ``request(method, url, json=..., params=..., headers=...)``
    returning a response with ``status_code`` and ``json()``: an ``httpx.Client`` by default,
    or a fake in tests. Tabular routes return pandas frames; ``vector/*`` frames carry a UTC
    ``time_index``, the other frames keep the values the API sent.
    """

    def __init__(
        self,
        base_url: str,
        *,
        headers: Callable[[bool], Mapping[str, str]] | None = None,
        session: Any | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self._headers = headers or (lambda _force: {})
        self._session = session
        self._session_lock = threading.Lock()
        self.timeout = timeout

    @classmethod
    def from_environment(cls, *, timeout: float = DEFAULT_TIMEOUT) -> ValmerDataClient:
        """Discover the Environment's Valmer data API, or use ``VALMER_DATA_API_URL``."""

        endpoint = resolve_valmer_data_api_endpoint()
        return cls(endpoint.url, headers=endpoint.headers, timeout=timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
    ) -> Any:
        """Send one request, refreshing the credential once after a 401."""

        url = f"{self.base_url}{path}"
        payload = _jsonable(json)
        query = _jsonable(params)
        response = self._send(method, url, json=payload, params=query, force=False)
        if response.status_code == 401:
            response = self._send(method, url, json=payload, params=query, force=True)
        if response.status_code >= 400:
            raise ValmerDataApiError(_error_detail(response), status_code=response.status_code)
        return response.json()

    def valuation_dates(self, *, limit: int = 400) -> list[dt.datetime]:
        """Vector valuation times, newest first."""

        payload = self.request(
            "GET",
            f"{API_PREFIX}/vector/valuation-dates/",
            params={"limit": limit},
        )
        return [_utc_datetime(value) for value in payload.get("valuation_dates") or []]

    def vector_snapshot(
        self,
        *,
        valuation_date: dt.date | None,
        columns: Sequence[str],
        asset_identifiers: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """Vector rows of one valuation date, every page."""

        request = {"valuation_date": valuation_date, "columns": list(columns)}
        if asset_identifiers is None:
            return _vector_frame(self._paged("/vector/snapshot/", request))
        return _concat(
            _vector_frame(self._paged("/vector/snapshot/", {**request, "asset_identifiers": batch}))
            for batch in _batches(asset_identifiers)
        )

    def vector_history(
        self,
        asset_identifiers: Sequence[str],
        *,
        start_date: dt.datetime | None,
        end_date: dt.datetime | None,
        columns: Sequence[str],
    ) -> pd.DataFrame:
        """Vector history of named instruments, every page."""

        request = {"start_date": start_date, "end_date": end_date, "columns": list(columns)}
        return _concat(
            _vector_frame(self._paged("/vector/history/", {**request, "asset_identifiers": batch}))
            for batch in _batches(asset_identifiers)
        )

    def vector_latest(
        self,
        asset_identifiers: Sequence[str],
        *,
        as_of: dt.datetime | None,
        columns: Sequence[str],
    ) -> pd.DataFrame:
        """The latest vector row per instrument at or before ``as_of``.

        When the latest-observation read fails, the API reduces a bounded history instead.
        """

        return _concat(
            _vector_frame(
                self.request(
                    "POST",
                    f"{API_PREFIX}/vector/latest/",
                    json={
                        "asset_identifiers": batch,
                        "as_of": as_of,
                        "columns": list(columns),
                    },
                )
            )
            for batch in _batches(asset_identifiers)
        )

    def asset_details(
        self,
        *,
        columns: Sequence[str],
        asset_identifiers: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """Valmer asset-detail rows, every page."""

        request = {"columns": list(columns)}
        if asset_identifiers is None:
            return _frame(self._paged("/assets/details/", request))
        return _concat(
            _frame(self._paged("/assets/details/", {**request, "asset_identifiers": batch}))
            for batch in _batches(asset_identifiers)
        )

    def asset_maturity(self, asset_identifiers: Sequence[str]) -> pd.DataFrame:
        """Static maturity fields keyed by Valmer and Markets identifiers alike."""

        return _concat(
            _frame(
                self.request(
                    "POST",
                    f"{API_PREFIX}/assets/maturity/",
                    json={"asset_identifiers": batch},
                )
            )
            for batch in _batches(asset_identifiers)
        )

    def bond_snapshot(self, **request: Any) -> pd.DataFrame:
        """Asset details joined with the vector on one valuation date.

        ``request`` holds the ``BondSnapshotRequest`` fields. Without ``limit`` every page is
        read; with it, at most that many rows.
        """

        limit = request.pop("limit", None)
        if limit is not None:
            return _frame(
                self.request(
                    "POST",
                    f"{API_PREFIX}/bonds/snapshot/",
                    json={**request, "limit": limit, "offset": 0},
                )
            )
        return _frame(self._paged("/bonds/snapshot/", request))

    def bond_history(self, **request: Any) -> pd.DataFrame:
        """Asset details joined with the vector over a time range, every page."""

        return _frame(self._paged("/bonds/history/", request))

    def bond_filters(
        self,
        *,
        valuation_date: dt.date | None,
        security_type: str | None,
        issuer: str | None,
    ) -> dict[str, Any]:
        """``BondFiltersResponse`` of one valuation date."""

        return self.request(
            "GET",
            f"{API_PREFIX}/bonds/filters/",
            params=_present(
                valuation_date=valuation_date,
                security_type=security_type,
                issuer=issuer,
            ),
        )

    def bond_search(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """One page of the bond search, as its ``core.tabular_frame@v1`` frame."""

        return self.request("POST", f"{API_PREFIX}/bonds/search/", json=dict(request))

    def bond_instrument(self, asset_identifier: str) -> dict[str, Any]:
        """``BondInstrumentResponse``, found by Valmer or Markets identifier."""

        return self.request(
            "GET",
            f"{API_PREFIX}/bonds/instrument/",
            params={"asset_identifier": asset_identifier},
        )

    def bond_comparison_filters(
        self,
        *,
        valuation_date: dt.date | None,
        security_type: str | None,
    ) -> dict[str, Any]:
        """``BondComparisonFiltersResponse`` of one valuation date."""

        return self.request(
            "GET",
            f"{API_PREFIX}/bond-comparison/filters/",
            params=_present(valuation_date=valuation_date, security_type=security_type),
        )

    def bond_comparison_universe(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """The Bond Comparison universe, as its ``core.tabular_frame@v1`` frame."""

        return self.request(
            "POST",
            f"{API_PREFIX}/bond-comparison/universe/",
            json=dict(request),
        )

    def _paged(self, route: str, request: Mapping[str, Any]) -> dict[str, Any]:
        """Read every page of a paged route and return one frame with all its rows."""

        frame: dict[str, Any] | None = None
        rows: list[Any] = []
        for _ in range(MAX_PAGES):
            page = self.request(
                "POST",
                f"{API_PREFIX}{route}",
                json={**request, "limit": PAGE_SIZE, "offset": len(rows)},
            )
            frame = frame or dict(page)
            page_rows = list(page.get("rows") or [])
            rows.extend(page_rows)
            if len(page_rows) < PAGE_SIZE:
                return {**frame, "rows": rows}
        raise ValmerDataApiError(
            f"More than {MAX_PAGES * PAGE_SIZE:,} Valmer rows match one {route} read; narrow it."
        )

    def _send(self, method: str, url: str, *, json: Any, params: Any, force: bool) -> Any:
        headers = dict(self._headers(force))
        return self._client().request(method, url, json=json, params=params, headers=headers)

    def _client(self) -> Any:
        if self._session is None:
            with self._session_lock:
                if self._session is None:
                    import httpx

                    self._session = httpx.Client(timeout=self.timeout)
        return self._session


_CLIENT: ValmerDataClient | None = None
_CLIENT_LOCK = threading.Lock()


def valmer_data_client() -> ValmerDataClient:
    """Return the process's Valmer data API client, found on its first use."""

    global _CLIENT
    if _CLIENT is None:
        with _CLIENT_LOCK:
            if _CLIENT is None:
                _CLIENT = ValmerDataClient.from_environment()
    return _CLIENT


def frame_meta(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Return a tabular frame's ``meta`` (route context such as ``total_rows``)."""

    meta = frame.get("meta")
    return dict(meta) if isinstance(meta, Mapping) else {}


def frame_rows(frame: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return a tabular frame's rows as dictionaries."""

    return [dict(row) for row in frame.get("rows") or [] if isinstance(row, Mapping)]


def _validate_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValmerDataApiError(
            "The Valmer data API URL must be an absolute HTTP(S) URL without credentials, "
            "query or fragment."
        )
    return value.rstrip("/")


def _platform_session_headers(force: bool) -> dict[str, str]:
    from mainsequence.client.utils import loaders

    return dict(loaders.refresh_headers(force=force))


def _discover_release_uid() -> str:
    from mainsequence.client import CodeRepository, CodeRepositoryBranch, ResourceRelease
    from mainsequence.code_repository_context import resolve_organization_environment_uid

    release_name = (
        os.environ.get(VALMER_DATA_API_RELEASE_NAME_ENV, "").strip() or DEFAULT_RELEASE_NAME
    )
    repository_name = (
        os.environ.get(VALMER_DATA_API_REPOSITORY_NAME_ENV, "").strip() or DEFAULT_REPOSITORY_NAME
    )
    environment_uid = str(resolve_organization_environment_uid("Valmer data API discovery"))
    candidates = [
        release
        for release in ResourceRelease.filter_admin(
            name=release_name, release_kind="fastapi", timeout=30
        )
        if getattr(release, "name", None) == release_name and getattr(release, "uid", None)
    ]
    branch_uids = sorted(
        {
            str(release.code_repository_branch_uid)
            for release in candidates
            if release.code_repository_branch_uid
        }
    )
    branches = {
        str(branch.uid): branch
        for branch in (
            CodeRepositoryBranch.filter(uid__in=branch_uids, timeout=30) if branch_uids else []
        )
    }
    repository_names: dict[str, str] = {}
    matches = []
    for release in candidates:
        branch = branches.get(str(release.code_repository_branch_uid))
        if branch is None or str(branch.organization_environment_uid) != environment_uid:
            continue
        repository_uid = str(branch.code_repository_uid)
        if repository_uid not in repository_names:
            repository = CodeRepository.get(uid=repository_uid)
            repository_names[repository_uid] = str(getattr(repository, "code_repository_name", ""))
        if repository_names[repository_uid] == repository_name:
            matches.append(release)
    if not matches:
        raise ValmerDataApiError(
            f"No visible Valmer data API (FastAPI release {release_name!r} of "
            f"{repository_name!r}) in Environment {environment_uid}. Grant this workload reader "
            f"on the {repository_name} branch in its workflow, or set "
            f"{VALMER_DATA_API_RELEASE_UID_ENV}."
        )
    if len(matches) != 1:
        raise ValmerDataApiError(
            f"More than one Valmer data API in Environment {environment_uid}; set "
            f"{VALMER_DATA_API_RELEASE_UID_ENV} to choose one."
        )
    return str(matches[0].uid)


def _release_endpoint(release_uid: str, *, timeout: float) -> ValmerDataApiEndpoint:
    access = _release_access(release_uid, timeout=timeout)
    url = _validate_url(str(access["rpc_url"]))
    state: dict[str, Any] = {"token": access["token"]}

    def headers(force: bool) -> dict[str, str]:
        if force:
            refreshed = _release_access(release_uid, timeout=timeout)
            if _validate_url(str(refreshed["rpc_url"])) != url:
                raise ValmerDataApiError(
                    "The Valmer data API endpoint changed; create a new client."
                )
            state["token"] = refreshed["token"]
        from mainsequence.client.utils import SessionJWTAuthProvider

        return dict(
            SessionJWTAuthProvider(access_token=state["token"], refresh_token="").get_headers()
        )

    return ValmerDataApiEndpoint(url, release_uid=release_uid, headers=headers)


def _release_access(release_uid: str, *, timeout: float) -> dict[str, Any]:
    from mainsequence.client import ResourceRelease
    from mainsequence.client.exceptions import TransportError

    release = ResourceRelease(uid=release_uid, release_kind="fastapi")
    deadline = time.monotonic() + timeout
    last_state = "no answer"
    while True:
        if time.monotonic() >= deadline:
            raise ValmerDataApiError(
                f"The Valmer data API did not become available within {timeout:g} s "
                f"(last state: {last_state})."
            )
        try:
            result = release.resolve_runtime_access(timeout=_RUNTIME_ACCESS_REQUEST_TIMEOUT)
        except TransportError as exc:
            last_state = type(exc).__name__
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            continue
        admission = result.runtime_access
        if (
            admission.state == "ready"
            and admission.can_request
            and result.routing.state == "routable"
        ):
            access = result.access
            if (
                not isinstance(access, dict)
                or access.get("mode") != "token"
                or not isinstance(access.get("rpc_url"), str)
                or not str(access.get("token") or "").strip()
            ):
                raise ValmerDataApiError(
                    "The Valmer data API returned no usable endpoint or token."
                )
            return access
        if admission.state != "waking":
            raise ValmerDataApiError(
                f"The Valmer data API is unavailable (state {admission.state!r}); "
                "check its deployment."
            )
        last_state = admission.state
        delay = max(0.05, (admission.retry_after_ms or 250) / 1000)
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))


def _error_detail(response: Any) -> str:
    try:
        body = response.json()
    except Exception:
        return getattr(response, "text", "") or f"HTTP {response.status_code}"
    if isinstance(body, Mapping):
        detail = body.get("detail")
        return detail if isinstance(detail, str) else str(detail)
    return str(body)


def _jsonable(value: Any) -> Any:
    """Encode dates and datetimes for the wire and drop unset (``None``) request fields."""

    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items() if item is not None}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def _present(**params: Any) -> dict[str, Any]:
    return {key: value for key, value in params.items() if value not in (None, "")}


def _batches(values: Sequence[str]) -> Iterator[list[str]]:
    items = list(dict.fromkeys(str(value) for value in values if str(value).strip()))
    for start in range(0, len(items), MAX_IDENTIFIERS):
        yield items[start : start + MAX_IDENTIFIERS]


def _frame(frame: Mapping[str, Any]) -> pd.DataFrame:
    columns = list(frame.get("columns") or [])
    return pd.DataFrame(frame_rows(frame), columns=columns or None)


def _vector_frame(frame: Mapping[str, Any]) -> pd.DataFrame:
    out = _frame(frame)
    if "time_index" in out.columns:
        out["time_index"] = pd.to_datetime(out["time_index"], utc=True, errors="coerce")
    return out


def _concat(frames: Iterator[pd.DataFrame]) -> pd.DataFrame:
    collected = [frame for frame in frames if not frame.empty or len(frame.columns)]
    if not collected:
        return pd.DataFrame()
    non_empty = [frame for frame in collected if not frame.empty]
    if not non_empty:
        return collected[0]
    return pd.concat(non_empty, ignore_index=True)


def _utc_datetime(value: Any) -> dt.datetime:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


__all__ = [
    "DEFAULT_RELEASE_NAME",
    "DEFAULT_REPOSITORY_NAME",
    "MAX_IDENTIFIERS",
    "PAGE_SIZE",
    "VALMER_DATA_API_RELEASE_NAME_ENV",
    "VALMER_DATA_API_RELEASE_UID_ENV",
    "VALMER_DATA_API_REPOSITORY_NAME_ENV",
    "VALMER_DATA_API_TOKEN_ENV",
    "VALMER_DATA_API_URL_ENV",
    "ValmerDataApiEndpoint",
    "ValmerDataApiError",
    "ValmerDataClient",
    "frame_meta",
    "frame_rows",
    "resolve_valmer_data_api_endpoint",
    "valmer_data_client",
]
