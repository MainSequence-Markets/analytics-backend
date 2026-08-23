"""Position valuation service for analytics API workflows."""

from __future__ import annotations

import datetime as dt
import math
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from msm_pricing.valuation import build_valuation_position as build_msm_valuation_position

from api.app.services.valuation.position_sources import (
    validate_position_source_frame,
)
from api.app.services.valuation.pricing_assets import (
    load_current_instruments,
    read_latest_valmer_quotes,
    resolve_assets_by_identifier,
)
from src.marketsanalytics.local_valmer.vector_quotes import quote_map
from src.marketsanalytics.settings import DEFAULT_CURVE_QUOTE_SIDE, VALUATION_COLUMN

StageRecorder = Callable[..., None]


class _StageMetadata:
    def __init__(self, metadata: Mapping[str, Any] | None = None) -> None:
        self.metadata = dict(metadata or {})

    def update(self, **metadata: Any) -> None:
        self.metadata.update({key: value for key, value in metadata.items() if value is not None})


@contextmanager
def _timed_stage(
    stage_recorder: StageRecorder | None,
    name: str,
    **metadata: Any,
):
    stage = _StageMetadata(metadata)
    if stage_recorder is None:
        yield stage
        return

    started_at = time.perf_counter()
    status = "ok"
    try:
        yield stage
    except Exception as exc:
        status = "error"
        stage.update(error_type=type(exc).__name__)
        raise
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        stage_recorder(
            name,
            elapsed_ms=elapsed_ms,
            status=status,
            **stage.metadata,
        )


@dataclass
class ValuationInputBundle:
    """Normalized valuation inputs and the structured errors found while building them."""

    source_frame: pd.DataFrame
    input_frame: pd.DataFrame
    errors: list[dict[str, Any]] = field(default_factory=list)
    assets_by_identifier: dict[str, Any] = field(default_factory=dict)
    instruments_by_asset_uid: dict[uuid.UUID, Any] = field(default_factory=dict)
    quotes_by_identifier: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class ValuationRunResult:
    """Frames produced by a priced valuation position."""

    total_price: float | None
    price_breakdown: pd.DataFrame
    analytics_lines: pd.DataFrame
    analytics_totals: pd.DataFrame
    cashflows: pd.DataFrame
    errors: list[dict[str, Any]] = field(default_factory=list)


def build_valuation_inputs(
    source_frame: pd.DataFrame,
    *,
    as_of: dt.datetime | pd.Timestamp | None = None,
    asset_resolver: Any = None,
    instrument_loader: Any = None,
    quote_reader: Any = None,
    stage_recorder: StageRecorder | None = None,
) -> ValuationInputBundle:
    """Join source rows, assets, instruments, and latest Valmer quotes."""

    return _build_position_input_bundle(
        source_frame,
        as_of=as_of,
        asset_resolver=asset_resolver,
        instrument_loader=instrument_loader,
        quote_reader=quote_reader,
        require_quotes=True,
        stage_prefix="valuation_inputs",
        stage_recorder=stage_recorder,
    )


def build_position_inputs(
    source_frame: pd.DataFrame,
    *,
    asset_resolver: Any = None,
    instrument_loader: Any = None,
    stage_recorder: StageRecorder | None = None,
) -> ValuationInputBundle:
    """Join source rows, assets, and instruments without Valmer quote dependency."""

    return _build_position_input_bundle(
        source_frame,
        asset_resolver=asset_resolver,
        instrument_loader=instrument_loader,
        require_quotes=False,
        stage_prefix="position_inputs",
        stage_recorder=stage_recorder,
    )


def _build_position_input_bundle(
    source_frame: pd.DataFrame,
    *,
    as_of: dt.datetime | pd.Timestamp | None = None,
    asset_resolver: Any = None,
    instrument_loader: Any = None,
    quote_reader: Any = None,
    require_quotes: bool,
    stage_prefix: str,
    stage_recorder: StageRecorder | None = None,
) -> ValuationInputBundle:
    """Build normalized position inputs with optional valuation quote enrichment."""

    with _timed_stage(
        stage_recorder,
        f"{stage_prefix}.validate_source",
        source_rows=len(source_frame),
    ) as stage:
        normalized_source, errors = validate_position_source_frame(source_frame)
        identifiers = _source_identifiers(normalized_source)
        stage.update(
            normalized_rows=len(normalized_source),
            identifiers=len(identifiers),
            validation_errors=len(errors),
        )

    with _timed_stage(
        stage_recorder,
        f"{stage_prefix}.asset_resolution",
        identifiers=len(identifiers),
    ) as stage:
        assets_by_identifier, asset_errors = resolve_assets_by_identifier(
            identifiers,
            resolver=asset_resolver,
        )
        stage.update(assets=len(assets_by_identifier), asset_errors=len(asset_errors))
    errors.extend(asset_errors)

    with _timed_stage(
        stage_recorder,
        f"{stage_prefix}.instrument_load",
        assets=len(assets_by_identifier),
    ) as stage:
        instruments_by_asset_uid, instrument_errors = load_current_instruments(
            list(assets_by_identifier.values()),
            loader=instrument_loader,
        )
        stage.update(
            instruments=len(instruments_by_asset_uid),
            instrument_errors=len(instrument_errors),
        )
    errors.extend(instrument_errors)

    if require_quotes:
        with _timed_stage(
            stage_recorder,
            f"{stage_prefix}.valmer_quotes",
            identifiers=len(identifiers),
        ) as stage:
            quote_as_of = as_of or _latest_valuation_date(normalized_source)
            quotes, quote_errors = read_latest_valmer_quotes(
                identifiers,
                as_of=quote_as_of,
                reader=quote_reader,
            )
            stage.update(quote_rows=len(quotes), quote_errors=len(quote_errors))
        errors.extend(quote_errors)
        quotes_by_identifier = quote_map(quotes)
    else:
        quotes_by_identifier = {}

    with _timed_stage(
        stage_recorder,
        f"{stage_prefix}.row_build",
        source_rows=len(normalized_source),
        require_quotes=require_quotes,
    ) as stage:
        input_rows: list[dict[str, Any]] = []
        row_error_count = 0
        for row in normalized_source.to_dict(orient="records"):
            input_row, row_errors = _build_input_row(
                row,
                assets_by_identifier=assets_by_identifier,
                instruments_by_asset_uid=instruments_by_asset_uid,
                quotes_by_identifier=quotes_by_identifier,
                require_quote=require_quotes,
            )
            input_rows.append(input_row)
            row_error_count += len(row_errors)
            errors.extend(row_errors)
        stage.update(input_rows=len(input_rows), row_errors=row_error_count)

    return ValuationInputBundle(
        source_frame=normalized_source,
        input_frame=pd.DataFrame(input_rows),
        errors=errors,
        assets_by_identifier=assets_by_identifier,
        instruments_by_asset_uid=instruments_by_asset_uid,
        quotes_by_identifier=quotes_by_identifier,
    )


def build_valuation_position(
    bundle_or_frame: ValuationInputBundle | pd.DataFrame,
    *,
    market_data_set: Any = None,
):
    """Build an ``msm_pricing`` ValuationPosition from ready normalized inputs."""

    frame = (
        bundle_or_frame.input_frame
        if isinstance(bundle_or_frame, ValuationInputBundle)
        else bundle_or_frame
    )
    if "ready_for_valuation" not in frame.columns:
        ready = pd.DataFrame()
    else:
        ready = frame.loc[frame["ready_for_valuation"].astype(bool)].copy()
    rows = []
    for row in ready.to_dict(orient="records"):
        out = dict(row)
        out["metadata_json"] = _line_metadata(out)
        rows.append(out)
    return build_msm_valuation_position(
        rows,
        market_data_set=market_data_set,
        valuation_date=_latest_valuation_date(ready) or dt.datetime.now(dt.UTC),
    )


def price_valuation_position(
    position: Any,
    *,
    anchor_z_spread: bool = True,
    curve_quote_side: str | None = DEFAULT_CURVE_QUOTE_SIDE,
    curve_handles_by_line: Mapping[int, Any] | None = None,
    pricing_context: Any | None = None,
    reconcile_tolerance: float = 1e-8,
) -> ValuationRunResult:
    """Price a position and return line-level breakdown, analytics, cashflows, and errors."""

    errors: list[dict[str, Any]] = []
    if pricing_context is not None:
        context = pricing_context
    else:
        try:
            context = _prepare_pricing_context(
                position,
                curve_quote_side=curve_quote_side,
                include_benchmark_resolution=curve_handles_by_line is None,
                resolve_market_data_set=False if curve_handles_by_line is not None else None,
                preserve_market_data_set=False if curve_handles_by_line is not None else True,
            )
        except Exception as exc:
            errors.extend(
                _position_error_rows(
                    position,
                    stage="pricing_context",
                    message=(
                        "bulk pricing context unavailable; continuing with "
                        f"line-level pricing diagnostics: {exc}"
                    ),
                )
            )
            context = _prepare_pricing_context(
                position,
                curve_quote_side=curve_quote_side,
                include_benchmark_resolution=False,
                resolve_market_data_set=False,
                preserve_market_data_set=False,
            )
    errors = (
        errors
        + anchor_z_spreads_with_curves(
            position,
            curve_quote_side=curve_quote_side,
            pricing_context=context,
        )
        if anchor_z_spread
        else errors
    )

    price_breakdown, total_price, price_errors = _price_breakdown_frame(
        position,
        pricing_context=context,
        curve_handles_by_line=curve_handles_by_line,
    )
    errors.extend(price_errors)

    line_total = (
        float(pd.to_numeric(price_breakdown["market_value"], errors="coerce").sum())
        if "market_value" in price_breakdown.columns and not price_breakdown.empty
        else 0.0
    )
    if total_price is not None and abs(total_price - line_total) > reconcile_tolerance:
        errors.append(
            _error(
                "price_reconciliation",
                None,
                f"computed total price {total_price} differs from line total {line_total}",
            )
        )

    analytics_lines, analytics_totals, analytics_errors = _analytics_frames(
        position,
        pricing_context=context,
        curve_handles_by_line=curve_handles_by_line,
    )
    errors.extend(analytics_errors)
    cashflows, cashflow_errors = _cashflow_frame(
        position,
        pricing_context=context,
        curve_handles_by_line=curve_handles_by_line,
    )
    errors.extend(cashflow_errors)

    return ValuationRunResult(
        total_price=total_price,
        price_breakdown=price_breakdown,
        analytics_lines=analytics_lines,
        analytics_totals=analytics_totals,
        cashflows=cashflows,
        errors=errors,
    )


def _price_breakdown_frame(
    position: Any,
    *,
    pricing_context: Any,
    curve_handles_by_line: Mapping[int, Any] | None,
) -> tuple[pd.DataFrame, float | None, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        metadata = dict(getattr(line, "metadata_json", {}) or {})
        row = {
            "line_index": line_index,
            "instrument_type": type(line.instrument).__name__,
            "asset_uid": getattr(line, "asset_uid", None),
            "units": getattr(line, "units", None),
            "unit_price": pd.NA,
            "market_value": pd.NA,
            "pricing_status": "error",
            "pricing_error": None,
            "metadata_json": metadata,
        }
        try:
            prepared = pricing_context.prepare_instrument(
                line.instrument,
                curve_handles=_line_curve_handle(curve_handles_by_line, line_index),
            )
            unit_price = float(prepared.price())
            units = float(getattr(line, "units"))
            row["unit_price"] = unit_price
            row["market_value"] = units * unit_price
            row["pricing_status"] = "priced"
        except Exception as exc:
            message = str(exc)
            row["pricing_error"] = message
            errors.append(
                _error(
                    "price",
                    metadata.get("asset_identifier"),
                    message,
                    line_index=line_index,
                )
            )
        rows.append(row)

    frame = _metadata_frame(rows)
    if frame.empty:
        return frame, 0.0, errors
    numeric_values = pd.to_numeric(frame["market_value"], errors="coerce")
    total_price = float(numeric_values.sum()) if numeric_values.notna().any() else None
    return frame, total_price, errors


def _prepare_pricing_context(
    position: Any,
    *,
    curve_quote_side: str | None,
    include_benchmark_resolution: bool = True,
    resolve_market_data_set: bool | None = None,
    preserve_market_data_set: bool = True,
) -> Any:
    from msm_pricing.valuation import PricingValuationContext

    explicit_no_resolution = resolve_market_data_set is False
    should_resolve = (
        _position_requires_pricing_resolution(
            position,
            include_benchmark=include_benchmark_resolution,
        )
        if resolve_market_data_set is None
        else bool(resolve_market_data_set)
    )
    return PricingValuationContext.prepare_for_position(
        position
        if not explicit_no_resolution
        else _without_market_data_set(
            position,
            preserve_selector=preserve_market_data_set,
        ),
        curve_quote_side=curve_quote_side,
        resolve_market_data_set=should_resolve,
    )


def _without_market_data_set(position: Any, *, preserve_selector: bool) -> Any:
    from msm_pricing.valuation import ValuationPosition

    return ValuationPosition(
        valuation_date=position.valuation_date,
        market_data_set=(
            _non_uuid_market_data_set(getattr(position, "market_data_set", None))
            if preserve_selector
            else None
        ),
        lines=tuple(getattr(position, "lines", []) or ()),
    )


def _non_uuid_market_data_set(value: Any) -> Any:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError):
        return value
    return None


def _position_requires_pricing_resolution(
    position: Any,
    *,
    include_benchmark: bool = True,
) -> bool:
    role_attributes = (
        "floating_rate_index_uid",
        "float_leg_index_uid",
    )
    if include_benchmark:
        role_attributes = (*role_attributes, "benchmark_rate_index_uid")
    for line in getattr(position, "lines", []) or []:
        instrument = getattr(line, "instrument", None)
        if instrument is None:
            continue
        for attribute in role_attributes:
            if getattr(instrument, attribute, None) not in (None, ""):
                return True
    return False


def _line_curve_handle(curve_handles_by_line: Mapping[int, Any] | None, line_index: int) -> Any:
    if curve_handles_by_line is None:
        return None
    return curve_handles_by_line.get(line_index)


def anchor_z_spreads(position: Any) -> list[dict[str, Any]]:
    """Compute observed z-spread from Valmer dirty quotes and expose failures."""

    return anchor_z_spreads_with_curves(position)


def anchor_z_spreads_with_curves(
    position: Any,
    *,
    discount_curves_by_line: dict[int, Any] | None = None,
    require_discount_curve_by_line: bool = False,
    curve_quote_side: str | None = DEFAULT_CURVE_QUOTE_SIDE,
    pricing_context: Any | None = None,
) -> list[dict[str, Any]]:
    """Compute observed z-spread, optionally reusing pre-resolved discount curves."""

    errors: list[dict[str, Any]] = []
    explicit_curves = discount_curves_by_line or {}
    if pricing_context is not None:
        context = pricing_context
    else:
        try:
            context = _prepare_pricing_context(
                position,
                curve_quote_side=curve_quote_side,
                include_benchmark_resolution=not explicit_curves
                and not require_discount_curve_by_line,
                resolve_market_data_set=False
                if explicit_curves or require_discount_curve_by_line
                else None,
            )
        except Exception as exc:
            return _position_error_rows(
                position,
                stage="z_spread",
                message=f"pricing context unavailable for z-spread anchoring: {exc}",
                only_with_method="z_spread",
                only_with_metadata_key="observed_dirty_price",
            )
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        metadata = line.metadata_json
        target_dirty = metadata.get("observed_dirty_price")
        if target_dirty is None or pd.isna(target_dirty):
            continue
        discount_curve = explicit_curves.get(line_index)
        if require_discount_curve_by_line and discount_curve is None:
            errors.append(
                _error(
                    "z_spread",
                    metadata.get("asset_identifier"),
                    "discount curve is unavailable for z-spread anchoring",
                    line_index=line_index,
                )
            )
            continue
        try:
            if _instrument_requires_index_hydration(
                line.instrument
            ) and not _context_has_index_rows(context):
                raise LookupError(
                    "pricing context unavailable for floating/indexed z-spread "
                    "anchoring; index conventions and fixing observations are required"
                )
            prepared = context.prepare_instrument(
                line.instrument,
            )
            if not callable(getattr(prepared.instrument, "z_spread", None)):
                continue
            target_dirty_ccy = float(target_dirty)
            kwargs = {"discount_curve": discount_curve} if discount_curve is not None else {}
            metadata["observed_z_spread"] = float(prepared.z_spread(target_dirty_ccy, **kwargs))
        except Exception as exc:
            errors.append(
                _error(
                    "z_spread",
                    metadata.get("asset_identifier"),
                    str(exc),
                    line_index=line_index,
                )
            )
    return errors


def _instrument_requires_index_hydration(instrument: Any) -> bool:
    for attribute in ("floating_rate_index_uid", "float_leg_index_uid"):
        if getattr(instrument, attribute, None) not in (None, ""):
            return True
    return False


def _context_has_index_rows(context: Any) -> bool:
    indexes = getattr(context, "indexes", None)
    if indexes is None:
        return False
    try:
        return bool(indexes)
    except Exception:
        return False


def _position_error_rows(
    position: Any,
    *,
    stage: str,
    message: str,
    only_with_method: str | None = None,
    only_with_metadata_key: str | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        metadata = dict(getattr(line, "metadata_json", {}) or {})
        if only_with_method and not callable(getattr(line.instrument, only_with_method, None)):
            continue
        if only_with_metadata_key is not None and _is_missing(metadata.get(only_with_metadata_key)):
            continue
        rows.append(
            _error(
                stage,
                metadata.get("asset_identifier"),
                message,
                line_index=line_index,
            )
        )
    if rows:
        return rows
    return [_error(stage, None, message)]


def _build_input_row(
    row: dict[str, Any],
    *,
    assets_by_identifier: dict[str, Any],
    instruments_by_asset_uid: dict[uuid.UUID, Any],
    quotes_by_identifier: dict[str, dict[str, Any]],
    require_quote: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    identifier = str(row.get("asset_identifier") or "")
    asset = assets_by_identifier.get(identifier)
    asset_uid = _asset_uid(asset)
    instrument = instruments_by_asset_uid.get(asset_uid) if asset_uid is not None else None
    quote = quotes_by_identifier.get(identifier) or {}
    dirty_price = quote.get(VALUATION_COLUMN)
    target_notional = row.get("target_notional")

    face_value = getattr(instrument, "face_value", None) if instrument is not None else None
    units: float | None = None
    if asset is None:
        errors.append(_error("asset_resolution", identifier, "asset is missing"))
    if instrument is None:
        errors.append(_error("pricing_details", identifier, "current pricing details are missing"))
    if require_quote and (dirty_price is None or pd.isna(dirty_price)):
        errors.append(_error("valmer_quote", identifier, "latest Valmer dirty quote is missing"))
    if instrument is not None:
        if not _positive_finite(face_value):
            errors.append(
                _error("unit_sizing", identifier, "instrument face_value must be positive")
            )
        elif _finite(target_notional):
            units = float(target_notional) / float(face_value)
        else:
            errors.append(_error("unit_sizing", identifier, "target_notional must be finite"))

    input_row = {
        **row,
        "asset": asset,
        "asset_uid": asset_uid,
        "instrument": instrument,
        "instrument_type": type(instrument).__name__ if instrument is not None else None,
        "face_value": face_value,
        "observed_dirty_price": dirty_price,
        "quote_time_index": quote.get("time_index"),
        "units": units,
    }
    input_row["ready_for_valuation"] = not errors and instrument is not None and units is not None
    input_row["error_stages"] = ",".join(dict.fromkeys(error["stage"] for error in errors))
    return input_row, errors


def _line_metadata(row: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "line_id",
        "source_label",
        "portfolio_name",
        "portfolio_uid",
        "portfolio_identifier",
        "asset_identifier",
        "asset_name",
        "asset_ticker",
        "weight",
        "portfolio_value",
        "target_notional",
        "observed_dirty_price",
        "quote_time_index",
    )
    return {
        key: _jsonable(row.get(key)) for key in keys if key in row and not _is_missing(row.get(key))
    }


def _metadata_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    expanded = []
    for row in rows:
        out = dict(row)
        metadata = out.pop("metadata_json", None) or {}
        out.update(metadata)
        expanded.append(out)
    return pd.DataFrame(expanded)


def _analytics_frames(
    position: Any,
    *,
    pricing_context: Any,
    curve_handles_by_line: Mapping[int, Any] | None,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict[str, Any]]]:
    totals: dict[str, float] = defaultdict(float)
    line_rows = []
    errors: list[dict[str, Any]] = []
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        metadata = dict(getattr(line, "metadata_json", {}) or {})
        row: dict[str, Any] = {
            "line_index": line_index,
            "instrument_type": type(line.instrument).__name__,
            "asset_uid": getattr(line, "asset_uid", None),
            "units": getattr(line, "units", None),
            "analytics": {},
            "scaled_analytics": {},
            "analytics_status": "error",
            "analytics_error": None,
            "metadata_json": metadata,
        }
        try:
            prepared = pricing_context.prepare_instrument(
                line.instrument,
                curve_handles=_line_curve_handle(curve_handles_by_line, line_index),
            )
            analytics = prepared.analytics()
            if not isinstance(analytics, Mapping):
                raise TypeError(
                    f"{type(line.instrument).__name__}.analytics() must return a mapping."
                )
            scaled = {
                key: float(getattr(line, "units")) * float(value)
                for key, value in analytics.items()
                if isinstance(value, (int, float)) and math.isfinite(float(value))
            }
            for key, value in scaled.items():
                totals[key] += value
            row["analytics"] = dict(analytics)
            row["scaled_analytics"] = scaled
            row["analytics_status"] = "ready"
        except Exception as exc:
            message = str(exc)
            row["analytics_error"] = message
            errors.append(
                _error(
                    "analytics",
                    metadata.get("asset_identifier"),
                    message,
                    line_index=line_index,
                )
            )
        out = dict(row)
        metadata = out.pop("metadata_json", None) or {}
        raw = out.pop("analytics", None) or {}
        scaled = out.pop("scaled_analytics", None) or {}
        out.update(metadata)
        out.update({f"raw_{key}": value for key, value in raw.items()})
        out.update({f"scaled_{key}": value for key, value in scaled.items()})
        line_rows.append(out)
    return pd.DataFrame(line_rows), pd.DataFrame([dict(totals)]), errors


def _cashflow_frame(
    position: Any,
    *,
    pricing_context: Any,
    curve_handles_by_line: Mapping[int, Any] | None,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        metadata = dict(getattr(line, "metadata_json", {}) or {})
        try:
            prepared = pricing_context.prepare_instrument(
                line.instrument,
                curve_handles=_line_curve_handle(curve_handles_by_line, line_index),
            )
            cashflows = prepared.get_cashflows()
            if not isinstance(cashflows, Mapping):
                raise TypeError(
                    f"{type(line.instrument).__name__}.get_cashflows() must return a mapping."
                )
            for leg, leg_rows in cashflows.items():
                if not isinstance(leg_rows, list):
                    raise TypeError(
                        f"{type(line.instrument).__name__}.get_cashflows()[{leg!r}] "
                        "must return a list of row mappings."
                    )
                for row in leg_rows:
                    if not isinstance(row, Mapping):
                        raise TypeError("cashflow rows must be mappings.")
                    out = dict(row)
                    amount = out.get("amount")
                    if isinstance(amount, (int, float)):
                        out["amount"] = float(getattr(line, "units")) * float(amount)
                    out["line_index"] = line_index
                    out["instrument_type"] = type(line.instrument).__name__
                    out["asset_uid"] = getattr(line, "asset_uid", None)
                    out["units"] = getattr(line, "units", None)
                    out["leg"] = str(leg)
                    out.update(metadata)
                    rows.append(out)
        except Exception as exc:
            errors.append(
                _error(
                    "cashflows",
                    metadata.get("asset_identifier"),
                    str(exc),
                    line_index=line_index,
                )
            )
    return pd.DataFrame(rows), errors


def _source_identifiers(frame: pd.DataFrame) -> list[str]:
    if frame.empty or "asset_identifier" not in frame.columns:
        return []
    return [
        value
        for value in dict.fromkeys(frame["asset_identifier"].dropna().astype(str).str.strip())
        if value and value.lower() != "nan"
    ]


def _latest_valuation_date(frame: pd.DataFrame) -> dt.datetime | None:
    if frame.empty or "valuation_date" not in frame.columns:
        return None
    dates = pd.to_datetime(frame["valuation_date"], utc=True, errors="coerce").dropna()
    if dates.empty:
        return None
    return dates.max().to_pydatetime()


def _asset_uid(asset: Any) -> uuid.UUID | None:
    if asset is None:
        return None
    value = getattr(asset, "uid", None)
    if value in (None, ""):
        return None
    return uuid.UUID(str(value))


def _positive_finite(value: Any) -> bool:
    return _finite(value) and float(value) > 0


def _finite(value: Any) -> bool:
    if value is None or pd.isna(value):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _jsonable(value: Any) -> Any:
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _error(
    stage: str,
    asset_identifier: Any,
    message: str,
    *,
    line_index: int | None = None,
) -> dict[str, Any]:
    return {
        "stage": stage,
        "asset_identifier": None if asset_identifier in (None, "") else str(asset_identifier),
        "line_index": line_index,
        "message": message,
    }
