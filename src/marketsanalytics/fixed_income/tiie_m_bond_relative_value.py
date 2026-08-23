"""Current M-Bond relative value against maturity-matched TIIE swap rates."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from msm_pricing.analytics.spreads import build_spread_series

TIIE_CURVE_NODE_COLUMNS = [
    "curve_identifier",
    "node_index",
    "tenor",
    "asset_identifier",
    "helper_type",
    "maturity_date",
    "days_to_maturity",
    "years_to_maturity",
    "tiie_rate_decimal",
    "tiie_rate_percent",
    "rate_type",
    "quote",
    "quote_type",
    "quote_unit",
    "quote_side",
]
RELATIVE_VALUE_COLUMNS = [
    "asset_identifier",
    "series",
    "name",
    "maturity_date",
    "remaining_days",
    "remaining_years",
    "bond_yield_percent",
    "bond_yield_decimal",
    "tiie_rate_percent",
    "tiie_rate_decimal",
    "bond_minus_tiie_bp",
    "relative_value",
    "status",
    "lower_curve_tenor",
    "lower_curve_days",
    "upper_curve_tenor",
    "upper_curve_days",
    "clean_price",
    "dirty_price",
    "duration",
    "liquidity",
    "valuation_date",
]
SUMMARY_COLUMNS = [
    "valuation_date",
    "curve_effective_date",
    "curve_identifier",
    "curve_date_gap_days",
    "curve_node_count",
    "available_bond_count",
    "ranked_bond_count",
    "cheap_count",
    "rich_count",
    "on_curve_count",
    "outside_curve_count",
    "average_spread_bp",
    "cheapest_identifier",
    "cheapest_spread_bp",
    "richest_identifier",
    "richest_spread_bp",
]
ON_CURVE_TOLERANCE_BP = 0.5


class TiieMBondRelativeValueDataError(ValueError):
    """Raised when M-Bond or TIIE inputs cannot produce the current surface."""


@dataclass(frozen=True)
class TiieMBondRelativeValueAnalysis:
    """Normalized TIIE nodes, M-Bond spreads, and one-row summary."""

    curve_nodes: pd.DataFrame
    relative_value: pd.DataFrame
    summary: pd.DataFrame


def build_tiie_m_bond_relative_value(
    bonds: pd.DataFrame,
    curve_nodes: pd.DataFrame,
    *,
    valuation_date: dt.date,
    curve_effective_date: dt.date,
    curve_identifier: str,
) -> TiieMBondRelativeValueAnalysis:
    """Calculate current bond-minus-TIIE spreads with bounded interpolation."""

    normalized_curve = normalize_tiie_curve_nodes(
        curve_nodes,
        valuation_date=valuation_date,
        curve_effective_date=curve_effective_date,
        curve_identifier=curve_identifier,
    )
    normalized_bonds = normalize_m_bonds(bonds, valuation_date=valuation_date)
    relative_value = _calculate_relative_value(normalized_bonds, normalized_curve)
    summary = _build_summary(
        relative_value,
        normalized_curve,
        valuation_date=valuation_date,
        curve_effective_date=curve_effective_date,
        curve_identifier=curve_identifier,
    )
    return TiieMBondRelativeValueAnalysis(
        curve_nodes=normalized_curve,
        relative_value=relative_value,
        summary=summary,
    )


def normalize_tiie_curve_nodes(
    frame: pd.DataFrame,
    *,
    valuation_date: dt.date,
    curve_effective_date: dt.date,
    curve_identifier: str,
) -> pd.DataFrame:
    """Normalize persisted TIIE construction nodes onto a decimal rate axis."""

    if frame is None or frame.empty:
        raise TiieMBondRelativeValueDataError(
            f"No TIIE curve nodes are available for {curve_identifier}."
        )
    if "days_to_maturity" not in frame.columns:
        raise TiieMBondRelativeValueDataError("TIIE curve nodes are missing days_to_maturity.")
    rate_column = next(
        (
            column
            for column in ("display_rate", "key_rate", "node_yield")
            if column in frame.columns
        ),
        None,
    )
    if rate_column is None:
        raise TiieMBondRelativeValueDataError(
            "TIIE curve nodes do not expose a normalized rate value."
        )

    normalized = frame.copy()
    normalized["days_to_maturity"] = pd.to_numeric(normalized["days_to_maturity"], errors="coerce")
    date_gap_days = (valuation_date - curve_effective_date).days
    normalized["days_to_maturity"] = normalized["days_to_maturity"] - date_gap_days
    if "maturity_date" in normalized.columns:
        maturity_dates = pd.to_datetime(
            normalized["maturity_date"], errors="coerce", utc=True
        ).dt.date
        rebased_days = maturity_dates.map(
            lambda value: (value - valuation_date).days if pd.notna(value) else np.nan
        )
        normalized["days_to_maturity"] = rebased_days.fillna(normalized["days_to_maturity"])
    normalized["tiie_rate_decimal"] = pd.to_numeric(normalized[rate_column], errors="coerce")
    normalized = normalized.loc[
        normalized["days_to_maturity"].gt(0) & normalized["tiie_rate_decimal"].map(np.isfinite)
    ].copy()
    if normalized.empty:
        raise TiieMBondRelativeValueDataError(
            f"No rate-bearing TIIE curve nodes are available for {curve_identifier}."
        )
    normalized["days_to_maturity"] = normalized["days_to_maturity"].astype(int)
    _reject_conflicting_curve_maturities(normalized)
    sort_columns = ["days_to_maturity"]
    if "node_index" in normalized.columns:
        sort_columns.append("node_index")
    normalized = normalized.sort_values(sort_columns, kind="stable").drop_duplicates(
        "days_to_maturity", keep="last"
    )
    if normalized["days_to_maturity"].nunique() < 2:
        raise TiieMBondRelativeValueDataError(
            "At least two distinct TIIE curve maturities are required."
        )
    normalized["curve_identifier"] = curve_identifier
    normalized["tiie_rate_percent"] = normalized["tiie_rate_decimal"] * 100.0
    normalized["years_to_maturity"] = normalized["days_to_maturity"] / 365.0
    if "rate_type" not in normalized.columns:
        normalized["rate_type"] = normalized.get("key_rate_type")
    for column in TIIE_CURVE_NODE_COLUMNS:
        if column not in normalized.columns:
            normalized[column] = None
    return normalized.loc[:, TIIE_CURVE_NODE_COLUMNS].reset_index(drop=True)


def normalize_m_bonds(frame: pd.DataFrame, *, valuation_date: dt.date) -> pd.DataFrame:
    """Normalize current quoted type-M bonds without synthesizing observations."""

    if frame is None or frame.empty:
        raise TiieMBondRelativeValueDataError(
            "No quoted type-M M-Bonds are available at this valuation date."
        )
    required = {"asset_identifier", "maturity_date", "yield_rate"}
    missing = required.difference(frame.columns)
    if missing:
        raise TiieMBondRelativeValueDataError(
            f"M-Bond rows are missing required columns: {sorted(missing)}"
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
    ].copy()
    if normalized.empty:
        raise TiieMBondRelativeValueDataError(
            "No unexpired type-M bonds have a current Valmer yield."
        )
    normalized["remaining_days"] = normalized["maturity_date"].map(
        lambda value: (value - valuation_date).days
    )
    normalized["remaining_years"] = normalized["remaining_days"] / 365.0
    normalized["bond_yield_percent"] = normalized["yield_rate"]
    normalized["bond_yield_decimal"] = normalized["yield_rate"] / 100.0
    normalized["valuation_date"] = valuation_date
    return normalized.sort_values(
        ["remaining_days", "asset_identifier"], kind="stable"
    ).reset_index(drop=True)


def _calculate_relative_value(
    bonds: pd.DataFrame,
    curve_nodes: pd.DataFrame,
) -> pd.DataFrame:
    curve_days = curve_nodes["days_to_maturity"].to_numpy(dtype=int)
    curve_rates = curve_nodes["tiie_rate_decimal"].to_numpy(dtype=float)
    curve_tenors = curve_nodes["tenor"].fillna("").astype(str).to_numpy()
    rows: list[dict[str, Any]] = []
    for source_row in bonds.to_dict(orient="records"):
        row = dict(source_row)
        remaining_days = int(row["remaining_days"])
        insert_at = int(np.searchsorted(curve_days, remaining_days, side="left"))
        if insert_at < len(curve_days) and curve_days[insert_at] == remaining_days:
            lower = upper = insert_at
        elif insert_at == 0 or insert_at == len(curve_days):
            rows.append(
                _relative_value_row(
                    row,
                    tiie_rate=None,
                    spread_bp=None,
                    relative_value="unranked",
                    status="outside_curve_range",
                    lower=None,
                    upper=None,
                    curve_days=curve_days,
                    curve_tenors=curve_tenors,
                )
            )
            continue
        else:
            lower = insert_at - 1
            upper = insert_at

        if lower == upper:
            tiie_rate = float(curve_rates[lower])
        else:
            lower_day = float(curve_days[lower])
            upper_day = float(curve_days[upper])
            weight = (remaining_days - lower_day) / (upper_day - lower_day)
            tiie_rate = float(
                curve_rates[lower] + weight * (curve_rates[upper] - curve_rates[lower])
            )

        observation_index = pd.DatetimeIndex([pd.Timestamp(row["valuation_date"], tz="UTC")])
        spread = build_spread_series(
            pd.Series([float(row["bond_yield_decimal"])], index=observation_index),
            pd.Series([tiie_rate], index=observation_index),
            hedge_ratio=1.0,
            name=f"{row['asset_identifier']}_minus_tiie",
            leg_a_name=str(row["asset_identifier"]),
            leg_b_name="TIIE",
            metadata_json={
                "formula": "m_bond_yield_decimal - tiie_swap_rate_decimal",
                "alignment": "maturity_interpolation",
                "output_unit": "decimal_rate",
            },
        )
        spread_bp = float(spread.values.iloc[-1]) * 10_000.0
        relative_value = (
            "on_curve"
            if abs(spread_bp) <= ON_CURVE_TOLERANCE_BP
            else "cheap"
            if spread_bp > 0
            else "rich"
        )
        rows.append(
            _relative_value_row(
                row,
                tiie_rate=tiie_rate,
                spread_bp=spread_bp,
                relative_value=relative_value,
                status="ranked",
                lower=lower,
                upper=upper,
                curve_days=curve_days,
                curve_tenors=curve_tenors,
            )
        )

    output = pd.DataFrame(rows)
    for column in RELATIVE_VALUE_COLUMNS:
        if column not in output.columns:
            output[column] = None
    return output.loc[:, RELATIVE_VALUE_COLUMNS]


def _relative_value_row(
    row: dict[str, Any],
    *,
    tiie_rate: float | None,
    spread_bp: float | None,
    relative_value: str,
    status: str,
    lower: int | None,
    upper: int | None,
    curve_days: np.ndarray,
    curve_tenors: np.ndarray,
) -> dict[str, Any]:
    out = dict(row)
    out.update(
        {
            "tiie_rate_decimal": tiie_rate,
            "tiie_rate_percent": tiie_rate * 100.0 if tiie_rate is not None else None,
            "bond_minus_tiie_bp": spread_bp,
            "relative_value": relative_value,
            "status": status,
            "lower_curve_tenor": _array_value(curve_tenors, lower),
            "lower_curve_days": int(curve_days[lower]) if lower is not None else None,
            "upper_curve_tenor": _array_value(curve_tenors, upper),
            "upper_curve_days": int(curve_days[upper]) if upper is not None else None,
        }
    )
    return out


def _build_summary(
    relative_value: pd.DataFrame,
    curve_nodes: pd.DataFrame,
    *,
    valuation_date: dt.date,
    curve_effective_date: dt.date,
    curve_identifier: str,
) -> pd.DataFrame:
    ranked = relative_value.loc[relative_value["status"] == "ranked"].copy()
    cheap = ranked.loc[ranked["relative_value"] == "cheap"]
    rich = ranked.loc[ranked["relative_value"] == "rich"]
    cheapest = cheap.loc[cheap["bond_minus_tiie_bp"].idxmax()] if not cheap.empty else None
    richest = rich.loc[rich["bond_minus_tiie_bp"].idxmin()] if not rich.empty else None
    row = {
        "valuation_date": valuation_date,
        "curve_effective_date": curve_effective_date,
        "curve_identifier": curve_identifier,
        "curve_date_gap_days": (valuation_date - curve_effective_date).days,
        "curve_node_count": len(curve_nodes),
        "available_bond_count": len(relative_value),
        "ranked_bond_count": len(ranked),
        "cheap_count": len(cheap),
        "rich_count": len(rich),
        "on_curve_count": int((ranked["relative_value"] == "on_curve").sum()),
        "outside_curve_count": int((relative_value["status"] == "outside_curve_range").sum()),
        "average_spread_bp": (
            float(ranked["bond_minus_tiie_bp"].mean()) if not ranked.empty else None
        ),
        "cheapest_identifier": (
            str(cheapest["asset_identifier"]) if cheapest is not None else None
        ),
        "cheapest_spread_bp": (
            float(cheapest["bond_minus_tiie_bp"]) if cheapest is not None else None
        ),
        "richest_identifier": (str(richest["asset_identifier"]) if richest is not None else None),
        "richest_spread_bp": (
            float(richest["bond_minus_tiie_bp"]) if richest is not None else None
        ),
    }
    return pd.DataFrame([row], columns=SUMMARY_COLUMNS)


def _reject_conflicting_curve_maturities(frame: pd.DataFrame) -> None:
    for days, group in frame.groupby("days_to_maturity", sort=False):
        values = group["tiie_rate_decimal"].astype(float).to_numpy()
        if len(values) > 1 and not np.allclose(values, values[0], rtol=0.0, atol=1e-12):
            raise TiieMBondRelativeValueDataError(
                f"TIIE curve has conflicting rates at {int(days)} days."
            )


def _array_value(values: np.ndarray, index: int | None) -> str | None:
    if index is None:
        return None
    value = str(values[index]).strip()
    return value or None


__all__ = [
    "TiieMBondRelativeValueAnalysis",
    "TiieMBondRelativeValueDataError",
    "build_tiie_m_bond_relative_value",
    "normalize_m_bonds",
    "normalize_tiie_curve_nodes",
]
