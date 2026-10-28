"""Focused tests for M-Bond relative value against the TIIE swap curve."""

from __future__ import annotations

import datetime as dt
import importlib
import sys
from pathlib import Path

import pandas as pd
import pytest
from conftest import tabular_frame
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.fixed_income_analytics import (  # noqa: E402
    TiieMBondRelativeValueResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)

tiie_rv_service = importlib.import_module(  # noqa: E402
    "api.app.services.fixed_income_analytics.tiie_m_bond_relative_value"
)

from src.marketsanalytics.fixed_income.tiie_m_bond_relative_value import (  # noqa: E402
    build_tiie_m_bond_relative_value,
)


def test_tiie_m_bond_relative_value_uses_m_bond_minus_tiie_in_basis_points() -> None:
    valuation_date = dt.date(2026, 7, 18)
    analysis = build_tiie_m_bond_relative_value(
        pd.DataFrame(
            [
                _bond("M_EXACT", valuation_date + dt.timedelta(days=365), 7.28),
                _bond("M_BETWEEN", valuation_date + dt.timedelta(days=730), 7.10),
                _bond("M_OUTSIDE", valuation_date + dt.timedelta(days=2_000), 8.00),
            ]
        ),
        pd.DataFrame(
            [
                _curve_node(365, 0.068905, "1Y"),
                _curve_node(1_095, 0.073000, "3Y"),
                _curve_node(1_825, 0.078000, "5Y"),
            ]
        ),
        valuation_date=valuation_date,
        curve_effective_date=valuation_date,
        curve_identifier="VALMER_TIIE_OVERNIGHT",
    )
    rows = analysis.relative_value.set_index("asset_identifier")

    assert rows.loc["M_EXACT", "tiie_rate_percent"] == pytest.approx(6.8905)
    assert rows.loc["M_EXACT", "bond_minus_tiie_bp"] == pytest.approx(38.95)
    assert rows.loc["M_EXACT", "relative_value"] == "cheap"
    assert rows.loc["M_BETWEEN", "tiie_rate_percent"] == pytest.approx(7.09525)
    assert rows.loc["M_BETWEEN", "bond_minus_tiie_bp"] == pytest.approx(0.475)
    assert rows.loc["M_BETWEEN", "relative_value"] == "on_curve"
    assert rows.loc["M_OUTSIDE", "status"] == "outside_curve_range"
    assert pd.isna(rows.loc["M_OUTSIDE", "bond_minus_tiie_bp"])

    summary = analysis.summary.iloc[0]
    assert summary["available_bond_count"] == 3
    assert summary["ranked_bond_count"] == 2
    assert summary["outside_curve_count"] == 1
    assert summary["cheapest_identifier"] == "M_EXACT"


def test_tiie_curve_maturities_are_rebased_when_source_dates_differ() -> None:
    curve_date = dt.date(2026, 6, 30)
    valuation_date = dt.date(2026, 7, 16)
    exact_maturity = curve_date + dt.timedelta(days=365)
    later_maturity = curve_date + dt.timedelta(days=730)
    curve_nodes = pd.DataFrame(
        [
            {
                **_curve_node(365, 0.068905, "1Y"),
                "maturity_date": exact_maturity,
            },
            {
                **_curve_node(730, 0.072000, "2Y"),
                "maturity_date": later_maturity,
            },
        ]
    )

    analysis = build_tiie_m_bond_relative_value(
        pd.DataFrame([_bond("M_EXACT", exact_maturity, 7.28)]),
        curve_nodes,
        valuation_date=valuation_date,
        curve_effective_date=curve_date,
        curve_identifier="VALMER_TIIE_OVERNIGHT",
    )
    curve = analysis.curve_nodes.set_index("tenor")
    bond = analysis.relative_value.iloc[0]

    assert curve.loc["1Y", "days_to_maturity"] == 349
    assert curve.loc["2Y", "days_to_maturity"] == 714
    assert bond["remaining_days"] == 349
    assert bond["tiie_rate_percent"] == pytest.approx(6.8905)
    assert bond["bond_minus_tiie_bp"] == pytest.approx(38.95)


def test_tiie_m_bond_route_is_typed_and_waits_for_pricing_runtime(monkeypatch) -> None:
    calls: list[int] = []
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.tiie_m_bond_relative_value.empty",
        operation_id="debtAnalysisTiieMBondRelativeValueEmpty",
    )
    response = TiieMBondRelativeValueResponse(
        valuation_date=dt.date(2026, 7, 17),
        curve_effective_date=dt.date(2026, 7, 17),
        curve_identifier="VALMER_TIIE_OVERNIGHT",
        curve_nodes=empty,
        relative_value=empty,
        summary=empty,
        source_status=empty,
    )
    monkeypatch.setattr(fixed_income_router, "require_markets_runtime", lambda: calls.append(1))
    monkeypatch.setattr(
        fixed_income_router,
        "tiie_m_bond_relative_value",
        lambda request: response,
    )
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/fixed-income-analytics/tiie-vs-m-bond-relative-value",
            json={"provider": "valmer", "market_data_set": "default"},
        )

    assert api_response.status_code == 200
    assert api_response.json()["curve_identifier"] == "VALMER_TIIE_OVERNIGHT"
    assert calls == [1]


def test_tiie_m_bond_openapi_operation_is_registered() -> None:
    operation = app.openapi()["paths"][
        "/workspace/fixed-income-analytics/tiie-vs-m-bond-relative-value"
    ]["post"]
    assert operation["operationId"] == "fixedIncomeAnalyticsTiieMBondRelativeValue"


def test_m_bond_snapshot_is_a_bounded_type_m_bond_snapshot(valmer_data_api) -> None:
    valmer_data_api.on(
        "POST",
        "/api/v1/bonds/snapshot/",
        tabular_frame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_identifier": "M_BONOS_280302",
                    "series": "280302",
                    "full_name": "Bono M 280302",
                    "maturity_date": "2028-03-02",
                    "yield_rate": 8.1,
                    "clean_price": 99.0,
                    "dirty_price": 99.5,
                    "duration": 1.4,
                    "liquidity": 1.0,
                    "time_index": "2026-07-17T23:59:59Z",
                }
            ]
        ),
    )
    valuation_time = dt.datetime(2026, 7, 17, 23, 59, 59, tzinfo=dt.UTC)

    rows = tiie_rv_service._current_m_bonds(valuation_time=valuation_time)

    (call,) = valmer_data_api.calls
    assert call["json"] == {
        "valuation_date": "2026-07-17",
        "security_types": ["M"],
        "detail_columns": ["series", "full_name", "maturity_date"],
        "vector_columns": ["yield_rate", "clean_price", "dirty_price", "duration", "liquidity"],
        "require_yield": True,
        "require_future_maturity": True,
        "order_by": "maturity",
        "limit": 100,
        "offset": 0,
    }
    assert tuple(rows[0]) == (
        "asset_identifier",
        "series",
        "name",
        "maturity_date",
        "yield_rate",
        "clean_price",
        "dirty_price",
        "duration",
        "liquidity",
        "valuation_date",
    )
    assert rows[0]["name"] == "Bono M 280302"


def _curve_node(days: int, rate: float, tenor: str) -> dict[str, object]:
    return {
        "curve_identifier": "VALMER_TIIE_OVERNIGHT",
        "node_index": days,
        "tenor": tenor,
        "asset_identifier": f"TIIE_{tenor}",
        "days_to_maturity": days,
        "display_rate": rate,
        "rate_type": "zero_rate",
        "quote": rate,
        "quote_type": "rate",
        "quote_unit": "decimal",
        "quote_side": "mid",
    }


def _bond(identifier: str, maturity: dt.date, yield_rate: float) -> dict[str, object]:
    return {
        "asset_identifier": identifier,
        "series": identifier,
        "name": identifier,
        "maturity_date": maturity,
        "yield_rate": yield_rate,
        "clean_price": 99.0,
        "dirty_price": 100.0,
        "duration": 2.0,
        "liquidity": 1.0,
    }
