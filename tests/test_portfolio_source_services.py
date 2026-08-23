"""Offline tests for portfolio source and valuation service normalizers."""

from dataclasses import dataclass

import pandas as pd
import pytest

from api.app.services.portfolio_sources.mexico_fund_competition import (
    groups as portfolio_groups,
)
from api.app.services.portfolio_sources.mexico_fund_competition.portfolio_data import (
    normalize_tabular_frame_response,
)
from api.app.services.valuation import position_sources, pricing_assets


def test_normalize_tabular_frame_response_adds_missing_columns_and_dates():
    response = {
        "columns": ["time_index", "portfolio_identifier", "close", "return"],
        "rows": [
            {
                "time_index": "2026-01-01T00:00:00Z",
                "portfolio_identifier": "fund-a",
                "close": 100.0,
            }
        ],
    }

    frame = normalize_tabular_frame_response(response)

    assert list(frame.columns) == ["time_index", "portfolio_identifier", "close", "return"]
    assert pd.notna(frame.loc[0, "time_index"])
    assert pd.isna(frame.loc[0, "return"])


def test_normalize_tabular_frame_response_handles_none():
    assert normalize_tabular_frame_response(None).empty


def test_portfolio_group_search_builds_sqlalchemy_or_filter():
    captured = []
    original = portfolio_groups._execute_select
    portfolio_groups._execute_select = lambda statement, **_kwargs: captured.append(statement) or []
    try:
        matches = portfolio_groups.search_groups("actigob", limit=10)
    finally:
        portfolio_groups._execute_select = original

    assert matches.empty
    assert captured
    statement_text = str(captured[0])
    assert "SELECT" in statement_text
    assert "display_name" in statement_text
    assert "unique_identifier" in statement_text
    assert "description" in statement_text
    assert " OR " in statement_text


def test_portfolio_group_context_gets_default_timeout():
    @dataclass(frozen=True)
    class Context:
        timeout: object = None

    context = portfolio_groups._context_with_timeout(Context())

    assert context.timeout == portfolio_groups.DEFAULT_OPERATION_TIMEOUT


def test_portfolio_group_context_resolves_only_portfolio_group_table(monkeypatch):
    from msm.models import PortfolioGroupTable
    from msm.models import registration as markets_registration

    calls = []
    monkeypatch.setattr(portfolio_groups, "_GROUP_CONTEXT", None)
    monkeypatch.setattr(
        markets_registration,
        "resolve_registered_markets_meta_tables",
        lambda **kwargs: calls.append(kwargs),
    )

    first = portfolio_groups._portfolio_group_context()
    second = portfolio_groups._portfolio_group_context()

    assert first is second
    assert first.timeout == portfolio_groups.DEFAULT_OPERATION_TIMEOUT
    assert calls == [
        {
            "models": [PortfolioGroupTable],
            "timeout": portfolio_groups.DEFAULT_OPERATION_TIMEOUT,
        }
    ]


def test_portfolio_group_context_preserves_existing_timeout():
    @dataclass(frozen=True)
    class Context:
        timeout: object = 3

    context = Context()

    assert portfolio_groups._context_with_timeout(context) is context


def test_asset_resolver_accepts_canonical_mapping_result():
    asset_a = object()
    asset_b = object()
    calls = []

    def resolver(identifiers):
        calls.append(list(identifiers))
        return {"A": asset_a, "B": asset_b}

    assets, errors = pricing_assets.resolve_assets_by_identifier(
        ["A", "B", "A"],
        resolver=resolver,
    )

    assert calls == [["A", "B"]]
    assert assets == {"A": asset_a, "B": asset_b}
    assert errors == []


def test_empty_asset_resolver_does_not_call_backend():
    def resolver(_identifiers):
        pytest.fail("empty identifiers must not call resolver")

    assets, errors = pricing_assets.resolve_assets_by_identifier(
        ["", None, "nan"],
        resolver=resolver,
    )

    assert assets == {}
    assert errors == []


def test_pricing_asset_identifier_cleaner_strips_empty_and_nan_values():
    identifiers = pricing_assets._clean_identifiers([" A ", "", "nan", None, "A"])

    assert identifiers == ["A"]


def test_position_source_validation_handles_missing_identifier_without_crashing():
    frame = pd.DataFrame(
        [
            {
                "source_label": "test",
                "asset_identifier": pd.NA,
                "target_notional": "bad-number",
                "valuation_date": pd.NaT,
            }
        ]
    )

    normalized, errors = position_sources.validate_position_source_frame(frame)

    assert len(normalized) == 1
    messages = {error["message"] for error in errors}
    assert "missing asset identifier" in messages
    assert "target_notional must be finite" in messages
    assert "missing valuation date" in messages
