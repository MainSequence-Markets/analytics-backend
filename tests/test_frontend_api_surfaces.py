"""Offline contract tests for the browser-facing FastAPI surfaces."""

from __future__ import annotations

import datetime as dt
import os
import sys
from types import SimpleNamespace

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from api.app import dependencies as api_dependencies
from api.app import main as api_main
from api.app.contracts.portfolio_analytics.api import (
    PortfolioSnapshotRequest,
)
from api.app.contracts.single_security import (
    SingleSecurityValuationRequest,
)
from api.app.dependencies import (
    REQUEST_RUNTIME_TIMEOUT,
    MarketsRuntimeStarting,
)
from api.app.main import app
from api.app.routers import (
    portfolio_analytics as portfolio_router,
)
from api.app.routers import single_security
from api.app.services.portfolio_analytics import analytics
from api.app.services.portfolio_sources.mexico_fund_competition import (
    groups,
    snapshot,
)
from api.app.services.single_security import valuation as single_security_service
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
)


def test_openapi_exposes_browser_application_routes() -> None:
    paths = app.openapi()["paths"]
    assert "/workspace/single-security/valuation/run" in paths
    assert "/workspace/single-security/curve-scenario/run" in paths
    assert "/workspace/data-operations/status/snapshot" not in paths
    assert "/workspace/portfolio-analytics/snapshot" in paths
    assert "/workspace/fixed-income-analytics/bonds/search" in paths
    assert "/workspace/index-studio/indexes" in paths
    assert not any(
        path.startswith(
            (
                "/workspace/portfolio-competition",
                "/workspace/debt-analysis",
                "/workspace/single-fi",
                "/workspace/pipeline-health",
            )
        )
        for path in paths
    )


def test_main_app_health(local_caller) -> None:
    with TestClient(api_main.app, headers=local_caller.headers) as client:
        response = client.get("/health")

        assert response.status_code == 200
        assert response.json()["service"] == "markets-analytics-api"


def test_main_app_startup_does_not_start_runtime_warmup(monkeypatch, local_caller) -> None:
    calls = []
    monkeypatch.setattr(
        api_dependencies,
        "start_markets_runtime_warmup",
        lambda: calls.append(True),
    )

    with TestClient(api_main.app, headers=local_caller.headers) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert calls == []


def test_group_search_accepts_picker_query_and_command_center_body(monkeypatch) -> None:
    captured: list[tuple[str, int]] = []
    frame = dataframe_to_tabular_frame(
        pd.DataFrame(
            [
                {
                    "group_uid": "7b4cd4f5-454e-4a54-b6e3-f9e30c60d7ae",
                    "unique_identifier": "peer-funds",
                    "display_name": "Peer funds",
                    "description": "Comparable fund group",
                }
            ]
        ),
        frame_id="portfolio_analytics.groups",
        operation_id="searchPortfolioGroups",
    )

    def fake_search_groups(query: str, *, limit: int):
        captured.append((query, limit))
        return pd.DataFrame(frame.rows)

    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("group search must not start the analytics runtime")
        ),
    )
    monkeypatch.setattr(groups, "search_groups", fake_search_groups)
    test_app = FastAPI()
    test_app.include_router(portfolio_router.router)

    with TestClient(test_app) as client:
        picker_response = client.get(
            "/workspace/portfolio-analytics/groups/search",
            params={"query": "peer", "limit": 50},
        )
        command_center_response = client.post(
            "/workspace/portfolio-analytics/groups/search",
            json={"query": "fund", "limit": 25},
        )

    assert picker_response.status_code == 200
    assert picker_response.json()["rows"][0]["display_name"] == "Peer funds"
    assert picker_response.json()["source"]["id"] == "searchPortfolioGroupsQuery"
    assert command_center_response.status_code == 200
    assert command_center_response.json()["source"]["id"] == "searchPortfolioGroups"
    assert captured == [("peer", 50), ("fund", 25)]


def _no_runtime(reason: str):
    return lambda **_kwargs: (_ for _ in ()).throw(AssertionError(reason))


def test_performance_snapshot_skips_weight_and_maturity_reads(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_build_selection_snapshot(**kwargs):
        captured.update(kwargs)
        return snapshot.SelectionSnapshot(group_uids=["group-1"])

    # Values within the Markets values frame's limit come from the Markets API alone.
    monkeypatch.setattr(
        portfolio_router,
        "require_core_markets_runtime",
        _no_runtime("performance reads the Markets API only"),
    )
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        _no_runtime("performance reads the Markets API only"),
    )
    monkeypatch.setattr(snapshot, "build_selection_snapshot", fake_build_selection_snapshot)
    monkeypatch.setattr(analytics, "snapshot_frames", lambda *_args, **_kwargs: {})

    response = portfolio_router.selection_snapshot(
        PortfolioSnapshotRequest(group_uids=["group-1"], sections=["performance"])
    )

    assert response.status == "ready"
    assert captured["include_portfolio_weights"] is False
    assert captured["include_portfolio_values"] is True
    assert captured["include_maturity_quotes"] is False


def test_overview_snapshot_skips_unneeded_data_reads(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_build_selection_snapshot(**kwargs):
        captured.update(kwargs)
        return snapshot.SelectionSnapshot(group_uids=["group-1"])

    monkeypatch.setattr(
        portfolio_router,
        "require_core_markets_runtime",
        _no_runtime("the overview reads the Markets API only"),
    )
    monkeypatch.setattr(snapshot, "build_selection_snapshot", fake_build_selection_snapshot)
    monkeypatch.setattr(analytics, "snapshot_frames", lambda *_args, **_kwargs: {})

    response = portfolio_router.selection_snapshot(
        PortfolioSnapshotRequest(group_uids=["group-1"], sections=["overview"])
    )

    assert response.status == "ready"
    assert captured["include_portfolio_weights"] is False
    assert captured["include_portfolio_values"] is False
    assert captured["include_maturity_quotes"] is False


def test_exposure_snapshot_waits_for_pricing_runtime(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_build_selection_snapshot(**kwargs):
        captured.update(kwargs)
        return snapshot.SelectionSnapshot(group_uids=["group-1"])

    monkeypatch.setattr(
        portfolio_router,
        "require_core_markets_runtime",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("exposures must wait for the pricing runtime")
        ),
    )
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(snapshot, "build_selection_snapshot", fake_build_selection_snapshot)
    monkeypatch.setattr(analytics, "snapshot_frames", lambda *_args, **_kwargs: {})

    response = portfolio_router.selection_snapshot(
        PortfolioSnapshotRequest(group_uids=["group-1"], sections=["exposures"])
    )

    assert response.status == "ready"
    assert captured["include_portfolio_weights"] is True
    assert captured["include_maturity_quotes"] is True
    assert captured["include_portfolio_values"] is False


def test_token_exposure_snapshot_reads_the_markets_api_only(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_build_selection_snapshot(**kwargs):
        captured.update(kwargs)
        return snapshot.SelectionSnapshot(group_uids=["group-1"])

    # Weights and asset names come from the Markets API (AssetSnapshots.latest).
    monkeypatch.setattr(
        portfolio_router,
        "require_core_markets_runtime",
        _no_runtime("token exposure reads the Markets API only"),
    )
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("token exposure must not wait for pricing")
        ),
    )
    monkeypatch.setattr(snapshot, "build_selection_snapshot", fake_build_selection_snapshot)
    monkeypatch.setattr(analytics, "snapshot_frames", lambda *_args, **_kwargs: {})

    response = portfolio_router.selection_snapshot(
        PortfolioSnapshotRequest(group_uids=["group-1"], sections=["token_exposures"])
    )

    assert response.status == "ready"
    assert captured["include_portfolio_weights"] is True
    assert captured["include_maturity_quotes"] is False


def test_maturity_exposure_snapshot_waits_for_pricing_runtime(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_build_selection_snapshot(**kwargs):
        captured.update(kwargs)
        return snapshot.SelectionSnapshot(group_uids=["group-1"])

    monkeypatch.setattr(
        portfolio_router,
        "require_core_markets_runtime",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("maturity exposure must wait for pricing")
        ),
    )
    monkeypatch.setattr(portfolio_router, "require_markets_runtime", lambda **_kwargs: None)
    monkeypatch.setattr(snapshot, "build_selection_snapshot", fake_build_selection_snapshot)
    monkeypatch.setattr(analytics, "snapshot_frames", lambda *_args, **_kwargs: {})

    response = portfolio_router.selection_snapshot(
        PortfolioSnapshotRequest(group_uids=["group-1"], sections=["maturity_exposures"])
    )

    assert response.status == "ready"
    assert captured["include_portfolio_weights"] is True
    assert captured["include_maturity_quotes"] is True


def test_runtime_status_endpoint_starts_runtime_warmup(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_runtime_status(*, start: bool):
        captured["start"] = start
        return {
            "status": "starting",
            "core_status": "starting",
            "message": "Markets runtime is attaching.",
            "elapsed_seconds": 1.0,
            "stages": [
                {
                    "key": "core",
                    "label": "Markets and portfolio data",
                    "status": "starting",
                    "detail": "Resolving and attaching 2 registered MetaTables.",
                    "model_count": 2,
                    "models": ["AssetTable", "PortfolioTable"],
                    "elapsed_seconds": 1.0,
                }
            ],
        }

    monkeypatch.setattr(portfolio_router, "runtime_status", fake_runtime_status)
    test_app = FastAPI()
    test_app.include_router(portfolio_router.router)

    with TestClient(test_app) as client:
        response = client.get("/workspace/portfolio-analytics/runtime/status")

    assert response.status_code == 200
    assert response.json()["status"] == "starting"
    assert response.json()["stages"][0]["models"] == [
        "AssetTable",
        "PortfolioTable",
    ]
    assert captured == {"start": True}


def test_runtime_status_waits_once_for_pricing_and_exposes_retry_after(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_require_runtime(**kwargs):
        captured.update(kwargs)
        raise MarketsRuntimeStarting("Pricing runtime is still starting.")

    monkeypatch.setattr(portfolio_router, "require_markets_runtime", fake_require_runtime)
    test_app = FastAPI()
    test_app.include_router(portfolio_router.router)

    with TestClient(test_app) as client:
        response = client.get(
            "/workspace/portfolio-analytics/runtime/status",
            params={"wait_for": "pricing", "wait_timeout_seconds": 30},
        )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert captured == {"timeout": 30.0}


def test_snapshot_returns_503_while_runtime_is_starting(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_require_runtime(**kwargs):
        captured.update(kwargs)
        raise MarketsRuntimeStarting("Markets runtime is still starting; retry in a few seconds.")

    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        fake_require_runtime,
    )
    test_app = FastAPI()
    test_app.include_router(portfolio_router.router)

    with TestClient(test_app) as client:
        # Exposures read Valmer maturity data on the pricing runtime.
        response = client.post(
            "/workspace/portfolio-analytics/snapshot",
            json={"group_uids": ["group-1"], "sections": ["exposures"]},
        )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert "still starting" in response.json()["detail"]
    assert captured == {"timeout": REQUEST_RUNTIME_TIMEOUT}
    assert REQUEST_RUNTIME_TIMEOUT > 0


def test_section_frame_builder_returns_only_holdings_payload() -> None:
    frames = analytics.snapshot_frames(
        snapshot.SelectionSnapshot(group_uids=[]),
        sections=["holdings"],
    )
    assert set(frames) == {
        "selected_groups",
        "selected_portfolios",
        "latest_weights",
    }


def test_overview_returns_only_analytical_selection_context() -> None:
    frames = analytics.snapshot_frames(
        snapshot.SelectionSnapshot(
            group_uids=[],
            weights=pd.DataFrame([{"asset_identifier": "asset-1"}]),
        ),
        sections=["overview"],
    )

    assert set(frames) == {"selected_groups", "selected_portfolios"}


def test_single_security_route_keeps_runtime_objects_behind_frames(monkeypatch) -> None:
    frame = dataframe_to_tabular_frame(
        pd.DataFrame([{"asset_identifier": "TEST", "value": 101.2}]),
        frame_id="test.single_security",
        operation_id="testSingleSecurity",
    )
    monkeypatch.setattr(single_security, "require_markets_runtime", lambda: None)
    monkeypatch.setattr(
        single_security_service,
        "run_single_security_analysis",
        lambda **_kwargs: {
            "total_base_price": 101.2,
            "dirty_price_units_preview": 9_881.42,
            "asset_detail": {"identifier": "TEST"},
            "pricing_detail": {"instrument_type": "bond"},
        },
    )
    monkeypatch.setattr(
        single_security_service,
        "result_frames",
        lambda _outputs: {"source_frame": frame},
    )

    response = single_security._run_single_security(
        SingleSecurityValuationRequest(
            asset_identifier="TEST",
            valuation_date=dt.date(2026, 7, 16),
        ),
        None,
    )

    assert response.status == "ready"
    assert response.total_base_price == 101.2
    assert response.frames["source_frame"]["rows"][0]["asset_identifier"] == "TEST"
    assert response.asset_detail == {"identifier": "TEST"}


def test_single_security_route_reports_missing_valuation_as_error(monkeypatch) -> None:
    error_frame = dataframe_to_tabular_frame(
        pd.DataFrame(
            [
                {
                    "asset_identifier": "MISSING",
                    "stage": "pricing_details",
                    "message": "current pricing details are missing",
                    "severity": "error",
                }
            ]
        ),
        frame_id="single_security.pricing_errors",
        operation_id="singleSecurityPricingErrorsFrame",
    )
    monkeypatch.setattr(single_security, "require_markets_runtime", lambda: None)
    monkeypatch.setattr(
        single_security_service,
        "run_single_security_analysis",
        lambda **_kwargs: {
            "total_base_price": None,
            "dirty_price_units_preview": None,
            "asset_detail": {"identifier": "MISSING"},
            "pricing_detail": {},
        },
    )
    monkeypatch.setattr(
        single_security_service,
        "result_frames",
        lambda _outputs: {"pricing_errors": error_frame},
    )

    response = single_security._run_single_security(
        SingleSecurityValuationRequest(
            asset_identifier="MISSING",
            valuation_date=dt.date(2026, 7, 18),
        ),
        None,
    )

    assert response.status == "error"
    assert response.total_base_price is None
    assert response.frames["pricing_errors"]["rows"][0]["stage"] == "pricing_details"


def test_single_security_propagates_selected_market_data_set_to_valuation(monkeypatch) -> None:
    input_frame = pd.DataFrame(columns=["ready_for_valuation"])
    bundle = SimpleNamespace(
        input_frame=input_frame,
        errors=[],
        assets_by_identifier={},
        quotes_by_identifier={},
    )
    position = SimpleNamespace(lines=[])
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        single_security_service.position_sources,
        "single_asset_position_source",
        lambda **_kwargs: (pd.DataFrame([{"asset_identifier": "TEST"}]), []),
    )
    monkeypatch.setattr(
        single_security_service.curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value),
    )
    def build_inputs(_source_frame, *, as_of):
        captured["quote_as_of"] = as_of
        return bundle

    monkeypatch.setattr(
        single_security_service.valuation_service,
        "build_valuation_inputs",
        build_inputs,
    )

    def build_position(_bundle, *, market_data_set):
        captured["market_data_set"] = market_data_set
        return position

    monkeypatch.setattr(
        single_security_service.valuation_service,
        "build_valuation_position",
        build_position,
    )
    monkeypatch.setattr(
        single_security_service.valuation_service,
        "price_valuation_position",
        lambda _position, **_kwargs: SimpleNamespace(
            errors=[],
            price_breakdown=pd.DataFrame(),
            analytics_lines=pd.DataFrame(),
            analytics_totals=pd.DataFrame(),
            cashflows=pd.DataFrame(),
            total_price=None,
        ),
    )

    single_security_service.run_single_security_analysis(
        asset_identifier="TEST",
        target_notional=1_000_000,
        valuation_date=dt.date(2026, 7, 18),
        market_data_set="risk_manager",
    )

    assert captured == {
        "market_data_set": "risk_manager",
        "quote_as_of": dt.datetime(2026, 7, 18, 23, 59, 59, 999999, tzinfo=dt.UTC),
    }


def test_single_security_prices_with_shared_role_aware_curve_context(monkeypatch) -> None:
    bundle = SimpleNamespace(
        input_frame=pd.DataFrame(columns=["ready_for_valuation"]),
        errors=[],
        assets_by_identifier={},
        quotes_by_identifier={},
    )
    line = SimpleNamespace(metadata_json={})
    position = SimpleNamespace(lines=[line])
    pricing_context = object()
    line_curves = {0: [SimpleNamespace(role_key="z_spread_base")]}
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        single_security_service.position_sources,
        "single_asset_position_source",
        lambda **_kwargs: (pd.DataFrame([{"asset_identifier": "TEST"}]), []),
    )
    monkeypatch.setattr(
        single_security_service.curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value),
    )
    monkeypatch.setattr(
        single_security_service.valuation_service,
        "build_valuation_inputs",
        lambda _source_frame, **_kwargs: bundle,
    )
    monkeypatch.setattr(
        single_security_service.valuation_service,
        "build_valuation_position",
        lambda _bundle, *, market_data_set: position,
    )
    monkeypatch.setattr(
        single_security_service.curve_controller,
        "prepare_pricing_context",
        lambda *_args, **_kwargs: pricing_context,
    )

    def resolve_line_curves(_position, **kwargs):
        captured["resolve_context"] = kwargs["pricing_context"]
        captured["latest_observation"] = kwargs["use_latest_curve_observation"]
        captured["market_data_set"] = kwargs["market_data_set"]
        return line_curves, [], {}, None, []

    monkeypatch.setattr(
        single_security_service.curve_controller,
        "resolve_line_curves",
        resolve_line_curves,
    )
    monkeypatch.setattr(
        single_security_service.curve_controller,
        "z_spread_base_handles_by_line",
        lambda _line_curves: {0: "benchmark-handle"},
    )
    monkeypatch.setattr(
        single_security_service,
        "compute_observed_z_spread_overlays",
        lambda *_args, **_kwargs: [
            SimpleNamespace(
                status="computed",
                z_spread_decimal=0.0245,
                line_index=0,
            )
        ],
    )
    monkeypatch.setattr(
        single_security_service,
        "prepare_resolved_curve_scenario_runtime_overrides",
        lambda *_args, **_kwargs: SimpleNamespace(
            errors=[],
            base_curve_handles_by_line={0: "base-handle"},
        ),
    )

    def price_position(_position, **kwargs):
        captured["price_kwargs"] = kwargs
        return SimpleNamespace(
            errors=[],
            price_breakdown=pd.DataFrame(),
            analytics_lines=pd.DataFrame(),
            analytics_totals=pd.DataFrame(),
            cashflows=pd.DataFrame(),
            total_price=123.45,
        )

    monkeypatch.setattr(
        single_security_service.valuation_service,
        "price_valuation_position",
        price_position,
    )

    outputs = single_security_service.run_single_security_analysis(
        asset_identifier="TEST",
        target_notional=1_000_000,
        valuation_date=dt.date(2026, 7, 18),
        market_data_set="default",
    )

    assert outputs["total_base_price"] == 123.45
    assert line.metadata_json["observed_z_spread"] == 0.0245
    assert captured["resolve_context"] is pricing_context
    assert captured["latest_observation"] is True
    assert captured["market_data_set"] == "default"
    assert captured["price_kwargs"] == {
        "anchor_z_spread": False,
        "curve_handles_by_line": {0: "base-handle"},
        "pricing_context": pricing_context,
    }
