"""Daily fixed-income mover analytics over two Valmer observations."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

ALLOWED_TOP_N = frozenset({10, 15, 20, 50})
GOVERNMENT_SECURITY_TYPES = frozenset({"BI", "M", "LD"})
GOVERNMENT_ISSUERS = frozenset(
    {
        "BONDESD",
        "BONOS",
        "CETES",
        "BPAG28",
        "BPAG91",
        "BPA182",
        "UDIBONOS",
    }
)
FLOATING_RATE_MARKERS = (
    "CETE",
    "FONDEO",
    "IRMXP",
    "TIIE",
)
FLOATING_RATE_ISSUERS = frozenset({"BONDESD", "BPAG28", "BPAG91", "BPA182"})

DAILY_MOVERS_COLUMNS = [
    "asset_identifier",
    "security_type",
    "issuer",
    "series",
    "name",
    "market_segment",
    "rate_type",
    "metric",
    "previous_value",
    "current_value",
    "delta_bp",
    "delta_percent",
    "direction",
    "rank_all",
    "rank_segment",
    "rank_security_type",
    "previous_date",
    "current_date",
]


class DailyMoversDataError(ValueError):
    """Raised when two comparable Valmer observations are not available."""


@dataclass(frozen=True)
class DailyMoversResult:
    """Ranked mover rows plus source coverage metadata."""

    frame: pd.DataFrame
    current_date: pd.Timestamp
    previous_date: pd.Timestamp
    current_instruments: int
    previous_instruments: int
    compared_instruments: int
    increases: int
    decreases: int
    fixed_rate_instruments: int
    floating_rate_instruments: int


def build_daily_movers(
    vector_frame: pd.DataFrame,
    detail_frame: pd.DataFrame,
    *,
    top_n: int = 10,
) -> DailyMoversResult:
    """Return ranked yield/spread changes from the latest two vector dates."""

    if top_n not in ALLOWED_TOP_N:
        raise ValueError(f"top_n must be one of {sorted(ALLOWED_TOP_N)}")

    vector = _normalize_vector(vector_frame)
    dates = vector["time_index"].dropna().drop_duplicates().sort_values()
    if len(dates) < 2:
        raise DailyMoversDataError(
            "Daily Movers requires at least two distinct Valmer observation dates."
        )

    previous_date = pd.Timestamp(dates.iloc[-2])
    current_date = pd.Timestamp(dates.iloc[-1])
    previous = _snapshot(vector, previous_date, suffix="previous")
    current = _snapshot(vector, current_date, suffix="current")
    joined = current.merge(previous, on="asset_identifier", how="inner")
    joined = joined.merge(_normalize_details(detail_frame), on="asset_identifier", how="left")

    identifier_parts = joined["asset_identifier"].str.split("_")
    joined["security_type"] = _fill_blank(
        joined["security_type"],
        identifier_parts.str[0],
    )
    joined["issuer"] = _fill_blank(joined["issuer"], identifier_parts.str[1])
    joined["series"] = _fill_blank(joined["series"], identifier_parts.str[-1])
    joined["name"] = joined["full_name"].fillna(joined["asset_identifier"])
    joined["market_segment"] = joined.apply(_market_segment, axis=1)
    floating_mask = joined.apply(_is_floating_rate, axis=1)
    joined["rate_type"] = np.where(floating_mask, "Floating", "Fixed")
    joined["metric"] = np.where(floating_mask, "Spread", "Yield")
    joined["previous_value"] = np.where(
        floating_mask,
        joined["spread_previous"],
        joined["yield_rate_previous"],
    )
    joined["current_value"] = np.where(
        floating_mask,
        joined["spread_current"],
        joined["yield_rate_current"],
    )
    joined["previous_value"] = pd.to_numeric(joined["previous_value"], errors="coerce")
    joined["current_value"] = pd.to_numeric(joined["current_value"], errors="coerce")
    joined = joined.replace([np.inf, -np.inf], np.nan).dropna(
        subset=["previous_value", "current_value"]
    )

    joined["delta_bp"] = ((joined["current_value"] - joined["previous_value"]) * 100.0).round(8)
    joined["delta_percent"] = np.where(
        joined["previous_value"].abs() > 1e-12,
        joined["delta_bp"] / (joined["previous_value"] * 100.0) * 100.0,
        np.nan,
    )
    compared_instruments = len(joined)
    increases = int((joined["delta_bp"] > 0).sum())
    decreases = int((joined["delta_bp"] < 0).sum())
    fixed_rate_instruments = int((joined["rate_type"] == "Fixed").sum())
    floating_rate_instruments = int((joined["rate_type"] == "Floating").sum())
    joined = joined.loc[joined["delta_bp"].abs() > 1e-12].copy()
    joined["direction"] = np.where(joined["delta_bp"] > 0, "Increase", "Decrease")
    joined["absolute_delta_bp"] = joined["delta_bp"].abs()
    joined = joined.sort_values(
        ["absolute_delta_bp", "asset_identifier"],
        ascending=[False, True],
        kind="stable",
    )
    joined["rank_all"] = _rank(joined, ["metric", "direction"])
    joined["rank_segment"] = _rank(
        joined,
        ["market_segment", "metric", "direction"],
    )
    joined["rank_security_type"] = _rank(
        joined,
        ["security_type", "metric", "direction"],
    )

    keep = joined[["rank_all", "rank_segment", "rank_security_type"]].le(top_n).any(axis=1)
    ranked = joined.loc[keep].copy()
    ranked["previous_date"] = previous_date
    ranked["current_date"] = current_date
    ranked = ranked[DAILY_MOVERS_COLUMNS].sort_values(
        ["metric", "direction", "rank_all", "asset_identifier"],
        kind="stable",
    )

    return DailyMoversResult(
        frame=ranked.reset_index(drop=True),
        current_date=current_date,
        previous_date=previous_date,
        current_instruments=int(current["asset_identifier"].nunique()),
        previous_instruments=int(previous["asset_identifier"].nunique()),
        compared_instruments=compared_instruments,
        increases=increases,
        decreases=decreases,
        fixed_rate_instruments=fixed_rate_instruments,
        floating_rate_instruments=floating_rate_instruments,
    )


def _normalize_vector(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        raise DailyMoversDataError("No Valmer vector observations are available.")
    normalized = frame.copy()
    if any(name in {"time_index", "asset_identifier"} for name in normalized.index.names):
        normalized = normalized.reset_index()
    required = {"time_index", "asset_identifier", "yield_rate", "spread"}
    missing = required.difference(normalized.columns)
    if missing:
        raise DailyMoversDataError(
            f"Valmer vector data is missing required columns: {sorted(missing)}"
        )
    normalized["time_index"] = pd.to_datetime(normalized["time_index"], utc=True, errors="coerce")
    normalized = normalized.dropna(subset=["time_index", "asset_identifier"])
    normalized["asset_identifier"] = normalized["asset_identifier"].astype(str).str.strip()
    for column in ("yield_rate", "spread"):
        normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
    return normalized.loc[normalized["asset_identifier"].ne("")]


def _snapshot(frame: pd.DataFrame, date: pd.Timestamp, *, suffix: str) -> pd.DataFrame:
    return (
        frame.loc[
            frame["time_index"] == date,
            ["asset_identifier", "yield_rate", "spread"],
        ]
        .drop_duplicates("asset_identifier", keep="last")
        .rename(
            columns={
                "yield_rate": f"yield_rate_{suffix}",
                "spread": f"spread_{suffix}",
            }
        )
    )


def _normalize_details(frame: pd.DataFrame) -> pd.DataFrame:
    columns = [
        "asset_identifier",
        "security_type",
        "issuer",
        "series",
        "full_name",
        "coupon_rule",
        "underlying",
    ]
    if frame is None or frame.empty:
        return pd.DataFrame(columns=columns)
    normalized = frame.copy()
    if "asset_identifier" not in normalized.columns:
        if "valmer_unique_identifier" not in normalized.columns:
            return pd.DataFrame(columns=columns)
        normalized = normalized.rename(columns={"valmer_unique_identifier": "asset_identifier"})
    for column in columns:
        if column not in normalized.columns:
            normalized[column] = None
    normalized = normalized.dropna(subset=["asset_identifier"])
    normalized["asset_identifier"] = normalized["asset_identifier"].astype(str).str.strip()
    normalized = normalized.loc[normalized["asset_identifier"].ne("")]
    return normalized[columns].drop_duplicates("asset_identifier", keep="last")


def _market_segment(row: pd.Series) -> str:
    return classify_market_segment(
        security_type=row.get("security_type"),
        issuer=row.get("issuer"),
    )


def classify_market_segment(*, security_type: object, issuer: object) -> str:
    """Classify the shared Debt Analysis government/corporate segment."""

    normalized_security_type = _normalized_text(security_type)
    normalized_issuer = _normalized_text(issuer)
    if (
        normalized_security_type in GOVERNMENT_SECURITY_TYPES
        or normalized_issuer in GOVERNMENT_ISSUERS
        or normalized_issuer.startswith("BPAG")
        or normalized_issuer.startswith("BPA")
    ):
        return "Government"
    return "Corporate"


def _is_floating_rate(row: pd.Series) -> bool:
    return (
        classify_rate_type(
            security_type=row.get("security_type"),
            issuer=row.get("issuer"),
            coupon_rule=row.get("coupon_rule"),
            underlying=row.get("underlying"),
        )
        == "Floating"
    )


def classify_rate_type(
    *,
    security_type: object,
    issuer: object,
    coupon_rule: object,
    underlying: object,
) -> str:
    """Classify instruments consistently from persisted Valmer conventions."""

    normalized_security_type = _normalized_text(security_type)
    normalized_issuer = _normalized_text(issuer)
    normalized_coupon_rule = _normalized_text(coupon_rule)
    normalized_underlying = _normalized_text(underlying)
    if normalized_security_type in {"BI", "M"} or normalized_issuer in {
        "BONOS",
        "CETES",
    }:
        return "Fixed"
    if "TASA FIJA" in normalized_coupon_rule:
        return "Fixed"
    if normalized_issuer in FLOATING_RATE_ISSUERS or normalized_issuer.startswith("BPAG"):
        return "Floating"
    convention = f"{normalized_coupon_rule} {normalized_underlying}"
    if any(marker in convention for marker in FLOATING_RATE_MARKERS):
        return "Floating"
    return "Fixed"


def _fill_blank(values: pd.Series, fallback: pd.Series) -> pd.Series:
    normalized = values.fillna("").astype(str).str.strip()
    return normalized.mask(normalized.eq(""), fallback.fillna("").astype(str).str.strip())


def _normalized_text(value: object) -> str:
    if value is None or pd.isna(value):
        return ""
    return str(value).strip().upper()


def _rank(frame: pd.DataFrame, groups: list[str]) -> pd.Series:
    return frame.groupby(groups, dropna=False, sort=False).cumcount().add(1).astype(int)
