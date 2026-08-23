"""Pure transformations for the Debt Analysis Bond Comparison shell."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

from src.marketsanalytics.fixed_income.daily_movers import (
    classify_market_segment,
    classify_rate_type,
)

BondComparisonAxis = Literal["yield", "spread"]

INSTRUMENT_COLUMNS = [
    "asset_uid",
    "asset_identifier",
    "security_type",
    "issuer",
    "series",
    "name",
    "sector",
    "currency",
    "rate_type",
    "reset_type",
    "market_segment",
    "rating",
    "rating_agency",
    "maturity_date",
    "days_to_maturity",
    "issue_date",
    "issue_term",
    "issued_amount",
    "face_value",
    "underlying",
    "coupon_frequency",
    "coupon_rate",
    "coupon_rule",
    "coupons_at_issue",
    "reference_m_bond",
    "reference_m_bond_identifier",
    "reference_m_bond_yield",
    "yield_vs_reference_bp",
    "placement_yield",
    "placement_spread",
    "yield_rate",
    "spread",
    "previous_yield_rate",
    "previous_spread",
    "yield_change_bp",
    "spread_change_bp",
    "yield_vs_placement_bp",
    "spread_vs_placement_bp",
    "spread_mean_1y",
    "spread_std_1y",
    "spread_observations_1y",
    "spread_z_score_1y",
    "bid_yield",
    "ask_yield",
    "bid_spread",
    "ask_spread",
    "posted_bid",
    "posted_ask",
    "clean_price",
    "dirty_price",
    "theoretical_price",
    "accrued_interest",
    "current_coupon",
    "coupon_carry_30d_bp",
    "amount_outstanding",
    "days_since_coupon",
    "coupons_remaining",
    "daily_change_pct",
    "weekly_change_pct",
    "max_price_12m",
    "min_price_12m",
    "max_price_date",
    "min_price_date",
    "duration",
    "macaulay_duration",
    "monetary_duration",
    "convexity",
    "sensitivity",
    "value_at_risk",
    "standard_deviation",
    "volatility",
    "volatility_secondary",
    "liquidity",
    "marketability",
    "market_event",
    "suspension_status",
    "adjusted_face_value",
    "hr_rating",
    "fitch_rating",
    "sp_rating",
    "moodys_rating",
    "fitted_value",
    "residual",
    "relative_signal",
    "previous_valuation_date",
    "uh_date",
    "valuation_date",
    "provider",
    "portfolio_uids",
    "portfolio_names",
    "group_uids",
    "group_names",
    "portfolio_count",
    "group_count",
]

NUMERIC_SOURCE_COLUMNS = [
    "issue_term",
    "issued_amount",
    "face_value",
    "coupon_rate",
    "coupons_at_issue",
    "placement_yield",
    "placement_spread",
    "yield_rate",
    "spread",
    "previous_yield_rate",
    "previous_spread",
    "spread_mean_1y",
    "spread_std_1y",
    "spread_observations_1y",
    "bid_yield",
    "ask_yield",
    "bid_spread",
    "ask_spread",
    "posted_bid",
    "posted_ask",
    "clean_price",
    "dirty_price",
    "theoretical_price",
    "accrued_interest",
    "current_coupon",
    "amount_outstanding",
    "days_since_coupon",
    "coupons_remaining",
    "daily_change_pct",
    "weekly_change_pct",
    "max_price_12m",
    "min_price_12m",
    "duration",
    "macaulay_duration",
    "monetary_duration",
    "convexity",
    "sensitivity",
    "value_at_risk",
    "standard_deviation",
    "volatility",
    "volatility_secondary",
    "liquidity",
    "adjusted_face_value",
]

SCATTER_COLUMNS = [
    "asset_identifier",
    "instrument_label",
    "duration",
    "value",
    "fitted_value",
    "residual",
    "relative_signal",
    "security_type",
    "issuer",
    "rate_type",
    "reset_type",
    "market_segment",
    "rating",
]


@dataclass(frozen=True)
class BondComparisonAnalysis:
    """Normalized universe plus scatter and regression outputs."""

    instruments: pd.DataFrame
    scatter: pd.DataFrame
    regression: pd.DataFrame
    plotted_instruments: int


def build_bond_comparison(
    frame: pd.DataFrame | None,
    reference_bonds: pd.DataFrame | None,
    *,
    valuation_date: dt.date,
    axis: BondComparisonAxis,
) -> BondComparisonAnalysis:
    """Build the filtered Valmer comparison universe and OLS curve."""

    instruments = _normalize_instruments(
        frame,
        reference_bonds,
        valuation_date=valuation_date,
    )
    metric_column = "yield_rate" if axis == "yield" else "spread"
    valid = instruments.loc[:, ["asset_identifier", "duration", metric_column]].copy()
    valid["duration"] = pd.to_numeric(valid["duration"], errors="coerce")
    valid["value"] = pd.to_numeric(valid[metric_column], errors="coerce")
    valid = valid.replace([np.inf, -np.inf], np.nan).dropna(subset=["duration", "value"])

    status = "insufficient_data"
    intercept: float | None = None
    slope: float | None = None
    r_squared: float | None = None
    if len(valid) >= 2:
        x = valid["duration"].to_numpy(dtype=float)
        y = valid["value"].to_numpy(dtype=float)
        centered_x = x - x.mean()
        denominator = float(np.dot(centered_x, centered_x))
        if denominator > 1e-12:
            slope = float(np.dot(centered_x, y - y.mean()) / denominator)
            intercept = float(y.mean() - slope * x.mean())
            fitted = intercept + slope * x
            residual = y - fitted
            total_variation = float(np.dot(y - y.mean(), y - y.mean()))
            r_squared = (
                float(1.0 - np.dot(residual, residual) / total_variation)
                if total_variation > 1e-12
                else None
            )
            valid["fitted_value"] = fitted
            valid["residual"] = residual
            status = "ready"
        else:
            status = "constant_duration"

    if "fitted_value" not in valid:
        valid["fitted_value"] = np.nan
        valid["residual"] = np.nan
    valid["relative_signal"] = valid["residual"].map(_relative_signal)
    regression_values = valid.set_index("asset_identifier")
    instruments["fitted_value"] = instruments["asset_identifier"].map(
        regression_values["fitted_value"]
    )
    instruments["residual"] = instruments["asset_identifier"].map(regression_values["residual"])
    instruments["relative_signal"] = instruments["asset_identifier"].map(
        regression_values["relative_signal"]
    )

    scatter = instruments.loc[
        instruments["asset_identifier"].isin(valid["asset_identifier"]),
        [
            "asset_identifier",
            "duration",
            "fitted_value",
            "residual",
            "relative_signal",
            "security_type",
            "issuer",
            "rate_type",
            "reset_type",
            "market_segment",
            "rating",
        ],
    ].copy()
    scatter["instrument_label"] = (
        instruments.set_index("asset_identifier")
        .loc[scatter["asset_identifier"], ["issuer", "series"]]
        .fillna("")
        .astype(str)
        .agg(" ".join, axis=1)
        .str.strip()
        .to_numpy()
    )
    scatter["value"] = scatter["asset_identifier"].map(valid.set_index("asset_identifier")["value"])
    scatter = scatter.loc[:, SCATTER_COLUMNS].sort_values(
        ["duration", "asset_identifier"], kind="stable"
    )

    regression = pd.DataFrame(
        [
            {
                "axis": "Yield" if axis == "yield" else "Spread",
                "status": status,
                "intercept": intercept,
                "slope": slope,
                "r_squared": r_squared,
                "observation_count": len(valid),
                "x_min": _optional_float(valid["duration"].min()),
                "x_max": _optional_float(valid["duration"].max()),
                "y_min": _optional_float(valid["value"].min()),
                "y_max": _optional_float(valid["value"].max()),
            }
        ]
    )
    instruments = instruments.loc[:, INSTRUMENT_COLUMNS].sort_values(
        [metric_column, "asset_identifier"],
        ascending=[False, True],
        na_position="last",
        kind="stable",
    )
    return BondComparisonAnalysis(
        instruments=instruments.reset_index(drop=True),
        scatter=scatter.reset_index(drop=True),
        regression=regression,
        plotted_instruments=len(valid),
    )


def _normalize_instruments(
    frame: pd.DataFrame | None,
    reference_bonds: pd.DataFrame | None,
    *,
    valuation_date: dt.date,
) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(columns=INSTRUMENT_COLUMNS)

    out = frame.copy()
    source_columns = set(NUMERIC_SOURCE_COLUMNS).union(
        {
            "full_name",
            "issue_currency",
            "issue_date",
            "underlying",
            "coupon_frequency",
            "coupon_rule",
            "maturity_date",
            "marketability",
            "market_event",
            "suspension_status",
            "max_price_date",
            "min_price_date",
            "previous_valuation_date",
            "uh_date",
            "hr_rating",
            "fitch_rating",
            "sp_rating",
            "moodys_rating",
            "portfolio_uids",
            "portfolio_names",
            "group_uids",
            "group_names",
            "portfolio_count",
            "group_count",
        }
    )
    for column in source_columns.difference(out.columns):
        out[column] = None
    ratings = out.apply(_preferred_rating, axis=1, result_type="expand")
    ratings.columns = ["rating", "rating_agency"]
    out[["rating", "rating_agency"]] = ratings
    out["name"] = out["full_name"].fillna(out["asset_identifier"])
    out["currency"] = out["issue_currency"]
    out["rate_type"] = out.apply(
        lambda row: classify_rate_type(
            security_type=row.get("security_type"),
            issuer=row.get("issuer"),
            coupon_rule=row.get("coupon_rule"),
            underlying=row.get("underlying"),
        ),
        axis=1,
    )
    out["reset_type"] = out.apply(_reset_type, axis=1)
    out["market_segment"] = out.apply(
        lambda row: classify_market_segment(
            security_type=row.get("security_type"), issuer=row.get("issuer")
        ),
        axis=1,
    )
    for column in NUMERIC_SOURCE_COLUMNS:
        out[column] = pd.to_numeric(out[column], errors="coerce")
    out["maturity_date"] = pd.to_datetime(out["maturity_date"], errors="coerce").dt.date
    out["issue_date"] = pd.to_datetime(out["issue_date"], errors="coerce").dt.date
    out["days_to_maturity"] = out["maturity_date"].map(
        lambda value: (value - valuation_date).days if pd.notna(value) else None
    )
    out["yield_vs_placement_bp"] = (out["yield_rate"] - out["placement_yield"]) * 100.0
    out["spread_vs_placement_bp"] = (out["spread"] - out["placement_spread"]) * 100.0
    out["yield_change_bp"] = (out["yield_rate"] - out["previous_yield_rate"]) * 100.0
    out["spread_change_bp"] = (out["spread"] - out["previous_spread"]) * 100.0
    out["coupon_carry_30d_bp"] = out["current_coupon"] * (30.0 / 365.0) * 10_000.0
    has_spread_history = (
        (out["spread_observations_1y"] >= 30)
        & out["spread_std_1y"].notna()
        & (out["spread_std_1y"].abs() > 1e-12)
        & out["spread"].notna()
    )
    out["spread_z_score_1y"] = np.where(
        has_spread_history,
        (out["spread"] - out["spread_mean_1y"]) / out["spread_std_1y"],
        np.nan,
    )
    if "reference_m_bond_identifier" in out:
        out["reference_m_bond_identifier"] = out["reference_m_bond_identifier"].map(_optional_text)
        out["reference_m_bond_yield"] = pd.to_numeric(
            out["reference_m_bond_yield"], errors="coerce"
        )
        reference_series = out["reference_m_bond_series"].map(_optional_text)
        out["reference_m_bond"] = reference_series.map(
            lambda value: f"M BONOS {value}" if value else None
        ).fillna(out["reference_m_bond_identifier"])
    else:
        references = _normalize_reference_bonds(reference_bonds)
        reference_values = out["maturity_date"].map(
            lambda maturity: _nearest_reference(maturity, references)
        )
        out["reference_m_bond"] = reference_values.map(lambda value: value[0])
        out["reference_m_bond_identifier"] = reference_values.map(lambda value: value[1])
        out["reference_m_bond_yield"] = reference_values.map(lambda value: value[2])
    out["yield_vs_reference_bp"] = (out["yield_rate"] - out["reference_m_bond_yield"]) * 100.0
    out["fitted_value"] = np.nan
    out["residual"] = np.nan
    out["relative_signal"] = None
    for column in (
        "previous_valuation_date",
        "uh_date",
        "max_price_date",
        "min_price_date",
        "valuation_date",
    ):
        out[column] = pd.to_datetime(out[column], utc=True, errors="coerce")
    out["provider"] = "Valmer"
    return out


def _normalize_reference_bonds(frame: pd.DataFrame | None) -> list[dict[str, object]]:
    if frame is None or frame.empty:
        return []
    normalized = frame.copy()
    normalized["maturity_date"] = pd.to_datetime(
        normalized["maturity_date"], errors="coerce"
    ).dt.date
    normalized["yield_rate"] = pd.to_numeric(normalized["yield_rate"], errors="coerce")
    normalized = normalized.dropna(subset=["maturity_date"])
    return normalized.to_dict(orient="records")


def _nearest_reference(
    maturity: object,
    references: list[dict[str, object]],
) -> tuple[str | None, str | None, float | None]:
    if maturity is None or pd.isna(maturity) or not references:
        return None, None, None
    nearest = min(
        references,
        key=lambda item: abs((item["maturity_date"] - maturity).days),  # type: ignore[operator]
    )
    identifier = _optional_text(nearest.get("asset_identifier"))
    series = _optional_text(nearest.get("series"))
    label = f"M BONOS {series}" if series else identifier
    return label, identifier, _optional_float(nearest.get("yield_rate"))


def _preferred_rating(row: pd.Series) -> tuple[str | None, str | None]:
    for column, agency in (
        ("hr_rating", "HR Ratings"),
        ("fitch_rating", "Fitch"),
        ("sp_rating", "S&P"),
        ("moodys_rating", "Moody's"),
    ):
        value = _optional_text(row.get(column))
        if value:
            return value, agency
    return None, None


def _reset_type(row: pd.Series) -> str:
    if row.get("rate_type") == "Fixed":
        return "Fixed Rate"
    return (
        _optional_text(row.get("underlying"))
        or _optional_text(row.get("coupon_rule"))
        or "Unspecified"
    )


def _relative_signal(value: object) -> str | None:
    number = _optional_float(value)
    if number is None:
        return None
    if abs(number) <= 1e-8:
        return "On curve"
    return "Cheap" if number > 0 else "Rich"


def _optional_text(value: object) -> str | None:
    if value is None or pd.isna(value):
        return None
    normalized = str(value).strip()
    return normalized or None


def _optional_float(value: object) -> float | None:
    if value is None or pd.isna(value):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


__all__ = [
    "BondComparisonAnalysis",
    "BondComparisonAxis",
    "build_bond_comparison",
]
