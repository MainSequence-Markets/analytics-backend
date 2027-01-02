"""Application curve discovery and scenario workflow."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from typing import Any

import pandas as pd
from msm_pricing.scenarios.curves import (
    CurveBumpSpec,
    CurveScenario,
    LineCurveResolution,
    prepare_resolved_curve_scenario_runtime_overrides,
)
from msm_pricing.scenarios.valuation import (
    compute_observed_z_spread_overlays,
    price_valuation_lines,
)
from msm_pricing.scenarios.valuation import (
    line_impacts as msm_line_impacts,
)
from msm_pricing.valuation import PricingValuationContext

from api.app.contracts import valuation_frames as api_valuation
from api.app.contracts.tabular_frame import TabularFrameResponse
from api.app.services.portfolio_sources.markets_portfolios import (
    snapshot,
)
from api.app.services.valuation import (
    position_sources,
    valuation_service,
    valuation_tables,
)
from api.app.transport.tabular import (
    currency,
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    hidden,
    number,
    percent,
)
from src.marketsanalytics.curve_analytics.scenarios import (
    CurveScenarioServiceResult,
    ResolvedCurve,
    curve_nodes_table,
)
from src.marketsanalytics.local_ms_markets.curve_data import (
    binding_storage_table_uid,
    discount_curve_data_interface,
    latest_discount_curve_observations,
)
from src.marketsanalytics.local_ms_markets.curve_observations import (
    build_curve_handle_from_observation,
)
from src.marketsanalytics.local_ms_markets.curve_scenarios import build_curve_scenario_handle
from src.marketsanalytics.local_ms_markets.overnight_indexes import resolve_overnight_index
from src.marketsanalytics.settings import DEFAULT_CURVE_QUOTE_SIDE

DEFAULT_CURVE_OVERRIDE_KEY = "DEFAULT"
ACTIVE_MARKET_DATA_SET_STATUS = "ACTIVE"
_SCENARIO_CACHE_LIMIT = 24
_SCENARIO_CACHE: OrderedDict[str, "CurveScenarioServiceResult"] = OrderedDict()
_SCENARIO_STATE_LOCK = threading.Lock()
_SCENARIO_IN_FLIGHT: dict[str, "_InFlightScenario"] = {}
LOGGER = logging.getLogger(__name__)

MARKET_DATA_SET_COLUMNS = [
    "set_key",
    "display_name",
    "description",
    "status",
    "uid",
]
CURVE_SEARCH_COLUMNS = [
    "curve_identifier",
    "display_name",
    "curve_type",
    "currency_code",
    "quote_side",
    "status",
    "uid",
]
PORTFOLIO_CURVE_LINK_COLUMNS = [
    "line_id",
    "portfolio_name",
    "portfolio_uid",
    "portfolio_identifier",
    "asset_identifier",
    "asset_name",
    "asset_ticker",
    "instrument_type",
    "instrument_maturity_date",
    "curve_role",
    "role_key",
    "quote_side",
    "index_uid",
    "index_identifier",
    "index_display_name",
    "curve_selection_binding_uid",
    "curve_uid",
    "curve_identifier",
    "curve_display_name",
    "curve_type",
    "currency_code",
    "market_data_set",
    "status",
    "message",
]
CURVE_UNIVERSE_COLUMNS = [
    "curve_identifier",
    "display_name",
    "selection_source",
    "status",
    "message",
    "portfolio_count",
    "instrument_count",
    "pricing_roles",
    "index_identifiers",
    "effective_curve_date",
    "curve_type",
    "currency_code",
    "curve_builder_type",
    "curve_interpolation_method",
    "curve_compounding",
    "market_data_set",
]


class _StageMetadata:
    def __init__(self, metadata: Mapping[str, Any] | None = None) -> None:
        self.metadata = dict(metadata or {})

    def update(self, **metadata: Any) -> None:
        self.metadata.update({key: value for key, value in metadata.items() if value is not None})


class _PrepareTrace:
    def __init__(self, *, workflow: str, request_hash: str) -> None:
        self.workflow = workflow
        self.request_hash = request_hash
        self.started_at = time.perf_counter()
        self.records: list[dict[str, Any]] = []

    def stage(self, name: str, **metadata: Any) -> "_PrepareStage":
        return _PrepareStage(self, name, metadata)

    def record_stage(
        self,
        name: str,
        *,
        elapsed_ms: float,
        status: str = "ok",
        **metadata: Any,
    ) -> None:
        fields = {
            "workflow": self.workflow,
            "request_hash": self.request_hash,
            "stage": name,
            "status": status,
            "elapsed_ms": round(float(elapsed_ms), 3),
            **{key: value for key, value in metadata.items() if value is not None},
        }
        self.records.append(fields)
        LOGGER.info("portfolio_curve_scenario_timing %s", _log_fields(fields))

    def finish(self, *, status: str = "ok", **metadata: Any) -> None:
        elapsed_ms = (time.perf_counter() - self.started_at) * 1000
        self.record_stage("total", elapsed_ms=elapsed_ms, status=status, **metadata)


class _PrepareStage:
    def __init__(
        self,
        trace: _PrepareTrace,
        name: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.trace = trace
        self.name = name
        self.metadata = _StageMetadata(metadata)
        self.started_at = 0.0

    def __enter__(self) -> _StageMetadata:
        self.started_at = time.perf_counter()
        return self.metadata

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, _tb: Any
    ) -> bool:
        elapsed_ms = (time.perf_counter() - self.started_at) * 1000
        if exc_type is not None:
            self.metadata.update(error_type=exc_type.__name__)
        self.trace.record_stage(
            self.name,
            elapsed_ms=elapsed_ms,
            status="error" if exc_type is not None else "ok",
            **self.metadata.metadata,
        )
        return False


@contextmanager
def _timed_stage(
    trace: _PrepareTrace | None,
    name: str,
    **metadata: Any,
):
    if trace is None:
        yield _StageMetadata(metadata)
        return
    with trace.stage(name, **metadata) as stage:
        yield stage


def _log_fields(fields: Mapping[str, Any]) -> str:
    return " ".join(
        f"{key}={_log_value(value)}" for key, value in fields.items() if value is not None
    )


def _log_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(item) for item in value)
    text = str(value)
    if any(char.isspace() for char in text):
        return json.dumps(text)
    return text


def _frame_len(frame: pd.DataFrame | None) -> int:
    return int(len(frame)) if frame is not None else 0


def _frame_nunique(frame: pd.DataFrame | None, column: str) -> int:
    if frame is None or frame.empty or column not in frame.columns:
        return 0
    return int(frame[column].dropna().astype(str).nunique())


@dataclass
class _InFlightScenario:
    event: threading.Event = dataclass_field(default_factory=threading.Event)
    result: CurveScenarioServiceResult | None = None
    exception: BaseException | None = None


@dataclass
class _PreparedCurveScenario:
    result: CurveScenarioServiceResult
    scenario_label: str
    scenario: CurveScenario | None = None
    position: Any | None = None
    pricing_context: Any | None = None
    line_curves: dict[int, list[LineCurveResolution]] = dataclass_field(default_factory=dict)
    requirements: pd.DataFrame = dataclass_field(default_factory=pd.DataFrame)
    resolved_by_key: dict[str, ResolvedCurve] = dataclass_field(default_factory=dict)
    primary_by_line: dict[int, ResolvedCurve] = dataclass_field(default_factory=dict)


class _CurveScenarioPricingValuationContext(PricingValuationContext):
    """Prepare curve scenarios without treating benchmark selectors as fixing indexes.

    ``benchmark_rate_index_uid`` selects the ``z_spread_base`` curve.  It does not
    drive a floating coupon, so requiring historical fixings for that relationship
    makes one missing benchmark fixing abort every otherwise-priceable fixed-rate
    line. Projection/forwarding relationships still hydrate fixings and QuantLib
    indexes normally.
    """

    def _prepare_resolution_caches(self) -> None:
        requirements = self.spec.requirements
        if not requirements or self.market_data_set_uid is None:
            return

        self._prepare_market_data_bindings()
        self._prepare_indexes(requirements)
        self._prepare_index_conventions(requirements)
        self._prepare_curve_bindings(requirements)
        curve_uids = {binding.curve_uid for binding in self.curve_bindings.values()}
        self._prepare_curves(curve_uids)
        self._prepare_curve_building_details(curve_uids)
        self._prepare_curve_observations(curve_uids)

        fixing_requirements = tuple(
            requirement
            for requirement in requirements
            if requirement.role_key in {"projection", "forwarding"}
        )
        if fixing_requirements:
            self._prepare_fixing_observations(fixing_requirements)

        self._prepare_curve_handles(curve_uids)
        if fixing_requirements:
            self._prepare_quantlib_indexes(fixing_requirements)

    def _prepare_curve_handles(self, curve_uids: set[uuid.UUID]) -> None:
        for curve_uid in sorted(curve_uids, key=str):
            self.curve_handles[curve_uid] = build_curve_handle_from_observation(
                curve=self.curves[curve_uid],
                building_details=self.curve_building_details[curve_uid],
                observation=self.curve_observations[curve_uid],
                effective_curve_date=self.curve_observation_dates[curve_uid],
                overnight_index_resolver=resolve_overnight_index,
            )

    def _prepare_curve_observations(self, curve_uids: set[uuid.UUID]) -> None:
        """Hydrate curves through the runtime-attached time-index storage contract.

        ``MSDataInterface`` normally rebuilds a ``TimeIndexTableRef`` from the catalog UID. That
        reconstruction only retains the base MetaTable contract, while the optimized discount
        curve query requires the already-attached ``TimeIndexMetaTable``. Shock Studio owns a shared
        runtime, so reuse its attached storage rather than performing another catalog lookup.
        """

        from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

        identifiers_to_uids = {
            self.curves[curve_uid].unique_identifier: curve_uid
            for curve_uid in sorted(curve_uids, key=lambda uid: self.curves[uid].unique_identifier)
        }
        source_binding = self.get_market_data_binding(PRICING_CONCEPT_DISCOUNT_CURVES)
        interface = discount_curve_data_interface(source_binding)
        observations = interface.get_historical_discount_curve_observations(
            tuple(identifiers_to_uids),
            self.valuation_date,
        )
        for identifier, (observation, effective_date) in observations.items():
            curve_uid = identifiers_to_uids[identifier]
            self.curve_observations[curve_uid] = observation
            self.curve_observation_dates[curve_uid] = effective_date

        missing = sorted(set(identifiers_to_uids).difference(observations))
        if missing:
            raise LookupError(
                "PricingValuationContext could not resolve curve observations: "
                + ", ".join(missing)
            )


def _scenario_cache_size() -> int:
    with _SCENARIO_STATE_LOCK:
        return len(_SCENARIO_CACHE)


def _scenario_inflight_size() -> int:
    with _SCENARIO_STATE_LOCK:
        return len(_SCENARIO_IN_FLIGHT)


def _scenario_cache_get(
    request_hash: str,
    *,
    use_cache: bool,
) -> CurveScenarioServiceResult | None:
    if not use_cache:
        return None
    with _SCENARIO_STATE_LOCK:
        cached = _SCENARIO_CACHE.pop(request_hash, None)
        if cached is not None:
            _SCENARIO_CACHE[request_hash] = cached
        return cached


def _claim_scenario_inflight(
    request_hash: str,
    *,
    use_cache: bool,
) -> tuple[_InFlightScenario | None, bool]:
    if not use_cache:
        return None, True
    with _SCENARIO_STATE_LOCK:
        existing = _SCENARIO_IN_FLIGHT.get(request_hash)
        if existing is not None:
            return existing, False
        entry = _InFlightScenario()
        _SCENARIO_IN_FLIGHT[request_hash] = entry
        return entry, True


def _complete_scenario_inflight(
    request_hash: str,
    entry: _InFlightScenario | None,
    *,
    result: CurveScenarioServiceResult | None = None,
    exception: BaseException | None = None,
) -> None:
    if entry is None:
        return
    with _SCENARIO_STATE_LOCK:
        entry.result = result
        entry.exception = exception
        if _SCENARIO_IN_FLIGHT.get(request_hash) is entry:
            _SCENARIO_IN_FLIGHT.pop(request_hash, None)
        entry.event.set()


def _wait_for_scenario_inflight(entry: _InFlightScenario) -> CurveScenarioServiceResult:
    entry.event.wait()
    if entry.exception is not None:
        raise entry.exception
    if entry.result is None:
        raise RuntimeError("in-flight curve scenario finished without a result")
    return entry.result


def prepare_curve_scenario(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    portfolio_notional: float | Mapping[str, float] = 1_000_000.0,
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
    market_data_set: str | None = None,
    scenario_name: str | None = None,
    curve_bumps: Mapping[str, Any] | None = None,
    curve_overrides: Mapping[str, str] | None = None,
    additional_curve_identifiers: Sequence[str] = (),
    include_curve_nodes: bool = True,
    include_par_curve: bool = True,
    use_latest_curve_observation: bool = False,
    carry_days: int = 365,
    curve_uid: str | None = None,
    include_valuation_inputs: bool = False,
    parallel_bp: float = 0.0,
    key_rate_bp: Mapping[int, float] | None = None,
    use_cache: bool = True,
) -> CurveScenarioServiceResult:
    """Resolve valuation inputs and curves without running the pricing loop."""

    valuation_dt = _to_utc_datetime(valuation_date) or dt.datetime.now(dt.UTC)
    market_data_set_key = str(market_data_set or "default")
    request_payload = _curve_scenario_request_payload(
        workflow="prepare",
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        portfolio_notional=portfolio_notional,
        valuation_dt=valuation_dt,
        market_data_set_key=market_data_set_key,
        scenario_name=scenario_name,
        curve_bumps=curve_bumps,
        curve_overrides=curve_overrides,
        additional_curve_identifiers=additional_curve_identifiers,
        include_curve_nodes=include_curve_nodes,
        include_par_curve=include_par_curve,
        use_latest_curve_observation=use_latest_curve_observation,
        carry_days=carry_days,
        curve_uid=curve_uid,
        include_valuation_inputs=include_valuation_inputs,
    )
    request_hash = _request_hash(request_payload)
    trace = _PrepareTrace(workflow="prepare", request_hash=request_hash)
    try:
        cached_result: CurveScenarioServiceResult | None = None
        with trace.stage(
            "cache_lookup",
            use_cache=use_cache,
            cache_size=_scenario_cache_size(),
            in_flight_size=_scenario_inflight_size(),
        ) as stage:
            cached_result = _scenario_cache_get(request_hash, use_cache=use_cache)
            stage.update(
                cache_hit=cached_result is not None,
                cache_size=_scenario_cache_size(),
            )

        if cached_result is not None:
            trace.finish(
                cache_hit=True,
                cache_size=_scenario_cache_size(),
                source_rows=_frame_len(cached_result.source_frame),
                curve_count=_frame_nunique(cached_result.curve_universe, "curve_identifier"),
                error_count=len(cached_result.errors),
            )
            return cached_result

        with trace.stage(
            "inflight_claim",
            use_cache=use_cache,
            in_flight_size=_scenario_inflight_size(),
        ) as stage:
            in_flight_entry, owns_in_flight = _claim_scenario_inflight(
                request_hash,
                use_cache=use_cache,
            )
            stage.update(
                in_flight_owner=owns_in_flight,
                in_flight_waiter=not owns_in_flight,
                in_flight_size=_scenario_inflight_size(),
            )

        if not owns_in_flight:
            if in_flight_entry is None:
                raise RuntimeError("missing in-flight curve scenario entry")
            with trace.stage(
                "inflight_wait",
                in_flight_size=_scenario_inflight_size(),
            ) as stage:
                result = _wait_for_scenario_inflight(in_flight_entry)
                stage.update(
                    source_rows=_frame_len(result.source_frame),
                    requirement_rows=_frame_len(result.curve_requirements),
                    curve_count=_frame_nunique(result.curve_universe, "curve_identifier"),
                    error_count=len(result.errors),
                )
            trace.finish(
                cache_hit=False,
                in_flight_wait=True,
                cache_size=_scenario_cache_size(),
                source_rows=_frame_len(result.source_frame),
                valuation_input_rows=_frame_len(result.valuation_inputs),
                requirement_rows=_frame_len(result.curve_requirements),
                curve_count=_frame_nunique(result.curve_universe, "curve_identifier"),
                error_count=len(result.errors),
            )
            return result

        try:
            prepared = _prepare_curve_scenario_context(
                request_hash=request_hash,
                group_uids=group_uids,
                portfolio_uids=portfolio_uids,
                portfolio_notional=portfolio_notional,
                valuation_dt=valuation_dt,
                market_data_set_key=market_data_set_key,
                scenario_name=scenario_name,
                curve_bumps=curve_bumps,
                curve_overrides=curve_overrides,
                additional_curve_identifiers=additional_curve_identifiers,
                include_curve_nodes=include_curve_nodes,
                include_par_curve=include_par_curve,
                use_latest_curve_observation=use_latest_curve_observation,
                include_valuation_inputs=include_valuation_inputs,
                curve_uid=curve_uid,
                parallel_bp=parallel_bp,
                key_rate_bp=key_rate_bp,
                trace=trace,
            )
            result = _finalize_result(prepared.result, use_cache=use_cache)
        except Exception as exc:
            _complete_scenario_inflight(
                request_hash,
                in_flight_entry,
                exception=exc,
            )
            raise
        _complete_scenario_inflight(request_hash, in_flight_entry, result=result)
        trace.finish(
            cache_hit=False,
            in_flight_wait=False,
            cache_size=_scenario_cache_size(),
            source_rows=_frame_len(result.source_frame),
            valuation_input_rows=_frame_len(result.valuation_inputs),
            requirement_rows=_frame_len(result.curve_requirements),
            curve_count=_frame_nunique(result.curve_universe, "curve_identifier"),
            error_count=len(result.errors),
        )
        return result
    except Exception as exc:
        trace.finish(
            status="error",
            cache_hit=False,
            error_type=type(exc).__name__,
        )
        raise


def run_curve_scenario(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    portfolio_notional: float | Mapping[str, float] = 1_000_000.0,
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
    market_data_set: str | None = None,
    scenario_name: str | None = None,
    curve_bumps: Mapping[str, Any] | None = None,
    curve_overrides: Mapping[str, str] | None = None,
    additional_curve_identifiers: Sequence[str] = (),
    include_curve_nodes: bool = True,
    include_par_curve: bool = True,
    use_latest_curve_observation: bool = False,
    carry_days: int = 365,
    curve_uid: str | None = None,
    parallel_bp: float = 0.0,
    key_rate_bp: Mapping[int, float] | None = None,
    use_cache: bool = True,
) -> CurveScenarioServiceResult:
    """Build and price a curve-keyed scenario once."""

    valuation_dt = _to_utc_datetime(valuation_date) or dt.datetime.now(dt.UTC)
    market_data_set_key = str(market_data_set or "default")
    request_payload = _curve_scenario_request_payload(
        workflow="run",
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        portfolio_notional=portfolio_notional,
        valuation_dt=valuation_dt,
        market_data_set_key=market_data_set_key,
        scenario_name=scenario_name,
        curve_bumps=curve_bumps,
        curve_overrides=curve_overrides,
        additional_curve_identifiers=additional_curve_identifiers,
        include_curve_nodes=include_curve_nodes,
        include_par_curve=include_par_curve,
        use_latest_curve_observation=use_latest_curve_observation,
        carry_days=carry_days,
        curve_uid=curve_uid,
        include_valuation_inputs=True,
    )
    request_hash = _request_hash(request_payload)
    cached = _scenario_cache_get(request_hash, use_cache=use_cache)
    if cached is not None:
        return cached

    in_flight_entry, owns_in_flight = _claim_scenario_inflight(
        request_hash,
        use_cache=use_cache,
    )
    if not owns_in_flight:
        if in_flight_entry is None:
            raise RuntimeError("missing in-flight curve scenario entry")
        return _wait_for_scenario_inflight(in_flight_entry)

    try:
        prepared = _prepare_curve_scenario_context(
            request_hash=request_hash,
            group_uids=group_uids,
            portfolio_uids=portfolio_uids,
            portfolio_notional=portfolio_notional,
            valuation_dt=valuation_dt,
            market_data_set_key=market_data_set_key,
            scenario_name=scenario_name,
            curve_bumps=curve_bumps,
            curve_overrides=curve_overrides,
            additional_curve_identifiers=additional_curve_identifiers,
            include_curve_nodes=include_curve_nodes,
            include_par_curve=include_par_curve,
            use_latest_curve_observation=use_latest_curve_observation,
            include_valuation_inputs=True,
            curve_uid=curve_uid,
            parallel_bp=parallel_bp,
            key_rate_bp=key_rate_bp,
        )
        result = prepared.result
        errors = result.errors
        if (
            prepared.position is None
            or prepared.scenario is None
            or prepared.pricing_context is None
        ):
            result = _finalize_result(result, use_cache=use_cache)
            _complete_scenario_inflight(request_hash, in_flight_entry, result=result)
            return result

        z_spread_overlays = compute_observed_z_spread_overlays(
            prepared.position,
            context=prepared.pricing_context,
            discount_curves_by_line=z_spread_base_handles_by_line(prepared.line_curves),
            strict=False,
        )
        for overlay in z_spread_overlays:
            if overlay.status == "computed" and overlay.z_spread_decimal is not None:
                prepared.position.lines[overlay.line_index].metadata_json["observed_z_spread"] = (
                    float(overlay.z_spread_decimal)
                )
        errors.extend(
            valuation_tables.diagnostics_to_errors(
                [overlay for overlay in z_spread_overlays if overlay.status != "computed"],
                default_stage="z_spread",
            )
        )

        runtime_overrides = prepare_resolved_curve_scenario_runtime_overrides(
            prepared.position,
            prepared.scenario,
            line_curve_resolutions=prepared.line_curves,
            strict=False,
        )
        errors.extend(
            valuation_tables.diagnostics_to_errors(
                runtime_overrides.errors,
                default_stage="curve_scenario",
            )
        )

        base_run = price_valuation_lines(
            prepared.position,
            context=prepared.pricing_context,
            curve_handles_by_line=runtime_overrides.base_curve_handles_by_line,
            scenario_name="base",
            strict=False,
        )
        scenario_run = price_valuation_lines(
            prepared.position,
            context=prepared.pricing_context,
            curve_handles_by_line=runtime_overrides.scenario_curve_handles_by_line,
            scenario_name=prepared.scenario_label,
            strict=False,
        )
        errors.extend(
            valuation_tables.diagnostics_to_errors(
                base_run.diagnostics,
                default_stage="price",
            )
        )
        errors.extend(
            valuation_tables.diagnostics_to_errors(
                scenario_run.diagnostics,
                default_stage="scenario_price",
            )
        )

        result.total_base_price = base_run.total_market_value
        result.total_scenario_price = scenario_run.total_market_value
        result.price_breakdown = _drop_backend_objects(
            valuation_tables.price_records_frame(base_run.line_prices)
        )
        result.scenario_price_breakdown = _drop_backend_objects(
            valuation_tables.price_records_frame(scenario_run.line_prices)
        )
        result.line_impacts = enrich_line_impacts(
            valuation_tables.line_impacts_frame(
                msm_line_impacts(
                    base_run,
                    scenario_run,
                    scenario_name=prepared.scenario_label,
                )
            ),
            prepared.requirements,
        )
        result.portfolio_impacts = portfolio_impact_summary(
            result.line_impacts,
            scenario_name=prepared.scenario_label,
        )
        result.analytics_lines = _drop_backend_objects(
            valuation_tables.analytics_records_frame(base_run.line_analytics)
        )
        result.analytics_totals = api_valuation._totals_long(
            pd.DataFrame([valuation_tables.analytics_totals(base_run.line_analytics)])
        )
        result.cashflows = _drop_backend_objects(
            valuation_tables.cashflow_records_frame(base_run.cashflows)
        )
        result.carry_impacts = carry_impacts_table(
            valuation_tables.cashflow_records_frame(base_run.cashflows),
            valuation_tables.cashflow_records_frame(scenario_run.cashflows),
            valuation_date=valuation_dt,
            carry_days=int(carry_days),
            scenario_name=prepared.scenario_label,
        )
        result = _finalize_result(result, use_cache=use_cache)
    except Exception as exc:
        _complete_scenario_inflight(
            request_hash,
            in_flight_entry,
            exception=exc,
        )
        raise
    _complete_scenario_inflight(request_hash, in_flight_entry, result=result)
    return result


def market_data_sets_table(
    *,
    include_inactive: bool = False,
    limit: int = 500,
) -> pd.DataFrame:
    """Return pricing market-data sets available to curve workflows.

    ``PricingMarketDataSet.filter`` runs on the Markets API, or on the attached runtime
    inside the curve-scenario routes (ms-markets ADR 0047).
    """

    from msm_pricing.api.market_data_bindings import PricingMarketDataSet

    filters = {} if include_inactive else {"status": ACTIVE_MARKET_DATA_SET_STATUS}
    rows = PricingMarketDataSet.filter(limit=int(limit), **filters)
    records = [
        {
            "set_key": str(getattr(row, "set_key", "") or ""),
            "display_name": str(getattr(row, "display_name", "") or ""),
            "description": getattr(row, "description", None),
            "status": str(getattr(row, "status", "") or ""),
            "uid": str(getattr(row, "uid", "") or ""),
        }
        for row in rows
    ]
    frame = _with_columns(pd.DataFrame(records), MARKET_DATA_SET_COLUMNS)
    if frame.empty:
        return frame[MARKET_DATA_SET_COLUMNS]
    frame["_default_rank"] = frame["set_key"].map(
        lambda value: 0 if str(value).strip() == "default" else 1
    )
    return (
        frame.sort_values(["_default_rank", "set_key"])
        .drop(columns=["_default_rank"])
        .reset_index(drop=True)[MARKET_DATA_SET_COLUMNS]
    )


def market_data_sets_frame(
    *,
    include_inactive: bool = False,
) -> TabularFrameResponse:
    """Return active pricing market-data sets as a Command Center tabular frame."""

    return dataframe_to_tabular_frame(
        market_data_sets_table(include_inactive=include_inactive),
        frame_id="portfolio_analytics.market_data_sets",
        operation_id="pricingMarketDataSetsFrame",
        field_specs=[
            field("set_key", "string", label="Set Key"),
            field("display_name", "string", label="Display Name"),
            field("description", "string", label="Description"),
            field("status", "string", label="Status"),
            field("uid", "string", label="UID"),
        ],
        visual_specs={"uid": hidden()},
    )


def curves_search_frame(*, query: str = "", limit: int = 25) -> TabularFrameResponse:
    """Return active pricing curves for the Shock Studio supplemental selector.

    ``Curve.list`` runs on the Markets API, which returns its page as JSON; each result is
    validated back into a ``Curve`` row.
    """

    from msm_pricing.api.curves import Curve

    payload = Curve.list(
        limit=int(limit),
        search=str(query).strip() or None,
        status=ACTIVE_MARKET_DATA_SET_STATUS,
    )
    curves = [
        row if isinstance(row, Curve) else Curve.model_validate(row)
        for row in payload["results"]
    ]
    records = [
        {
            "curve_identifier": str(row.unique_identifier),
            "display_name": str(row.display_name or row.unique_identifier),
            "curve_type": str(row.curve_type),
            "currency_code": row.currency_code,
            "quote_side": row.quote_side,
            "status": str(row.status),
            "uid": str(row.uid),
        }
        for row in curves
    ]
    frame = _with_columns(pd.DataFrame(records), CURVE_SEARCH_COLUMNS)
    return dataframe_to_tabular_frame(
        frame[CURVE_SEARCH_COLUMNS],
        frame_id="portfolio_analytics.pricing_curves",
        operation_id="pricingCurvesSearchFrame",
        field_specs=[
            field("curve_identifier", "string", label="Curve Identifier"),
            field("display_name", "string", label="Curve"),
            field("curve_type", "string", label="Type"),
            field("currency_code", "string", label="Currency"),
            field("quote_side", "string", label="Quote Side"),
            field("status", "string", label="Status"),
            field("uid", "string", label="UID"),
        ],
        visual_specs={"uid": hidden()},
    )


def portfolio_curve_links_table(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    portfolio_notional: float | Mapping[str, float] = 1_000_000.0,
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
    market_data_set: str | None = None,
) -> pd.DataFrame:
    """Discover portfolio-instrument curve selections without loading curve observations.

    Shock Studio needs the configured curve universe before it needs QuantLib handles or
    persisted curve nodes.  This path stops at the canonical
    ``PricingMarketDataSetCurveBinding`` relationship, allowing the browser to show the
    portfolio-linked configuration first and fetch observations only for those curves.
    """

    from msm.api.indices import Index
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetCurveBinding,
        curve_binding_key,
    )

    valuation_dt = _to_utc_datetime(valuation_date) or dt.datetime.now(dt.UTC)
    market_data_set_key = str(market_data_set or "default")
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_end=valuation_dt,
        include_portfolio_values=False,
        include_maturity_quotes=False,
    )
    source_frame, source_errors = position_sources.portfolio_weight_position_source(
        selection.weights,
        portfolio_value=portfolio_notional,
        valuation_date=valuation_dt,
    )
    if source_frame.empty:
        return _with_columns(pd.DataFrame(), PORTFOLIO_CURVE_LINK_COLUMNS)[
            PORTFOLIO_CURVE_LINK_COLUMNS
        ]

    bundle = valuation_service.build_position_inputs(source_frame)
    errors_by_asset: dict[str, list[str]] = {}
    for error in [*source_errors, *bundle.errors]:
        identifier = str(error.get("asset_identifier") or "").strip()
        message = str(error.get("message") or "").strip()
        if identifier and message:
            errors_by_asset.setdefault(identifier, []).append(message)

    requirements: list[dict[str, Any]] = []
    binding_keys: set[str] = set()
    index_uids: set[str] = set()
    for row in bundle.input_frame.to_dict(orient="records"):
        instrument = row.get("instrument")
        asset_identifier = str(row.get("asset_identifier") or "").strip()
        base = {
            key: row.get(key)
            for key in (
                "line_id",
                "portfolio_name",
                "portfolio_uid",
                "portfolio_identifier",
                "asset_identifier",
                "asset_name",
                "asset_ticker",
            )
        }
        base["instrument_type"] = type(instrument).__name__ if instrument is not None else None
        base["instrument_maturity_date"] = _portfolio_link_instrument_maturity_date(instrument)
        if instrument is None:
            requirements.append(
                {
                    **base,
                    "market_data_set": market_data_set_key,
                    "status": "error",
                    "message": "; ".join(dict.fromkeys(errors_by_asset.get(asset_identifier, [])))
                    or "current pricing details are missing",
                }
            )
            continue

        instrument_requirements = _line_index_requirements(instrument)
        if not instrument_requirements:
            requirements.append(
                {
                    **base,
                    "market_data_set": market_data_set_key,
                    "status": "not_required",
                    "message": "instrument has no current index-scoped curve relationship",
                }
            )
            continue

        for curve_role, index_uid in instrument_requirements:
            role_key = _curve_role_key(curve_role)
            binding_key = curve_binding_key(
                role_key=role_key,
                selector_type="index",
                selector_key=index_uid,
                quote_side=DEFAULT_CURVE_QUOTE_SIDE,
            )
            binding_keys.add(binding_key)
            index_uids.add(index_uid)
            requirements.append(
                {
                    **base,
                    "curve_role": curve_role,
                    "role_key": role_key,
                    "quote_side": DEFAULT_CURVE_QUOTE_SIDE,
                    "index_uid": index_uid,
                    "_binding_key": binding_key,
                    "market_data_set": market_data_set_key,
                }
            )

    market_data_set_uid = PricingMarketDataSet.resolve_uid(market_data_set_key)
    bindings = PricingMarketDataSetCurveBinding.filter_by_binding_keys(
        market_data_set_uid=market_data_set_uid,
        binding_keys=binding_keys,
        status=ACTIVE_MARKET_DATA_SET_STATUS,
    )
    bindings_by_key = {str(binding.binding_key): binding for binding in bindings}
    curve_uids = {binding.curve_uid for binding in bindings}
    curves_by_uid = {str(curve.uid): curve for curve in Curve.filter_by_uids(curve_uids)}
    indexes_by_uid = {str(index.uid): index for index in Index.filter_by_uids(index_uids)}

    rows: list[dict[str, Any]] = []
    for requirement in requirements:
        binding_key = str(requirement.pop("_binding_key", "") or "")
        index_uid = str(requirement.get("index_uid") or "")
        index = indexes_by_uid.get(index_uid)
        binding = bindings_by_key.get(binding_key)
        curve = curves_by_uid.get(str(binding.curve_uid)) if binding is not None else None
        if index is not None:
            requirement["index_identifier"] = str(index.unique_identifier)
            requirement["index_display_name"] = str(index.display_name or index.unique_identifier)
        if binding is None and binding_key:
            requirement.update(
                status="error",
                message=(
                    "no active pricing curve binding for this instrument role, index, "
                    "market data set, and quote side"
                ),
            )
        elif curve is None and binding is not None:
            requirement.update(
                curve_selection_binding_uid=str(binding.uid),
                curve_uid=str(binding.curve_uid),
                status="error",
                message="the pricing curve binding points to a missing curve registry row",
            )
        elif curve is not None and binding is not None:
            requirement.update(
                curve_selection_binding_uid=str(binding.uid),
                curve_uid=str(curve.uid),
                curve_identifier=str(curve.unique_identifier),
                curve_display_name=str(curve.display_name or curve.unique_identifier),
                curve_type=str(curve.curve_type),
                currency_code=curve.currency_code,
                status="ready",
                message="portfolio instrument curve selection",
            )
        rows.append(requirement)

    return _with_columns(pd.DataFrame(rows), PORTFOLIO_CURVE_LINK_COLUMNS)[
        PORTFOLIO_CURVE_LINK_COLUMNS
    ]


def portfolio_curve_links_frame(**kwargs: Any) -> TabularFrameResponse:
    frame = portfolio_curve_links_table(**kwargs)
    return dataframe_to_tabular_frame(
        frame,
        frame_id="portfolio_analytics.portfolio_curve_links",
        operation_id="portfolioCurveLinksFrame",
        field_specs=[
            field("portfolio_name", "string", label="Portfolio"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("instrument_type", "string", label="Instrument Type"),
            field(
                "instrument_maturity_date",
                "datetime",
                label="Instrument Maturity",
            ),
            field("role_key", "string", label="Pricing Role"),
            field("index_identifier", "string", label="Index"),
            field("curve_identifier", "string", label="Linked Curve"),
            field("curve_display_name", "string", label="Curve"),
            field("curve_type", "string", label="Curve Type"),
            field("currency_code", "string", label="Currency"),
            field("market_data_set", "string", label="Market Data Set"),
            field("status", "string", label="Status"),
            field("message", "string", label="Message"),
        ],
        visual_specs={
            "line_id": hidden(),
            "portfolio_uid": hidden(),
            "curve_selection_binding_uid": hidden(),
            "curve_uid": hidden(),
            "index_uid": hidden(),
            "instrument_maturity_date": datetime_visual(),
        },
    )


def _portfolio_link_instrument_maturity_date(instrument: Any) -> dt.datetime | None:
    if instrument is None:
        return None
    payload: Mapping[str, Any] = {}
    model_dump = getattr(instrument, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump(mode="python")
        except TypeError:
            dumped = model_dump()
        if isinstance(dumped, Mapping):
            payload = dumped
    for name in ("maturity_date", "fecha_vencimiento", "termination_date", "end_date"):
        value = payload.get(name, getattr(instrument, name, None))
        maturity = _to_utc_datetime(value)
        if maturity is not None:
            return maturity
    return None


def validate_market_data_set_key(market_data_set: str | None) -> str:
    """Validate that a scenario uses an active backend-owned market data set key."""

    key = str(market_data_set or "default").strip()
    if not key:
        raise ValueError("Market data set is required.")
    frame = market_data_sets_table(include_inactive=False)
    available = [
        str(value).strip()
        for value in frame.get("set_key", pd.Series(dtype=str)).tolist()
        if str(value).strip()
    ]
    if key not in available:
        options = ", ".join(available) if available else "no active market data sets"
        raise ValueError(
            f"Market data set {key!r} is not active or available. Pick one of: {options}."
        )
    return key


def _prepare_curve_scenario_context(
    *,
    request_hash: str,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None,
    portfolio_notional: float | Mapping[str, float],
    valuation_dt: dt.datetime,
    market_data_set_key: str,
    scenario_name: str | None,
    curve_bumps: Mapping[str, Any] | None,
    curve_overrides: Mapping[str, str] | None,
    additional_curve_identifiers: Sequence[str],
    include_curve_nodes: bool,
    include_par_curve: bool,
    use_latest_curve_observation: bool,
    include_valuation_inputs: bool,
    curve_uid: str | None,
    parallel_bp: float,
    key_rate_bp: Mapping[int, float] | None,
    trace: _PrepareTrace | None = None,
) -> _PreparedCurveScenario:
    result = CurveScenarioServiceResult(request_hash=request_hash)
    errors = result.errors
    scenario_label = scenario_name or _scenario_name(curve_bumps)
    if float(parallel_bp or 0.0) != 0.0 or key_rate_bp:
        errors.append(
            _error(
                "curve_bump",
                "Top-level parallel_bp/key_rate_bp are deprecated and ignored. "
                "Curve scenario bumps must be supplied in curve_bumps keyed by "
                "Curve.unique_identifier.",
            )
        )
    overrides = {str(key): str(value) for key, value in (curve_overrides or {}).items()}
    if curve_uid:
        overrides[DEFAULT_CURVE_OVERRIDE_KEY] = str(curve_uid)
        errors.append(
            _error(
                "curve_override",
                "Deprecated single curve_uid override was provided. It is applied only "
                "when no index-specific override is present.",
                severity="warning",
            )
        )
    prepared = _PreparedCurveScenario(result=result, scenario_label=scenario_label)

    def finish_with_supplemental_curves() -> _PreparedCurveScenario:
        if not additional_curve_identifiers:
            return prepared
        return _prepare_supplemental_only_curve_context(
            prepared,
            valuation_dt=valuation_dt,
            market_data_set_key=market_data_set_key,
            scenario_name=scenario_label,
            curve_bumps=curve_bumps,
            additional_curve_identifiers=additional_curve_identifiers,
            include_curve_nodes=include_curve_nodes,
            include_par_curve=include_par_curve,
            use_latest_curve_observation=use_latest_curve_observation,
            trace=trace,
        )

    # A construction-node preview is a valid curve workflow on its own. Do not
    # force portfolio selection, asset resolution, and pricing-context work when
    # the caller requested only supplemental registry curves. The full scenario
    # path still supplies group/portfolio identifiers and resolves valuation lines.
    if not group_uids and not portfolio_uids:
        return finish_with_supplemental_curves()

    with _timed_stage(
        trace,
        "selection_snapshot",
        requested_groups=len(group_uids),
        requested_portfolios=len(portfolio_uids or ()),
    ) as stage:
        selection = snapshot.build_selection_snapshot(
            group_uids=group_uids,
            portfolio_uids=portfolio_uids,
            value_end=valuation_dt,
            include_portfolio_values=False,
            include_maturity_quotes=False,
        )
        stage.update(
            selected_groups=_frame_len(selection.groups),
            selected_portfolios=_frame_len(selection.portfolios),
            weight_rows=_frame_len(selection.weights),
            selection_errors=len(selection.errors),
        )
    errors.extend(selection.errors)

    with _timed_stage(
        trace,
        "position_source",
        weight_rows=_frame_len(selection.weights),
    ) as stage:
        source_frame, source_errors = position_sources.portfolio_weight_position_source(
            selection.weights,
            portfolio_value=portfolio_notional,
            valuation_date=valuation_dt,
        )
        stage.update(
            source_rows=_frame_len(source_frame),
            source_errors=len(source_errors),
        )
    result.source_frame = source_frame
    errors.extend(source_errors)
    if source_frame.empty:
        errors.append(
            _error(
                "position_source",
                "selected portfolios did not return latest weight rows",
            )
        )
        return finish_with_supplemental_curves()

    try:
        with _timed_stage(
            trace,
            "valuation_inputs" if include_valuation_inputs else "position_inputs",
            source_rows=_frame_len(source_frame),
            include_valuation_inputs=include_valuation_inputs,
        ) as stage:
            if include_valuation_inputs:
                bundle = valuation_service.build_valuation_inputs(
                    source_frame,
                    as_of=valuation_dt,
                    stage_recorder=trace.record_stage if trace is not None else None,
                )
            else:
                bundle = valuation_service.build_position_inputs(
                    source_frame,
                    stage_recorder=trace.record_stage if trace is not None else None,
                )
            stage.update(
                input_rows=_frame_len(bundle.input_frame),
                assets=len(bundle.assets_by_identifier),
                instruments=len(bundle.instruments_by_asset_uid),
                quotes=len(bundle.quotes_by_identifier),
                valuation_input_errors=len(bundle.errors),
            )
    except Exception as exc:
        errors.append(_error("valuation_inputs", str(exc)))
        return finish_with_supplemental_curves()

    errors.extend(bundle.errors)
    if include_valuation_inputs:
        result.valuation_inputs = _drop_backend_objects(bundle.input_frame)

    try:
        with _timed_stage(
            trace,
            "valuation_position",
            input_rows=_frame_len(bundle.input_frame),
        ) as stage:
            position = valuation_service.build_valuation_position(
                bundle,
                market_data_set=market_data_set_key,
            )
            stage.update(position_lines=len(getattr(position, "lines", []) or ()))
    except Exception as exc:
        errors.append(_error("valuation_position", str(exc)))
        return finish_with_supplemental_curves()

    try:
        with _timed_stage(
            trace,
            "pricing_context",
            position_lines=len(getattr(position, "lines", []) or ()),
            use_latest_curve_observation=use_latest_curve_observation,
        ) as stage:
            prepared.pricing_context = _prepare_curve_resolution_context(
                position,
                valuation_date=valuation_dt,
                market_data_set=market_data_set_key,
                use_latest_curve_observation=use_latest_curve_observation,
                trace=trace,
            )
            stage.update(
                indexes=len(getattr(prepared.pricing_context, "indexes", {}) or {}),
                curves=len(getattr(prepared.pricing_context, "curves", {}) or {}),
                curve_observations=len(
                    getattr(prepared.pricing_context, "curve_observations", {}) or {}
                ),
                fixing_identifiers=len(
                    getattr(prepared.pricing_context, "fixing_observations", {}) or {}
                ),
            )
    except Exception as exc:
        errors.append(_error("pricing_context", str(exc)))
        return finish_with_supplemental_curves()

    scenario = CurveScenario(
        name=scenario_label,
        shocks_by_curve_identifier=_parse_bump_specs(curve_bumps),
        default_shock=CurveBumpSpec(),
    )
    try:
        with _timed_stage(
            trace,
            "curve_requirements",
            position_lines=len(getattr(position, "lines", []) or ()),
        ) as stage:
            line_curves, requirements, resolved_by_key, primary_by_line, curve_errors = (
                resolve_line_curves(
                    position,
                    market_data_set=market_data_set_key,
                    valuation_date=valuation_dt,
                    curve_overrides=overrides,
                    use_latest_curve_observation=use_latest_curve_observation,
                    pricing_context=prepared.pricing_context,
                )
            )
            stage.update(
                requirement_rows=_frame_len(requirements),
                resolved_curves=len(resolved_by_key),
                line_curve_rows=sum(len(items) for items in line_curves.values()),
                curve_errors=len(curve_errors),
            )
    except Exception as exc:
        errors.append(_error("curve_requirements", str(exc)))
        return finish_with_supplemental_curves()

    errors.extend(curve_errors)
    result.curve_requirements = requirements
    with _timed_stage(
        trace,
        "additional_curves",
        requested_additional_curves=len(additional_curve_identifiers),
    ) as stage:
        additional_errors = _resolve_additional_curves(
            resolved_by_key,
            additional_curve_identifiers,
            pricing_context=prepared.pricing_context,
            valuation_date=valuation_dt,
            market_data_set=market_data_set_key,
            use_latest_curve_observation=use_latest_curve_observation,
            trace=trace,
        )
        stage.update(
            resolved_curves=len(resolved_by_key),
            additional_errors=len(additional_errors),
        )
    errors.extend(additional_errors)
    with _timed_stage(
        trace,
        "curve_universe_frame",
        resolved_curves=len(resolved_by_key),
    ) as stage:
        result.curve_universe = curve_universe_table(
            resolved_by_key,
            requirements,
            additional_curve_identifiers=additional_curve_identifiers,
        )
        stage.update(curve_universe_rows=_frame_len(result.curve_universe))
    with _timed_stage(
        trace,
        "scenario_handles",
        resolved_curves=len(resolved_by_key),
        line_curve_rows=sum(len(items) for items in line_curves.values()),
    ) as stage:
        line_curves = _attach_scenario_handles(
            line_curves,
            resolved_by_key,
            scenario,
            errors,
        )
        stage.update(
            line_curve_rows=sum(len(items) for items in line_curves.values()),
            error_count=len(errors),
        )
    if include_curve_nodes:
        with _timed_stage(
            trace,
            "curve_nodes",
            resolved_curves=len(resolved_by_key),
        ) as stage:
            result.base_curve_nodes = curve_nodes_table(
                list(resolved_by_key.values()),
                scenario,
                leg="base",
                scenario_name="Base",
            )
            result.bumped_curve_nodes = curve_nodes_table(
                list(resolved_by_key.values()),
                scenario,
                leg="scenario",
                scenario_name=scenario_label,
            )
            result.effective_curve_dates = effective_curve_dates_table(
                list(resolved_by_key.values()),
                valuation_date=valuation_dt,
            )
            stage.update(
                base_curve_node_rows=_frame_len(result.base_curve_nodes),
                bumped_curve_node_rows=_frame_len(result.bumped_curve_nodes),
                effective_curve_date_rows=_frame_len(result.effective_curve_dates),
            )
    if include_par_curve:
        with _timed_stage(
            trace,
            "par_curve",
            base_curve_node_rows=_frame_len(result.base_curve_nodes),
            bumped_curve_node_rows=_frame_len(result.bumped_curve_nodes),
        ) as stage:
            result.par_curve_points = par_curve_points_table(
                result.base_curve_nodes,
                result.bumped_curve_nodes,
                scenario_name=scenario_label,
            )
            stage.update(par_curve_rows=_frame_len(result.par_curve_points))

    prepared.scenario = scenario
    prepared.position = position
    prepared.line_curves = line_curves
    prepared.requirements = requirements
    prepared.resolved_by_key = resolved_by_key
    prepared.primary_by_line = primary_by_line
    return prepared


def _prepare_supplemental_only_curve_context(
    prepared: _PreparedCurveScenario,
    *,
    valuation_dt: dt.datetime,
    market_data_set_key: str,
    scenario_name: str,
    curve_bumps: Mapping[str, Any] | None,
    additional_curve_identifiers: Sequence[str],
    include_curve_nodes: bool,
    include_par_curve: bool,
    use_latest_curve_observation: bool,
    trace: _PrepareTrace | None,
) -> _PreparedCurveScenario:
    """Resolve explicitly selected curves even when no valuation position exists."""

    result = prepared.result
    scenario = CurveScenario(
        name=scenario_name,
        shocks_by_curve_identifier=_parse_bump_specs(curve_bumps),
        default_shock=CurveBumpSpec(),
    )

    resolved_by_key: dict[str, ResolvedCurve] = {}
    additional_errors = _resolve_additional_curves(
        resolved_by_key,
        additional_curve_identifiers,
        pricing_context=None,
        valuation_date=valuation_dt,
        market_data_set=market_data_set_key,
        use_latest_curve_observation=use_latest_curve_observation,
        trace=trace,
    )
    result.errors.extend(additional_errors)
    result.curve_universe = curve_universe_table(
        resolved_by_key,
        result.curve_requirements,
        additional_curve_identifiers=additional_curve_identifiers,
    )
    if include_curve_nodes:
        resolved = list(resolved_by_key.values())
        result.base_curve_nodes = curve_nodes_table(
            resolved,
            scenario,
            leg="base",
            scenario_name="Base",
        )
        result.bumped_curve_nodes = curve_nodes_table(
            resolved,
            scenario,
            leg="scenario",
            scenario_name=scenario_name,
        )
        result.effective_curve_dates = effective_curve_dates_table(
            resolved,
            valuation_date=valuation_dt,
        )
    if include_par_curve:
        result.par_curve_points = par_curve_points_table(
            result.base_curve_nodes,
            result.bumped_curve_nodes,
            scenario_name=scenario_name,
        )

    prepared.scenario = scenario
    prepared.resolved_by_key = resolved_by_key
    return prepared


def _curve_scenario_request_payload(
    *,
    workflow: str,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None,
    portfolio_notional: float | Mapping[str, float],
    valuation_dt: dt.datetime,
    market_data_set_key: str,
    scenario_name: str | None,
    curve_bumps: Mapping[str, Any] | None,
    curve_overrides: Mapping[str, str] | None,
    additional_curve_identifiers: Sequence[str],
    include_curve_nodes: bool,
    include_par_curve: bool,
    use_latest_curve_observation: bool,
    carry_days: int,
    curve_uid: str | None,
    include_valuation_inputs: bool,
) -> dict[str, Any]:
    return {
        "workflow": workflow,
        "group_uids": list(group_uids),
        "portfolio_uids": list(portfolio_uids or []),
        "portfolio_notional": portfolio_notional,
        "valuation_date": valuation_dt.date().isoformat(),
        "market_data_set": market_data_set_key,
        "scenario_name": scenario_name,
        "curve_bumps": curve_bumps or {},
        "curve_overrides": curve_overrides or {},
        "additional_curve_identifiers": list(additional_curve_identifiers),
        "include_curve_nodes": bool(include_curve_nodes),
        "include_par_curve": bool(include_par_curve),
        "use_latest_curve_observation": bool(use_latest_curve_observation),
        "carry_days": int(carry_days),
        "curve_uid": curve_uid,
        "include_valuation_inputs": bool(include_valuation_inputs),
    }


def resolve_line_curves(
    position: Any,
    *,
    market_data_set: str,
    valuation_date: dt.datetime,
    curve_overrides: Mapping[str, str] | None = None,
    use_latest_curve_observation: bool = False,
    pricing_context: Any | None = None,
) -> tuple[
    dict[int, list[LineCurveResolution]],
    pd.DataFrame,
    dict[str, ResolvedCurve],
    dict[int, ResolvedCurve],
    list[dict[str, Any]],
]:
    """Resolve each line's reference curve roles to upstream line-curve records.

    Shared by the portfolio controller and the single-instrument flow: a single
    instrument is just a one-line position. Returns every ready role/curve relationship
    per line so a bumped curve is propagated to every line role that references it.
    """

    requirements, resolved_by_key, primary_by_line, errors = discover_curve_requirements(
        position,
        valuation_date=valuation_date,
        market_data_set=market_data_set,
        curve_overrides=curve_overrides or {},
        use_latest_curve_observation=use_latest_curve_observation,
        pricing_context=pricing_context,
    )
    line_curves: dict[int, list[LineCurveResolution]] = {}
    for row in requirements.to_dict(orient="records"):
        if row.get("status") != "ready":
            continue
        line_index = int(row["line_index"])
        role_key = str(row.get("role_key") or "")
        index_uid = str(row.get("index_uid") or "")
        key = _curve_requirement_key(role_key=role_key, index_uid=index_uid)
        resolved = resolved_by_key.get(key)
        if resolved is None or resolved.base_handle is None:
            continue
        if resolved.curve_uid in (None, "") or resolved.curve_identifier in (None, ""):
            continue
        line_curves.setdefault(line_index, []).append(
            LineCurveResolution(
                line_index=line_index,
                role_key=role_key,
                selector_type="index",
                selector_key=index_uid,
                quote_side=resolved.quote_side,
                curve_uid=uuid.UUID(str(resolved.curve_uid)),
                curve_identifier=str(resolved.curve_identifier),
                base_handle=resolved.base_handle,
            )
        )
    return line_curves, requirements, resolved_by_key, primary_by_line, errors


def _attach_scenario_handles(
    line_curves: dict[int, list[LineCurveResolution]],
    resolved_by_key: Mapping[str, ResolvedCurve],
    scenario: CurveScenario,
    errors: list[dict[str, Any]],
) -> dict[int, list[LineCurveResolution]]:
    """Attach scenario handles rebuilt from bumped curve node quotes/yields."""

    handles_by_curve_key: dict[str, Any] = {}
    updated: dict[int, list[LineCurveResolution]] = {}
    for line_index, line_curve_items in line_curves.items():
        updated_items: list[LineCurveResolution] = []
        for line_curve in line_curve_items:
            key = _curve_requirement_key(
                role_key=line_curve.role_key,
                index_uid=line_curve.selector_key,
            )
            resolved = resolved_by_key.get(key)
            if resolved is None or resolved.base_handle is None:
                updated_items.append(line_curve)
                continue
            key = str(resolved.curve_identifier or resolved.curve_uid or line_index)
            if key not in handles_by_curve_key:
                try:
                    handles_by_curve_key[key] = _scenario_handle_for_resolved(
                        resolved,
                        scenario,
                    )
                except Exception as exc:
                    errors.append(
                        _line_error(
                            "scenario_curve",
                            line_index,
                            {},
                            str(exc),
                        )
                    )
                    handles_by_curve_key[key] = None
            updated_items.append(replace(line_curve, scenario_handle=handles_by_curve_key[key]))
        updated[line_index] = updated_items
    return updated


def _scenario_handle_for_resolved(
    resolved: ResolvedCurve,
    scenario: CurveScenario,
) -> Any:
    spec = scenario.shock_for(resolved.curve_identifier)
    if spec.is_empty():
        return resolved.base_handle
    if resolved.curve_row is None:
        raise ValueError(f"Resolved curve {resolved.curve_identifier!r} is missing its curve row.")
    if resolved.curve_building_details is None:
        raise ValueError(
            f"Resolved curve {resolved.curve_identifier!r} is missing CurveBuildingDetails."
        )
    return build_curve_scenario_handle(
        curve=resolved.curve_row,
        building_details=resolved.curve_building_details,
        observation=resolved.curve_observation,
        key_nodes=resolved.key_nodes,
        bump_spec=spec,
        effective_curve_date=resolved.effective_curve_date,
        base_handle=resolved.base_handle,
        overnight_index_resolver=resolve_overnight_index,
    )


def z_spread_base_handles_by_line(
    line_curves: Mapping[int, Sequence[LineCurveResolution]],
) -> dict[int, Any]:
    handles: dict[int, Any] = {}
    for line_index, curve_items in line_curves.items():
        for line_curve in curve_items:
            if line_curve.role_key == "z_spread_base" and line_curve.base_handle is not None:
                handles[int(line_index)] = line_curve.base_handle
                break
    return handles


def discover_curve_requirements(
    position: Any,
    *,
    valuation_date: dt.datetime,
    market_data_set: str,
    curve_overrides: Mapping[str, str] | None = None,
    use_latest_curve_observation: bool = False,
    pricing_context: Any | None = None,
) -> tuple[pd.DataFrame, dict[str, ResolvedCurve], dict[int, ResolvedCurve], list[dict[str, Any]]]:
    """Discover and resolve curve requirements from a valuation position."""

    errors: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    resolved_by_key: dict[str, ResolvedCurve] = {}
    primary_by_line: dict[int, ResolvedCurve] = {}
    overrides = curve_overrides or {}
    line_requirements: list[tuple[int, Any, dict[str, Any], list[tuple[str, str]]]] = []
    for line_index, line in enumerate(getattr(position, "lines", []) or []):
        instrument = line.instrument
        metadata = getattr(line, "metadata_json", {}) or {}
        requirements = _line_index_requirements(instrument)
        line_requirements.append((line_index, line, metadata, requirements))

    if any(requirements for _, _, _, requirements in line_requirements) and pricing_context is None:
        try:
            pricing_context = _prepare_curve_resolution_context(
                position,
                valuation_date=valuation_date,
                market_data_set=market_data_set,
                use_latest_curve_observation=use_latest_curve_observation,
            )
        except Exception as exc:
            message = f"curve context preparation failed: {exc}"
            for line_index, line, metadata, requirements in line_requirements:
                for role, index_uid in requirements:
                    resolved = ResolvedCurve(
                        index_uid=str(index_uid),
                        role_key=_curve_role_key(role),
                        market_data_set=market_data_set,
                        status="error",
                        message=message,
                    )
                    rows.append(
                        _requirement_row(
                            line_index=line_index,
                            line=line,
                            curve_role=role,
                            resolved=resolved,
                            metadata=metadata,
                        )
                    )
                    errors.append(
                        _line_error(
                            "curve_requirements",
                            line_index,
                            metadata,
                            message,
                        )
                    )
            frame = pd.DataFrame(rows)
            return (
                _with_columns(frame, CURVE_REQUIREMENT_COLUMNS),
                resolved_by_key,
                primary_by_line,
                errors,
            )

    for line_index, line, metadata, requirements in line_requirements:
        if not requirements:
            rows.append(
                _requirement_row(
                    line_index=line_index,
                    line=line,
                    curve_role="unresolved",
                    resolved=ResolvedCurve(
                        index_uid=None,
                        market_data_set=market_data_set,
                        status="warning",
                        message="instrument has no current *_index_uid curve relationship",
                    ),
                    metadata=metadata,
                )
            )
            errors.append(
                _line_error(
                    "curve_requirements",
                    line_index,
                    metadata,
                    "instrument has no current *_index_uid curve relationship",
                    severity="warning",
                )
            )
            continue

        for role, index_uid in requirements:
            role_key = _curve_role_key(role)
            key = _curve_requirement_key(role_key=role_key, index_uid=index_uid)
            if key not in resolved_by_key:
                resolved = resolve_curve_for_index(
                    index_uid=str(index_uid),
                    curve_role=role,
                    valuation_date=valuation_date,
                    market_data_set=market_data_set,
                    curve_overrides=overrides,
                    pricing_context=pricing_context,
                )
                resolved_by_key[key] = resolved
            resolved = resolved_by_key[key]
            rows.append(
                _requirement_row(
                    line_index=line_index,
                    line=line,
                    curve_role=role,
                    resolved=resolved,
                    metadata=metadata,
                )
            )
            if line_index not in primary_by_line and resolved.status == "ready":
                primary_by_line[line_index] = resolved
            if resolved.status != "ready":
                errors.append(
                    _line_error(
                        "curve_requirements",
                        line_index,
                        metadata,
                        resolved.message or "curve requirement could not be resolved",
                    )
                )

    frame = pd.DataFrame(rows)
    return _with_columns(frame, CURVE_REQUIREMENT_COLUMNS), resolved_by_key, primary_by_line, errors


def resolve_curve_for_index(
    *,
    index_uid: str,
    curve_role: str = "discount",
    valuation_date: dt.datetime,
    market_data_set: str,
    curve_overrides: Mapping[str, str] | None = None,
    pricing_context: Any | None = None,
) -> ResolvedCurve:
    """Resolve one index UID through `msm_pricing` curve registry and bindings.

    Resolves the canonical (unshocked) base curve handle only. The curve-keyed shock is
    applied downstream by :func:`price_resolved_curve_scenario`, so a curve used by
    several lines or roles is bumped once and seen consistently by all of them.
    """

    resolved = ResolvedCurve(index_uid=str(index_uid), market_data_set=str(market_data_set))
    role_key = _curve_role_key(curve_role)
    resolved.role_key = role_key
    if pricing_context is None:
        resolved.message = "pricing valuation context was not prepared"
        return resolved

    try:
        index_row = pricing_context.get_index(index_uid)
        convention = pricing_context.get_index_convention(index_uid)
        resolved.index_identifier = (
            str(getattr(index_row, "unique_identifier", "") or "") if index_row else None
        )
        resolved.index_display_name = (
            str(
                getattr(index_row, "display_name", "")
                or getattr(index_row, "unique_identifier", "")
                or ""
            )
            if index_row
            else None
        )
        resolved.convention = convention
    except Exception as exc:
        resolved.message = f"index convention lookup failed: {exc}"
        return resolved

    override_identifier = _override_for_index(
        index_uid=resolved.index_uid,
        index_identifier=resolved.index_identifier,
        overrides=curve_overrides or {},
    )

    try:
        resolved = _resolved_curve_from_context(
            resolved=resolved,
            pricing_context=pricing_context,
            index_uid=index_uid,
            role_key=role_key,
            market_data_set=market_data_set,
            curve_unique_identifier=override_identifier,
        )
    except Exception as exc:
        resolved.message = f"curve context resolution failed: {exc}"
        return resolved
    return resolved


def _prepare_curve_resolution_context(
    position: Any,
    *,
    valuation_date: dt.datetime,
    market_data_set: str,
    use_latest_curve_observation: bool,
    trace: _PrepareTrace | None = None,
) -> Any:
    instruments = tuple(line.instrument for line in getattr(position, "lines", []) or ())
    with _timed_stage(
        trace,
        "pricing_context.prepare",
        instrument_count=len(instruments),
    ) as stage:
        pricing_context = _CurveScenarioPricingValuationContext.prepare(
            valuation_date=valuation_date,
            market_data_set=market_data_set,
            instruments=instruments,
            curve_quote_side=DEFAULT_CURVE_QUOTE_SIDE,
            resolve_market_data_set=True,
        )
        stage.update(
            indexes=len(getattr(pricing_context, "indexes", {}) or {}),
            curves=len(getattr(pricing_context, "curves", {}) or {}),
            curve_bindings=len(getattr(pricing_context, "curve_bindings", {}) or {}),
            curve_observations=len(getattr(pricing_context, "curve_observations", {}) or {}),
            fixing_identifiers=len(getattr(pricing_context, "fixing_observations", {}) or {}),
        )
    if use_latest_curve_observation:
        with _timed_stage(
            trace,
            "pricing_context.latest_curve_refresh",
            curve_count=len(getattr(pricing_context, "curves", {}) or {}),
        ) as stage:
            _refresh_context_with_latest_curve_observations(pricing_context)
            stage.update(
                curve_observations=len(getattr(pricing_context, "curve_observations", {}) or {}),
                curve_handles=len(getattr(pricing_context, "curve_handles", {}) or {}),
            )
    return pricing_context


def prepare_pricing_context(
    position: Any,
    *,
    valuation_date: dt.datetime,
    market_data_set: str,
    use_latest_curve_observation: bool = True,
) -> Any:
    """Prepare the shared role-aware pricing context for an application valuation.

    Single-security and portfolio workflows must use the same attached curve-storage
    path.  This keeps discount, projection, and benchmark selection on persisted
    market-data-set bindings and avoids rebuilding a generic MetaTable reader that
    loses the TimeIndexMetaTable contract required by curve observations.
    """

    return _prepare_curve_resolution_context(
        position,
        valuation_date=valuation_date,
        market_data_set=market_data_set,
        use_latest_curve_observation=use_latest_curve_observation,
    )


def _resolve_additional_curves(
    resolved_by_key: dict[str, ResolvedCurve],
    curve_identifiers: Sequence[str],
    *,
    pricing_context: Any,
    valuation_date: dt.datetime,
    market_data_set: str,
    use_latest_curve_observation: bool,
    trace: _PrepareTrace | None = None,
) -> list[dict[str, Any]]:
    """Resolve supplemental display curves without attaching them to valuation lines."""

    from msm_pricing.api.curve_building_details import CurveBuildingDetails
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetBinding,
    )
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    requested = list(
        dict.fromkeys(
            str(identifier).strip() for identifier in curve_identifiers if str(identifier).strip()
        )
    )
    existing = {
        str(resolved.curve_identifier)
        for resolved in resolved_by_key.values()
        if resolved.curve_identifier
    }
    pending = [identifier for identifier in requested if identifier not in existing]
    if not pending:
        return []

    errors: list[dict[str, Any]] = []
    curves_by_identifier: dict[str, Any] = {}
    with _timed_stage(
        trace,
        "additional_curves.registry_lookup",
        pending_curves=len(pending),
    ) as stage:
        registry_curves = Curve.filter(
            limit=max(500, len(pending)),
            status=ACTIVE_MARKET_DATA_SET_STATUS,
        )
        registry_by_identifier = {str(curve.unique_identifier): curve for curve in registry_curves}
        for identifier in pending:
            curve = registry_by_identifier.get(identifier)
            if curve is None:
                resolved_by_key[f"additional:{identifier}"] = ResolvedCurve(
                    index_uid=None,
                    curve_identifier=identifier,
                    market_data_set=market_data_set,
                    role_key="supplemental",
                    status="error",
                    message="curve identifier was not found in the pricing registry",
                )
                errors.append(
                    _error(
                        "additional_curve",
                        f"Supplemental curve {identifier!r} was not found in the pricing registry.",
                        severity="warning",
                    )
                )
                continue
            curves_by_identifier[identifier] = curve
        stage.update(
            registry_curves=len(registry_by_identifier),
            found_curves=len(curves_by_identifier),
            lookup_errors=len(errors),
        )

    if not curves_by_identifier:
        return errors

    with _timed_stage(
        trace,
        "additional_curves.building_details",
        curve_count=len(curves_by_identifier),
    ) as stage:
        details_by_uid = {
            str(details.curve_uid): details
            for details in CurveBuildingDetails.filter_by_curve_uids(
                {curve.uid for curve in curves_by_identifier.values()}
            )
        }
        stage.update(details=len(details_by_uid))
    try:
        with _timed_stage(
            trace,
            "additional_curves.observations",
            curve_count=len(curves_by_identifier),
            use_latest_curve_observation=use_latest_curve_observation,
        ) as stage:
            source_binding = None
            if pricing_context is not None:
                try:
                    source_binding = pricing_context.get_market_data_binding(
                        PRICING_CONCEPT_DISCOUNT_CURVES
                    )
                except LookupError:
                    source_binding = None
            if source_binding is None:
                market_data_set_uid = PricingMarketDataSet.resolve_uid(market_data_set)
                source_binding = PricingMarketDataSetBinding.get_by_set_and_concept(
                    market_data_set_uid=market_data_set_uid,
                    concept_key=PRICING_CONCEPT_DISCOUNT_CURVES,
                )
                if source_binding is None:
                    raise LookupError(
                        "No discount-curve market-data binding exists for "
                        f"market_data_set={market_data_set!r}."
                    )
            interface = discount_curve_data_interface(source_binding)
            observation_cutoff = (
                dt.datetime.now(dt.UTC) if use_latest_curve_observation else valuation_date
            )
            if use_latest_curve_observation:
                observations = latest_discount_curve_observations(
                    interface,
                    tuple(curves_by_identifier),
                )
            else:
                observations = interface.get_historical_discount_curve_observations(
                    tuple(curves_by_identifier),
                    observation_cutoff,
                )
            stage.update(observations=len(observations))
    except Exception as exc:
        for identifier, curve in curves_by_identifier.items():
            resolved_by_key[f"additional:{identifier}"] = ResolvedCurve(
                index_uid=None,
                curve_uid=str(curve.uid),
                curve_identifier=identifier,
                curve_row=curve,
                market_data_set=market_data_set,
                role_key="supplemental",
                status="error",
                message=f"curve observation lookup failed: {exc}",
            )
        errors.append(
            _error(
                "additional_curve",
                f"Supplemental curve observation lookup failed: {exc}",
                severity="warning",
            )
        )
        return errors

    with _timed_stage(
        trace,
        "additional_curves.row_build",
        curve_count=len(curves_by_identifier),
    ) as stage:
        ready_count = 0
        for identifier, curve in curves_by_identifier.items():
            details = details_by_uid.get(str(curve.uid))
            observation_and_date = observations.get(identifier)
            if details is None or observation_and_date is None:
                missing = "CurveBuildingDetails" if details is None else "curve observation"
                resolved_by_key[f"additional:{identifier}"] = ResolvedCurve(
                    index_uid=None,
                    curve_uid=str(curve.uid),
                    curve_identifier=identifier,
                    curve_row=curve,
                    market_data_set=market_data_set,
                    role_key="supplemental",
                    status="error",
                    message=f"supplemental curve is missing {missing}",
                )
                errors.append(
                    _error(
                        "additional_curve",
                        f"Supplemental curve {identifier!r} is missing {missing}.",
                        severity="warning",
                    )
                )
                continue
            observation, effective_date = observation_and_date
            try:
                runtime_nodes = _required_curve_observation_nodes(
                    observation,
                    curve_identifier=identifier,
                )
                key_nodes = _required_curve_observation_key_nodes(
                    observation,
                    curve_identifier=identifier,
                )
            except Exception as exc:
                resolved_by_key[f"additional:{identifier}"] = ResolvedCurve(
                    index_uid=None,
                    curve_uid=str(curve.uid),
                    curve_identifier=identifier,
                    curve_row=curve,
                    curve_building_details=details,
                    market_data_set=market_data_set,
                    role_key="supplemental",
                    status="error",
                    message=str(exc),
                )
                errors.append(_error("additional_curve", str(exc), severity="warning"))
                continue
            resolved_by_key[f"additional:{identifier}"] = ResolvedCurve(
                index_uid=None,
                role_key="supplemental",
                quote_side=getattr(curve, "quote_side", None),
                curve_uid=str(curve.uid),
                curve_identifier=identifier,
                curve_type=str(curve.curve_type),
                curve_row=curve,
                curve_builder_type=details.builder_type,
                curve_interpolation_method=details.interpolation_method,
                curve_compounding=details.compounding,
                curve_table_source=getattr(curve, "source", None),
                curve_building_details=details,
                market_data_set=market_data_set,
                curve_storage_table_uid=binding_storage_table_uid(source_binding),
                curve_storage_table_identifier=getattr(
                    source_binding,
                    "storage_table_identifier",
                    None,
                ),
                effective_curve_date=effective_date,
                curve_observation=dict(observation or {}),
                base_nodes=list(runtime_nodes),
                runtime_nodes=list(runtime_nodes),
                key_nodes=list(key_nodes),
                status="ready",
                message="ready",
            )
            ready_count += 1
        stage.update(ready_curves=ready_count, error_count=len(errors))
    return errors


def curve_universe_table(
    resolved_by_key: Mapping[str, ResolvedCurve],
    requirements: pd.DataFrame,
    *,
    additional_curve_identifiers: Sequence[str] = (),
) -> pd.DataFrame:
    """Summarize the distinct resolved and supplemental curves in one analysis universe."""

    additional = {
        str(identifier).strip()
        for identifier in additional_curve_identifiers
        if str(identifier).strip()
    }
    requirement_rows = requirements if requirements is not None else pd.DataFrame()
    rows: list[dict[str, Any]] = []
    by_identifier: dict[str, ResolvedCurve] = {}
    for resolved in resolved_by_key.values():
        identifier = str(resolved.curve_identifier or "").strip()
        current = by_identifier.get(identifier)
        if identifier and (current is None or current.status != "ready"):
            by_identifier[identifier] = resolved
    ordered = [by_identifier[key] for key in sorted(by_identifier)]
    for resolved in ordered:
        identifier = str(resolved.curve_identifier or "").strip()
        if not identifier:
            continue
        used = (
            requirement_rows.loc[requirement_rows["curve_identifier"].astype(str) == identifier]
            if not requirement_rows.empty and "curve_identifier" in requirement_rows
            else pd.DataFrame()
        )
        is_additional = identifier in additional
        selection_source = (
            "portfolio + supplemental"
            if not used.empty and is_additional
            else "portfolio requirement"
            if not used.empty
            else "supplemental"
        )
        curve_row = resolved.curve_row
        roles = sorted(
            {
                str(value)
                for value in used.get("role_key", pd.Series(dtype=str)).dropna()
                if str(value)
            }
        )
        indexes = sorted(
            {
                str(value)
                for value in used.get("index_identifier", pd.Series(dtype=str)).dropna()
                if str(value)
            }
        )
        instrument_pairs = (
            used[["portfolio_identifier", "asset_identifier"]].drop_duplicates()
            if {"portfolio_identifier", "asset_identifier"}.issubset(used.columns)
            else pd.DataFrame()
        )
        rows.append(
            {
                "curve_identifier": identifier,
                "display_name": str(getattr(curve_row, "display_name", "") or identifier),
                "selection_source": selection_source,
                "status": resolved.status,
                "message": resolved.message,
                "portfolio_count": int(
                    used.get("portfolio_identifier", pd.Series(dtype=str)).nunique()
                ),
                "instrument_count": int(len(instrument_pairs)),
                "pricing_roles": ", ".join(roles),
                "index_identifiers": ", ".join(indexes),
                "effective_curve_date": resolved.effective_curve_date,
                "curve_type": resolved.curve_type,
                "currency_code": getattr(curve_row, "currency_code", None),
                "curve_builder_type": resolved.curve_builder_type,
                "curve_interpolation_method": resolved.curve_interpolation_method,
                "curve_compounding": resolved.curve_compounding,
                "market_data_set": resolved.market_data_set,
            }
        )
    return _with_columns(pd.DataFrame(rows), CURVE_UNIVERSE_COLUMNS)[CURVE_UNIVERSE_COLUMNS]


def _refresh_context_with_latest_curve_observations(pricing_context: Any) -> None:
    """Replace prepared curve observations with the latest available observations."""

    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    source_binding = pricing_context.get_market_data_binding(PRICING_CONCEPT_DISCOUNT_CURVES)
    interface = discount_curve_data_interface(source_binding)
    identifiers_to_uids = {
        curve.unique_identifier: curve_uid for curve_uid, curve in pricing_context.curves.items()
    }
    observations = interface.get_historical_discount_curve_observations(
        tuple(identifiers_to_uids),
        dt.datetime.now(dt.UTC),
    )
    for identifier, (observation, effective_date) in observations.items():
        curve_uid = identifiers_to_uids[identifier]
        curve = pricing_context.curves[curve_uid]
        pricing_context.curve_observations[curve_uid] = observation
        pricing_context.curve_observation_dates[curve_uid] = effective_date
        pricing_context.curve_handles[curve_uid] = build_curve_handle_from_observation(
            curve=curve,
            building_details=pricing_context.get_curve_building_details(curve_uid),
            observation=observation,
            effective_curve_date=effective_date,
            overnight_index_resolver=resolve_overnight_index,
        )

    missing = sorted(set(identifiers_to_uids).difference(observations))
    if missing:
        raise LookupError(
            "PricingValuationContext could not resolve latest curve observations: "
            + ", ".join(missing)
        )


def _resolved_curve_from_context(
    *,
    resolved: ResolvedCurve,
    pricing_context: Any,
    index_uid: str,
    role_key: str,
    market_data_set: str,
    curve_unique_identifier: str | None,
) -> ResolvedCurve:
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    source_binding = pricing_context.get_market_data_binding(PRICING_CONCEPT_DISCOUNT_CURVES)
    expected_curve_type = _expected_curve_type_for_role(role_key)
    selection = None
    if curve_unique_identifier:
        base_handle = pricing_context.resolve_curve_for_index_binding(
            index_uid=index_uid,
            role_key=role_key,
            quote_side=DEFAULT_CURVE_QUOTE_SIDE,
            curve_unique_identifier=curve_unique_identifier,
            expected_curve_type=expected_curve_type,
        )
        curve_row = next(
            curve
            for curve in pricing_context.curves.values()
            if str(curve.unique_identifier) == str(curve_unique_identifier)
        )
    else:
        selection = pricing_context.get_index_curve_binding(
            role_key=role_key,
            index_uid=index_uid,
            quote_side=DEFAULT_CURVE_QUOTE_SIDE,
        )
        curve_row = pricing_context.get_curve(selection.curve_uid)
        base_handle = pricing_context.resolve_curve_for_index_binding(
            index_uid=index_uid,
            role_key=role_key,
            quote_side=DEFAULT_CURVE_QUOTE_SIDE,
            curve_uid=curve_row.uid,
            expected_curve_type=expected_curve_type,
        )

    building_details = pricing_context.get_curve_building_details(curve_row.uid)
    observation = pricing_context.get_curve_observation(curve_row.uid)
    runtime_nodes = _required_curve_observation_nodes(
        observation,
        curve_identifier=str(curve_row.unique_identifier),
    )
    key_nodes = _required_curve_observation_key_nodes(
        observation,
        curve_identifier=str(curve_row.unique_identifier),
    )

    resolved.market_data_set_uid = (
        str(pricing_context.market_data_set_uid)
        if pricing_context.market_data_set_uid is not None
        else None
    )
    resolved.market_data_set = str(pricing_context.market_data_set or market_data_set)
    resolved.market_data_set_binding_uid = str(getattr(source_binding, "uid", "") or "")
    resolved.curve_storage_table_uid = binding_storage_table_uid(source_binding)
    resolved.curve_storage_table_identifier = getattr(
        source_binding,
        "storage_table_identifier",
        None,
    )
    resolved.quote_side = (
        str(getattr(selection, "quote_side", "") or "")
        if selection is not None
        else DEFAULT_CURVE_QUOTE_SIDE
    )
    if selection is not None:
        resolved.curve_selection_binding_uid = str(getattr(selection, "uid", "") or "")
    resolved.curve_uid = str(curve_row.uid)
    resolved.curve_row = curve_row
    resolved.curve_identifier = str(curve_row.unique_identifier)
    resolved.curve_type = str(curve_row.curve_type)
    resolved.curve_interpolation_method = getattr(curve_row, "interpolation_method", None)
    resolved.curve_compounding = getattr(curve_row, "compounding", None)
    resolved.curve_table_source = getattr(curve_row, "source", None)
    resolved.curve_builder_type = building_details.builder_type
    resolved.curve_interpolation_method = building_details.interpolation_method
    resolved.curve_compounding = building_details.compounding
    resolved.curve_building_details = building_details
    resolved.curve_observation = dict(observation or {})
    resolved.runtime_nodes = runtime_nodes
    resolved.base_nodes = list(runtime_nodes)
    resolved.key_nodes = key_nodes
    resolved.effective_curve_date = pricing_context.curve_observation_dates.get(curve_row.uid)
    resolved.base_handle = base_handle
    resolved.status = "ready"
    resolved.message = "ready"
    return resolved


def _expected_curve_type_for_role(role_key: str) -> str | None:
    """Return only role constraints that are stricter than the binding itself."""

    return "discount" if role_key == "z_spread_base" else None


def _required_curve_observation_nodes(
    observation: Mapping[str, Any],
    *,
    curve_identifier: str,
) -> list[dict[str, Any]]:
    nodes = observation.get("nodes") if isinstance(observation, Mapping) else None
    if not isinstance(nodes, list) or not nodes:
        raise LookupError(
            f"No discount-curve runtime nodes returned for curve_identifier={curve_identifier!r}."
        )
    return [dict(node) for node in nodes]


def _required_curve_observation_key_nodes(
    observation: Mapping[str, Any],
    *,
    curve_identifier: str,
) -> list[dict[str, Any]]:
    key_nodes = observation.get("key_nodes") if isinstance(observation, Mapping) else None
    if not isinstance(key_nodes, list) or not key_nodes:
        raise LookupError(
            "No discount-curve key_nodes returned for "
            f"curve_identifier={curve_identifier!r}. The curve observation must include "
            "source construction nodes for API bump workflows."
        )
    return [dict(node) for node in key_nodes]


def effective_curve_dates_table(
    resolved_curves: Sequence[ResolvedCurve],
    *,
    valuation_date: dt.datetime,
) -> pd.DataFrame:
    rows = []
    for resolved in resolved_curves:
        effective = _to_utc_datetime(resolved.effective_curve_date)
        days_stale = (
            (valuation_date.date() - effective.date()).days if effective is not None else None
        )
        rows.append(
            {
                "index_identifier": resolved.index_identifier,
                "curve_identifier": resolved.curve_identifier,
                "valuation_date": valuation_date,
                "effective_curve_date": effective,
                "days_stale": days_stale,
                "market_data_set": resolved.market_data_set,
                "market_data_set_binding_uid": resolved.market_data_set_binding_uid,
                "curve_storage_table_uid": resolved.curve_storage_table_uid,
                "curve_storage_table_identifier": resolved.curve_storage_table_identifier,
                "status": resolved.status,
                "message": resolved.message,
            }
        )
    return pd.DataFrame(rows)


def par_curve_points_table(
    base_nodes: pd.DataFrame,
    bumped_nodes: pd.DataFrame,
    *,
    scenario_name: str,
) -> pd.DataFrame:
    """Build chart-ready base versus scenario source key-node yield points."""

    columns = [
        "index_identifier",
        "curve_identifier",
        "scenario",
        "scenario_name",
        "curve_series",
        "tenor",
        "years",
        "node_yield",
        "effective_curve_date",
    ]
    frames = []
    if base_nodes is not None and not base_nodes.empty:
        base = base_nodes.copy()
        base["scenario"] = "base"
        base["scenario_name"] = "Base"
        frames.append(base)
    if bumped_nodes is not None and not bumped_nodes.empty:
        bumped = bumped_nodes.copy()
        bumped["scenario"] = "scenario"
        bumped["scenario_name"] = scenario_name
        frames.append(bumped)
    if not frames:
        return pd.DataFrame(columns=columns)
    combined = pd.concat(frames, ignore_index=True)
    combined["years"] = (
        pd.to_numeric(
            combined["days_to_maturity"],
            errors="coerce",
        )
        / 365.0
    )
    combined["node_yield"] = pd.to_numeric(combined["node_yield"], errors="coerce")
    combined["curve_series"] = combined.apply(
        lambda row: _curve_series_label(
            scenario=str(row.get("scenario") or ""),
            scenario_name=str(row.get("scenario_name") or ""),
            curve_identifier=str(row.get("curve_identifier") or ""),
        ),
        axis=1,
    )
    combined = _with_columns(combined, columns)
    return combined[columns].sort_values(["curve_series", "years"]).reset_index(drop=True)


def _curve_series_label(
    *,
    scenario: str,
    scenario_name: str,
    curve_identifier: str,
) -> str:
    curve = curve_identifier or "unresolved"
    label = "BASE" if scenario == "base" else scenario_name or "Scenario"
    return f"{label} - {curve}"


def enrich_line_impacts(
    line_impacts: pd.DataFrame,
    requirements: pd.DataFrame,
) -> pd.DataFrame:
    if line_impacts.empty:
        return line_impacts
    columns = [
        "line_index",
        "index_identifier",
        "curve_identifier",
        "curve_type",
        "status",
        "message",
    ]
    req = _with_columns(requirements, columns)
    req = req.sort_values(["line_index", "status"]).drop_duplicates("line_index")
    return line_impacts.merge(req[columns], on="line_index", how="left")


def line_level_impact_frame(
    base_breakdown: pd.DataFrame,
    scenario_breakdown: pd.DataFrame,
    *,
    scenario_name: str,
) -> pd.DataFrame:
    """Join API base and scenario line-level NPV frames for workspace output."""

    if base_breakdown.empty or scenario_breakdown.empty:
        return pd.DataFrame()
    base = base_breakdown.copy()
    scenario = scenario_breakdown.copy()
    keep_columns = [
        column
        for column in (
            "line_index",
            "source_label",
            "portfolio_name",
            "portfolio_identifier",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "asset_uid",
            "instrument_type",
            "units",
            "target_notional",
        )
        if column in base.columns
    ]
    base_optional = [column for column in ("pricing_status", "pricing_error") if column in base]
    scenario_optional = [
        column for column in ("pricing_status", "pricing_error") if column in scenario
    ]
    base = base[keep_columns + ["market_value", *base_optional]].rename(
        columns={
            "market_value": "base_npv",
            "pricing_status": "base_pricing_status",
            "pricing_error": "base_pricing_error",
        }
    )
    scenario = scenario[["line_index", "market_value", *scenario_optional]].rename(
        columns={
            "market_value": "scenario_npv",
            "pricing_status": "scenario_pricing_status",
            "pricing_error": "scenario_pricing_error",
        }
    )
    out = base.merge(scenario, on="line_index", how="left")
    out["scenario_name"] = scenario_name
    out["base_npv"] = pd.to_numeric(out["base_npv"], errors="coerce")
    out["scenario_npv"] = pd.to_numeric(out["scenario_npv"], errors="coerce")
    out["npv_impact"] = out["scenario_npv"] - out["base_npv"]
    out["pricing_status"] = out.apply(_line_pricing_status, axis=1)
    out["pricing_error"] = out.apply(_line_pricing_error, axis=1)
    return out


def portfolio_impact_summary(line_impacts: pd.DataFrame, *, scenario_name: str) -> pd.DataFrame:
    """Aggregate line impacts by source/portfolio label for workspace output."""

    if line_impacts.empty:
        return pd.DataFrame()
    for candidate in ("portfolio_name", "portfolio_identifier", "source_label"):
        if candidate in line_impacts.columns:
            group_column = candidate
            break
    else:
        group_column = "scenario_name"
    summary = (
        line_impacts.groupby(group_column, dropna=False)
        .agg(
            base_npv=("base_npv", _sum_with_na),
            scenario_npv=("scenario_npv", _sum_with_na),
            npv_impact=("npv_impact", _sum_with_na),
            line_count=("line_index", "count"),
            priced_line_count=(
                "pricing_status",
                lambda values: int((values == "priced").sum()),
            ),
            failed_line_count=(
                "pricing_status",
                lambda values: int((values != "priced").sum()),
            ),
        )
        .reset_index()
    )
    if group_column != "portfolio_name":
        summary = summary.rename(columns={group_column: "portfolio_name"})
    summary["scenario_name"] = scenario_name
    return summary


def _line_pricing_status(row: pd.Series) -> str:
    base_status = str(row.get("base_pricing_status") or "")
    scenario_status = str(row.get("scenario_pricing_status") or "")
    if base_status == "priced" and scenario_status == "priced":
        return "priced"
    return "error"


def _line_pricing_error(row: pd.Series) -> str | None:
    messages = [
        str(value)
        for value in (
            row.get("base_pricing_error"),
            row.get("scenario_pricing_error"),
        )
        if value not in (None, "") and not pd.isna(value)
    ]
    if not messages:
        return None
    return "; ".join(dict.fromkeys(messages))


def _sum_with_na(values: pd.Series) -> float | pd.NA:
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.notna().any():
        return float(numeric.sum())
    return pd.NA


def carry_impacts_table(
    base_cashflows: pd.DataFrame,
    scenario_cashflows: pd.DataFrame,
    *,
    valuation_date: dt.datetime,
    carry_days: int,
    scenario_name: str,
) -> pd.DataFrame:
    base = _carry_by_source(base_cashflows, valuation_date=valuation_date, carry_days=carry_days)
    scenario = _carry_by_source(
        scenario_cashflows,
        valuation_date=valuation_date,
        carry_days=carry_days,
    ).rename(columns={"base_carry": "scenario_carry"})
    if base.empty and scenario.empty:
        return pd.DataFrame(
            columns=[
                "portfolio_name",
                "base_carry",
                "scenario_carry",
                "carry_impact",
                "carry_days",
                "scenario_name",
            ]
        )
    out = base.merge(scenario, on="portfolio_name", how="outer").fillna(0.0)
    out["carry_impact"] = out["scenario_carry"] - out["base_carry"]
    out["carry_days"] = int(carry_days)
    out["scenario_name"] = scenario_name
    return out


def result_frames(result: CurveScenarioServiceResult) -> dict[str, TabularFrameResponse]:
    return {
        "source_frame": dataframe_to_tabular_frame(
            result.source_frame,
            frame_id="portfolio_analytics.position_source",
            operation_id="curveScenarioPositionSourceFrame",
        ),
        "valuation_inputs": api_valuation.valuation_inputs_dataframe_frame(
            result.valuation_inputs,
            operation_id="curveScenarioValuationInputsFrame",
        ),
        "curve_requirements": curve_requirements_dataframe_frame(result.curve_requirements),
        "curve_universe": curve_universe_dataframe_frame(result.curve_universe),
        "base_curve_nodes": curve_nodes_dataframe_frame(
            result.base_curve_nodes,
            frame_id="portfolio_analytics.curve_base_nodes",
            operation_id="curveBaseNodesFrame",
        ),
        "bumped_curve_nodes": curve_nodes_dataframe_frame(
            result.bumped_curve_nodes,
            frame_id="portfolio_analytics.curve_bumped_nodes",
            operation_id="curveBumpedNodesFrame",
        ),
        "par_curve_points": par_curve_dataframe_frame(result.par_curve_points),
        "effective_curve_dates": effective_dates_dataframe_frame(result.effective_curve_dates),
        "price_breakdown": api_valuation.price_breakdown_dataframe_frame(
            result.price_breakdown,
            operation_id="curveScenarioBasePriceBreakdownFrame",
        ),
        "scenario_price_breakdown": api_valuation.price_breakdown_dataframe_frame(
            result.scenario_price_breakdown,
            operation_id="curveScenarioPriceBreakdownFrame",
        ),
        "analytics_lines": api_valuation.analytics_lines_dataframe_frame(
            result.analytics_lines,
            operation_id="curveScenarioAnalyticsLinesFrame",
        ),
        "analytics_totals": api_valuation.analytics_totals_dataframe_frame(
            result.analytics_totals,
            operation_id="curveScenarioAnalyticsTotalsFrame",
        ),
        "cashflows": api_valuation.cashflows_dataframe_frame(
            result.cashflows,
            operation_id="curveScenarioCashflowsFrame",
        ),
        "line_impacts": api_valuation.line_impacts_dataframe_frame(
            result.line_impacts,
            operation_id="curveScenarioLineImpactsFrame",
        ),
        "portfolio_impacts": api_valuation.portfolio_impacts_dataframe_frame(
            result.portfolio_impacts,
            operation_id="curveScenarioPortfolioImpactsFrame",
        ),
        "carry_impacts": carry_impacts_dataframe_frame(result.carry_impacts),
        "pricing_errors": api_valuation.errors_dataframe_frame(
            pd.DataFrame(result.errors),
            operation_id="curveScenarioPricingErrorsFrame",
        ),
    }


def curve_requirements_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["curve_requirements"]


def base_nodes_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["base_curve_nodes"]


def bumped_nodes_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["bumped_curve_nodes"]


def par_curve_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["par_curve_points"]


def effective_dates_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["effective_curve_dates"]


def line_impacts_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["line_impacts"]


def portfolio_impacts_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["portfolio_impacts"]


def carry_impacts_frame(**kwargs: Any) -> TabularFrameResponse:
    return result_frames(run_curve_scenario(**kwargs))["carry_impacts"]


CURVE_REQUIREMENT_COLUMNS = [
    "portfolio_name",
    "portfolio_identifier",
    "asset_identifier",
    "asset_name",
    "asset_ticker",
    "instrument_type",
    "curve_role",
    "role_key",
    "quote_side",
    "index_identifier",
    "index_display_name",
    "curve_identifier",
    "curve_type",
    "curve_builder_type",
    "curve_interpolation_method",
    "curve_compounding",
    "curve_table_source",
    "curve_source",
    "market_data_set",
    "curve_storage_table_identifier",
    "status",
    "message",
]


def curve_requirements_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "curveRequirementsFrame",
) -> TabularFrameResponse:
    frame = _with_columns(frame, CURVE_REQUIREMENT_COLUMNS)
    return dataframe_to_tabular_frame(
        frame[CURVE_REQUIREMENT_COLUMNS],
        frame_id="portfolio_analytics.curve_requirements",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_name", "string", label="Portfolio"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("asset_name", "string", label="Asset Name"),
            field("asset_ticker", "string", label="Asset Ticker"),
            field("instrument_type", "string", label="Instrument Type"),
            field("curve_role", "string", label="Curve Role"),
            field("role_key", "string", label="Pricing Role"),
            field("quote_side", "string", label="Quote Side"),
            field("index_identifier", "string", label="Index Identifier"),
            field("index_display_name", "string", label="Index"),
            field("curve_identifier", "string", label="Curve Identifier"),
            field("curve_type", "string", label="Curve Type"),
            field("curve_builder_type", "string", label="Curve Builder"),
            field("curve_interpolation_method", "string", label="Interpolation"),
            field("curve_compounding", "string", label="Compounding"),
            field("curve_table_source", "string", label="Curve Source"),
            field("curve_source", "string", label="Runtime Source"),
            field("market_data_set", "string", label="Market Data Set"),
            field("curve_storage_table_identifier", "string", label="Storage Identifier"),
            field("status", "string", label="Status"),
            field("message", "string", label="Message"),
        ],
    )


def curve_universe_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "curveUniverseFrame",
) -> TabularFrameResponse:
    frame = _with_columns(frame, CURVE_UNIVERSE_COLUMNS)
    return dataframe_to_tabular_frame(
        frame[CURVE_UNIVERSE_COLUMNS],
        frame_id="portfolio_analytics.curve_universe",
        operation_id=operation_id,
        field_specs=[
            field("curve_identifier", "string", label="Curve Identifier"),
            field("display_name", "string", label="Curve"),
            field("selection_source", "string", label="Selection Source"),
            field("status", "string", label="Status"),
            field("message", "string", label="Resolution Message"),
            field("portfolio_count", "integer", label="Portfolios"),
            field("instrument_count", "integer", label="Instruments"),
            field("pricing_roles", "string", label="Pricing Roles"),
            field("index_identifiers", "string", label="Indexes"),
            field("effective_curve_date", "datetime", label="Effective Curve Date"),
            field("curve_type", "string", label="Curve Type"),
            field("currency_code", "string", label="Currency"),
            field("curve_builder_type", "string", label="Curve Builder"),
            field("curve_interpolation_method", "string", label="Interpolation"),
            field("curve_compounding", "string", label="Compounding"),
            field("market_data_set", "string", label="Market Data Set"),
        ],
        visual_specs={
            "portfolio_count": number(0),
            "instrument_count": number(0),
            "effective_curve_date": datetime_visual(),
        },
    )


def curve_nodes_dataframe_frame(
    frame: pd.DataFrame,
    *,
    frame_id: str,
    operation_id: str,
) -> TabularFrameResponse:
    columns = [
        "curve_identifier",
        "index_identifier",
        "node_index",
        "key_rate_key",
        "key_rate_label",
        "asset_identifier",
        "instrument_type",
        "helper_type",
        "tenor",
        "days_to_maturity",
        "years_to_maturity",
        "maturity_date",
        "pillar_date",
        "earliest_date",
        "quote",
        "quote_type",
        "quote_unit",
        "quote_side",
        "quote_source",
        "source_quote",
        "source_quote_unit",
        "source_quote_type",
        "yield",
        "yield_type",
        "yield_unit",
        "implied_rate",
        "implied_rate_unit",
        "key_rate",
        "base_key_rate",
        "key_rate_type",
        "quote_family",
        "plot_panel",
        "plot_value",
        "plot_unit",
        "shockable",
        "shock_field",
        "display_rate",
        "display_rate_type",
        "node_yield",
        "bump_bp",
        "requested_bump_bp",
        "scenario",
        "scenario_name",
        "effective_curve_date",
        "valuation_date",
        "status",
        "message",
        "node_details_json",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id=frame_id,
        operation_id=operation_id,
        visual_specs={
            "effective_curve_date": datetime_visual(),
            "valuation_date": datetime_visual(),
            "maturity_date": datetime_visual(),
            "pillar_date": datetime_visual(),
            "earliest_date": datetime_visual(),
            "node_index": number(0),
            "days_to_maturity": number(0),
            "years_to_maturity": number(3),
            "quote": number(6),
            "source_quote": number(6),
            "yield": percent(4),
            "implied_rate": percent(4),
            "key_rate": percent(4),
            "base_key_rate": percent(4),
            "display_rate": percent(4),
            "node_yield": percent(4),
            "plot_value": number(6),
            "bump_bp": number(2),
            "requested_bump_bp": number(2),
        },
    )


def par_curve_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "curveYieldPointsFrame",
) -> TabularFrameResponse:
    columns = [
        "index_identifier",
        "curve_identifier",
        "scenario",
        "scenario_name",
        "curve_series",
        "tenor",
        "years",
        "node_yield",
        "effective_curve_date",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.curve_yield_points",
        operation_id=operation_id,
        time_series={
            "shape": "long",
            "timeField": "years",
            "valueField": "node_yield",
            "seriesField": "curve_series",
            "sorted": True,
        },
        visual_specs={
            "years": number(2),
            "node_yield": percent(4),
            "effective_curve_date": datetime_visual(),
        },
    )


def effective_dates_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "curveEffectiveDatesFrame",
) -> TabularFrameResponse:
    columns = [
        "curve_identifier",
        "index_identifier",
        "valuation_date",
        "effective_curve_date",
        "days_stale",
        "market_data_set",
        "curve_storage_table_identifier",
        "status",
        "message",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.curve_effective_dates",
        operation_id=operation_id,
        visual_specs={
            "valuation_date": datetime_visual(),
            "effective_curve_date": datetime_visual(),
            "days_stale": number(0),
        },
    )


def carry_impacts_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "curveScenarioCarryImpactsFrame",
) -> TabularFrameResponse:
    columns = [
        "portfolio_name",
        "base_carry",
        "scenario_carry",
        "carry_impact",
        "carry_days",
        "scenario_name",
    ]
    if (
        frame is not None
        and "portfolio_name" not in frame.columns
        and "source_label" in frame.columns
    ):
        frame = frame.copy()
        frame["portfolio_name"] = frame["source_label"]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.scenario_carry_impacts",
        operation_id=operation_id,
        visual_specs={
            "base_carry": currency(),
            "scenario_carry": currency(),
            "carry_impact": currency(),
            "carry_days": number(0),
        },
    )


def _line_index_requirements(instrument: Any) -> list[tuple[str, str]]:
    requirements: list[tuple[str, str]] = []
    for role, attr in (
        ("floating", "floating_rate_index_uid"),
        ("projection", "float_leg_index_uid"),
        ("benchmark", "benchmark_rate_index_uid"),
    ):
        value = getattr(instrument, attr, None)
        if value not in (None, ""):
            pair = (role, str(value))
            if pair not in requirements:
                requirements.append(pair)
    return requirements


def _curve_role_key(curve_role: str) -> str:
    role = str(curve_role or "").strip().lower()
    if role == "benchmark":
        return "z_spread_base"
    if role in {"floating", "projection"}:
        return "projection"
    if role:
        return role
    return "discount"


def _curve_requirement_key(*, role_key: str, index_uid: Any) -> str:
    return f"{role_key}:{index_uid}"


def _requirement_row(
    *,
    line_index: int,
    line: Any,
    curve_role: str,
    resolved: ResolvedCurve,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "line_index": line_index,
        "line_id": metadata.get("line_id"),
        "portfolio_name": metadata.get("portfolio_name"),
        "portfolio_uid": metadata.get("portfolio_uid"),
        "portfolio_identifier": metadata.get("portfolio_identifier"),
        "source_label": metadata.get("source_label"),
        "asset_uid": getattr(line, "asset_uid", None),
        "asset_identifier": metadata.get("asset_identifier"),
        "asset_name": metadata.get("asset_name"),
        "asset_ticker": metadata.get("asset_ticker"),
        "instrument_type": type(line.instrument).__name__,
        "curve_role": curve_role,
        "role_key": resolved.role_key,
        "quote_side": resolved.quote_side,
        "index_uid": resolved.index_uid,
        "index_identifier": resolved.index_identifier,
        "index_display_name": resolved.index_display_name,
        "curve_selection_binding_uid": resolved.curve_selection_binding_uid,
        "curve_identifier": resolved.curve_identifier,
        "curve_uid": resolved.curve_uid,
        "curve_type": resolved.curve_type,
        "curve_builder_type": resolved.curve_builder_type,
        "curve_interpolation_method": resolved.curve_interpolation_method,
        "curve_compounding": resolved.curve_compounding,
        "curve_table_source": resolved.curve_table_source,
        "curve_source": resolved.curve_table_source,
        "market_data_set": resolved.market_data_set,
        "market_data_set_uid": resolved.market_data_set_uid,
        "market_data_set_binding_uid": resolved.market_data_set_binding_uid,
        "curve_storage_table_uid": resolved.curve_storage_table_uid,
        "curve_storage_table_identifier": resolved.curve_storage_table_identifier,
        "status": resolved.status,
        "message": resolved.message,
    }


def _parse_bump_specs(raw: Mapping[str, Any] | None) -> dict[str, CurveBumpSpec]:
    """Parse a request mapping of ``key -> {parallel_bp, keyrate_bp}`` into bump specs."""

    out: dict[str, CurveBumpSpec] = {}
    for key, value in (raw or {}).items():
        payload = value.model_dump() if hasattr(value, "model_dump") else dict(value or {})
        out[str(key)] = CurveBumpSpec(
            parallel_bp=float(payload.get("parallel_bp") or 0.0),
            keyrate_bp={
                _canonical_key_rate_key(tenor): float(bp)
                for tenor, bp in (payload.get("keyrate_bp") or {}).items()
            },
        )
    return out


def _canonical_key_rate_key(value: Any) -> str | int:
    """Restore positive day counts encoded as JSON object keys to integers."""

    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return value
    token = str(value).strip()
    if token.isdecimal() and int(token) > 0:
        return int(token)
    return token


def _carry_by_source(
    cashflows: pd.DataFrame,
    *,
    valuation_date: dt.datetime,
    carry_days: int,
) -> pd.DataFrame:
    if cashflows is None or cashflows.empty:
        return pd.DataFrame(columns=["portfolio_name", "base_carry"])
    frame = cashflows.copy()
    date_column = next(
        (
            column
            for column in ("payment_date", "cashflow_date", "date", "time_index")
            if column in frame.columns
        ),
        None,
    )
    if date_column is None or "amount" not in frame.columns:
        return pd.DataFrame(columns=["portfolio_name", "base_carry"])
    frame[date_column] = pd.to_datetime(frame[date_column], utc=True, errors="coerce")
    start = pd.Timestamp(valuation_date)
    end = start + pd.Timedelta(days=int(carry_days))
    frame = frame.loc[(frame[date_column] >= start) & (frame[date_column] <= end)].copy()
    if frame.empty:
        return pd.DataFrame(columns=["portfolio_name", "base_carry"])
    if "portfolio_name" not in frame.columns:
        if "source_label" in frame.columns:
            frame["portfolio_name"] = frame["source_label"]
        else:
            frame["portfolio_name"] = "position"
    frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce").fillna(0.0)
    return (
        frame.groupby("portfolio_name", dropna=False)["amount"]
        .sum()
        .reset_index()
        .rename(columns={"amount": "base_carry"})
    )


def _override_for_index(
    *,
    index_uid: str | None,
    index_identifier: str | None,
    overrides: Mapping[str, str],
) -> str | None:
    for key in (index_uid, index_identifier, DEFAULT_CURVE_OVERRIDE_KEY):
        if key and str(key) in overrides:
            return overrides[str(key)]
        if key and str(key).upper() in overrides:
            return overrides[str(key).upper()]
    return None


def _scenario_name(
    curve_bumps: Mapping[str, Any] | None,
) -> str:
    if curve_bumps:
        return "Per-curve scenario"
    return "No curve bump"


def _request_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(encoded.encode("utf-8")).hexdigest()


def _finalize_result(
    result: CurveScenarioServiceResult,
    *,
    use_cache: bool,
) -> CurveScenarioServiceResult:
    result.errors = [_normalize_error(error) for error in result.errors]
    if use_cache:
        with _SCENARIO_STATE_LOCK:
            _SCENARIO_CACHE[result.request_hash] = result
            _SCENARIO_CACHE.move_to_end(result.request_hash)
            while len(_SCENARIO_CACHE) > _SCENARIO_CACHE_LIMIT:
                _SCENARIO_CACHE.popitem(last=False)
    return result


def _drop_backend_objects(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame() if frame is None else frame
    return frame.drop(columns=["asset", "instrument"], errors="ignore")


def _with_columns(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    out = pd.DataFrame() if frame is None else frame.copy()
    for column in columns:
        if column not in out.columns:
            out[column] = pd.NA
    return out


def _to_utc_datetime(value: Any) -> dt.datetime | None:
    if value in (None, ""):
        return None
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (dt.datetime, dt.date, pd.Timestamp)):
        return pd.Timestamp(value).isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _normalize_error(error: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(error)
    out.setdefault("severity", "error")
    return out


def _line_error(
    stage: str,
    line_index: int,
    metadata: Mapping[str, Any],
    message: str,
    *,
    severity: str = "error",
) -> dict[str, Any]:
    return {
        "stage": stage,
        "line_id": metadata.get("line_id"),
        "line_index": line_index,
        "source_label": metadata.get("source_label"),
        "asset_identifier": metadata.get("asset_identifier"),
        "asset_uid": metadata.get("asset_uid"),
        "message": message,
        "severity": severity,
    }


def _error(stage: str, message: str, *, severity: str = "error") -> dict[str, Any]:
    return {"stage": stage, "message": message, "severity": severity}
