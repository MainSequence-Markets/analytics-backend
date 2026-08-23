"""Unit tests for portfolio analytics calculations."""

import numpy as np
import pandas as pd

from api.app.services.portfolio_analytics.analytics import compute_correlation
from api.app.services.valuation.analytics_tables import bucketize_days, match_mask


def test_compute_correlation():
    index = pd.date_range("2025-01-01", periods=30, freq="D", tz="UTC")
    values = pd.Series(np.linspace(1, 2, 30), index=index)
    frame = pd.DataFrame({"A": values, "B": values * 2.0})

    correlation = compute_correlation(frame, mode="prices", min_periods=20)

    assert abs(correlation.loc["A", "B"] - 1.0) < 1e-9
    assert correlation.loc["A", "A"] == 1.0


def test_match_mask_and_buckets():
    identifiers = pd.Series(["LF_BONDESF", "M_BONOS_240905", "S_UDIBONO_1"])

    assert match_mask(
        identifiers,
        "bondes",
        match_mode="contains",
    ).tolist() == [True, False, False]
    assert match_mask(identifiers, "M", match_mode="delimited").tolist() == [
        False,
        True,
        False,
    ]
    categories, labels = bucketize_days(pd.Series([100, 500, 900]), [365, 730])
    assert labels == ["0–365d", "365–730d", ">730d"]
    assert list(categories) == ["0–365d", "365–730d", ">730d"]
