"""Pure transformations for the Debt Analysis Bonds shell."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import pandas as pd

BondHistoryMetric = Literal["yield", "spread"]

BOND_COLUMNS = [
    "asset_uid",
    "asset_identifier",
    "security_type",
    "issuer",
    "series",
    "name",
    "rating",
    "rating_agency",
    "spread",
    "yield_rate",
    "clean_price",
    "dirty_price",
    "duration",
    "maturity_date",
    "liquidity",
    "valuation_date",
    "provider",
]


@dataclass(frozen=True)
class BondHistoryAnalysis:
    """Normalized history and summary statistics for one source metric."""

    frame: pd.DataFrame
    current: float | None
    mean: float | None
    minimum: float | None
    maximum: float | None
    observation_count: int


def normalize_bonds(frame: pd.DataFrame | None) -> pd.DataFrame:
    """Normalize joined Valmer/Asset rows into the public Bonds shape."""

    if frame is None or frame.empty:
        return pd.DataFrame(columns=BOND_COLUMNS)

    out = frame.copy()
    ratings = out.apply(_preferred_rating, axis=1, result_type="expand")
    ratings.columns = ["rating", "rating_agency"]
    out[["rating", "rating_agency"]] = ratings
    out["name"] = out["full_name"].fillna(out["asset_identifier"])
    out["provider"] = "Valmer"

    for column in (
        "spread",
        "yield_rate",
        "clean_price",
        "dirty_price",
        "duration",
        "liquidity",
    ):
        out[column] = pd.to_numeric(out[column], errors="coerce")
    out["valuation_date"] = pd.to_datetime(out["valuation_date"], utc=True, errors="coerce")
    out["maturity_date"] = pd.to_datetime(out["maturity_date"], errors="coerce").dt.date
    return out.loc[:, BOND_COLUMNS]


def build_bond_history(
    frame: pd.DataFrame | None,
    *,
    metric: BondHistoryMetric,
) -> BondHistoryAnalysis:
    """Build a chronological Yield or Spread series from observed Valmer rows."""

    metric_column = "yield_rate" if metric == "yield" else "spread"
    label = "Yield" if metric == "yield" else "Spread"
    if frame is None or frame.empty:
        normalized = pd.DataFrame(columns=["time_index", "metric", "value"])
    else:
        normalized = frame.loc[:, ["time_index", metric_column]].copy()
        normalized["time_index"] = pd.to_datetime(
            normalized["time_index"], utc=True, errors="coerce"
        )
        normalized["value"] = pd.to_numeric(normalized[metric_column], errors="coerce")
        normalized = (
            normalized.dropna(subset=["time_index", "value"])
            .sort_values("time_index")
            .drop_duplicates("time_index", keep="last")
        )
        normalized["metric"] = label
        normalized = normalized.loc[:, ["time_index", "metric", "value"]]

    values = normalized["value"]
    return BondHistoryAnalysis(
        frame=normalized.reset_index(drop=True),
        current=_optional_float(values.iloc[-1]) if not values.empty else None,
        mean=_optional_float(values.mean()) if not values.empty else None,
        minimum=_optional_float(values.min()) if not values.empty else None,
        maximum=_optional_float(values.max()) if not values.empty else None,
        observation_count=int(values.count()),
    )


def _preferred_rating(row: pd.Series) -> tuple[str | None, str | None]:
    for column, agency in (
        ("hr_rating", "HR Ratings"),
        ("fitch_rating", "Fitch"),
        ("sp_rating", "S&P"),
        ("moodys_rating", "Moody's"),
    ):
        value = row.get(column)
        if pd.notna(value) and str(value).strip():
            return str(value).strip(), agency
    return None, None


def _optional_float(value: object) -> float | None:
    return float(value) if pd.notna(value) else None


__all__ = [
    "BondHistoryAnalysis",
    "BondHistoryMetric",
    "build_bond_history",
    "normalize_bonds",
]
