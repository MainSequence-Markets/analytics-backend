"""Offline tests for portfolio source and valuation service normalizers."""

import uuid
from types import SimpleNamespace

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


def _group(display_name: str, *, uid: str | None = None):
    return SimpleNamespace(
        uid=uid or str(uuid.uuid4()),
        unique_identifier=display_name.lower().replace(" ", "-"),
        display_name=display_name,
        description=None,
    )


def test_portfolio_group_search_filters_each_column_through_the_markets_api(monkeypatch):
    from msm.api.portfolios import PortfolioGroup

    calls = []
    peers = _group("Peer funds")
    gov = _group("ACTIGOB funds")

    def fake_filter(cls=None, **kwargs):
        calls.append(kwargs)
        if kwargs.get("display_name_contains"):
            return [peers, gov]
        if kwargs.get("unique_identifier_contains"):
            return [gov]
        return []

    monkeypatch.setattr(PortfolioGroup, "filter", classmethod(lambda cls, **kw: fake_filter(**kw)))

    matches = portfolio_groups.search_groups("funds", limit=10)

    assert calls == [
        {"limit": 10, "order_by": "display_name", f"{column}_contains": "funds"}
        for column in ("display_name", "unique_identifier", "description")
    ]
    # One row per group, ordered by display name, as the single SQL query returned them.
    assert matches["display_name"].tolist() == ["ACTIGOB funds", "Peer funds"]
    assert matches["group_uid"].tolist() == [gov.uid, peers.uid]


def test_portfolio_group_search_without_text_lists_groups_in_one_call(monkeypatch):
    from msm.api.portfolios import PortfolioGroup

    calls = []
    monkeypatch.setattr(
        PortfolioGroup,
        "filter",
        classmethod(lambda cls, **kw: calls.append(kw) or [_group("Peer funds")]),
    )

    matches = portfolio_groups.search_groups("  ", limit=5)

    assert calls == [{"limit": 5, "order_by": "display_name"}]
    assert matches["display_name"].tolist() == ["Peer funds"]


def test_selected_portfolios_join_memberships_portfolios_and_groups_in_batches(monkeypatch):
    from msm.api.portfolios import Portfolio, PortfolioGroup, PortfolioGroupMembership

    group = _group("Peer funds")
    other_group = _group("Balanced")
    first, second = (
        SimpleNamespace(uid=str(uuid.uuid4()), unique_identifier=name) for name in ("FUND-B", "FUND-A")
    )
    memberships = [
        SimpleNamespace(portfolio_group_uid=group.uid, portfolio_uid=first.uid),
        SimpleNamespace(portfolio_group_uid=group.uid, portfolio_uid=second.uid),
        SimpleNamespace(portfolio_group_uid=other_group.uid, portfolio_uid=second.uid),
    ]
    calls: list[tuple[str, dict]] = []

    def membership_filter(cls=None, **kwargs):
        calls.append(("memberships", kwargs))
        return memberships[kwargs["offset"] : kwargs["offset"] + kwargs["limit"]]

    monkeypatch.setattr(
        PortfolioGroupMembership, "filter", classmethod(lambda cls, **kw: membership_filter(**kw))
    )
    monkeypatch.setattr(
        Portfolio,
        "filter",
        classmethod(
            lambda cls, **kw: calls.append(("portfolios", kw))
            or [row for row in (first, second) if row.uid in kw["uid__in"]]
        ),
    )
    monkeypatch.setattr(
        PortfolioGroup,
        "filter",
        classmethod(
            lambda cls, **kw: calls.append(("groups", kw))
            or [row for row in (group, other_group) if row.uid in kw["uid__in"]]
        ),
    )

    selected = portfolio_groups.selected_portfolios([group.uid, other_group.uid])
    memberships_frame = portfolio_groups.selected_portfolio_memberships([group.uid, other_group.uid])

    assert selected["portfolio_identifier"].tolist() == ["FUND-A", "FUND-B"]
    assert selected["portfolio_uid"].tolist() == [second.uid, first.uid]
    assert len(memberships_frame) == 3
    membership_calls = [kwargs for name, kwargs in calls if name == "memberships"]
    assert membership_calls[0] == {
        "limit": 500,
        "offset": 0,
        "order_by": "uid",
        "portfolio_group_uid__in": [group.uid, other_group.uid],
    }
    # One call per table and selection, never one per portfolio.
    assert [name for name, _ in calls] == ["memberships", "portfolios", "groups"] * 2


def test_selected_groups_keep_the_requested_order(monkeypatch):
    from msm.api.portfolios import PortfolioGroup

    first, second = _group("Zeta"), _group("Alpha")
    monkeypatch.setattr(
        PortfolioGroup,
        "filter",
        classmethod(lambda cls, **kw: [second, first] if kw["uid__in"] == [first.uid, second.uid] else []),
    )

    selected = portfolio_groups.selected_groups([first.uid, second.uid, "not-a-uid"])

    assert selected["group_uid"].tolist() == [first.uid, second.uid]
    assert selected["group"].tolist() == ["Zeta", "Alpha"]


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
