from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from src.marketsanalytics.local_valmer import vector_quotes as local_vector_quotes


def test_latest_quote_success_does_not_read_history(monkeypatch) -> None:
    expected = pd.DataFrame(
        [
            {
                "time_index": pd.Timestamp("2026-08-20T23:59:59Z"),
                "asset_identifier": "M_BONOS_310529",
                "dirty_price": 99.018491,
            }
        ]
    )
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: expected,
    )
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_history",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("history fallback must not run")
        ),
    )

    actual = local_vector_quotes.read_latest_valuation_quotes(
        ["M_BONOS_310529"],
        dt.datetime(2026, 8, 20, 23, 59, 59, tzinfo=dt.UTC),
    )

    assert actual.loc[0, "dirty_price"] == pytest.approx(99.018491)


def test_empty_latest_quote_does_not_read_history(monkeypatch) -> None:
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: pd.DataFrame(),
    )
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_history",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("an empty snapshot is not a read failure")
        ),
    )

    actual = local_vector_quotes.read_latest_valuation_quotes(
        ["MISSING"],
        dt.datetime(2026, 8, 20, 23, 59, 59, tzinfo=dt.UTC),
    )

    assert actual.empty
    assert list(actual.columns) == ["asset_identifier", "dirty_price"]


def test_latest_quote_failure_uses_bounded_history_snapshot(monkeypatch) -> None:
    as_of = dt.datetime(2026, 8, 20, 23, 59, 59, tzinfo=dt.UTC)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("opaque upstream 500")),
    )

    def read_history(asset_identifiers, *, start_date, end_date, columns):
        captured.update(
            asset_identifiers=asset_identifiers,
            start_date=start_date,
            end_date=end_date,
            columns=columns,
        )
        return pd.DataFrame(
            [
                {
                    "time_index": start_date - dt.timedelta(seconds=1),
                    "asset_identifier": "A",
                    "dirty_price": 50.0,
                },
                {
                    "time_index": start_date,
                    "asset_identifier": "A",
                    "dirty_price": 98.0,
                },
                {
                    "time_index": as_of - dt.timedelta(days=1),
                    "asset_identifier": "B",
                    "dirty_price": 100.0,
                },
                {
                    "time_index": as_of,
                    "asset_identifier": "A",
                    "dirty_price": 99.0,
                },
                {
                    "time_index": as_of,
                    "asset_identifier": "B",
                    "dirty_price": pd.NA,
                },
                {
                    "time_index": as_of,
                    "asset_identifier": "UNREQUESTED",
                    "dirty_price": 500.0,
                },
                {
                    "time_index": as_of + dt.timedelta(microseconds=1),
                    "asset_identifier": "A",
                    "dirty_price": 999.0,
                },
            ]
        )

    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_history",
        read_history,
    )

    actual = local_vector_quotes.read_latest_valuation_quotes(["B", "A", "B"], as_of)

    assert captured["asset_identifiers"] == ["B", "A"]
    assert captured["start_date"] == as_of - dt.timedelta(days=14)
    assert captured["end_date"] == as_of
    assert captured["columns"][0] == "dirty_price"
    assert actual["asset_identifier"].tolist() == ["B", "A"]
    assert pd.isna(actual.loc[0, "dirty_price"])
    assert actual.loc[1, "dirty_price"] == pytest.approx(99.0)
    assert actual["time_index"].max() == pd.Timestamp(as_of)


def test_latest_and_history_failures_are_both_reported(monkeypatch) -> None:
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("primary failed")),
    )
    monkeypatch.setattr(
        local_vector_quotes.vector_quotes,
        "read_valmer_history",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("fallback failed")),
    )

    with pytest.raises(RuntimeError) as exc_info:
        local_vector_quotes.read_latest_valuation_quotes(
            ["A"],
            dt.datetime(2026, 8, 20, tzinfo=dt.UTC),
        )

    assert "primary failed" in str(exc_info.value)
    assert "fallback failed" in str(exc_info.value)
    assert str(exc_info.value.__cause__) == "fallback failed"
