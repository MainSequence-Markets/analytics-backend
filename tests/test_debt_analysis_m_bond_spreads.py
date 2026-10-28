"""Focused tests for M-Bond curve-spread analytics."""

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
    MBondSpreadsResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)
from src.marketsanalytics.fixed_income.m_bond_spreads import (  # noqa: E402
    build_m_bond_spreads,
    select_m_bond_benchmarks,
)


def test_selects_nearest_distinct_benchmarks_with_documented_ties() -> None:
    valuation_date = dt.date(2026, 7, 17)
    candidates = pd.DataFrame(
        [
            _candidate("M_BONOS_280701", dt.date(2028, 7, 1), 7.10, 0.2),
            _candidate("M_BONOS_280802", dt.date(2028, 8, 2), 7.11, 0.9),
            _candidate("M_BONOS_310717", dt.date(2031, 7, 17), 7.30, 0.8),
            _candidate("M_BONOS_360717", dt.date(2036, 7, 17), 7.60, 0.7),
            _candidate("M_BONOS_560717", dt.date(2056, 7, 17), 8.00, 0.6),
        ]
    )

    selected = select_m_bond_benchmarks(candidates, valuation_date=valuation_date)

    assert selected["target_tenor"].tolist() == ["2Y", "5Y", "10Y", "30Y"]
    assert selected["asset_identifier"].is_unique
    assert selected.set_index("target_tenor").loc["5Y", "asset_identifier"] == "M_BONOS_310717"
    assert selected.set_index("target_tenor").loc["30Y", "asset_identifier"] == "M_BONOS_560717"


def test_manual_override_is_explicit_and_validated() -> None:
    valuation_date = dt.date(2026, 7, 17)
    candidates = pd.DataFrame(
        [
            _candidate("M_2", dt.date(2028, 7, 17), 7.1, 1.0),
            _candidate("M_5_NEAR", dt.date(2031, 7, 17), 7.3, 1.0),
            _candidate("M_5_OVERRIDE", dt.date(2032, 7, 17), 7.4, 1.0),
            _candidate("M_10", dt.date(2036, 7, 17), 7.6, 1.0),
            _candidate("M_30", dt.date(2056, 7, 17), 8.0, 1.0),
        ]
    )

    selected = select_m_bond_benchmarks(
        candidates,
        valuation_date=valuation_date,
        benchmark_overrides={"5Y": "M_5_OVERRIDE"},
    ).set_index("target_tenor")

    assert selected.loc["5Y", "asset_identifier"] == "M_5_OVERRIDE"
    assert selected.loc["5Y", "selection_method"] == "manual_override"
    with pytest.raises(ValueError, match="not a quoted"):
        select_m_bond_benchmarks(
            candidates,
            valuation_date=valuation_date,
            benchmark_overrides={"5Y": "MISSING"},
        )


def test_spreads_use_common_dates_long_minus_short_and_population_stats() -> None:
    valuation_date = dt.date(2026, 7, 17)
    candidates = pd.DataFrame(
        [
            _candidate("M_2", dt.date(2028, 7, 17), 7.0, 1.0),
            _candidate("M_5", dt.date(2031, 7, 17), 7.5, 1.0),
            _candidate("M_10", dt.date(2036, 7, 17), 8.0, 1.0),
            _candidate("M_30", dt.date(2056, 7, 17), 8.5, 1.0),
        ]
    )
    dates = pd.date_range("2026-05-01", periods=40, freq="B", tz="UTC")
    history = pd.DataFrame(
        {
            "M_2": [7.0] * 40,
            "M_5": [7.2 + index * 0.01 for index in range(40)],
            "M_10": [7.5 + index * 0.02 for index in range(40)],
            "M_30": [8.0 + index * 0.01 for index in range(40)],
        },
        index=dates,
    )
    history.loc[dates[10], "M_2"] = None
    history.index.name = "time_index"

    result = build_m_bond_spreads(
        candidates,
        history,
        valuation_date=valuation_date,
    )
    spread = result.spread_history.loc[result.spread_history["spread"] == "2s10s"]
    stats = result.statistics.set_index("spread").loc["2s10s"]

    assert len(spread) == 39
    assert dates[10] not in set(spread["time_index"])
    assert spread.iloc[0]["spread_bp"] == pytest.approx(50.0)
    assert spread.iloc[-1]["spread_bp"] == pytest.approx(128.0)
    assert stats["std_bp"] == pytest.approx(spread["spread_bp"].std(ddof=0))
    assert stats["status"] == "ready"
    assert stats["action"] == "Short 2s10s"
    assert stats["target_bp"] == pytest.approx(spread["spread_bp"].mean())
    assert stats["stop_bp"] > stats["current_bp"]


def test_short_history_reports_no_signal() -> None:
    valuation_date = dt.date(2026, 7, 17)
    candidates = pd.DataFrame(
        [
            _candidate("M_2", dt.date(2028, 7, 17), 7.0, 1.0),
            _candidate("M_5", dt.date(2031, 7, 17), 7.5, 1.0),
            _candidate("M_10", dt.date(2036, 7, 17), 8.0, 1.0),
            _candidate("M_30", dt.date(2056, 7, 17), 8.5, 1.0),
        ]
    )
    history = pd.DataFrame(
        {"M_2": [7.0] * 5, "M_5": [7.2] * 5, "M_10": [7.5] * 5, "M_30": [8.0] * 5},
        index=pd.date_range("2026-07-01", periods=5, freq="B", tz="UTC"),
    )
    history.index.name = "time_index"

    stats = build_m_bond_spreads(
        candidates,
        history,
        valuation_date=valuation_date,
    ).statistics

    assert set(stats["status"]) == {"insufficient_history"}
    assert set(stats["action"]) == {"No signal"}
    assert set(stats["conviction"]) == {0}


def test_m_bond_spreads_route_is_typed_and_needs_no_markets_runtime(monkeypatch) -> None:
    calls: list[int] = []
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.m_bond_spreads.empty",
        operation_id="debtAnalysisMBondSpreadsEmpty",
    )
    response = MBondSpreadsResponse(
        valuation_date=dt.date(2026, 7, 17),
        window="3y",
        benchmarks=empty,
        yield_history=empty,
        spread_history=empty,
        statistics=empty,
        source_status=empty,
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_markets_runtime",
        lambda **_: calls.append(1),
    )
    monkeypatch.setattr(fixed_income_router, "m_bond_spreads", lambda request: response)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/fixed-income-analytics/m-bond-spreads",
            json={"provider": "valmer", "window": "3y"},
        )

    assert api_response.status_code == 200
    assert api_response.json()["window"] == "3y"
    assert calls == []


def test_m_bond_universe_history_is_a_type_m_bond_history(valmer_data_api) -> None:
    from api.app.services.fixed_income_analytics import m_bond_spreads as m_bond_service

    valmer_data_api.on(
        "POST",
        "/api/v1/bonds/history/",
        tabular_frame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_identifier": "M_BONOS_280302",
                    "series": "280302",
                    "full_name": "Bono M 280302",
                    "maturity_date": "2028-03-02",
                    "yield_rate": 8.1,
                    "liquidity": 1.0,
                    "time_index": "2026-07-17T23:59:59Z",
                }
            ]
        ),
    )
    start = dt.datetime(2025, 6, 16, tzinfo=dt.UTC)
    end = dt.datetime(2026, 7, 17, 23, 59, 59, tzinfo=dt.UTC)

    rows = m_bond_service.m_bond_universe_history(
        start_time=start,
        end_time=end,
        asset_identifiers=["M_BONOS_280302", ""],
    )

    (call,) = valmer_data_api.calls
    assert call["json"] == {
        "start_date": "2025-06-16T00:00:00+00:00",
        "end_date": "2026-07-17T23:59:59+00:00",
        "security_types": ["M"],
        "asset_identifiers": ["M_BONOS_280302"],
        "detail_columns": ["series", "full_name", "maturity_date"],
        "vector_columns": ["yield_rate", "liquidity"],
        "require_yield": True,
        "limit": 25000,
        "offset": 0,
    }
    assert rows == [
        {
            "asset_uid": "asset-1",
            "asset_identifier": "M_BONOS_280302",
            "series": "280302",
            "name": "Bono M 280302",
            "maturity_date": "2028-03-02",
            "yield_rate": 8.1,
            "liquidity": 1.0,
            "time_index": "2026-07-17T23:59:59Z",
        }
    ]


def test_m_bond_spreads_openapi_operation_is_registered() -> None:
    operation = app.openapi()["paths"]["/workspace/fixed-income-analytics/m-bond-spreads"]["post"]
    assert operation["operationId"] == "fixedIncomeAnalyticsMBondSpreads"


def _candidate(
    identifier: str,
    maturity: dt.date,
    yield_rate: float,
    liquidity: float,
) -> dict[str, object]:
    return {
        "asset_identifier": identifier,
        "series": identifier.rsplit("_", 1)[-1],
        "name": identifier,
        "maturity_date": maturity,
        "yield_rate": yield_rate,
        "liquidity": liquidity,
    }
