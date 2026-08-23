"""M-Bond benchmark selection and curve-spread analytics."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Mapping

import numpy as np
import pandas as pd

TARGET_TENORS: tuple[tuple[str, float], ...] = (
    ("2Y", 2.0),
    ("5Y", 5.0),
    ("10Y", 10.0),
    ("30Y", 30.0),
)
SPREAD_DEFINITIONS: tuple[tuple[str, str, str], ...] = (
    ("2s5s", "2Y", "5Y"),
    ("2s10s", "2Y", "10Y"),
    ("5s10s", "5Y", "10Y"),
    ("10s30s", "10Y", "30Y"),
)
MIN_SIGNAL_OBSERVATIONS = 30
ENTRY_Z_SCORE = 1.5
EXIT_Z_SCORE = 0.5
STOP_SIGMA = 0.75

BENCHMARK_COLUMNS = [
    "target_tenor",
    "target_years",
    "asset_identifier",
    "series",
    "name",
    "maturity_date",
    "remaining_days",
    "remaining_years",
    "tenor_distance_days",
    "yield_rate",
    "liquidity",
    "valuation_date",
    "selection_method",
]
YIELD_HISTORY_COLUMNS = [
    "time_index",
    "target_tenor",
    "asset_identifier",
    "yield_rate",
]
SPREAD_HISTORY_COLUMNS = [
    "time_index",
    "spread",
    "short_tenor",
    "long_tenor",
    "short_yield",
    "long_yield",
    "spread_bp",
]
STATISTICS_COLUMNS = [
    "spread",
    "formula",
    "short_tenor",
    "long_tenor",
    "status",
    "observation_count",
    "available_start",
    "available_end",
    "current_date",
    "current_bp",
    "mean_bp",
    "std_bp",
    "z_score",
    "lower_entry_bp",
    "upper_entry_bp",
    "target_bp",
    "stop_bp",
    "minimum_bp",
    "minimum_date",
    "maximum_bp",
    "maximum_date",
    "state",
    "action",
    "conviction",
]


class MBondSpreadDataError(ValueError):
    """Raised when the benchmark or history inputs cannot produce the shell."""


@dataclass(frozen=True)
class MBondSpreadAnalysis:
    """Selected benchmarks and their observed curve-spread outputs."""

    benchmarks: pd.DataFrame
    yield_history: pd.DataFrame
    spread_history: pd.DataFrame
    statistics: pd.DataFrame


def build_m_bond_spreads(
    candidates: pd.DataFrame,
    yield_history: pd.DataFrame,
    *,
    valuation_date: dt.date,
    benchmark_overrides: Mapping[str, str] | None = None,
) -> MBondSpreadAnalysis:
    """Select benchmark M-Bonds and calculate aligned long-minus-short spreads."""

    benchmarks = select_m_bond_benchmarks(
        candidates,
        valuation_date=valuation_date,
        benchmark_overrides=benchmark_overrides,
    )
    normalized_yields = normalize_yield_history(yield_history, benchmarks)
    spreads = build_spread_history(normalized_yields)
    statistics = build_spread_statistics(spreads)
    return MBondSpreadAnalysis(
        benchmarks=benchmarks,
        yield_history=normalized_yields,
        spread_history=spreads,
        statistics=statistics,
    )


def select_m_bond_benchmarks(
    candidates: pd.DataFrame,
    *,
    valuation_date: dt.date,
    benchmark_overrides: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Select distinct 2Y/5Y/10Y/30Y M-Bonds using the shared tenor policy."""

    if candidates is None or candidates.empty:
        raise MBondSpreadDataError("No quoted type-M bonds are available at this valuation date.")
    required = {"asset_identifier", "maturity_date", "yield_rate"}
    missing = required.difference(candidates.columns)
    if missing:
        raise MBondSpreadDataError(
            f"M-Bond candidates are missing required columns: {sorted(missing)}"
        )

    normalized = candidates.copy()
    normalized["asset_identifier"] = normalized["asset_identifier"].astype(str).str.strip()
    normalized["maturity_date"] = pd.to_datetime(
        normalized["maturity_date"], errors="coerce"
    ).dt.date
    normalized["yield_rate"] = pd.to_numeric(normalized["yield_rate"], errors="coerce")
    normalized["liquidity"] = pd.to_numeric(normalized.get("liquidity", np.nan), errors="coerce")
    normalized = normalized.dropna(subset=["asset_identifier", "maturity_date", "yield_rate"])
    normalized = normalized.loc[
        normalized["asset_identifier"].ne("")
        & normalized["maturity_date"].map(lambda value: value > valuation_date)
    ].copy()
    if normalized.empty:
        raise MBondSpreadDataError("No unexpired type-M bonds have a valid Valmer yield.")

    normalized["remaining_days"] = normalized["maturity_date"].map(
        lambda value: (value - valuation_date).days
    )
    normalized["remaining_years"] = normalized["remaining_days"] / 365.25
    normalized["_liquidity_sort"] = normalized["liquidity"].fillna(-np.inf)
    overrides = {
        str(key).upper(): str(value).strip()
        for key, value in (benchmark_overrides or {}).items()
        if str(value).strip()
    }
    invalid_tenors = set(overrides).difference(dict(TARGET_TENORS))
    if invalid_tenors:
        raise MBondSpreadDataError(
            f"Unsupported benchmark override tenors: {sorted(invalid_tenors)}"
        )

    selected_rows: list[dict[str, object]] = []
    selected_identifiers: set[str] = set()
    for target_tenor, target_years in TARGET_TENORS:
        target_days = target_years * 365.25
        override = overrides.get(target_tenor)
        if override:
            eligible = normalized.loc[normalized["asset_identifier"] == override].copy()
            if eligible.empty:
                raise MBondSpreadDataError(
                    f"Benchmark override {override!r} is not a quoted, unexpired type-M bond."
                )
            selection_method = "manual_override"
        else:
            eligible = normalized.loc[
                ~normalized["asset_identifier"].isin(selected_identifiers)
            ].copy()
            selection_method = "nearest_tenor"
        if eligible.empty:
            raise MBondSpreadDataError(
                f"No distinct type-M benchmark is available for target tenor {target_tenor}."
            )
        eligible["tenor_distance_days"] = (eligible["remaining_days"] - target_days).abs()
        eligible = eligible.sort_values(
            [
                "tenor_distance_days",
                "_liquidity_sort",
                "maturity_date",
                "asset_identifier",
            ],
            ascending=[True, False, False, True],
            kind="stable",
        )
        selected = eligible.iloc[0]
        identifier = str(selected["asset_identifier"])
        if identifier in selected_identifiers:
            raise MBondSpreadDataError(
                f"Benchmark {identifier!r} cannot be assigned to more than one target tenor."
            )
        selected_identifiers.add(identifier)
        selected_rows.append(
            {
                "target_tenor": target_tenor,
                "target_years": target_years,
                "asset_identifier": identifier,
                "series": _optional_text(selected.get("series")),
                "name": _optional_text(selected.get("name") or selected.get("full_name")),
                "maturity_date": selected["maturity_date"],
                "remaining_days": int(selected["remaining_days"]),
                "remaining_years": float(selected["remaining_years"]),
                "tenor_distance_days": float(selected["tenor_distance_days"]),
                "yield_rate": float(selected["yield_rate"]),
                "liquidity": _optional_float(selected.get("liquidity")),
                "valuation_date": valuation_date,
                "selection_method": selection_method,
            }
        )
    return pd.DataFrame(selected_rows, columns=BENCHMARK_COLUMNS)


def normalize_yield_history(
    frame: pd.DataFrame,
    benchmarks: pd.DataFrame,
) -> pd.DataFrame:
    """Normalize wide or long Valmer observations to one long benchmark series."""

    if frame is None or frame.empty:
        return pd.DataFrame(columns=YIELD_HISTORY_COLUMNS)
    mapping = benchmarks.set_index("asset_identifier")["target_tenor"].to_dict()
    identifiers = list(mapping)
    normalized = frame.copy()
    if "time_index" in normalized.columns and {
        "asset_identifier",
        "yield_rate",
    }.issubset(normalized.columns):
        long = normalized.loc[:, ["time_index", "asset_identifier", "yield_rate"]].copy()
    else:
        if "time_index" in normalized.columns:
            normalized = normalized.set_index("time_index")
        normalized.index.name = "time_index"
        available = [identifier for identifier in identifiers if identifier in normalized.columns]
        long = (
            normalized.loc[:, available]
            .reset_index()
            .melt(
                id_vars="time_index",
                var_name="asset_identifier",
                value_name="yield_rate",
            )
        )
    long["time_index"] = pd.to_datetime(long["time_index"], utc=True, errors="coerce")
    long["asset_identifier"] = long["asset_identifier"].astype(str)
    long["yield_rate"] = pd.to_numeric(long["yield_rate"], errors="coerce")
    long = long.loc[long["asset_identifier"].isin(identifiers)].dropna(
        subset=["time_index", "yield_rate"]
    )
    long = long.sort_values(["time_index", "asset_identifier"], kind="stable").drop_duplicates(
        ["time_index", "asset_identifier"], keep="last"
    )
    long["target_tenor"] = long["asset_identifier"].map(mapping)
    return long.loc[:, YIELD_HISTORY_COLUMNS].reset_index(drop=True)


def build_spread_history(yield_history: pd.DataFrame) -> pd.DataFrame:
    """Calculate each long-minus-short curve spread on pairwise common dates only."""

    if yield_history is None or yield_history.empty:
        return pd.DataFrame(columns=SPREAD_HISTORY_COLUMNS)
    wide = yield_history.pivot_table(
        index="time_index",
        columns="target_tenor",
        values="yield_rate",
        aggfunc="last",
    ).sort_index()
    outputs: list[pd.DataFrame] = []
    for spread_name, short_tenor, long_tenor in SPREAD_DEFINITIONS:
        if short_tenor not in wide or long_tenor not in wide:
            continue
        aligned = wide.loc[:, [short_tenor, long_tenor]].dropna().copy()
        if aligned.empty:
            continue
        aligned = aligned.rename(columns={short_tenor: "short_yield", long_tenor: "long_yield"})
        aligned["spread_bp"] = (aligned["long_yield"] - aligned["short_yield"]) * 100.0
        aligned["spread"] = spread_name
        aligned["short_tenor"] = short_tenor
        aligned["long_tenor"] = long_tenor
        outputs.append(aligned.reset_index().loc[:, SPREAD_HISTORY_COLUMNS])
    if not outputs:
        return pd.DataFrame(columns=SPREAD_HISTORY_COLUMNS)
    return (
        pd.concat(outputs, ignore_index=True)
        .sort_values(["time_index", "spread"], kind="stable")
        .reset_index(drop=True)
    )


def build_spread_statistics(spread_history: pd.DataFrame) -> pd.DataFrame:
    """Apply the shared population-z-score and deterministic signal policy."""

    rows: list[dict[str, object]] = []
    for spread_name, short_tenor, long_tenor in SPREAD_DEFINITIONS:
        series_frame = spread_history.loc[
            spread_history["spread"] == spread_name,
            ["time_index", "spread_bp"],
        ].dropna()
        series_frame = series_frame.sort_values("time_index", kind="stable")
        values = series_frame["spread_bp"].astype(float)
        count = int(values.count())
        mean = float(values.mean()) if count else None
        sigma = float(values.std(ddof=0)) if count else None
        current = float(values.iloc[-1]) if count else None
        z_score = (
            (current - mean) / sigma
            if current is not None and mean is not None and sigma is not None and sigma > 0
            else None
        )
        status = "ready" if count >= MIN_SIGNAL_OBSERVATIONS else "insufficient_history"
        state, action = _signal_state(spread_name, z_score, status=status)
        conviction = _conviction(z_score) if status == "ready" else 0
        stop = _stop_level(current, sigma, z_score, status=status)
        minimum_index = values.idxmin() if count else None
        maximum_index = values.idxmax() if count else None
        rows.append(
            {
                "spread": spread_name,
                "formula": f"({long_tenor} yield - {short_tenor} yield) x 100",
                "short_tenor": short_tenor,
                "long_tenor": long_tenor,
                "status": status,
                "observation_count": count,
                "available_start": _timestamp_at(series_frame, 0) if count else None,
                "available_end": _timestamp_at(series_frame, -1) if count else None,
                "current_date": _timestamp_at(series_frame, -1) if count else None,
                "current_bp": current,
                "mean_bp": mean,
                "std_bp": sigma,
                "z_score": z_score,
                "lower_entry_bp": mean - ENTRY_Z_SCORE * sigma
                if mean is not None and sigma is not None
                else None,
                "upper_entry_bp": mean + ENTRY_Z_SCORE * sigma
                if mean is not None and sigma is not None
                else None,
                "target_bp": mean,
                "stop_bp": stop,
                "minimum_bp": float(values.loc[minimum_index])
                if minimum_index is not None
                else None,
                "minimum_date": pd.Timestamp(series_frame.loc[minimum_index, "time_index"])
                if minimum_index is not None
                else None,
                "maximum_bp": float(values.loc[maximum_index])
                if maximum_index is not None
                else None,
                "maximum_date": pd.Timestamp(series_frame.loc[maximum_index, "time_index"])
                if maximum_index is not None
                else None,
                "state": state,
                "action": action,
                "conviction": conviction,
            }
        )
    return pd.DataFrame(rows, columns=STATISTICS_COLUMNS)


def _signal_state(
    spread_name: str,
    z_score: float | None,
    *,
    status: str,
) -> tuple[str, str]:
    if status != "ready" or z_score is None:
        return "Insufficient history", "No signal"
    if z_score < -ENTRY_Z_SCORE:
        return "Cheap / entry", f"Long {spread_name}"
    if z_score > ENTRY_Z_SCORE:
        return "Expensive / entry", f"Short {spread_name}"
    if abs(z_score) <= EXIT_Z_SCORE:
        return "At mean", "Observe / exit if position is open"
    return "Observe", "No new entry"


def _stop_level(
    current: float | None,
    sigma: float | None,
    z_score: float | None,
    *,
    status: str,
) -> float | None:
    if (
        status != "ready"
        or current is None
        or sigma is None
        or z_score is None
        or abs(z_score) <= ENTRY_Z_SCORE
    ):
        return None
    direction = 1.0 if z_score > 0 else -1.0
    return current + direction * STOP_SIGMA * sigma


def _conviction(z_score: float | None) -> int:
    absolute = abs(z_score) if z_score is not None else 0.0
    if absolute < 1.0:
        return 1
    if absolute < 1.5:
        return 2
    if absolute < 2.0:
        return 3
    if absolute < 2.5:
        return 4
    return 5


def _timestamp_at(frame: pd.DataFrame, position: int) -> pd.Timestamp:
    return pd.Timestamp(frame.iloc[position]["time_index"])


def _optional_text(value: object) -> str | None:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


def _optional_float(value: object) -> float | None:
    return float(value) if value is not None and pd.notna(value) else None


__all__ = [
    "MBondSpreadAnalysis",
    "MBondSpreadDataError",
    "SPREAD_DEFINITIONS",
    "TARGET_TENORS",
    "build_m_bond_spreads",
    "build_spread_history",
    "build_spread_statistics",
    "normalize_yield_history",
    "select_m_bond_benchmarks",
]
