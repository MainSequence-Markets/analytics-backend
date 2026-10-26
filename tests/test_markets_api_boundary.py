"""Markets Analytics reaches Markets through the Markets API (ms-markets ADR 0047).

``create_app()`` selects ms-markets' remote row backend; the portfolio, Index Studio and
pricing-registry reads are ``msm.api`` row calls or ``MarketsClient`` frame calls, never
compiled SQL on a Markets table. A fake remote backend stands in for the Markets API here:
it decodes each call's arguments exactly as the Markets API's rows route does and answers
with JSON, so these tests exercise the real dispatch, encoding and decoding offline.
"""

from __future__ import annotations

import ast
import json
import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.app.routers import portfolio_analytics as portfolio_router
from api.app.services.curve_analytics import controller as curve_controller
from api.app.services.portfolio_sources.mexico_fund_competition import groups, snapshot
from src.marketsanalytics.platform import markets_api

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

# The only modules that still compile SQL on Markets tables or attach them, and why. Each
# leaves this list when Markets serves what it reads.
REMAINING_DIRECT_MARKETS_ACCESS = {
    # Values above the 5,000-row values frame.
    "api/app/services/markets_runtime_reads.py",
    # Portfolios holding given assets (reverse lookup), with their groups.
    "api/app/services/portfolio_analytics/holdings.py",
    # Valmer-backed fixed income: Valmer tables joined to AssetTable.
    "api/app/services/fixed_income_analytics/bond_comparison.py",
    "api/app/services/fixed_income_analytics/bonds.py",
    "api/app/services/fixed_income_analytics/daily_movers.py",
    # The discount-curve storage a pricing binding points at (valuation context).
    "src/marketsanalytics/local_ms_markets/curve_data.py",
    # The runtime those routes attach.
    "src/marketsanalytics/platform/runtime.py",
}
DIRECT_MARKETS_ACCESS = re.compile(
    r"from msm\.models|msm\.repositories|compile_markets_statement|execute_markets_operation"
    r"|_active_context\(|resolve_registered_markets_meta_tables"
    r"|(msm|msm_portfolios|msm_pricing)\.(time_index|data_nodes)\.[a-z_.]*storage"
    r"|msm_pricing\.(models|meta_tables)"
)


class FakeMarketsApi:
    """A remote row backend that answers like the Markets API's rows route."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.handlers: dict[tuple[str, str], Callable[[dict[str, Any]], Any]] = {}

    def on(self, resource: str, operation: str, handler: Callable[[dict[str, Any]], Any]) -> None:
        self.handlers[(resource, operation)] = handler

    def call(self, resource: str, operation: str, arguments: dict[str, Any]) -> Any:
        from msm.api.remote import decode_arguments, registered_row_classes

        body = json.loads(json.dumps(arguments))
        decoded = decode_arguments(registered_row_classes()[resource], operation, body)
        self.calls.append((resource, operation, decoded))
        handler = self.handlers.get((resource, operation))
        if handler is None:
            pytest.fail(f"unexpected Markets API call {resource}.{operation}({decoded})")
        return json.loads(json.dumps(handler(decoded), default=str))


@pytest.fixture
def markets_api_fake() -> Iterator[FakeMarketsApi]:
    from msm.api import remote

    previous = remote.active_remote_backend()
    fake = FakeMarketsApi()
    remote.use_remote_backend(fake)
    try:
        yield fake
    finally:
        if previous is None:
            remote.use_runtime_backend()
        else:
            remote.use_remote_backend(previous)


def _uid() -> str:
    return str(uuid.uuid4())


def test_create_app_selects_the_markets_api_without_contacting_it(monkeypatch) -> None:
    from msm.api import remote
    from msm.client import LazyRemoteBackend, MarketsClient

    from api.app import main

    selected: list[Any] = []
    monkeypatch.setattr(remote, "active_remote_backend", lambda: None)
    monkeypatch.setattr(remote, "use_remote_backend", selected.append)
    monkeypatch.setattr(
        MarketsClient,
        "from_environment",
        classmethod(lambda cls, **_: pytest.fail("the Markets API is found on the first call")),
    )

    main.create_app()

    assert len(selected) == 1 and isinstance(selected[0], LazyRemoteBackend)


def test_markets_client_is_the_remote_backend_s_client(monkeypatch) -> None:
    from msm.api import remote
    from msm.client import LazyRemoteBackend

    client = object()
    monkeypatch.setattr(remote, "active_remote_backend", lambda: LazyRemoteBackend(lambda: client))

    assert markets_api.markets_client() is client


def test_runtime_row_calls_keep_legacy_routes_on_the_attached_runtime(markets_api_fake) -> None:
    from msm.api.assets import Asset
    from msm.api.remote import remote_backend_for

    assert remote_backend_for(Asset) is markets_api_fake
    with markets_api.runtime_row_calls():
        assert remote_backend_for(Asset) is None
    assert remote_backend_for(Asset) is markets_api_fake


def test_group_selection_is_set_based_row_calls_on_the_markets_api(markets_api_fake) -> None:
    group_uid, portfolio_uid = _uid(), _uid()
    markets_api_fake.on(
        "portfolio-group-membership",
        "filter",
        lambda args: [{"uid": _uid(), "portfolio_group_uid": group_uid, "portfolio_uid": portfolio_uid}],
    )
    markets_api_fake.on(
        "portfolio",
        "filter",
        lambda args: [{"uid": portfolio_uid, "unique_identifier": "FUND-A", "calendar_uid": _uid()}],
    )
    markets_api_fake.on(
        "portfolio-group",
        "filter",
        lambda args: [{"uid": group_uid, "unique_identifier": "peers", "display_name": "Peers"}],
    )

    selected = groups.selected_portfolios([group_uid])

    assert selected.to_dict(orient="records") == [
        {
            "portfolio_uid": portfolio_uid,
            "portfolio": "FUND-A",
            "portfolio_identifier": "FUND-A",
            "group_uid": group_uid,
            "group": "Peers",
        }
    ]
    assert [(resource, operation) for resource, operation, _ in markets_api_fake.calls] == [
        ("portfolio-group-membership", "filter"),
        ("portfolio", "filter"),
        ("portfolio-group", "filter"),
    ]
    _, _, membership_args = markets_api_fake.calls[0]
    assert membership_args["portfolio_group_uid__in"] == [uuid.UUID(group_uid)]
    assert markets_api_fake.calls[1][2]["uid__in"] == [uuid.UUID(portfolio_uid)]


def test_market_data_sets_and_curve_search_use_the_pricing_composites(markets_api_fake) -> None:
    markets_api_fake.on(
        "pricing-market-data-set",
        "filter",
        lambda args: [
            {"uid": _uid(), "set_key": "default", "display_name": "Default", "status": "ACTIVE"}
        ],
    )
    curve = {
        "uid": _uid(),
        "unique_identifier": "MXN_TIIE",
        "display_name": "MXN TIIE",
        "curve_type": "zero",
        "currency_code": "MXN",
        "quote_side": "mid",
        "status": "ACTIVE",
    }
    markets_api_fake.on(
        "curve",
        "list",
        lambda args: {"count": 1, "limit": 25, "offset": 0, "results": [curve]},
    )

    sets = curve_controller.market_data_sets_table()
    curves = curve_controller.curves_search_frame(query="tiie")

    assert sets["set_key"].tolist() == ["default"]
    # Curve.list returns its page as JSON; the rows still become Curve rows.
    assert curves.rows[0]["curve_identifier"] == "MXN_TIIE"
    assert curves.rows[0]["currency_code"] == "MXN"
    assert markets_api_fake.calls[0][2] == {"limit": 500, "status": "ACTIVE"}
    assert markets_api_fake.calls[1][2] == {"limit": 25, "search": "tiie", "status": "ACTIVE"}


def test_asset_names_and_tickers_come_from_asset_snapshots_latest(markets_api_fake) -> None:
    asset_uid = _uid()
    markets_api_fake.on(
        "asset-snapshots",
        "latest",
        lambda args: [
            {
                "asset_uid": asset_uid,
                "asset_identifier": "M_BONOS_310529",
                "asset_type": "bond",
                "snapshot_time": "2026-06-30T00:00:00+00:00",
                "name": "Bono M 310529",
                "ticker": "M 310529",
            },
            {"asset_uid": _uid(), "asset_identifier": "NO_SNAPSHOT", "asset_type": "bond"},
        ],
    )

    details = snapshot._asset_details_by_identifier(["M_BONOS_310529", "NO_SNAPSHOT", None, ""])

    assert markets_api_fake.calls == [
        ("asset-snapshots", "latest", {"asset_identifiers": ["M_BONOS_310529", "NO_SNAPSHOT"]})
    ]
    assert details["M_BONOS_310529"] == {
        "asset_uid": asset_uid,
        "asset_identifier": "M_BONOS_310529",
        "asset_type": "bond",
        "asset_name": "Bono M 310529",
        "asset_ticker": "M 310529",
    }
    assert details["NO_SNAPSHOT"]["asset_name"] is None


def test_curve_bindings_by_binding_key_are_a_remote_row_operation(markets_api_fake) -> None:
    from msm_pricing.api.market_data_bindings import PricingMarketDataSetCurveBinding

    set_uid, curve_uid = _uid(), _uid()
    markets_api_fake.on(
        "pricing-market-data-set-curve-binding",
        "filter_by_binding_keys",
        lambda args: [
            {
                "uid": _uid(),
                "market_data_set_uid": set_uid,
                "binding_key": "z_spread_base:index:abc:mid",
                "role_key": "z_spread_base",
                "selector_type": "index",
                "selector_key": "abc",
                "quote_side": "mid",
                "curve_uid": curve_uid,
                "status": "ACTIVE",
            }
        ],
    )

    (binding,) = PricingMarketDataSetCurveBinding.filter_by_binding_keys(
        market_data_set_uid=set_uid,
        binding_keys={"z_spread_base:index:abc:mid"},
        status="ACTIVE",
    )

    assert str(binding.curve_uid) == curve_uid
    assert markets_api_fake.calls[0][2]["binding_keys"] == ["z_spread_base:index:abc:mid"]


def _no_runtime(**_kwargs: Any) -> None:
    pytest.fail("this route reads the Markets API only")


@pytest.mark.parametrize(
    ("path", "body", "service", "attribute"),
    [
        ("/selected-portfolios", {"group_uids": []}, snapshot, "selected_portfolios_frame"),
        (
            "/latest-weights",
            {"group_uids": [], "include_asset_detail": False},
            snapshot,
            "latest_weights_frame",
        ),
        # Asset names and tickers come from AssetSnapshots.latest on the Markets API.
        ("/latest-weights", {"group_uids": []}, snapshot, "latest_weights_frame"),
        ("/portfolio-values", {"group_uids": []}, snapshot, "portfolio_values_frame"),
        ("/market-data-sets", {}, curve_controller, "market_data_sets_frame"),
        ("/curves/search", {"query": "tiie"}, curve_controller, "curves_search_frame"),
        (
            "/curves/portfolio-links",
            {"group_uids": [], "valuation_date": "2026-06-30"},
            curve_controller,
            "portfolio_curve_links_frame",
        ),
    ],
)
def test_markets_api_routes_never_wait_for_the_runtime(
    monkeypatch, path, body, service, attribute
) -> None:
    from api.app.transport.tabular import dataframe_to_tabular_frame

    frame = dataframe_to_tabular_frame(pd.DataFrame(), frame_id="f", operation_id="o")
    reached: list[bool] = []
    monkeypatch.setattr(portfolio_router, "require_core_markets_runtime", _no_runtime)
    monkeypatch.setattr(portfolio_router, "require_markets_runtime", _no_runtime)
    monkeypatch.setattr(service, attribute, lambda *args, **kwargs: reached.append(True) or frame)
    app = FastAPI()
    app.include_router(portfolio_router.router)

    response = TestClient(app).post(f"/workspace/portfolio-analytics{path}", json=body)

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert reached == [True]


def test_routes_that_read_large_values_wait_only_for_the_core_runtime(
    monkeypatch,
) -> None:
    from msm.api.assets import Asset
    from msm.api.remote import remote_backend_for

    stages: list[str] = []
    backends: list[Any] = []
    monkeypatch.setattr(portfolio_router, "require_core_markets_runtime", lambda **_: stages.append("core"))
    monkeypatch.setattr(portfolio_router, "require_markets_runtime", _no_runtime)

    def frame(**_kwargs):
        backends.append(remote_backend_for(Asset))
        return snapshot.errors_frame([])

    monkeypatch.setattr(snapshot, "portfolio_values_frame", frame)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    client = TestClient(app)

    response = client.post(
        "/workspace/portfolio-analytics/portfolio-values",
        json={"group_uids": [], "value_row_limit": snapshot.MARKETS_VALUES_FRAME_LIMIT + 1},
    )

    assert response.status_code == 200
    assert stages == ["core"]
    # Its row calls still go to the Markets API; only the gap read uses the runtime.
    from msm.api.remote import active_remote_backend

    assert backends == [active_remote_backend()]


def test_pricing_routes_run_their_row_calls_on_the_attached_runtime(monkeypatch) -> None:
    from msm.api.assets import Asset
    from msm.api.remote import remote_backend_for

    backends: list[Any] = []
    monkeypatch.setattr(portfolio_router, "require_markets_runtime", lambda **_: None)

    def frame(**_kwargs):
        backends.append(remote_backend_for(Asset))
        return snapshot.errors_frame([])

    monkeypatch.setattr(portfolio_router.analytics, "maturity_buckets_frame", frame)
    app = FastAPI()
    app.include_router(portfolio_router.router)

    response = TestClient(app).post(
        "/workspace/portfolio-analytics/maturity-buckets", json={"group_uids": []}
    )

    assert response.status_code == 200
    assert backends == [None]


def test_only_the_documented_modules_access_markets_tables_directly() -> None:
    found = {
        path.relative_to(REPOSITORY_ROOT).as_posix()
        for root in ("api", "src")
        for path in (REPOSITORY_ROOT / root).rglob("*.py")
        if DIRECT_MARKETS_ACCESS.search(path.read_text(encoding="utf-8"))
    }

    assert found == REMAINING_DIRECT_MARKETS_ACCESS


def test_api_backed_services_never_build_a_statement_on_a_markets_table() -> None:
    """The moved route families import no Markets table class, repository or runtime context."""

    modules = [
        "api/app/services/portfolio_sources/mexico_fund_competition/groups.py",
        "api/app/services/portfolio_sources/mexico_fund_competition/snapshot.py",
        "api/app/services/portfolio_sources/mexico_fund_competition/portfolio_data.py",
        "api/app/services/portfolio_sources/mexico_fund_competition/asset_universe.py",
        "api/app/services/portfolio_analytics/analytics.py",
        "api/app/services/index_studio.py",
        "api/app/routers/index_studio.py",
        "api/app/routers/portfolio_analytics.py",
    ]
    for module in modules:
        tree = ast.parse((REPOSITORY_ROOT / module).read_text(encoding="utf-8"))
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        forbidden = {
            name
            for name in imported
            if name.startswith(("msm.models", "msm.repositories", "sqlalchemy", "msm.bootstrap"))
            or ".storage" in name
        }
        assert not forbidden, f"{module} imports {sorted(forbidden)}"
        source = (REPOSITORY_ROOT / module).read_text(encoding="utf-8")
        assert "_active_context" not in source, module
