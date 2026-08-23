"""Offline tests for portfolio analytics table builders."""

from __future__ import annotations

import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.app.services.valuation import (
    analytics_tables as competition_tables,  # noqa: E402
)


def test_weights_by_token_sums_to_selected_weights_plus_others():
    weights = pd.DataFrame(
        {
            "portfolio_name": ["p1", "p1", "p2", "p2"],
            "unique_identifier": ["CETES_28", "BONDES_F", "UDIBONO_2030", "OTHER"],
            "weight": [0.25, 0.35, 0.3, 0.1],
        }
    )

    table = competition_tables.weights_by_token(weights, ["CETES", "BONDES"])

    assert set(table["token"]) == {"CETES", "BONDES", "Others"}
    assert round(table["weight"].sum(), 10) == round(weights["weight"].sum(), 10)
    assert len(table) == 6
    by_portfolio_token = table.set_index(["portfolio_name", "token"])["weight"]
    assert by_portfolio_token.loc[("p1", "CETES")] == 0.25
    assert by_portfolio_token.loc[("p1", "BONDES")] == 0.35
    assert by_portfolio_token.loc[("p2", "Others")] == 0.4
    assert by_portfolio_token.loc[("p2", "CETES")] == 0.0


def test_exposure_frames_keep_each_portfolio_as_an_independent_series():
    weights = pd.DataFrame(
        {
            "portfolio_identifier": ["portfolio-1", "portfolio-2"],
            "portfolio_name": ["Fund A", "Fund B"],
            "asset_identifier": ["CETE_A", "CETE_B"],
            "weight": [0.2, 0.7],
            "days_to_maturity": [180, 180],
        }
    )

    tokens = competition_tables.weights_by_token(weights, ["CETE"])
    maturities = competition_tables.maturity_bucket_table(
        weights,
        bucket_days=(365,),
    )

    assert tokens[["portfolio_name", "weight"]].to_dict(orient="records") == [
        {"portfolio_name": "Fund A", "weight": 0.2},
        {"portfolio_name": "Fund A", "weight": 0.0},
        {"portfolio_name": "Fund B", "weight": 0.7},
        {"portfolio_name": "Fund B", "weight": 0.0},
    ]
    maturity_weights = maturities.set_index("portfolio_name")["weight"].to_dict()
    assert maturity_weights == {"Fund A": 0.2, "Fund B": 0.7}


def test_maturity_bucket_uses_duration_when_maturity_is_missing():
    weights = pd.DataFrame(
        {
            "portfolio_name": ["p1"],
            "unique_identifier": ["BONDES_F"],
            "weight": [1.0],
        }
    )
    quotes = pd.DataFrame({"asset_identifier": ["BONDES_F"], "duration": [2.0]})

    table = competition_tables.maturity_bucket_table(weights, quotes, bucket_days=(365, 730))
    summary = competition_tables.maturity_warning_summary(weights, quotes)

    bucket = str(table.loc[0, "bucket"])
    assert bucket.startswith("365") and bucket.endswith("730d")
    assert table.loc[0, "weight"] == 1.0
    assert summary["rows_using_duration_fallback"] == 1


def test_missing_maturity_rows_explains_absent_valmer_asset_details():
    weights = pd.DataFrame(
        {
            "portfolio_name": ["p1"],
            "asset_uid": ["asset-1"],
            "asset_identifier": ["BI_CETES_260723"],
            "weight": [1.0],
        }
    )
    maturity_inputs = pd.DataFrame(
        {
            "asset_identifier": ["BI_CETES_260723"],
            "pricing_details_status": ["missing"],
            "pricing_details_error": [None],
        }
    )

    rows = competition_tables.missing_maturity_rows(weights, maturity_inputs)

    assert rows.loc[0, "asset_identifier"] == "BI_CETES_260723"
    assert rows.loc[0, "asset_uid"] == "asset-1"
    assert rows.loc[0, "maturity_missing_reason"] == (
        "no exact ValmerAssetDetails row for asset_identifier"
    )


def test_rolling_leaders_returns_top_three_where_data_exists():
    values = pd.DataFrame(
        {
            "p1": [100, 101, 102],
            "p2": [100, 99, 98],
            "p3": [100, 103, 106],
            "p4": [100, 105, 104],
        },
        index=pd.date_range("2026-01-01", periods=3),
    )

    table = competition_tables.rolling_leaders(values, windows=(2,), top_n=3)

    assert len(table) == 3
    assert table.iloc[0]["portfolio_name"] == "p3"


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\n{len(fns)} tests passed.")


if __name__ == "__main__":
    _run_all()
