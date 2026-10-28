"""Focused tests for the Fixed Income Analytics bond comparison."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import pytest
from conftest import tabular_frame
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.fixed_income_analytics import (  # noqa: E402
    BondComparisonRequest,
    BondComparisonResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.services.fixed_income_analytics import (  # noqa: E402
    bond_comparison as bond_comparison_service,
)
from api.app.services.portfolio_sources.mexico_fund_competition import (  # noqa: E402
    asset_universe as asset_universe_service,
)
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)
from src.marketsanalytics.fixed_income.bond_comparison import (  # noqa: E402
    build_bond_comparison,
)


def test_comparison_regression_and_nearest_m_bond_are_deterministic() -> None:
    frame = pd.DataFrame(
        [
            _comparison_row("91_ACME_27", "ACME", "27", 1.0, 3.0, dt.date(2027, 7, 17)),
            _comparison_row("91_ACME_28", "ACME", "28", 2.0, 5.0, dt.date(2028, 7, 17)),
            _comparison_row("91_ACME_29", "ACME", "29", 3.0, 7.0, dt.date(2029, 7, 17)),
        ]
    )
    references = pd.DataFrame(
        [
            {
                "asset_identifier": "M_BONOS_280302",
                "series": "280302",
                "maturity_date": dt.date(2028, 3, 2),
                "yield_rate": 8.1,
            },
            {
                "asset_identifier": "M_BONOS_300529",
                "series": "300529",
                "maturity_date": dt.date(2030, 5, 29),
                "yield_rate": 8.4,
            },
        ]
    )

    result = build_bond_comparison(
        frame,
        references,
        valuation_date=dt.date(2026, 7, 17),
        axis="yield",
    )

    regression = result.regression.iloc[0]
    assert regression["status"] == "ready"
    assert regression["intercept"] == pytest.approx(1.0)
    assert regression["slope"] == pytest.approx(2.0)
    assert regression["r_squared"] == pytest.approx(1.0)
    assert result.scatter["residual"].abs().max() == pytest.approx(0.0)
    first = result.instruments.set_index("asset_identifier").loc["91_ACME_27"]
    assert first["reference_m_bond_identifier"] == "M_BONOS_280302"
    assert first["rate_type"] == "Floating"
    assert first["market_segment"] == "Corporate"
    assert first["yield_change_bp"] == pytest.approx(10.0)
    assert first["spread_change_bp"] == pytest.approx(10.0)
    assert first["spread_z_score_1y"] == pytest.approx(3.0)
    assert first["coupon_carry_30d_bp"] == pytest.approx(82.1917808219)
    assert first["yield_vs_reference_bp"] == pytest.approx(-510.0)


def test_comparison_request_requires_a_real_bounded_filter() -> None:
    with pytest.raises(ValueError, match="Select at least one universe filter"):
        BondComparisonRequest(
            security_types=[],
            issuers=[],
            currencies=[],
            sectors=[],
            ratings=[],
            rate_types=[],
            reset_types=[],
        )

    with pytest.raises(ValueError, match="Select at least one universe filter"):
        BondComparisonRequest()

    request = BondComparisonRequest(security_types=["91"])
    assert request.security_types == ["91"]
    assert request.max_days == 12000
    assert request.axis == "yield"

    portfolio_request = BondComparisonRequest(
        scope="portfolio_universe",
        group_uids=["group-a"],
        security_types=[],
    )
    assert portfolio_request.scope == "portfolio_universe"
    with pytest.raises(ValueError, match="requires at least one portfolio group"):
        BondComparisonRequest(scope="portfolio_universe", security_types=[])


@pytest.mark.parametrize(
    ("available", "total", "expected"),
    [
        (0, 268, "unavailable"),
        (42, 268, "partial"),
        (268, 268, "ready"),
    ],
)
def test_source_coverage_status_is_exact(
    available: int,
    total: int,
    expected: str,
) -> None:
    assert bond_comparison_service._coverage_status(available, total) == expected


def test_portfolio_scope_preserves_group_and_portfolio_provenance(monkeypatch) -> None:
    memberships = pd.DataFrame(
        [
            {
                "portfolio_uid": "portfolio-a",
                "portfolio": "Portfolio A",
                "portfolio_identifier": "Portfolio A",
                "group_uid": "group-a",
                "group": "Group A",
            },
            {
                "portfolio_uid": "portfolio-b",
                "portfolio": "Portfolio B",
                "portfolio_identifier": "Portfolio B",
                "group_uid": "group-b",
                "group": "Group B",
            },
        ]
    )
    weights = pd.DataFrame(
        [
            {
                "portfolio_uid": "portfolio-a",
                "portfolio_name": "Portfolio A",
                "asset_identifier": "91_ACME_27",
                "weight": 0.10,
            },
            {
                "portfolio_uid": "portfolio-b",
                "portfolio_name": "Portfolio B",
                "asset_identifier": "91_ACME_27",
                "weight": 0.20,
            },
            {
                "portfolio_uid": "portfolio-b",
                "portfolio_name": "Portfolio B",
                "asset_identifier": "91_ZERO_27",
                "weight": 0.0,
            },
        ]
    )
    monkeypatch.setattr(
        asset_universe_service.groups,
        "selected_portfolio_memberships",
        lambda *_args, **_kwargs: memberships,
    )
    monkeypatch.setattr(
        asset_universe_service.snapshot,
        "load_latest_weights",
        lambda *_args, **_kwargs: weights,
    )

    resolved = asset_universe_service.resolve_portfolio_asset_universe(
        ["group-a"],
    )

    assert resolved.asset_identifiers == ("91_ACME_27",)
    assert resolved.provenance["91_ACME_27"]["portfolio_names"] == "Portfolio A, Portfolio B"
    assert resolved.provenance["91_ACME_27"]["group_names"] == "Group A, Group B"
    assert resolved.provenance["91_ACME_27"]["portfolio_count"] == 2
    assert resolved.group_count == 2
    assert resolved.portfolio_count == 2
    assert resolved.asset_count == 1


def test_comparison_route_is_typed_and_needs_no_markets_runtime(monkeypatch) -> None:
    calls: list[int] = []
    frame = dataframe_to_tabular_frame(
        pd.DataFrame([{"asset_identifier": "91_ACME_27"}]),
        frame_id="fixed_income_analytics.bond_comparison.instruments",
        operation_id="debtAnalysisBondComparison",
        source_context={"provider": "Valmer"},
    )
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.bond_comparison.empty",
        operation_id="debtAnalysisBondComparisonEmpty",
    )
    response = BondComparisonResponse(
        valuation_date=dt.date(2026, 7, 17),
        axis="yield",
        instruments=frame,
        scatter=empty,
        regression=empty,
        source_status=empty,
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_markets_runtime",
        lambda **_: calls.append(1),
    )
    monkeypatch.setattr(fixed_income_router, "bond_comparison", lambda request: response)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/fixed-income-analytics/bond-comparison",
            json={"provider": "valmer", "security_types": ["91"]},
        )

    assert api_response.status_code == 200
    assert api_response.json()["instruments"]["rows"][0]["asset_identifier"] == "91_ACME_27"
    assert calls == []


def test_comparison_sends_the_market_universe_request(monkeypatch, valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    rows = [
        _comparison_row("91_ACME_27", "ACME", "27", 1.0, 3.0, dt.date(2027, 7, 17)),
        _comparison_row("91_ACME_28", "ACME", "28", 2.0, 5.0, dt.date(2028, 7, 17)),
    ]
    valmer_data_api.on(
        "POST",
        "/api/v1/bond-comparison/universe/",
        tabular_frame(rows, meta={"total_rows": 2, "valuation_time": "2026-07-17T23:59:59Z"}),
    )

    response = bond_comparison_service.bond_comparison(
        BondComparisonRequest(security_types=["91"], axis="spread", min_days=30)
    )

    (call,) = valmer_data_api.requests_to("/api/v1/bond-comparison/universe/")
    assert call["json"] == {
        "valuation_date": "2026-07-17",
        "security_types": ["91"],
        "issuers": [],
        "currencies": [],
        "sectors": [],
        "ratings": [],
        "rate_types": [],
        "reset_types": [],
        "min_days": 30,
        "max_days": 12000,
        "axis": "spread",
        "max_rows": bond_comparison_service.MAX_COMPARISON_ROWS,
    }
    assert response.valuation_date == dt.date(2026, 7, 17)
    assert len(response.instruments.rows) == 2


def test_comparison_scopes_the_universe_to_portfolio_holdings(monkeypatch, valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    # The fake answers one row whatever the scope; the request is what is under test.
    row = _comparison_row("91_ACME_27", "ACME", "27", 1.0, 3.0, dt.date(2027, 7, 17))
    valmer_data_api.on(
        "POST",
        "/api/v1/bond-comparison/universe/",
        tabular_frame([row], meta={"total_rows": 1}),
    )
    monkeypatch.setattr(
        bond_comparison_service,
        "resolve_portfolio_asset_universe",
        lambda group_uids, portfolio_uids: asset_universe_service.PortfolioAssetUniverse(
            (), {}, group_count=1, portfolio_count=0
        ),
    )

    bond_comparison_service.bond_comparison(
        BondComparisonRequest(scope="portfolio_universe", group_uids=["group-a"])
    )

    (call,) = valmer_data_api.requests_to("/api/v1/bond-comparison/universe/")
    assert call["json"]["asset_identifiers"] == []


def test_an_oversized_universe_is_refused(valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on(
        "POST",
        "/api/v1/bond-comparison/universe/",
        tabular_frame([], meta={"total_rows": bond_comparison_service.MAX_COMPARISON_ROWS + 1}),
    )

    with pytest.raises(bond_comparison_service.BondComparisonUniverseTooLarge, match="2,001"):
        bond_comparison_service.bond_comparison(BondComparisonRequest(security_types=["91"]))


def test_comparison_filters_take_dimensions_from_the_valmer_data_api(valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on(
        "GET",
        "/api/v1/bond-comparison/filters/",
        {
            "valuation_dates": ["2026-07-17"],
            "selected_valuation_date": "2026-07-17",
            "security_types": ["91", "M"],
            "issuers": ["ACME"],
            "currencies": ["MXN"],
            "sectors": ["Industrial"],
            "ratings": ["HR AA"],
            "reset_types": ["Fixed Rate"],
            "instrument_count": 12,
        },
    )

    response = bond_comparison_service.bond_comparison_filters(
        valuation_date=dt.date(2026, 7, 16),
        security_type=" 91 ",
    )

    (call,) = valmer_data_api.requests_to("/api/v1/bond-comparison/filters/")
    assert call["params"] == {"valuation_date": "2026-07-16", "security_type": "91"}
    assert response.valuation_dates == [dt.date(2026, 7, 17), dt.date(2026, 7, 16)]
    assert response.selected_valuation_date == dt.date(2026, 7, 16)
    assert response.issuers == ["ACME"]
    assert response.min_days == bond_comparison_service.DEFAULT_MIN_DAYS
    assert response.max_days == bond_comparison_service.DEFAULT_MAX_DAYS
    assert response.instrument_count == 12


@pytest.fixture(autouse=True)
def _clear_comparison_caches(monkeypatch) -> None:
    from api.app.services.fixed_income_analytics import bonds

    monkeypatch.setattr(bonds, "_VALUATION_TIME_CACHE", None)
    monkeypatch.setattr(bond_comparison_service, "_FILTER_CACHE", {})


def _answer_valuation_dates(fake) -> None:
    fake.on(
        "GET",
        "/api/v1/vector/valuation-dates/",
        {"valuation_dates": ["2026-07-17T23:59:59Z", "2026-07-16T23:59:59Z"]},
    )


def test_comparison_openapi_operations_are_registered() -> None:
    paths = app.openapi()["paths"]
    assert (
        paths["/workspace/fixed-income-analytics/bond-comparison/filters"]["get"]["operationId"]
        == "fixedIncomeAnalyticsBondComparisonFilters"
    )
    assert (
        paths["/workspace/fixed-income-analytics/bond-comparison"]["post"]["operationId"]
        == "fixedIncomeAnalyticsBondComparison"
    )


def _comparison_row(
    identifier: str,
    issuer: str,
    series: str,
    duration: float,
    yield_rate: float,
    maturity_date: dt.date,
) -> dict[str, object]:
    return {
        "asset_uid": f"uid-{series}",
        "asset_identifier": identifier,
        "security_type": "91",
        "issuer": issuer,
        "series": series,
        "full_name": f"{issuer} {series}",
        "sector": "Industrial",
        "maturity_date": maturity_date,
        "issue_currency": "MXN",
        "underlying": "TIIE 28",
        "placement_yield": yield_rate - 0.5,
        "placement_spread": 1.0,
        "coupon_rule": "TIIE 28 + spread",
        "current_coupon": 0.10,
        "hr_rating": "HR AA",
        "fitch_rating": None,
        "sp_rating": None,
        "moodys_rating": None,
        "yield_rate": yield_rate,
        "spread": 1.5,
        "previous_yield_rate": yield_rate - 0.1,
        "previous_spread": 1.4,
        "spread_mean_1y": 1.2,
        "spread_std_1y": 0.1,
        "spread_observations_1y": 120,
        "bid_yield": yield_rate - 0.01,
        "ask_yield": yield_rate + 0.01,
        "bid_spread": 1.49,
        "ask_spread": 1.51,
        "clean_price": 100.0,
        "dirty_price": 100.5,
        "duration": duration,
        "liquidity": 0.8,
        "valuation_date": "2026-07-17T23:59:59Z",
    }
