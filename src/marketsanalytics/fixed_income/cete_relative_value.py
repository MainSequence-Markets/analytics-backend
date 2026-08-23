"""CETE relative value against an F-TIIE discount-curve benchmark."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from msm_pricing.analytics.spreads import build_spread_series

CURVE_POINT_COLUMNS = [
    "curve_identifier",
    "point_index",
    "maturity_date",
    "days_to_maturity",
    "years_to_maturity",
    "discount_factor",
    "fttiie_fair_yield_decimal",
    "fttiie_fair_yield_percent",
    "plot_panel",
    "plot_value",
    "plot_unit",
    "rate_type",
    "rate_unit",
    "is_source_node",
    "valuation_date",
    "effective_curve_date",
]
CETE_RELATIVE_VALUE_COLUMNS = [
    "asset_identifier",
    "series",
    "name",
    "maturity_date",
    "remaining_days",
    "remaining_years",
    "yield_rate",
    "yield_decimal",
    "cete_yield_percent",
    "cete_yield_decimal",
    "fttiie_discount_factor",
    "fttiie_fair_yield_percent",
    "fttiie_fair_yield_decimal",
    "rv_bp",
    "relative_value",
    "status",
    "clean_price",
    "dirty_price",
    "liquidity",
    "valuation_date",
]
SUMMARY_COLUMNS = [
    "valuation_date",
    "curve_identifier",
    "curve_node_count",
    "available_cete_count",
    "ranked_cete_count",
    "cheap_count",
    "rich_count",
    "on_curve_count",
    "outside_curve_count",
    "largest_cheap_identifier",
    "largest_cheap_bp",
    "largest_rich_identifier",
    "largest_rich_bp",
]
ON_CURVE_TOLERANCE_BP = 0.5


class CeteRelativeValueDataError(ValueError):
    """Raised when CETE or F-TIIE inputs cannot produce the RV surface."""


@dataclass(frozen=True)
class CeteRelativeValueAnalysis:
    """Normalized F-TIIE fair-yield points, CETE residuals, and summary."""

    curve_nodes: pd.DataFrame
    cete_relative_value: pd.DataFrame
    summary: pd.DataFrame


def build_cete_relative_value(
    cetes: pd.DataFrame,
    curve_points: pd.DataFrame,
    *,
    valuation_date: dt.date,
    curve_identifier: str,
) -> CeteRelativeValueAnalysis:
    """Calculate observed CETE yield minus F-TIIE-implied fair yield."""

    normalized_curve = normalize_curve_points(
        curve_points,
        curve_identifier=curve_identifier,
    )
    normalized_cetes = normalize_cetes(cetes, valuation_date=valuation_date)
    relative_value = _calculate_relative_value(normalized_cetes, normalized_curve)
    summary = _build_summary(
        relative_value,
        normalized_curve,
        valuation_date=valuation_date,
        curve_identifier=curve_identifier,
    )
    return CeteRelativeValueAnalysis(
        curve_nodes=normalized_curve,
        cete_relative_value=relative_value,
        summary=summary,
    )


def normalize_curve_points(
    frame: pd.DataFrame,
    *,
    curve_identifier: str,
) -> pd.DataFrame:
    """Normalize server-evaluated F-TIIE discount factors and fair yields."""

    if frame is None or frame.empty:
        raise CeteRelativeValueDataError(
            f"No F-TIIE fair-yield points are available for {curve_identifier}."
        )
    required = {
        "maturity_date",
        "days_to_maturity",
        "discount_factor",
        "fttiie_fair_yield_decimal",
    }
    missing = required.difference(frame.columns)
    if missing:
        raise CeteRelativeValueDataError(
            f"F-TIIE curve points are missing required columns: {sorted(missing)}"
        )

    normalized = frame.copy()
    normalized["maturity_date"] = pd.to_datetime(
        normalized["maturity_date"], errors="coerce"
    ).dt.date
    for column in (
        "days_to_maturity",
        "discount_factor",
        "fttiie_fair_yield_decimal",
    ):
        normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
    normalized = normalized.loc[
        normalized["maturity_date"].notna()
        & normalized["days_to_maturity"].gt(0)
        & normalized["discount_factor"].gt(0)
        & normalized["discount_factor"].map(np.isfinite)
        & normalized["fttiie_fair_yield_decimal"].map(np.isfinite)
    ].copy()
    if normalized.empty:
        raise CeteRelativeValueDataError(
            f"No valid F-TIIE fair-yield points are available for {curve_identifier}."
        )
    normalized["days_to_maturity"] = normalized["days_to_maturity"].astype(int)
    _reject_conflicting_maturities(normalized)
    normalized = normalized.sort_values(
        ["days_to_maturity", "maturity_date"], kind="stable"
    ).drop_duplicates("maturity_date", keep="last")
    normalized["curve_identifier"] = curve_identifier
    normalized["years_to_maturity"] = normalized["days_to_maturity"] / 365.0
    normalized["fttiie_fair_yield_percent"] = normalized["fttiie_fair_yield_decimal"] * 100.0
    normalized["plot_panel"] = "key_rate"
    normalized["plot_value"] = normalized["fttiie_fair_yield_decimal"]
    normalized["plot_unit"] = "decimal"
    normalized["rate_type"] = "cete_equivalent_simple_yield"
    normalized["rate_unit"] = "decimal"
    normalized["point_index"] = range(len(normalized))
    if "is_source_node" not in normalized.columns:
        normalized["is_source_node"] = False
    for column in CURVE_POINT_COLUMNS:
        if column not in normalized.columns:
            normalized[column] = None
    return normalized.loc[:, CURVE_POINT_COLUMNS].reset_index(drop=True)


def normalize_cetes(frame: pd.DataFrame, *, valuation_date: dt.date) -> pd.DataFrame:
    """Normalize current Valmer CETE yields without deriving another zero curve."""

    if frame is None or frame.empty:
        raise CeteRelativeValueDataError(
            "No quoted type-BI CETES are available at this valuation date."
        )
    required = {"asset_identifier", "maturity_date", "yield_rate"}
    missing = required.difference(frame.columns)
    if missing:
        raise CeteRelativeValueDataError(
            f"CETE rows are missing required columns: {sorted(missing)}"
        )
    normalized = frame.copy()
    normalized["asset_identifier"] = normalized["asset_identifier"].astype(str).str.strip()
    normalized["maturity_date"] = pd.to_datetime(
        normalized["maturity_date"], errors="coerce"
    ).dt.date
    normalized["yield_rate"] = pd.to_numeric(normalized["yield_rate"], errors="coerce")
    normalized = normalized.dropna(subset=["asset_identifier", "maturity_date", "yield_rate"])
    normalized = normalized.loc[
        normalized["asset_identifier"].ne("")
        & normalized["maturity_date"].map(lambda value: value > valuation_date)
        & normalized["yield_rate"].map(np.isfinite)
    ].copy()
    if normalized.empty:
        raise CeteRelativeValueDataError("No unexpired type-BI CETES have a current Valmer yield.")
    normalized["remaining_days"] = normalized["maturity_date"].map(
        lambda value: (value - valuation_date).days
    )
    normalized["remaining_years"] = normalized["remaining_days"] / 365.0
    normalized["yield_decimal"] = normalized["yield_rate"] / 100.0
    normalized["cete_yield_percent"] = normalized["yield_rate"]
    normalized["cete_yield_decimal"] = normalized["yield_decimal"]
    normalized["valuation_date"] = valuation_date
    return normalized.sort_values(
        ["remaining_days", "asset_identifier"], kind="stable"
    ).reset_index(drop=True)


def _calculate_relative_value(
    cetes: pd.DataFrame,
    curve_points: pd.DataFrame,
) -> pd.DataFrame:
    points_by_maturity = curve_points.set_index("maturity_date", drop=False)
    rows: list[dict[str, Any]] = []
    for source_row in cetes.to_dict(orient="records"):
        row = dict(source_row)
        maturity_date = row["maturity_date"]
        if maturity_date not in points_by_maturity.index:
            rows.append(
                _relative_value_row(
                    row,
                    curve_point=None,
                    rv_bp=None,
                    relative_value="unranked",
                    status="outside_curve_range",
                )
            )
            continue
        point = points_by_maturity.loc[maturity_date]
        if isinstance(point, pd.DataFrame):
            raise CeteRelativeValueDataError(
                f"F-TIIE curve has duplicate points at {maturity_date.isoformat()}."
            )
        fair_yield = float(point["fttiie_fair_yield_decimal"])
        observation_index = pd.DatetimeIndex([pd.Timestamp(row["valuation_date"], tz="UTC")])
        spread = build_spread_series(
            pd.Series([float(row["cete_yield_decimal"])], index=observation_index),
            pd.Series([fair_yield], index=observation_index),
            hedge_ratio=1.0,
            name=f"{row['asset_identifier']}_minus_fttiie",
            leg_a_name=str(row["asset_identifier"]),
            leg_b_name="F-TIIE fair yield",
            metadata_json={
                "formula": "cete_yield_decimal - fttiie_fair_yield_decimal",
                "alignment": "exact_maturity_discount_factor_evaluation",
                "output_unit": "decimal_rate",
            },
        )
        rv_bp = float(spread.values.iloc[-1]) * 10_000.0
        relative_value = (
            "on_curve" if abs(rv_bp) <= ON_CURVE_TOLERANCE_BP else "cheap" if rv_bp > 0 else "rich"
        )
        rows.append(
            _relative_value_row(
                row,
                curve_point=point,
                rv_bp=rv_bp,
                relative_value=relative_value,
                status="ranked",
            )
        )
    output = pd.DataFrame(rows)
    for column in CETE_RELATIVE_VALUE_COLUMNS:
        if column not in output.columns:
            output[column] = None
    return output.loc[:, CETE_RELATIVE_VALUE_COLUMNS]


def _relative_value_row(
    row: dict[str, Any],
    *,
    curve_point: pd.Series | None,
    rv_bp: float | None,
    relative_value: str,
    status: str,
) -> dict[str, Any]:
    out = dict(row)
    out.update(
        {
            "fttiie_discount_factor": (
                float(curve_point["discount_factor"]) if curve_point is not None else None
            ),
            "fttiie_fair_yield_decimal": (
                float(curve_point["fttiie_fair_yield_decimal"]) if curve_point is not None else None
            ),
            "fttiie_fair_yield_percent": (
                float(curve_point["fttiie_fair_yield_percent"]) if curve_point is not None else None
            ),
            "rv_bp": rv_bp,
            "relative_value": relative_value,
            "status": status,
        }
    )
    return out


def _build_summary(
    relative_value: pd.DataFrame,
    curve_points: pd.DataFrame,
    *,
    valuation_date: dt.date,
    curve_identifier: str,
) -> pd.DataFrame:
    ranked = relative_value.loc[relative_value["status"] == "ranked"].copy()
    cheap = ranked.loc[ranked["relative_value"] == "cheap"]
    rich = ranked.loc[ranked["relative_value"] == "rich"]
    largest_cheap = cheap.loc[cheap["rv_bp"].idxmax()] if not cheap.empty else None
    largest_rich = rich.loc[rich["rv_bp"].idxmin()] if not rich.empty else None
    row = {
        "valuation_date": valuation_date,
        "curve_identifier": curve_identifier,
        "curve_node_count": len(curve_points),
        "available_cete_count": len(relative_value),
        "ranked_cete_count": len(ranked),
        "cheap_count": len(cheap),
        "rich_count": len(rich),
        "on_curve_count": int((ranked["relative_value"] == "on_curve").sum()),
        "outside_curve_count": int((relative_value["status"] == "outside_curve_range").sum()),
        "largest_cheap_identifier": (
            str(largest_cheap["asset_identifier"]) if largest_cheap is not None else None
        ),
        "largest_cheap_bp": (float(largest_cheap["rv_bp"]) if largest_cheap is not None else None),
        "largest_rich_identifier": (
            str(largest_rich["asset_identifier"]) if largest_rich is not None else None
        ),
        "largest_rich_bp": (float(largest_rich["rv_bp"]) if largest_rich is not None else None),
    }
    return pd.DataFrame([row], columns=SUMMARY_COLUMNS)


def _reject_conflicting_maturities(frame: pd.DataFrame) -> None:
    for maturity_date, group in frame.groupby("maturity_date", sort=False):
        discounts = group["discount_factor"].astype(float).to_numpy()
        yields = group["fttiie_fair_yield_decimal"].astype(float).to_numpy()
        if len(discounts) > 1 and (
            not np.allclose(discounts, discounts[0], rtol=0.0, atol=1e-12)
            or not np.allclose(yields, yields[0], rtol=0.0, atol=1e-12)
        ):
            raise CeteRelativeValueDataError(
                f"F-TIIE curve has conflicting evaluations at {maturity_date.isoformat()}."
            )


__all__ = [
    "CeteRelativeValueAnalysis",
    "CeteRelativeValueDataError",
    "build_cete_relative_value",
    "normalize_cetes",
    "normalize_curve_points",
]
