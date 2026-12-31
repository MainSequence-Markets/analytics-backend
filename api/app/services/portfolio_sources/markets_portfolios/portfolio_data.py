"""Frame normalizers for portfolio data read from the Markets API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pandas as pd


def normalize_tabular_frame_response(response: Mapping[str, Any] | None) -> pd.DataFrame:
    """Normalize a Command Center-style tabular frame response into a dataframe."""

    if response is None:
        return pd.DataFrame()
    rows = response.get("rows") or []
    columns = response.get("columns")
    frame = pd.DataFrame(rows)
    if columns:
        for column in columns:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[list(columns)]
    for column in ("time_index", "close_time", "weights_date"):
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column], utc=True, errors="coerce")
    return frame


def portfolio_display_name(portfolio: Any) -> str:
    """Return a display label for a portfolio row."""

    return str(getattr(portfolio, "unique_identifier", None) or getattr(portfolio, "uid", ""))


def portfolio_identifier(portfolio: Any) -> str:
    """Return the portfolio storage identifier."""

    return str(getattr(portfolio, "unique_identifier", None) or "")
