"""Focused tests for Mexico-U.S. benchmark spread analytics."""

from __future__ import annotations

import datetime as dt
import importlib
import sys
from pathlib import Path

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.fixed_income_analytics import (  # noqa: E402
    MexicoUSSpreadResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)

mexico_us_service = importlib.import_module(  # noqa: E402
    "api.app.services.fixed_income_analytics.mexico_us_spread"
)

from src.marketsanalytics.fixed_income.mexico_us_spread import (  # noqa: E402
    BANXICO_POLICY_IDENTIFIER,
    FED_POLICY_IDENTIFIER,
    TREASURY_IDENTIFIERS,
    build_mexico_us_spread,
)


def test_builds_date_aligned_decimal_rate_spreads_and_policy_differential() -> None:
    valuation_date = dt.date(2026, 7, 17)
    dates = pd.date_range("2026-05-18", periods=40, freq="B", tz="UTC")
    candidates = _candidates(valuation_date)
    m_bond_history = _m_bond_history(dates)
    reference_rates = _reference_rates(dates)
    reference_rates = reference_rates.loc[
        ~(
            (reference_rates["time_index"] == dates[10])
            & (reference_rates["index_identifier"] == TREASURY_IDENTIFIERS["10Y"])
        )
    ]

    analysis = build_mexico_us_spread(
        candidates,
        m_bond_history,
        reference_rates,
        valuation_date=valuation_date,
    )

    benchmarks = analysis.benchmarks.set_index("target_tenor")
    statistics = analysis.statistics.set_index("target_tenor")
    ten_year = analysis.spread_history.loc[analysis.spread_history["target_tenor"] == "10Y"]

    assert benchmarks.loc["2Y", "treasury_identifier"] == "US_TREASURY_CMT_2Y"
    assert benchmarks.loc["2Y", "spread_bp"] == pytest.approx(339.0)
    assert benchmarks.loc["2Y", "common_date"] == dates[-1].normalize()
    assert len(ten_year) == 39
    assert dates[10].normalize() not in set(ten_year["time_index"])
    assert statistics.loc["10Y", "status"] == "ready"
    assert statistics.loc["10Y", "observation_count"] == 39
    assert statistics.loc["10Y", "std_bp"] == pytest.approx(ten_year["spread_bp"].std(ddof=0))
    assert len(analysis.policy_history) == 40
    assert analysis.policy_history.iloc[-1]["policy_differential_bp"] == pytest.approx(600.0)


def test_missing_banxico_policy_does_not_block_treasury_spreads() -> None:
    valuation_date = dt.date(2026, 7, 17)
    dates = pd.date_range("2026-07-01", periods=5, freq="B", tz="UTC")
    reference_rates = _reference_rates(dates)
    reference_rates = reference_rates.loc[
        reference_rates["index_identifier"] != BANXICO_POLICY_IDENTIFIER
    ]

    analysis = build_mexico_us_spread(
        _candidates(valuation_date),
        _m_bond_history(dates),
        reference_rates,
        valuation_date=valuation_date,
    )

    assert analysis.policy_history.empty
    assert set(analysis.benchmarks["status"]) == {"ready"}
    assert set(analysis.statistics["status"]) == {"insufficient_history"}
    assert set(analysis.statistics["action"]) == {"No signal"}


def test_mexico_us_route_is_typed_and_waits_for_core_runtime(monkeypatch) -> None:
    calls: list[int] = []
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.mexico_us_spread.empty",
        operation_id="debtAnalysisMexicoUSSpreadEmpty",
    )
    response = MexicoUSSpreadResponse(
        valuation_date=dt.date(2026, 7, 17),
        window="3y",
        benchmarks=empty,
        yield_history=empty,
        spread_history=empty,
        policy_history=empty,
        statistics=empty,
        source_status=empty,
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_core_markets_runtime",
        lambda **_: calls.append(1),
    )
    monkeypatch.setattr(fixed_income_router, "mexico_us_spread", lambda request: response)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/fixed-income-analytics/mexico-us-spread",
            json={"provider": "valmer", "window": "3y"},
        )

    assert api_response.status_code == 200
    assert api_response.json()["window"] == "3y"
    assert calls == [1]


def test_mexico_us_openapi_operation_is_registered() -> None:
    operation = app.openapi()["paths"]["/workspace/fixed-income-analytics/mexico-us-spread"]["post"]
    assert operation["operationId"] == "fixedIncomeAnalyticsMexicoUSSpread"


def test_reference_rate_read_is_bounded_by_dates_identifiers_and_columns(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class DataNode:
        def get_df_between_dates(self, **kwargs):
            calls.append(kwargs)
            return pd.DataFrame(
                [{"value": 0.04, "unit": "decimal"}],
                index=pd.MultiIndex.from_tuples(
                    [(pd.Timestamp("2026-07-16", tz="UTC"), "US_TREASURY_CMT_2Y")],
                    names=["time_index", "index_identifier"],
                ),
            )

    meta_table = object()
    monkeypatch.setattr(
        mexico_us_service.DailyIndexValuesStorage,
        "get_meta_table",
        lambda: meta_table,
    )
    monkeypatch.setattr(
        mexico_us_service.APIDataNode,
        "build_from_meta_table",
        lambda value: DataNode() if value is meta_table else None,
    )
    start = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
    end = dt.datetime(2026, 7, 17, tzinfo=dt.UTC)

    frame = mexico_us_service._reference_rate_history(
        start_time=start,
        end_time=end,
    )

    assert frame.to_dict(orient="records") == [
        {
            "time_index": pd.Timestamp("2026-07-16", tz="UTC"),
            "index_identifier": "US_TREASURY_CMT_2Y",
            "rate": 0.04,
        }
    ]
    assert calls == [
        {
            "start_date": start,
            "end_date": end,
            "dimension_filters": {
                "index_identifier": list(mexico_us_service.REFERENCE_RATE_IDENTIFIERS)
            },
            "columns": ["time_index", "index_identifier", "value", "unit"],
        }
    ]


def test_reference_rate_read_normalizes_canonical_rate_units() -> None:
    assert mexico_us_service._canonical_rate_decimal(0.04, unit="decimal") == 0.04
    assert mexico_us_service._canonical_rate_decimal(4.0, unit="percent") == 0.04
    assert mexico_us_service._canonical_rate_decimal(400.0, unit="basis_points") == 0.04


def _candidates(valuation_date: dt.date) -> pd.DataFrame:
    return pd.DataFrame(
        [
            _candidate("M_2", valuation_date + dt.timedelta(days=730), 7.39),
            _candidate("M_5", valuation_date + dt.timedelta(days=1_826), 8.19),
            _candidate("M_10", valuation_date + dt.timedelta(days=3_652), 8.89),
            _candidate("M_30", valuation_date + dt.timedelta(days=10_957), 9.39),
        ]
    )


def _candidate(identifier: str, maturity: dt.date, yield_rate: float) -> dict[str, object]:
    return {
        "asset_identifier": identifier,
        "series": identifier,
        "name": identifier,
        "maturity_date": maturity,
        "yield_rate": yield_rate,
        "liquidity": 1.0,
    }


def _m_bond_history(dates: pd.DatetimeIndex) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    base_yields = {"M_2": 7.0, "M_5": 7.8, "M_10": 8.5, "M_30": 9.0}
    for index, date in enumerate(dates):
        for identifier, base_yield in base_yields.items():
            rows.append(
                {
                    "time_index": date + pd.Timedelta(hours=23, minutes=59, seconds=59),
                    "asset_identifier": identifier,
                    "yield_rate": base_yield + index * 0.01,
                }
            )
    return pd.DataFrame(rows)


def _reference_rates(dates: pd.DatetimeIndex) -> pd.DataFrame:
    rates = {
        TREASURY_IDENTIFIERS["2Y"]: 0.04,
        TREASURY_IDENTIFIERS["5Y"]: 0.042,
        TREASURY_IDENTIFIERS["10Y"]: 0.045,
        TREASURY_IDENTIFIERS["30Y"]: 0.05,
        BANXICO_POLICY_IDENTIFIER: 0.11,
        FED_POLICY_IDENTIFIER: 0.05,
    }
    return pd.DataFrame(
        [
            {
                "time_index": date,
                "index_identifier": identifier,
                "rate": rate,
            }
            for date in dates
            for identifier, rate in rates.items()
        ]
    )
