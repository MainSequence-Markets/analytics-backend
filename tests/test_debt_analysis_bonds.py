"""Focused tests for the Fixed Income Analytics bonds view."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.fixed_income_analytics import (  # noqa: E402
    BondSearchRequest,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.services.fixed_income_analytics import bonds  # noqa: E402
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)
from src.marketsanalytics.fixed_income.bonds import (  # noqa: E402
    build_bond_history,
    normalize_bonds,
)


def test_bond_normalization_preserves_valmer_fields_and_selects_rating() -> None:
    frame = normalize_bonds(
        pd.DataFrame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_identifier": "91_ACME_25",
                    "security_type": "91",
                    "issuer": "ACME",
                    "series": "25",
                    "full_name": "ACME Senior Notes",
                    "hr_rating": "HR AAA",
                    "fitch_rating": "AAA(mex)",
                    "sp_rating": None,
                    "moodys_rating": None,
                    "spread": 0.42,
                    "yield_rate": 8.12,
                    "clean_price": 100.1,
                    "dirty_price": 100.8,
                    "duration": 2.3,
                    "maturity_date": dt.date(2029, 6, 1),
                    "liquidity": 0.85,
                    "valuation_date": "2026-07-16T23:59:59Z",
                }
            ]
        )
    )

    row = frame.iloc[0]
    assert row["rating"] == "HR AAA"
    assert row["rating_agency"] == "HR Ratings"
    assert row["spread"] == 0.42
    assert row["yield_rate"] == 8.12
    assert row["provider"] == "Valmer"
    assert row["maturity_date"] == dt.date(2029, 6, 1)


def test_history_uses_only_observed_metric_values() -> None:
    result = build_bond_history(
        pd.DataFrame(
            [
                {"time_index": "2026-07-14T23:59:59Z", "yield_rate": 7.0},
                {"time_index": "2026-07-15T23:59:59Z", "yield_rate": None},
                {"time_index": "2026-07-16T23:59:59Z", "yield_rate": 7.4},
            ]
        ),
        metric="yield",
    )

    assert result.observation_count == 2
    assert result.current == 7.4
    assert result.mean == 7.2
    assert result.minimum == 7.0
    assert result.maximum == 7.4
    assert result.frame["metric"].tolist() == ["Yield", "Yield"]


def test_bond_search_route_is_typed_and_waits_for_core_runtime(monkeypatch) -> None:
    calls: list[int] = []
    frame = dataframe_to_tabular_frame(
        pd.DataFrame([{"asset_identifier": "M_BONOS_280302", "yield_rate": 8.1}]),
        frame_id="fixed_income_analytics.bonds.results",
        operation_id="debtAnalysisBondSearch",
        source_context={"provider": "Valmer", "total_rows": 1},
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_core_markets_runtime",
        lambda **_: calls.append(1),
    )
    monkeypatch.setattr(bonds, "bond_search", lambda request: frame)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.post(
            "/workspace/fixed-income-analytics/bonds/search",
            json={"provider": "valmer", "page_size": 25},
        )

    assert response.status_code == 200
    assert response.json()["source"]["id"] == "debtAnalysisBondSearch"
    assert response.json()["rows"][0]["asset_identifier"] == "M_BONOS_280302"
    assert calls == [1]


def test_bonds_rejects_unavailable_provider_and_excessive_page_size() -> None:
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)
    with TestClient(test_app) as client:
        provider_response = client.post(
            "/workspace/fixed-income-analytics/bonds/search",
            json={"provider": "pip", "page_size": 25},
        )
        page_response = client.post(
            "/workspace/fixed-income-analytics/bonds/search",
            json={"provider": "valmer", "page_size": 500},
        )
    assert provider_response.status_code == 422
    assert page_response.status_code == 422


def test_bonds_openapi_operations_are_registered() -> None:
    paths = app.openapi()["paths"]
    assert (
        paths["/workspace/fixed-income-analytics/bonds/filters"]["get"]["operationId"]
        == "fixedIncomeAnalyticsBondFilters"
    )
    assert (
        paths["/workspace/fixed-income-analytics/bonds/search"]["post"]["operationId"]
        == "fixedIncomeAnalyticsBondSearch"
    )
    assert (
        paths["/workspace/fixed-income-analytics/bonds/history"]["post"]["operationId"]
        == "fixedIncomeAnalyticsBondHistory"
    )


def test_bond_filters_returns_retryable_503_while_runtime_starts(monkeypatch) -> None:
    def starting(**_: object) -> None:
        raise fixed_income_router.MarketsRuntimeStarting("Portfolio runtime is still starting")

    monkeypatch.setattr(fixed_income_router, "require_core_markets_runtime", starting)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.get("/workspace/fixed-income-analytics/bonds/filters")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert response.json()["detail"] == "Portfolio runtime is still starting"


def test_search_contract_defaults_are_bounded() -> None:
    request = BondSearchRequest()
    assert request.security_type == "M"
    assert request.page == 1
    assert request.page_size == 25
    assert request.sort_by == "instrument"
