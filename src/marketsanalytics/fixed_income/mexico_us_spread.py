"""Mexico-U.S. benchmark-rate spread analytics."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Mapping

import numpy as np
import pandas as pd
from msm_pricing.analytics.spreads import build_spread_series, spread_zscore_matrix

from .m_bond_spreads import normalize_yield_history, select_m_bond_benchmarks

TREASURY_IDENTIFIERS: dict[str, str] = {
    "2Y": "US_TREASURY_CMT_2Y",
    "5Y": "US_TREASURY_CMT_5Y",
    "10Y": "US_TREASURY_CMT_10Y",
    "30Y": "US_TREASURY_CMT_30Y",
}
BANXICO_POLICY_IDENTIFIER = "BANXICO_POLICY_TARGET"
FED_POLICY_IDENTIFIER = "FED_FUNDS_TARGET_UPPER"
MIN_SIGNAL_OBSERVATIONS = 30
ENTRY_Z_SCORE = 1.5
EXIT_Z_SCORE = 0.5
STOP_SIGMA = 0.75

BENCHMARK_COLUMNS = [
    "target_tenor",
    "target_years",
    "m_bond_identifier",
    "m_bond_series",
    "m_bond_name",
    "m_bond_maturity_date",
    "m_bond_remaining_years",
    "m_bond_tenor_distance_days",
    "m_bond_selection_method",
    "m_bond_source_date",
    "m_bond_source_yield_percent",
    "treasury_identifier",
    "treasury_source_date",
    "treasury_source_yield_percent",
    "common_date",
    "m_bond_yield_percent",
    "treasury_yield_percent",
    "spread_bp",
    "status",
]
YIELD_HISTORY_COLUMNS = [
    "time_index",
    "target_tenor",
    "m_bond_identifier",
    "treasury_identifier",
    "m_bond_yield_percent",
    "treasury_yield_percent",
]
SPREAD_HISTORY_COLUMNS = [
    "time_index",
    "target_tenor",
    "m_bond_identifier",
    "treasury_identifier",
    "spread_bp",
]
POLICY_HISTORY_COLUMNS = [
    "time_index",
    "banxico_identifier",
    "fed_identifier",
    "banxico_rate_percent",
    "fed_rate_percent",
    "policy_differential_bp",
]
STATISTICS_COLUMNS = [
    "target_tenor",
    "formula",
    "m_bond_identifier",
    "treasury_identifier",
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


@dataclass(frozen=True)
class MexicoUSSpreadAnalysis:
    """Cross-market benchmark, history, policy, and signal outputs."""

    benchmarks: pd.DataFrame
    yield_history: pd.DataFrame
    spread_history: pd.DataFrame
    policy_history: pd.DataFrame
    statistics: pd.DataFrame


def build_mexico_us_spread(
    candidates: pd.DataFrame,
    m_bond_history: pd.DataFrame,
    reference_rate_history: pd.DataFrame,
    *,
    valuation_date: dt.date,
    benchmark_overrides: Mapping[str, str] | None = None,
) -> MexicoUSSpreadAnalysis:
    """Build Mexico-minus-U.S. benchmark spreads on common observation dates."""

    selected = select_m_bond_benchmarks(
        candidates,
        valuation_date=valuation_date,
        benchmark_overrides=benchmark_overrides,
    )
    m_bond_yields = _normalize_m_bond_history(m_bond_history, selected)
    reference_rates = _normalize_reference_rates(reference_rate_history)

    yield_parts: list[pd.DataFrame] = []
    spread_parts: list[pd.DataFrame] = []
    benchmark_rows: list[dict[str, object]] = []
    for benchmark in selected.to_dict(orient="records"):
        tenor = str(benchmark["target_tenor"])
        m_bond_identifier = str(benchmark["asset_identifier"])
        treasury_identifier = TREASURY_IDENTIFIERS[tenor]
        m_series = _indexed_series(
            m_bond_yields,
            identity_column="target_tenor",
            identity=tenor,
            value_column="yield_rate_decimal",
        )
        treasury_series = _indexed_series(
            reference_rates,
            identity_column="index_identifier",
            identity=treasury_identifier,
            value_column="rate",
        )
        aligned = _aligned_spread(
            m_series,
            treasury_series,
            name=f"MX-US {tenor}",
            leg_a_name=m_bond_identifier,
            leg_b_name=treasury_identifier,
        )
        if not aligned.empty:
            yields = pd.DataFrame(
                {
                    "time_index": aligned.index,
                    "target_tenor": tenor,
                    "m_bond_identifier": m_bond_identifier,
                    "treasury_identifier": treasury_identifier,
                    "m_bond_yield_percent": aligned["leg_a"] * 100.0,
                    "treasury_yield_percent": aligned["leg_b"] * 100.0,
                }
            )
            spreads = pd.DataFrame(
                {
                    "time_index": aligned.index,
                    "target_tenor": tenor,
                    "m_bond_identifier": m_bond_identifier,
                    "treasury_identifier": treasury_identifier,
                    "spread_bp": aligned["spread"] * 10_000.0,
                }
            )
            yield_parts.append(yields)
            spread_parts.append(spreads)
        benchmark_rows.append(
            _benchmark_row(
                benchmark,
                treasury_identifier=treasury_identifier,
                m_series=m_series,
                treasury_series=treasury_series,
                aligned=aligned,
            )
        )

    yield_history = _concat(yield_parts, YIELD_HISTORY_COLUMNS)
    spread_history = _concat(spread_parts, SPREAD_HISTORY_COLUMNS)
    policy_history = _policy_history(reference_rates)
    statistics = _spread_statistics(spread_history, selected)
    return MexicoUSSpreadAnalysis(
        benchmarks=pd.DataFrame(benchmark_rows, columns=BENCHMARK_COLUMNS),
        yield_history=yield_history,
        spread_history=spread_history,
        policy_history=policy_history,
        statistics=statistics,
    )


def _normalize_m_bond_history(
    frame: pd.DataFrame,
    benchmarks: pd.DataFrame,
) -> pd.DataFrame:
    normalized = normalize_yield_history(frame, benchmarks)
    if normalized.empty:
        return pd.DataFrame(
            columns=["time_index", "target_tenor", "asset_identifier", "yield_rate_decimal"]
        )
    normalized["time_index"] = _observation_dates(normalized["time_index"])
    normalized["yield_rate_decimal"] = normalized["yield_rate"] / 100.0
    return (
        normalized.sort_values("time_index", kind="stable")
        .drop_duplicates(["time_index", "target_tenor"], keep="last")
        .loc[:, ["time_index", "target_tenor", "asset_identifier", "yield_rate_decimal"]]
        .reset_index(drop=True)
    )


def _normalize_reference_rates(frame: pd.DataFrame) -> pd.DataFrame:
    columns = ["time_index", "index_identifier", "rate"]
    if frame is None or frame.empty:
        return pd.DataFrame(columns=columns)
    missing = set(columns).difference(frame.columns)
    if missing:
        raise ValueError(f"Reference-rate history is missing columns: {sorted(missing)}")
    normalized = frame.loc[:, columns].copy()
    normalized["time_index"] = _observation_dates(normalized["time_index"])
    normalized["index_identifier"] = normalized["index_identifier"].astype(str).str.strip()
    normalized["rate"] = pd.to_numeric(normalized["rate"], errors="coerce")
    normalized = normalized.replace([np.inf, -np.inf], np.nan).dropna(subset=columns)
    return (
        normalized.sort_values("time_index", kind="stable")
        .drop_duplicates(["time_index", "index_identifier"], keep="last")
        .reset_index(drop=True)
    )


def _observation_dates(values: pd.Series) -> pd.Series:
    return pd.to_datetime(values, utc=True, errors="coerce").dt.normalize()


def _indexed_series(
    frame: pd.DataFrame,
    *,
    identity_column: str,
    identity: str,
    value_column: str,
) -> pd.Series:
    selected = frame.loc[
        frame[identity_column] == identity,
        ["time_index", value_column],
    ].dropna()
    if selected.empty:
        return pd.Series(dtype=float, name=identity)
    return (
        selected.set_index("time_index")[value_column].astype(float).sort_index().rename(identity)
    )


def _aligned_spread(
    leg_a: pd.Series,
    leg_b: pd.Series,
    *,
    name: str,
    leg_a_name: str,
    leg_b_name: str,
) -> pd.DataFrame:
    if leg_a.empty or leg_b.empty:
        return pd.DataFrame(columns=["leg_a", "leg_b", "spread"])
    try:
        spread = build_spread_series(
            leg_a,
            leg_b,
            name=name,
            leg_a_name=leg_a_name,
            leg_b_name=leg_b_name,
            metadata_json={
                "formula": "leg_a - leg_b",
                "alignment": "calendar_date_inner_join",
                "forward_fill": False,
            },
        )
    except ValueError:
        return pd.DataFrame(columns=["leg_a", "leg_b", "spread"])
    aligned = pd.DataFrame(index=spread.values.index)
    aligned["leg_a"] = leg_a.reindex(aligned.index)
    aligned["leg_b"] = leg_b.reindex(aligned.index)
    aligned["spread"] = spread.values
    return aligned


def _benchmark_row(
    benchmark: Mapping[str, object],
    *,
    treasury_identifier: str,
    m_series: pd.Series,
    treasury_series: pd.Series,
    aligned: pd.DataFrame,
) -> dict[str, object]:
    common_date = aligned.index[-1] if not aligned.empty else None
    return {
        "target_tenor": benchmark["target_tenor"],
        "target_years": benchmark["target_years"],
        "m_bond_identifier": benchmark["asset_identifier"],
        "m_bond_series": benchmark.get("series"),
        "m_bond_name": benchmark.get("name"),
        "m_bond_maturity_date": benchmark["maturity_date"],
        "m_bond_remaining_years": benchmark["remaining_years"],
        "m_bond_tenor_distance_days": benchmark["tenor_distance_days"],
        "m_bond_selection_method": benchmark["selection_method"],
        "m_bond_source_date": m_series.index[-1] if not m_series.empty else None,
        "m_bond_source_yield_percent": float(m_series.iloc[-1] * 100.0)
        if not m_series.empty
        else None,
        "treasury_identifier": treasury_identifier,
        "treasury_source_date": treasury_series.index[-1] if not treasury_series.empty else None,
        "treasury_source_yield_percent": float(treasury_series.iloc[-1] * 100.0)
        if not treasury_series.empty
        else None,
        "common_date": common_date,
        "m_bond_yield_percent": float(aligned.iloc[-1]["leg_a"] * 100.0)
        if common_date is not None
        else None,
        "treasury_yield_percent": float(aligned.iloc[-1]["leg_b"] * 100.0)
        if common_date is not None
        else None,
        "spread_bp": float(aligned.iloc[-1]["spread"] * 10_000.0)
        if common_date is not None
        else None,
        "status": "ready" if common_date is not None else "unavailable",
    }


def _policy_history(reference_rates: pd.DataFrame) -> pd.DataFrame:
    banxico = _indexed_series(
        reference_rates,
        identity_column="index_identifier",
        identity=BANXICO_POLICY_IDENTIFIER,
        value_column="rate",
    )
    fed = _indexed_series(
        reference_rates,
        identity_column="index_identifier",
        identity=FED_POLICY_IDENTIFIER,
        value_column="rate",
    )
    aligned = _aligned_spread(
        banxico,
        fed,
        name="Banxico-Fed policy differential",
        leg_a_name=BANXICO_POLICY_IDENTIFIER,
        leg_b_name=FED_POLICY_IDENTIFIER,
    )
    if aligned.empty:
        return pd.DataFrame(columns=POLICY_HISTORY_COLUMNS)
    return pd.DataFrame(
        {
            "time_index": aligned.index,
            "banxico_identifier": BANXICO_POLICY_IDENTIFIER,
            "fed_identifier": FED_POLICY_IDENTIFIER,
            "banxico_rate_percent": aligned["leg_a"] * 100.0,
            "fed_rate_percent": aligned["leg_b"] * 100.0,
            "policy_differential_bp": aligned["spread"] * 10_000.0,
        },
        columns=POLICY_HISTORY_COLUMNS,
    ).reset_index(drop=True)


def _spread_statistics(
    spread_history: pd.DataFrame,
    benchmarks: pd.DataFrame,
) -> pd.DataFrame:
    benchmark_by_tenor = benchmarks.set_index("target_tenor")
    rows: list[dict[str, object]] = []
    for tenor, treasury_identifier in TREASURY_IDENTIFIERS.items():
        values_frame = spread_history.loc[
            spread_history["target_tenor"] == tenor,
            ["time_index", "spread_bp"],
        ].sort_values("time_index", kind="stable")
        values = values_frame.set_index("time_index")["spread_bp"].astype(float)
        metrics = spread_zscore_matrix(
            {tenor: values},
            ddof=0,
            min_observations=MIN_SIGNAL_OBSERVATIONS,
        ).loc[tenor]
        count = int(metrics["observation_count"])
        current = _optional_float(metrics["latest_spread"])
        mean = _optional_float(metrics["mean"])
        sigma = _optional_float(metrics["standard_deviation"])
        z_score = _optional_float(metrics["z_score"])
        status = "ready" if count >= MIN_SIGNAL_OBSERVATIONS else "insufficient_history"
        state, action = _signal_state(z_score, status=status)
        minimum_index = values.idxmin() if count else None
        maximum_index = values.idxmax() if count else None
        rows.append(
            {
                "target_tenor": tenor,
                "formula": "(M-Bond yield - U.S. Treasury yield) x 10,000",
                "m_bond_identifier": benchmark_by_tenor.loc[tenor, "asset_identifier"],
                "treasury_identifier": treasury_identifier,
                "status": status,
                "observation_count": count,
                "available_start": values.index[0] if count else None,
                "available_end": values.index[-1] if count else None,
                "current_date": values.index[-1] if count else None,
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
                "stop_bp": _stop_level(current, sigma, z_score, status=status),
                "minimum_bp": float(values.loc[minimum_index])
                if minimum_index is not None
                else None,
                "minimum_date": minimum_index,
                "maximum_bp": float(values.loc[maximum_index])
                if maximum_index is not None
                else None,
                "maximum_date": maximum_index,
                "state": state,
                "action": action,
                "conviction": _conviction(z_score) if status == "ready" else 0,
            }
        )
    return pd.DataFrame(rows, columns=STATISTICS_COLUMNS)


def _signal_state(z_score: float | None, *, status: str) -> tuple[str, str]:
    if status != "ready" or z_score is None:
        return "Insufficient history", "No signal"
    if z_score > ENTRY_Z_SCORE:
        return "Wide / entry", "Long M-Bond / short Treasury"
    if z_score < -ENTRY_Z_SCORE:
        return "Tight / entry", "Short M-Bond / long Treasury"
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


def _optional_float(value: object) -> float | None:
    return float(value) if value is not None and pd.notna(value) else None


def _concat(parts: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    if not parts:
        return pd.DataFrame(columns=columns)
    return (
        pd.concat(parts, ignore_index=True)
        .loc[:, columns]
        .sort_values(["time_index", "target_tenor"], kind="stable")
        .reset_index(drop=True)
    )


__all__ = [
    "BANXICO_POLICY_IDENTIFIER",
    "FED_POLICY_IDENTIFIER",
    "MexicoUSSpreadAnalysis",
    "TREASURY_IDENTIFIERS",
    "build_mexico_us_spread",
]
