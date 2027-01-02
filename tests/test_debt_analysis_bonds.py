"""Focused tests for the Fixed Income Analytics bonds view."""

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
    BondHistoryRequest,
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


def test_bond_search_route_is_typed_and_needs_no_markets_runtime(monkeypatch) -> None:
    calls: list[int] = []
    frame = dataframe_to_tabular_frame(
        pd.DataFrame([{"asset_identifier": "M_BONOS_280302", "yield_rate": 8.1}]),
        frame_id="fixed_income_analytics.bonds.results",
        operation_id="debtAnalysisBondSearch",
        source_context={"provider": "Valmer", "total_rows": 1},
    )
    monkeypatch.setattr(
        fixed_income_router,
        "require_markets_runtime",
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
    assert calls == []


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


def test_bond_filters_are_served_while_the_markets_runtime_starts(
    monkeypatch, valmer_data_api
) -> None:
    def starting(**_: object) -> None:
        raise fixed_income_router.MarketsRuntimeStarting("Portfolio runtime is still starting")

    monkeypatch.setattr(fixed_income_router, "require_markets_runtime", starting)
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on("GET", "/api/v1/bonds/filters/", _filter_options())
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.get("/workspace/fixed-income-analytics/bonds/filters")

    assert response.status_code == 200
    assert response.json()["security_types"] == ["BI", "M"]


def test_bond_filters_take_dates_locally_and_options_from_the_valmer_data_api(
    valmer_data_api,
) -> None:
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on("GET", "/api/v1/bonds/filters/", _filter_options())

    first = bonds.bond_filters(valuation_date=None, security_type=" M ", issuer="BONOS")
    second = bonds.bond_filters(valuation_date=None, security_type="M", issuer="BONOS")

    assert first == second
    assert first.valuation_dates == [dt.date(2026, 7, 17), dt.date(2026, 7, 16)]
    assert first.selected_valuation_date == dt.date(2026, 7, 17)
    assert first.issuers == ["BONOS"]
    assert first.series == ["280302"]
    assert first.instrument_count == 1
    # The valuation calendar and the options are cached for five minutes.
    assert len(valmer_data_api.requests_to("/api/v1/vector/valuation-dates/")) == 1
    (filters_call,) = valmer_data_api.requests_to("/api/v1/bonds/filters/")
    assert filters_call["params"] == {
        "valuation_date": "2026-07-17",
        "security_type": "M",
        "issuer": "BONOS",
    }


def test_a_valuation_date_without_a_snapshot_is_a_value_error(valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)

    with pytest.raises(ValueError, match="No Valmer vector snapshot is available for 2026-07-01"):
        bonds.bond_filters(valuation_date=dt.date(2026, 7, 1), security_type="M", issuer=None)


@pytest.mark.parametrize(
    "path",
    ["bonds/filters", "bond-comparison/filters", "bonds/filters?valuation_date=2026-07-01"],
)
def test_missing_valmer_prices_answer_422_with_the_reason(path, valmer_data_api) -> None:
    valmer_data_api.on("GET", "/api/v1/vector/valuation-dates/", {"valuation_dates": []})
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        response = client.get(f"/workspace/fixed-income-analytics/{path}")

    assert response.status_code == 422
    assert response.json() == {"detail": "Valmer has published no prices yet."}


def test_bond_search_sends_the_search_and_reads_the_total_from_meta(valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on(
        "POST",
        "/api/v1/bonds/search/",
        tabular_frame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_identifier": "M_BONOS_280302",
                    "security_type": "M",
                    "issuer": "BONOS",
                    "series": "280302",
                    "full_name": None,
                    "hr_rating": "",
                    "fitch_rating": "AAA(mex)",
                    "sp_rating": None,
                    "moodys_rating": None,
                    "spread": None,
                    "yield_rate": 8.1,
                    "clean_price": 99.0,
                    "dirty_price": 99.5,
                    "duration": 1.2,
                    "maturity_date": "2028-03-02",
                    "liquidity": 0.9,
                    "valuation_date": "2026-07-17T23:59:59Z",
                }
            ],
            meta={"total_rows": 51, "valuation_time": "2026-07-17T23:59:59Z"},
        ),
    )

    frame = bonds.bond_search(
        BondSearchRequest(security_type="M", query=" bon ", page=2, page_size=25, sort_by="yield_rate")
    )

    (call,) = valmer_data_api.requests_to("/api/v1/bonds/search/")
    assert call["json"] == {
        "valuation_date": "2026-07-17",
        "security_type": "M",
        "query": "bon",
        "page": 2,
        "page_size": 25,
        "sort_by": "yield_rate",
        "sort_direction": "asc",
    }
    payload = frame.model_dump(mode="json", by_alias=True)
    assert payload["rows"][0]["name"] == "M_BONOS_280302"
    assert payload["rows"][0]["rating_agency"] == "Fitch"
    assert payload["source"]["context"]["total_rows"] == 51
    assert payload["source"]["context"]["total_pages"] == 3


def test_bond_history_reads_one_metric_and_the_instrument(valmer_data_api) -> None:
    _answer_valuation_dates(valmer_data_api)
    valmer_data_api.on(
        "POST",
        "/api/v1/vector/history/",
        tabular_frame(
            [
                {"time_index": "2026-07-16T23:59:59Z", "asset_identifier": "M_A", "spread": 0.4},
                {"time_index": "2026-07-17T23:59:59Z", "asset_identifier": "M_A", "spread": 0.5},
            ]
        ),
    )
    valmer_data_api.on(
        "GET",
        "/api/v1/bonds/instrument/",
        {"asset_identifier": "M_A", "security_type": "M", "issuer": "BONOS", "found": True},
    )

    response = bonds.bond_history(
        BondHistoryRequest(asset_identifier="M_A", metric="spread", period="1m")
    )

    (call,) = valmer_data_api.requests_to("/api/v1/vector/history/")
    assert call["json"]["asset_identifiers"] == ["M_A"]
    assert call["json"]["columns"] == ["spread"]
    assert call["json"]["end_date"] == "2026-07-17T23:59:59+00:00"
    assert call["json"]["start_date"] == "2026-06-17T23:59:59+00:00"
    assert response.instrument.issuer == "BONOS"
    assert response.statistics.rows[0]["observation_count"] == 2
    assert response.statistics.rows[0]["available_market_dates"] == 2


@pytest.fixture(autouse=True)
def _clear_bond_caches(monkeypatch) -> None:
    monkeypatch.setattr(bonds, "_VALUATION_TIME_CACHE", None)
    monkeypatch.setattr(bonds, "_FILTER_OPTION_CACHE", {})


def _answer_valuation_dates(fake) -> None:
    fake.on(
        "GET",
        "/api/v1/vector/valuation-dates/",
        {"valuation_dates": ["2026-07-17T23:59:59Z", "2026-07-16T23:59:59Z"]},
    )


def _filter_options() -> dict[str, object]:
    return {
        "valuation_dates": ["2026-07-17"],
        "selected_valuation_date": "2026-07-17",
        "security_types": ["BI", "M"],
        "issuers": ["BONOS"],
        "series": ["280302"],
        "instrument_count": 1,
    }


def test_search_contract_defaults_are_bounded() -> None:
    request = BondSearchRequest()
    assert request.security_type == "M"
    assert request.page == 1
    assert request.page_size == 25
    assert request.sort_by == "instrument"
