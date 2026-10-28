"""Focused tests for the Fixed Income Analytics daily-movers view."""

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
    DailyMoversRequest,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.services.fixed_income_analytics import (  # noqa: E402
    daily_movers,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,  # noqa: E402
)
from src.marketsanalytics.fixed_income.daily_movers import (  # noqa: E402
    DailyMoversDataError,
    build_daily_movers,
)


def test_daily_movers_uses_yield_for_fixed_and_spread_for_floating() -> None:
    vector = pd.DataFrame(
        [
            _quote("2026-07-15", "M_BONOS_280302", 7.00, 0.0),
            _quote("2026-07-16", "M_BONOS_280302", 7.10, 0.0),
            _quote("2026-07-15", "91_FIXED_30", 9.00, 2.50),
            _quote("2026-07-16", "91_FIXED_30", 8.80, 2.80),
            _quote("2026-07-15", "91_FLOAT_30", 9.20, 1.50),
            _quote("2026-07-16", "91_FLOAT_30", 9.40, 1.60),
            _quote("2026-07-15", "LD_GOV_30", 7.10, 0.20),
            _quote("2026-07-16", "LD_GOV_30", 7.20, 0.15),
            _quote("2026-07-15", "IS_BPA182_310918", 6.85, 0.20),
            _quote("2026-07-16", "IS_BPA182_310918", 6.92, 0.22),
            _quote("2026-07-16", "91_NEW_30", 10.00, 3.00),
        ]
    )
    details = pd.DataFrame(
        [
            _detail("M_BONOS_280302", "M", "BONOS", "Tasa Fija", "Bonos M Bruta(Yield)"),
            _detail("91_FIXED_30", "91", "ACME", "Tasa Fija", "Bonos M Bruta(Yield)"),
            _detail("91_FLOAT_30", "91", "ACME", "TIIE28", "TIIE28"),
            _detail("LD_GOV_30", "LD", "BONDESD", "TIIE28", "TIIE28"),
            _detail("91_NEW_30", "91", "NEWCO", "TIIE28", "TIIE28"),
        ]
    )

    result = build_daily_movers(vector, details, top_n=10)
    rows = result.frame.set_index("asset_identifier")

    assert rows.loc["M_BONOS_280302", "metric"] == "Yield"
    assert rows.loc["M_BONOS_280302", "delta_bp"] == 10.0
    assert rows.loc["M_BONOS_280302", "market_segment"] == "Government"
    assert rows.loc["91_FIXED_30", "metric"] == "Yield"
    assert rows.loc["91_FIXED_30", "delta_bp"] == -20.0
    assert rows.loc["91_FLOAT_30", "metric"] == "Spread"
    assert rows.loc["91_FLOAT_30", "delta_bp"] == 10.0
    assert rows.loc["LD_GOV_30", "rate_type"] == "Floating"
    assert rows.loc["LD_GOV_30", "delta_bp"] == -5.0
    assert rows.loc["IS_BPA182_310918", "market_segment"] == "Government"
    assert rows.loc["IS_BPA182_310918", "rate_type"] == "Floating"
    assert rows.loc["IS_BPA182_310918", "metric"] == "Spread"
    assert rows.loc["IS_BPA182_310918", "delta_bp"] == 2.0
    assert "91_NEW_30" not in rows.index
    assert result.compared_instruments == 5
    assert result.increases == 3
    assert result.decreases == 2
    assert result.fixed_rate_instruments == 2
    assert result.floating_rate_instruments == 3


def test_daily_movers_route_is_typed_and_needs_no_markets_runtime(monkeypatch) -> None:
    calls: list[int] = []
    service_calls: list[dict[str, object]] = []
    frame = dataframe_to_tabular_frame(
        pd.DataFrame([{"asset_identifier": "M_BONOS_280302", "delta_bp": 10.0}]),
        frame_id="fixed_income_analytics.daily_movers",
        operation_id="debtAnalysisDailyMovers",
        source_context={"provider": "Valmer", "top_n": 15},
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_markets_runtime",
        lambda **_: calls.append(1),
    )
    monkeypatch.setattr(
        daily_movers,
        "daily_movers_frame",
        lambda **kwargs: service_calls.append(kwargs) or frame,
    )
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.post(
            "/workspace/fixed-income-analytics/daily-movers",
            json={"provider": "valmer", "top_n": 15},
        )

    assert response.status_code == 200
    assert response.json()["source"]["id"] == "debtAnalysisDailyMovers"
    assert response.json()["rows"][0]["delta_bp"] == 10.0
    assert calls == []
    assert service_calls == [{"top_n": 15, "group_uids": None, "portfolio_uids": None}]


def test_daily_movers_accepts_an_explicit_portfolio_universe() -> None:
    request = DailyMoversRequest(
        scope="portfolio_universe",
        group_uids=["group-a", "group-b"],
    )

    assert request.scope == "portfolio_universe"
    assert request.group_uids == ["group-a", "group-b"]


def test_daily_movers_route_rejects_unsupported_depth() -> None:
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)
    with TestClient(test_app) as client:
        response = client.post(
            "/workspace/fixed-income-analytics/daily-movers",
            json={"provider": "valmer", "top_n": 12},
        )
    assert response.status_code == 422


def test_daily_movers_route_maps_insufficient_history_to_422(monkeypatch) -> None:
    monkeypatch.setattr(
        fixed_income_router,
        "require_markets_runtime",
        lambda **_: None,
    )

    def insufficient_history(**_kwargs):
        raise DailyMoversDataError(
            "Daily Movers requires at least two distinct Valmer observation dates."
        )

    monkeypatch.setattr(daily_movers, "daily_movers_frame", insufficient_history)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.post(
            "/workspace/fixed-income-analytics/daily-movers",
            json={"provider": "valmer", "top_n": 10},
        )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Daily Movers requires at least two distinct Valmer observation dates."
    }


def test_main_openapi_includes_daily_movers() -> None:
    operation = app.openapi()["paths"]["/workspace/fixed-income-analytics/daily-movers"]["post"]
    assert operation["operationId"] == "fixedIncomeAnalyticsDailyMovers"


def test_daily_movers_reads_the_two_latest_snapshots_and_the_details(valmer_data_api) -> None:
    today = dt.datetime.now(dt.UTC).date()
    current, previous = today - dt.timedelta(days=1), today - dt.timedelta(days=2)
    valmer_data_api.on(
        "GET",
        "/api/v1/vector/valuation-dates/",
        {"valuation_dates": [f"{current}T23:59:59Z", f"{previous}T23:59:59Z"]},
    )
    snapshots = {
        previous.isoformat(): [
            _wire_quote(f"{previous}T23:59:59Z", "M_BONOS_280302", 7.00, 0.0),
            _wire_quote(f"{previous}T23:59:59Z", "91_FLOAT_30", 9.20, 1.50),
        ],
        current.isoformat(): [
            _wire_quote(f"{current}T23:59:59Z", "M_BONOS_280302", 7.10, 0.0),
            _wire_quote(f"{current}T23:59:59Z", "91_FLOAT_30", 9.40, 1.60),
        ],
    }
    valmer_data_api.on(
        "POST",
        "/api/v1/vector/snapshot/",
        lambda call: tabular_frame(snapshots[call["json"]["valuation_date"]]),
    )
    valmer_data_api.on(
        "POST",
        "/api/v1/assets/details/",
        tabular_frame(
            [
                {**_detail("M_BONOS_280302", "M", "BONOS", "Tasa Fija", "Bonos M"), "asset_uid": "1"},
                {**_detail("91_FLOAT_30", "91", "ACME", "TIIE28", "TIIE28"), "asset_uid": "2"},
            ]
        ),
    )

    frame = daily_movers.daily_movers_frame(top_n=10)

    assert valmer_data_api.requests_to("/api/v1/vector/valuation-dates/")[0]["params"] == {
        "limit": 2
    }
    assert [call["json"] for call in valmer_data_api.requests_to("/api/v1/vector/snapshot/")] == [
        {
            "valuation_date": day.isoformat(),
            "columns": ["yield_rate", "spread"],
            "limit": 25000,
            "offset": 0,
        }
        for day in (current, previous)
    ]
    (details_call,) = valmer_data_api.requests_to("/api/v1/assets/details/")
    assert details_call["json"]["columns"] == [
        "security_type",
        "issuer",
        "series",
        "full_name",
        "coupon_rule",
        "underlying",
    ]
    rows = {row["asset_identifier"]: row for row in frame.rows}
    assert rows["M_BONOS_280302"]["delta_bp"] == pytest.approx(10.0)
    assert rows["91_FLOAT_30"]["metric"] == "Spread"


def test_daily_movers_ignore_dates_older_than_the_lookback(monkeypatch, valmer_data_api) -> None:
    valmer_data_api.on(
        "GET",
        "/api/v1/vector/valuation-dates/",
        {"valuation_dates": ["2020-01-02T23:59:59Z", "2020-01-01T23:59:59Z"]},
    )
    valmer_data_api.on("POST", "/api/v1/assets/details/", tabular_frame([]))

    with pytest.raises(DailyMoversDataError):
        daily_movers.daily_movers_frame(top_n=10)

    assert valmer_data_api.requests_to("/api/v1/vector/snapshot/") == []


def _wire_quote(time_index: str, identifier: str, yield_rate: float, spread: float) -> dict:
    return {
        "time_index": time_index,
        "asset_identifier": identifier,
        "yield_rate": yield_rate,
        "spread": spread,
    }


def _quote(date: str, identifier: str, yield_rate: float, spread: float) -> dict[str, object]:
    return {
        "time_index": pd.Timestamp(date, tz="UTC"),
        "asset_identifier": identifier,
        "yield_rate": yield_rate,
        "spread": spread,
    }


def _detail(
    identifier: str,
    security_type: str,
    issuer: str,
    coupon_rule: str,
    underlying: str,
) -> dict[str, object]:
    return {
        "asset_identifier": identifier,
        "security_type": security_type,
        "issuer": issuer,
        "series": identifier.rsplit("_", 1)[-1],
        "full_name": identifier.replace("_", " "),
        "coupon_rule": coupon_rule,
        "underlying": underlying,
    }
