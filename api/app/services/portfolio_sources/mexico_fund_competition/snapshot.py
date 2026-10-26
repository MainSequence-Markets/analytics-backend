"""Selection snapshots produced by the Mexico Fund Competition portfolio source.

Portfolio values and latest weights are read through the Markets API (ms-markets ADR 0047):
``GET /portfolio/values/`` and ``GET /portfolio/weights/`` read each portfolio from the
table the Markets portfolio dataset catalog records for it, so portfolios a provider keeps
in its own namespace read the same as Markets-owned ones. Asset names and tickers come
from each asset's latest snapshot through ``AssetSnapshots.latest``. Values requests above
the frame's row limit still read the local Markets runtime
(``api.app.services.markets_runtime_reads``).
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import traceback
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from typing import Any

import pandas as pd
from msm.api.http import TabularFrameResponse
from valmer_connectors.queries import (
    expand_valmer_asset_detail_alias_frame,
    read_valmer_asset_detail_maturity_fields,
    vector_quotes,
)

from api.app.services import markets_runtime_reads
from api.app.services.portfolio_sources.mexico_fund_competition import (
    groups,
)
from api.app.services.valuation import pricing_assets
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    field,
    hidden,
    number,
    percent,
)
from src.marketsanalytics.platform.markets_api import batched, markets_client

MAX_STORAGE_ROWS = 100_000
MARKETS_VALUES_FRAME_LIMIT = 5_000
"""Most rows ``GET /portfolio/values/`` returns; it has no paging."""
PORTFOLIO_FRAME_BATCH_SIZE = 100
"""Portfolio uids per values or weights frame request; they travel in the query string."""
LATEST_WEIGHTS_CACHE_TTL_SECONDS = 2 * 60.0
LATEST_WEIGHTS_CACHE_MAX_ENTRIES = 32
LOGGER = logging.getLogger(__name__)

_LatestWeightsCacheKey = tuple[tuple[str, ...], str | None]
_LATEST_WEIGHTS_CACHE_LOCK = threading.Lock()
_LATEST_WEIGHTS_CACHE: dict[_LatestWeightsCacheKey, tuple[float, "_LatestWeightsBundle"]] = {}
_LATEST_WEIGHTS_IN_FLIGHT: dict[_LatestWeightsCacheKey, "_InFlightLatestWeights"] = {}


@dataclass
class _LatestWeightsBundle:
    rows: tuple[dict[str, Any], ...]
    # ``None`` until a caller asks for asset detail (one more Markets API call).
    asset_details: dict[str, dict[str, Any]] | None = None


@dataclass
class _InFlightLatestWeights:
    event: threading.Event = dataclass_field(default_factory=threading.Event)
    result: _LatestWeightsBundle | None = None
    error: BaseException | None = None


@dataclass
class SelectionSnapshot:
    """Reusable snapshot shared by table, analytics, and valuation operations."""

    group_uids: list[str]
    groups: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    portfolios: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    weights: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    values_long: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    values_wide: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    maturity_quotes: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    errors: list[dict[str, Any]] = dataclass_field(default_factory=list)


def build_selection_snapshot(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_start: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_row_limit: int = 5000,
    include_asset_detail: bool = True,
    include_portfolio_weights: bool = True,
    include_portfolio_values: bool = True,
    include_maturity_quotes: bool = True,
) -> SelectionSnapshot:
    """Load selected groups, portfolios, latest weights, values, and maturity quotes."""

    snapshot = SelectionSnapshot(group_uids=[str(value) for value in group_uids])
    try:
        snapshot.groups = groups.selected_groups(group_uids)
    except Exception as exc:
        _append_stage_error(snapshot, "selected_groups", exc)

    try:
        snapshot.portfolios = groups.selected_portfolios(group_uids, portfolio_uids=portfolio_uids)
    except Exception as exc:
        _append_stage_error(snapshot, "selected_portfolios", exc)
        return snapshot

    if include_portfolio_weights:
        try:
            snapshot.weights = load_latest_weights(
                snapshot.portfolios,
                include_asset_detail=include_asset_detail,
            )
            if not snapshot.portfolios.empty and snapshot.weights.empty:
                identifiers = [
                    row["portfolio_identifier"] for row in _portfolio_rows(snapshot.portfolios)
                ]
                snapshot.errors.append(
                    _error(
                        "latest_weights",
                        "No PortfolioWeightsStorage rows were found for selected portfolios: "
                        + ", ".join(identifiers),
                        severity="warning",
                    )
                )
        except Exception as exc:
            _append_stage_error(snapshot, "latest_weights", exc)

    if include_portfolio_values:
        try:
            snapshot.values_long = load_portfolio_values(
                snapshot.portfolios,
                start_date=_to_utc_datetime(value_start),
                end_date=_to_utc_datetime(value_end),
                limit=value_row_limit,
            )
            snapshot.values_wide = portfolio_values_wide(snapshot.values_long)
        except Exception as exc:
            _append_stage_error(snapshot, "portfolio_values", exc)

    if include_maturity_quotes and include_portfolio_weights:
        try:
            snapshot.maturity_quotes = load_maturity_quotes(
                snapshot.weights,
                as_of=_to_utc_datetime(value_end),
            )
        except Exception as exc:
            _append_stage_error(snapshot, "valmer_maturity_fields", exc)
    return snapshot


def load_latest_weights(
    portfolios: pd.DataFrame,
    *,
    weights_date: dt.datetime | pd.Timestamp | None = None,
    include_asset_detail: bool = True,
) -> pd.DataFrame:
    """Load the latest weight rows of every selected portfolio through the Markets API."""

    portfolio_rows = _portfolio_rows(portfolios)
    portfolio_uids = [row["portfolio_uid"] for row in portfolio_rows if row["portfolio_uid"]]
    if not portfolio_uids:
        return _empty_weights_frame()
    bundle = _load_latest_weights_bundle(
        portfolio_uids,
        weights_date=_to_utc_datetime(weights_date),
        include_asset_detail=include_asset_detail,
    )
    if not bundle.rows:
        return _empty_weights_frame()

    portfolio_by_identifier = {row["portfolio_identifier"]: row for row in portfolio_rows}
    asset_details = (bundle.asset_details or {}) if include_asset_detail else {}
    out_rows: list[dict[str, Any]] = []
    for row in bundle.rows:
        portfolio_identifier = _string_or_none(row.get("portfolio_identifier"))
        portfolio = portfolio_by_identifier.get(str(portfolio_identifier)) or {}
        asset_identifier = _string_or_none(row.get("asset_identifier"))
        asset = asset_details.get(str(asset_identifier), {})
        out_rows.append(
            {
                "portfolio_uid": portfolio.get("portfolio_uid")
                or _string_or_none(row.get("portfolio_uid")),
                "portfolio_identifier": portfolio_identifier,
                "portfolio_name": portfolio.get("portfolio") or portfolio_identifier,
                "weights_date": _to_utc_datetime(row.get("weights_date") or row.get("time_index")),
                "asset_uid": asset.get("asset_uid"),
                "asset_identifier": asset_identifier,
                "asset_name": asset.get("asset_name"),
                "asset_ticker": asset.get("asset_ticker"),
                "weight": _numeric(row.get("weight")),
                "weight_before": _numeric(row.get("weight_before")),
                "price_current": _numeric(row.get("price_current")),
                "price_before": _numeric(row.get("price_before")),
                "volume_current": _numeric(row.get("volume_current")),
                "volume_before": _numeric(row.get("volume_before")),
            }
        )
    frame = pd.DataFrame(out_rows)
    return frame.sort_values(["portfolio_name", "asset_identifier"]).reset_index(drop=True)


def load_portfolio_values(
    portfolios: pd.DataFrame,
    *,
    start_date: dt.datetime | None = None,
    end_date: dt.datetime | None = None,
    limit: int = 5000,
    order: str = "asc",
) -> pd.DataFrame:
    """Load long portfolio values of every selected portfolio through the Markets API."""

    portfolio_rows = _portfolio_rows(portfolios)
    if not portfolio_rows:
        return _empty_values_frame()
    rows = _portfolio_values_rows(
        portfolio_rows,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        order=order,
    )
    portfolio_by_identifier = {row["portfolio_identifier"]: row for row in portfolio_rows}
    out_rows = []
    for row in rows:
        identifier = _string_or_none(row.get("portfolio_identifier"))
        portfolio = portfolio_by_identifier.get(str(identifier)) or {}
        out_rows.append(
            {
                "time_index": _to_utc_datetime(row.get("time_index")),
                "portfolio_uid": portfolio.get("portfolio_uid")
                or _string_or_none(row.get("portfolio_uid")),
                "portfolio_identifier": identifier,
                "portfolio_name": portfolio.get("portfolio") or identifier,
                "close": _numeric(row.get("close")),
                "return": _numeric(row.get("return")),
                "calculated_close": _numeric(row.get("calculated_close")),
                "close_time": _to_utc_datetime(row.get("close_time")),
            }
        )
    if not out_rows:
        return _empty_values_frame()
    frame = pd.DataFrame(out_rows)
    return frame.sort_values(["time_index", "portfolio_name"]).reset_index(drop=True)


def portfolio_values_wide(
    values_long: pd.DataFrame, *, value_column: str = "close"
) -> pd.DataFrame:
    """Pivot long portfolio values into the API time-series shape."""

    if values_long.empty or value_column not in values_long.columns:
        return pd.DataFrame()
    return (
        values_long.pivot_table(
            index="time_index",
            columns="portfolio_name",
            values=value_column,
            aggfunc="last",
        )
        .sort_index()
        .rename_axis(columns=None)
    )


def load_maturity_quotes(
    weights: pd.DataFrame,
    *,
    as_of: dt.datetime | None = None,
) -> pd.DataFrame:
    """Load maturity inputs for selected weight assets.

    Contractual maturity is static instrument metadata from
    ``valmer_connectors__valmerassetdetails`` or current pricing details. The
    Valmer vector is historical time-series data, so it is read only for
    observed duration fields.
    """

    identifiers = _asset_identifiers(weights)
    if not identifiers:
        return pd.DataFrame()
    vector_frame = vector_quotes.read_valmer_last_observation(
        identifiers,
        as_of=as_of,
        columns=[
            "yield_rate",
            "duration",
            "macaulay_duration",
        ],
    )
    valmer_detail_frame = _valmer_asset_detail_maturity_fields(identifiers)
    instrument_frame = _current_pricing_maturity_fields(identifiers)
    static_frame = _merge_maturity_inputs(valmer_detail_frame, instrument_frame)
    return _merge_maturity_inputs(vector_frame, static_frame)


def _valmer_asset_detail_maturity_fields(asset_identifiers: Sequence[str]) -> pd.DataFrame:
    return read_valmer_asset_detail_maturity_fields(asset_identifiers)


def _valmer_asset_detail_alias_frame(rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    return expand_valmer_asset_detail_alias_frame(rows)


def _current_pricing_maturity_fields(asset_identifiers: Sequence[str]) -> pd.DataFrame:
    assets_by_identifier, asset_errors = pricing_assets.resolve_assets_by_identifier(
        asset_identifiers
    )
    assets = [
        assets_by_identifier[identifier]
        for identifier in asset_identifiers
        if identifier in assets_by_identifier
    ]
    instruments_by_asset_uid, instrument_errors = pricing_assets.load_current_instruments(assets)
    errors_by_identifier = {
        str(error.get("asset_identifier")): str(error.get("message") or "")
        for error in [*asset_errors, *instrument_errors]
        if error.get("asset_identifier")
    }

    rows: list[dict[str, Any]] = []
    for identifier in asset_identifiers:
        asset = assets_by_identifier.get(identifier)
        asset_uid = getattr(asset, "uid", None)
        instrument = _instrument_for_asset_uid(instruments_by_asset_uid, asset_uid)
        row: dict[str, Any] = {
            "asset_identifier": identifier,
            "asset_uid": _string_or_none(asset_uid),
            "pricing_details_status": "available" if instrument is not None else "missing",
            "pricing_details_error": errors_by_identifier.get(identifier),
        }
        if instrument is not None:
            row.update(_instrument_maturity_fields(instrument))
        rows.append(row)
    return pd.DataFrame(rows)


def _instrument_for_asset_uid(
    instruments_by_asset_uid: Mapping[Any, Any], asset_uid: Any
) -> Any | None:
    if asset_uid in (None, ""):
        return None
    keys = [asset_uid, str(asset_uid)]
    try:
        keys.append(uuid.UUID(str(asset_uid)))
    except (TypeError, ValueError):
        pass
    for key in keys:
        if key in instruments_by_asset_uid:
            return instruments_by_asset_uid[key]
    return None


def _instrument_maturity_fields(instrument: Any) -> dict[str, Any]:
    payload = _instrument_payload(instrument)
    maturity_date = _first_date(
        _instrument_field(instrument, payload, name)
        for name in ("maturity_date", "fecha_vencimiento", "termination_date", "end_date")
    ) or _cashflow_maturity_date(instrument)
    issue_date = _first_date(
        _instrument_field(instrument, payload, name)
        for name in ("issue_date", "start_date", "settlement_date")
    )
    fields: dict[str, Any] = {
        "instrument_type": type(instrument).__name__,
        "pricing_maturity_date": maturity_date,
        "maturity_date": maturity_date,
        "pricing_issue_date": issue_date,
        "face_value": _instrument_field(instrument, payload, "face_value"),
    }
    pricing_duration = _first_number(
        _instrument_field(instrument, payload, name)
        for name in ("duration", "macaulay_duration", "modified_duration")
    )
    if pricing_duration is not None:
        fields["pricing_duration"] = pricing_duration
    return fields


def _instrument_payload(instrument: Any) -> dict[str, Any]:
    model_dump = getattr(instrument, "model_dump", None)
    if callable(model_dump):
        try:
            payload = model_dump(mode="python")
        except TypeError:
            payload = model_dump()
        if isinstance(payload, dict):
            return payload
    return {}


def _instrument_field(instrument: Any, payload: Mapping[str, Any], name: str) -> Any:
    if name in payload:
        return payload[name]
    return getattr(instrument, name, None)


def _cashflow_maturity_date(instrument: Any) -> dt.date | None:
    get_cashflows = getattr(instrument, "get_cashflows", None)
    if not callable(get_cashflows):
        return None
    try:
        cashflows = get_cashflows()
    except Exception:
        return None
    dates: list[dt.date] = []
    for row in _iter_cashflow_rows(cashflows):
        if not isinstance(row, Mapping):
            continue
        value = next(
            (
                row.get(key)
                for key in ("payment_date", "cashflow_date", "date", "time_index")
                if row.get(key) not in (None, "")
            ),
            None,
        )
        parsed = _date_or_none(value)
        if parsed is not None:
            dates.append(parsed)
    return max(dates) if dates else None


def _iter_cashflow_rows(value: Any):
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_cashflow_rows(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _iter_cashflow_rows(item)
    else:
        yield value


def _merge_maturity_inputs(
    quote_frame: pd.DataFrame, instrument_frame: pd.DataFrame
) -> pd.DataFrame:
    if quote_frame is None or quote_frame.empty or "asset_identifier" not in quote_frame:
        return instrument_frame if instrument_frame is not None else pd.DataFrame()
    if (
        instrument_frame is None
        or instrument_frame.empty
        or "asset_identifier" not in instrument_frame
    ):
        return quote_frame
    frame = quote_frame.merge(
        instrument_frame,
        on="asset_identifier",
        how="outer",
        suffixes=("", "_pricing"),
    )
    if "maturity_date_pricing" in frame.columns:
        if "maturity_date" in frame.columns:
            frame["maturity_date"] = frame["maturity_date_pricing"].combine_first(
                frame["maturity_date"]
            )
        else:
            frame["maturity_date"] = frame["maturity_date_pricing"]
    if "pricing_maturity_date" not in frame.columns and "maturity_date" in frame.columns:
        frame["pricing_maturity_date"] = frame["maturity_date"]
    return frame


def _first_date(values) -> dt.date | None:
    for value in values:
        parsed = _date_or_none(value)
        if parsed is not None:
            return parsed
    return None


def _date_or_none(value: Any) -> dt.date | None:
    if value in (None, ""):
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def _first_number(values) -> float | None:
    for value in values:
        if value in (None, ""):
            continue
        parsed = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
        if pd.notna(parsed):
            return float(parsed)
    return None


def selected_groups_frame(group_uids: Sequence[str]) -> TabularFrameResponse:
    return groups.selected_groups_frame(group_uids)


def selected_portfolios_frame(
    group_uids: Sequence[str],
    *,
    portfolio_uids: Sequence[str] | None = None,
) -> TabularFrameResponse:
    return groups.selected_portfolios_frame(group_uids, portfolio_uids=portfolio_uids)


def latest_weights_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    include_asset_detail: bool = True,
) -> TabularFrameResponse:
    portfolios = groups.selected_portfolios(group_uids, portfolio_uids=portfolio_uids)
    weights = load_latest_weights(portfolios, include_asset_detail=include_asset_detail)
    return latest_weights_dataframe_frame(weights, selected_portfolio_count=len(portfolios))


def latest_weights_dataframe_frame(
    weights: pd.DataFrame,
    *,
    selected_portfolio_count: int,
    operation_id: str = "latestWeightsFrame",
) -> TabularFrameResponse:
    columns = [
        "portfolio_uid",
        "portfolio_identifier",
        "weights_date",
        "asset_uid",
        "asset_identifier",
        "asset_name",
        "asset_ticker",
        "weight",
        "weight_before",
        "price_current",
        "price_before",
        "volume_current",
        "volume_before",
    ]
    frame = _with_columns(weights, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.latest_weights",
        operation_id=operation_id,
        source_context={"selected_portfolio_count": selected_portfolio_count},
        field_specs=[
            field("portfolio_uid", "string", label="Portfolio UID"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("weights_date", "datetime", label="Weights Date"),
            field("asset_uid", "string", label="Asset UID"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("asset_name", "string", label="Asset Name"),
            field("asset_ticker", "string", label="Asset Ticker"),
            field("weight", "number", label="Weight"),
            field("weight_before", "number", label="Weight Before"),
            field("price_current", "number", label="Price Current"),
            field("price_before", "number", label="Price Before"),
            field("volume_current", "number", label="Volume Current"),
            field("volume_before", "number", label="Volume Before"),
        ],
        visual_specs={
            "portfolio_uid": hidden(),
            "asset_uid": hidden(),
            "weight": percent(),
            "weight_before": percent(),
            "price_current": number(6),
            "price_before": number(6),
        },
    )


def portfolio_values_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_start: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_row_limit: int = 5000,
) -> TabularFrameResponse:
    portfolios = groups.selected_portfolios(group_uids, portfolio_uids=portfolio_uids)
    values = load_portfolio_values(
        portfolios,
        start_date=_to_utc_datetime(value_start),
        end_date=_to_utc_datetime(value_end),
        limit=value_row_limit,
    )
    return portfolio_values_dataframe_frame(values, selected_portfolio_count=len(portfolios))


def portfolio_values_dataframe_frame(
    values_long: pd.DataFrame,
    *,
    selected_portfolio_count: int,
    operation_id: str = "portfolioValuesFrame",
) -> TabularFrameResponse:
    columns = [
        "time_index",
        "portfolio_uid",
        "portfolio_identifier",
        "portfolio_name",
        "close",
        "return",
        "calculated_close",
        "close_time",
    ]
    frame = _with_columns(values_long, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.portfolio_values",
        operation_id=operation_id,
        source_context={"selected_portfolio_count": selected_portfolio_count},
        field_specs=[
            field("time_index", "datetime", label="Time Index"),
            field("portfolio_uid", "string", label="Portfolio UID"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("portfolio_name", "string", label="Portfolio"),
            field("close", "number", label="Close"),
            field("return", "number", label="Return"),
            field("calculated_close", "number", label="Calculated Close"),
            field("close_time", "datetime", label="Close Time"),
        ],
        visual_specs={
            "portfolio_uid": hidden(),
            "close": number(6),
            "return": percent(),
            "calculated_close": number(6),
        },
        time_series={
            "shape": "long",
            "timeField": "time_index",
            "valueField": "close",
            "seriesField": "portfolio_name",
            "sorted": True,
        },
    )


def errors_frame(
    errors: Sequence[Mapping[str, Any]],
    *,
    operation_id: str = "snapshotErrorsFrame",
) -> TabularFrameResponse:
    frame = pd.DataFrame([dict(error) for error in errors])
    columns = ["stage", "exception_type", "message", "traceback", "severity"]
    frame = _with_columns(frame, columns)
    if not frame.empty:
        frame["severity"] = frame["severity"].fillna("error")
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.snapshot_errors",
        operation_id=operation_id,
        field_specs=[
            field("stage", "string", label="Stage"),
            field("exception_type", "string", label="Exception Type"),
            field("message", "string", label="Message"),
            field("traceback", "string", label="Traceback"),
            field("severity", "string", label="Severity"),
        ],
    )


def _latest_weights_rows(
    portfolio_uids: Sequence[str],
    *,
    weights_date: dt.datetime | None,
) -> list[dict[str, Any]]:
    """Each portfolio's latest weights (or its exact ``weights_date`` snapshot).

    ``GET /portfolio/weights/`` reads each portfolio from its catalogued table.
    """

    client = markets_client()
    rows: list[dict[str, Any]] = []
    for batch in batched(_non_empty_strings(portfolio_uids), PORTFOLIO_FRAME_BATCH_SIZE):
        frame = client.portfolio_weights(
            batch,
            weights_date=weights_date,
            as_of=weights_date is None,
        )
        rows.extend(_frame_rows(frame))
    return [_rename_key(row, "time_index", "weights_date") for row in rows]


def _load_latest_weights_bundle(
    portfolio_uids: Sequence[str],
    *,
    weights_date: dt.datetime | None,
    include_asset_detail: bool = True,
) -> _LatestWeightsBundle:
    key = _latest_weights_cache_key(portfolio_uids, weights_date=weights_date)
    bundle = _latest_weights_cache_get(key)
    if bundle is None:
        in_flight, owner = _claim_latest_weights_in_flight(key)
        if not owner:
            bundle = _wait_for_latest_weights_in_flight(in_flight)
        else:
            try:
                rows = _latest_weights_rows(key[0], weights_date=weights_date)
                bundle = _LatestWeightsBundle(
                    rows=tuple(dict(row) for row in rows),
                    asset_details=(
                        _asset_details_for_rows(rows) if include_asset_detail or not rows else None
                    ),
                )
                _latest_weights_cache_set(key, bundle)
                _complete_latest_weights_in_flight(key, in_flight, result=bundle)
                return _copy_latest_weights_bundle(bundle)
            except BaseException as exc:
                _complete_latest_weights_in_flight(key, in_flight, error=exc)
                raise
    if include_asset_detail and bundle.asset_details is None:
        bundle = replace(bundle, asset_details=_asset_details_for_rows(bundle.rows))
        _latest_weights_cache_set(key, bundle)
    return _copy_latest_weights_bundle(bundle)


def _asset_details_for_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    if not rows:
        return {}
    details = _asset_details_by_identifier([row.get("asset_identifier") for row in rows])
    return {str(identifier): dict(detail) for identifier, detail in details.items()}


def _latest_weights_cache_key(
    portfolio_uids: Sequence[str],
    *,
    weights_date: dt.datetime | None,
) -> _LatestWeightsCacheKey:
    identifiers = tuple(sorted(_non_empty_strings(portfolio_uids)))
    normalized_date = _to_utc_datetime(weights_date)
    return identifiers, normalized_date.isoformat() if normalized_date is not None else None


def _latest_weights_cache_get(key: _LatestWeightsCacheKey) -> _LatestWeightsBundle | None:
    now = time.monotonic()
    with _LATEST_WEIGHTS_CACHE_LOCK:
        cached = _LATEST_WEIGHTS_CACHE.get(key)
        if cached is None:
            return None
        cached_at, bundle = cached
        if now - cached_at > LATEST_WEIGHTS_CACHE_TTL_SECONDS:
            _LATEST_WEIGHTS_CACHE.pop(key, None)
            return None
        return _copy_latest_weights_bundle(bundle)


def _latest_weights_cache_set(
    key: _LatestWeightsCacheKey,
    bundle: _LatestWeightsBundle,
) -> None:
    with _LATEST_WEIGHTS_CACHE_LOCK:
        _LATEST_WEIGHTS_CACHE[key] = (
            time.monotonic(),
            _copy_latest_weights_bundle(bundle),
        )
        while len(_LATEST_WEIGHTS_CACHE) > LATEST_WEIGHTS_CACHE_MAX_ENTRIES:
            _LATEST_WEIGHTS_CACHE.pop(next(iter(_LATEST_WEIGHTS_CACHE)))


def _claim_latest_weights_in_flight(
    key: _LatestWeightsCacheKey,
) -> tuple[_InFlightLatestWeights, bool]:
    with _LATEST_WEIGHTS_CACHE_LOCK:
        existing = _LATEST_WEIGHTS_IN_FLIGHT.get(key)
        if existing is not None:
            return existing, False
        in_flight = _InFlightLatestWeights()
        _LATEST_WEIGHTS_IN_FLIGHT[key] = in_flight
        return in_flight, True


def _complete_latest_weights_in_flight(
    key: _LatestWeightsCacheKey,
    in_flight: _InFlightLatestWeights,
    *,
    result: _LatestWeightsBundle | None = None,
    error: BaseException | None = None,
) -> None:
    with _LATEST_WEIGHTS_CACHE_LOCK:
        if result is not None:
            in_flight.result = _copy_latest_weights_bundle(result)
        in_flight.error = error
        _LATEST_WEIGHTS_IN_FLIGHT.pop(key, None)
        in_flight.event.set()


def _wait_for_latest_weights_in_flight(
    in_flight: _InFlightLatestWeights,
) -> _LatestWeightsBundle:
    in_flight.event.wait()
    if in_flight.error is not None:
        raise in_flight.error
    if in_flight.result is None:
        return _LatestWeightsBundle(rows=(), asset_details={})
    return _copy_latest_weights_bundle(in_flight.result)


def _copy_latest_weights_bundle(bundle: _LatestWeightsBundle) -> _LatestWeightsBundle:
    return _LatestWeightsBundle(
        rows=tuple(dict(row) for row in bundle.rows),
        asset_details=(
            None
            if bundle.asset_details is None
            else {
                str(identifier): dict(details)
                for identifier, details in bundle.asset_details.items()
            }
        ),
    )


def _asset_details_by_identifier(asset_identifiers: Sequence[Any]) -> dict[str, dict[str, Any]]:
    """Asset uid, type, name and ticker from each asset's latest snapshot.

    ``AssetSnapshots.latest`` reads them in one Markets API call (batched by 500 there);
    assets without a snapshot keep ``None`` name and ticker, unknown assets are left out.
    """

    from msm.api.assets import AssetSnapshots

    identifiers = list(dict.fromkeys(_non_empty_strings(asset_identifiers)))
    if not identifiers:
        return {}
    return {
        str(row.asset_identifier): {
            "asset_uid": _string_or_none(row.asset_uid),
            "asset_identifier": _string_or_none(row.asset_identifier),
            "asset_type": _string_or_none(row.asset_type),
            "asset_name": _string_or_none(row.name),
            "asset_ticker": _string_or_none(row.ticker),
        }
        for row in AssetSnapshots.latest(asset_identifiers=identifiers)
        if row.asset_identifier
    }


def _portfolio_values_rows(
    portfolio_rows: Sequence[Mapping[str, Any]],
    *,
    start_date: dt.datetime | None,
    end_date: dt.datetime | None,
    limit: int,
    order: str,
) -> list[dict[str, Any]]:
    """Value rows of the selected portfolios, at most ``limit`` of them.

    Up to ``MARKETS_VALUES_FRAME_LIMIT`` rows come from ``GET /portfolio/values/``; each
    batch returns its first ``limit`` rows in time order, and the merged rows are cut to
    ``limit`` again here. A larger request still reads the local runtime.
    """

    limit = min(int(limit), MAX_STORAGE_ROWS)
    if limit > MARKETS_VALUES_FRAME_LIMIT:
        rows = markets_runtime_reads.portfolio_values_beyond_frame_limit(
            _non_empty_strings([row["portfolio_identifier"] for row in portfolio_rows]),
            start=start_date,
            end=end_date,
            limit=limit,
        )
    else:
        client = markets_client()
        portfolio_uids = _non_empty_strings([row["portfolio_uid"] for row in portfolio_rows])
        rows = []
        for batch in batched(portfolio_uids, PORTFOLIO_FRAME_BATCH_SIZE):
            frame = client.portfolio_values(
                batch,
                start_date=start_date,
                end_date=end_date,
                order="asc" if order == "asc" else "desc",
                limit=limit,
            )
            rows.extend(_frame_rows(frame))
        rows.sort(
            key=lambda row: (
                _sort_timestamp(row.get("time_index")),
                str(row.get("portfolio_identifier") or ""),
            ),
            reverse=order != "asc",
        )
        rows = rows[:limit]
    sorted_rows = sorted(
        [dict(row) for row in rows],
        key=lambda row: str(row.get("portfolio_identifier") or ""),
    )
    return sorted(
        sorted_rows,
        key=lambda row: _sort_timestamp(row.get("time_index")),
        reverse=order != "asc",
    )


def _frame_rows(frame: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Rows of a ``core.tabular_frame@v1`` payload as mappings keyed by column."""

    if not frame:
        return []
    columns = list(frame.get("columns") or [])
    rows: list[dict[str, Any]] = []
    for row in frame.get("rows") or []:
        if isinstance(row, Mapping):
            rows.append(dict(row))
        elif isinstance(row, Sequence) and not isinstance(row, str):
            rows.append(dict(zip(columns, row, strict=False)))
    return rows


def _sort_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value) if not _is_missing(value) else pd.NaT
    if pd.isna(timestamp):
        return pd.Timestamp.min.tz_localize("UTC")
    if timestamp.tzinfo is None:
        return timestamp.tz_localize("UTC")
    return timestamp.tz_convert("UTC")


def _non_empty_strings(values: Sequence[Any]) -> list[str]:
    return [str(value) for value in values if not _is_missing(value) and str(value).strip()]


def _rename_key(row: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    if old in row and new not in row:
        row[new] = row.pop(old)
    return row


def _portfolio_rows(portfolios: pd.DataFrame) -> list[dict[str, str]]:
    if portfolios is None or portfolios.empty:
        return []
    identifier_column = (
        "portfolio_identifier" if "portfolio_identifier" in portfolios else "unique_identifier"
    )
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in portfolios.to_dict(orient="records"):
        identifier = _string_or_none(row.get(identifier_column))
        uid = _string_or_none(row.get("portfolio_uid") or row.get("uid"))
        if identifier is None or identifier in seen:
            continue
        seen.add(identifier)
        rows.append(
            {
                "portfolio_uid": uid,
                "portfolio_identifier": identifier,
                "portfolio": _string_or_none(row.get("portfolio")) or identifier,
            }
        )
    return rows


def _asset_identifiers(weights: pd.DataFrame) -> list[str]:
    for column in (
        "asset_identifier",
        "unique_identifier",
        "asset_ticker",
        "asset_name",
        "identifier",
    ):
        if column not in weights.columns:
            continue
        return [
            str(value)
            for value in weights[column].dropna().drop_duplicates().tolist()
            if str(value).strip()
        ]
    return []


def _empty_weights_frame() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "portfolio_uid",
            "portfolio_identifier",
            "portfolio_name",
            "weights_date",
            "asset_uid",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "weight",
        ]
    )


def _empty_values_frame() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "time_index",
            "portfolio_uid",
            "portfolio_identifier",
            "portfolio_name",
            "close",
            "return",
            "calculated_close",
            "close_time",
        ]
    )


def _with_columns(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    out = pd.DataFrame() if frame is None else frame.copy()
    for column in columns:
        if column not in out.columns:
            out[column] = pd.NA
    return out


def _to_utc_datetime(value: Any) -> dt.datetime | None:
    if _is_missing(value) or str(value).strip() == "":
        return None
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


def _numeric(value: Any) -> float | None:
    if _is_missing(value) or str(value).strip() == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    return parsed


def _string_or_none(value: Any) -> str | None:
    if _is_missing(value) or str(value).strip() == "":
        return None
    return str(value)


def _error(
    stage: str,
    message: str,
    *,
    severity: str = "error",
    exception_type: str | None = None,
    traceback_text: str | None = None,
) -> dict[str, Any]:
    row = {
        "stage": stage,
        "message": message,
        "severity": severity,
    }
    if exception_type:
        row["exception_type"] = exception_type
    if traceback_text:
        row["traceback"] = traceback_text
    return row


def _append_stage_error(
    snapshot: SelectionSnapshot,
    stage: str,
    exc: Exception,
    *,
    severity: str = "error",
) -> None:
    LOGGER.exception(
        "Portfolio analytics snapshot stage failed: %s",
        stage,
        extra={
            "snapshot_stage": stage,
            "group_uids": snapshot.group_uids,
            "severity": severity,
        },
    )
    snapshot.errors.append(
        _error(
            stage,
            str(exc),
            severity=severity,
            exception_type=type(exc).__name__,
            traceback_text="".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
        )
    )


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(result) if isinstance(result, bool) else False
