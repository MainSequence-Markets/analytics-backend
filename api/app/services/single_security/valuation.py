"""Single fixed-income valuation and curve-scenario application service."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pandas as pd
from msm_pricing.scenarios.curves import (
    CurveBumpSpec,
    CurveScenario,
    prepare_resolved_curve_scenario_runtime_overrides,
    price_resolved_curve_scenario,
)
from msm_pricing.scenarios.valuation import compute_observed_z_spread_overlays

from api.app.contracts import valuation_frames
from api.app.contracts.tabular_frame import TabularFrameResponse
from api.app.services.curve_analytics import controller as curve_controller
from api.app.services.valuation import (
    position_sources,
    valuation_service,
    valuation_tables,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
)


def run_single_security_analysis(
    *,
    asset_identifier: str,
    target_notional: float,
    valuation_date: dt.date,
    market_data_set: str,
    parallel_bp: float | None = None,
) -> dict[str, Any]:
    """Value one asset and optionally calculate a curve-keyed parallel scenario."""

    identifier = asset_identifier.strip()
    valuation_datetime = dt.datetime.combine(
        valuation_date,
        dt.time.min,
        tzinfo=dt.UTC,
    )
    quote_as_of = dt.datetime.combine(
        valuation_date,
        dt.time.max,
        tzinfo=dt.UTC,
    )
    errors: list[dict[str, Any]] = []
    source_frame, source_errors = position_sources.single_asset_position_source(
        asset_identifier=identifier,
        target_notional=float(target_notional),
        valuation_date=valuation_datetime,
    )
    errors.extend(source_errors)
    outputs: dict[str, Any] = {
        "source_frame": source_frame,
        "valuation_inputs": pd.DataFrame(),
        "market_fields": pd.DataFrame(),
        "price_breakdown": pd.DataFrame(),
        "analytics_lines": pd.DataFrame(),
        "analytics_totals": pd.DataFrame(),
        "cashflows": pd.DataFrame(),
        "line_impacts": pd.DataFrame(),
        "portfolio_impacts": pd.DataFrame(),
        "errors": errors,
        "total_base_price": None,
        "asset_detail": {},
        "pricing_detail": {},
        "dirty_price_units_preview": None,
    }

    market_data_set_key = curve_controller.validate_market_data_set_key(market_data_set)
    bundle = valuation_service.build_valuation_inputs(source_frame, as_of=quote_as_of)
    errors.extend(bundle.errors)
    raw_inputs = bundle.input_frame
    outputs["valuation_inputs"] = raw_inputs.drop(columns=["asset", "instrument"], errors="ignore")
    asset = bundle.assets_by_identifier.get(identifier)
    outputs["asset_detail"] = _serialize_object(asset)

    if not raw_inputs.empty:
        instrument = raw_inputs.loc[0, "instrument"]
        outputs["pricing_detail"] = _serialize_object(instrument)
        dirty_price = raw_inputs.loc[0, "observed_dirty_price"]
        if dirty_price is not None and pd.notna(dirty_price) and float(dirty_price):
            outputs["dirty_price_units_preview"] = float(target_notional) / float(dirty_price)
        outputs["market_fields"] = pd.DataFrame(
            [
                row
                for quote_identifier, row in bundle.quotes_by_identifier.items()
                if quote_identifier == identifier
            ]
        )

    position = valuation_service.build_valuation_position(
        bundle,
        market_data_set=market_data_set_key,
    )
    line_curves = {}
    resolved = {}
    pricing_context = None
    base_curve_handles_by_line = None
    if position.lines:
        try:
            pricing_context = curve_controller.prepare_pricing_context(
                position,
                valuation_date=valuation_datetime,
                market_data_set=market_data_set_key,
                use_latest_curve_observation=True,
            )
            line_curves, requirements, resolved, _primary, resolve_errors = (
                curve_controller.resolve_line_curves(
                    position,
                    market_data_set=market_data_set_key,
                    valuation_date=valuation_datetime,
                    use_latest_curve_observation=True,
                    pricing_context=pricing_context,
                )
            )
            outputs["curve_requirements"] = requirements
            errors.extend(resolve_errors)
            overlays = compute_observed_z_spread_overlays(
                position,
                context=pricing_context,
                discount_curves_by_line=curve_controller.z_spread_base_handles_by_line(line_curves),
                strict=False,
            )
            for overlay in overlays:
                if overlay.status == "computed" and overlay.z_spread_decimal is not None:
                    position.lines[overlay.line_index].metadata_json["observed_z_spread"] = float(
                        overlay.z_spread_decimal
                    )
            errors.extend(
                valuation_tables.diagnostics_to_errors(
                    [overlay for overlay in overlays if overlay.status != "computed"],
                    default_stage="z_spread",
                )
            )
            base_runtime = prepare_resolved_curve_scenario_runtime_overrides(
                position,
                CurveScenario(name="Base", default_shock=CurveBumpSpec()),
                line_curve_resolutions=line_curves,
                strict=False,
            )
            errors.extend(
                valuation_tables.diagnostics_to_errors(
                    base_runtime.errors,
                    default_stage="curve_resolution",
                )
            )
            base_curve_handles_by_line = base_runtime.base_curve_handles_by_line
        except Exception as exc:
            errors.append(
                {
                    "stage": "pricing_context",
                    "asset_identifier": identifier,
                    "message": str(exc),
                    "severity": "error",
                }
            )

    valuation_result = valuation_service.price_valuation_position(
        position,
        anchor_z_spread=pricing_context is None,
        curve_handles_by_line=base_curve_handles_by_line,
        pricing_context=pricing_context,
    )
    errors.extend(valuation_result.errors)
    outputs["price_breakdown"] = valuation_result.price_breakdown
    outputs["analytics_lines"] = valuation_result.analytics_lines
    outputs["analytics_totals"] = valuation_result.analytics_totals
    outputs["cashflows"] = valuation_result.cashflows
    outputs["total_base_price"] = valuation_result.total_price if position.lines else None

    if parallel_bp is not None and position.lines and line_curves:
        scenario = CurveScenario(
            name=f"Parallel {float(parallel_bp):g}bp",
            default_shock=CurveBumpSpec(parallel_bp=float(parallel_bp)),
        )
        line_curves = curve_controller._attach_scenario_handles(
            line_curves,
            resolved,
            scenario,
            errors,
        )
        scenario_result = price_resolved_curve_scenario(
            position,
            scenario,
            line_curve_resolutions=line_curves,
            strict=False,
        )
        errors.extend(
            valuation_tables.diagnostics_to_errors(
                scenario_result.errors,
                default_stage="scenario_pricing",
            )
        )
        line_impacts = pd.DataFrame(scenario_result.line_impacts)
        outputs["line_impacts"] = line_impacts
        outputs["portfolio_impacts"] = curve_controller.portfolio_impact_summary(
            line_impacts,
            scenario_name=scenario.name,
        )

    outputs["errors"] = errors
    return outputs


def result_frames(outputs: dict[str, Any]) -> dict[str, TabularFrameResponse]:
    """Serialize service dataframes using the shared canonical tabular contract."""

    frames = {
        "source_frame": dataframe_to_tabular_frame(
            outputs.get("source_frame"),
            frame_id="single_security.position_source",
            operation_id="singleSecurityPositionSourceFrame",
        ),
        "market_fields": dataframe_to_tabular_frame(
            outputs.get("market_fields"),
            frame_id="single_security.market_fields",
            operation_id="singleSecurityMarketFieldsFrame",
        ),
        "valuation_inputs": valuation_frames.valuation_inputs_dataframe_frame(
            outputs.get("valuation_inputs", pd.DataFrame()),
            operation_id="singleSecurityValuationInputsFrame",
        ),
        "price_breakdown": valuation_frames.price_breakdown_dataframe_frame(
            outputs.get("price_breakdown", pd.DataFrame()),
            operation_id="singleSecurityPriceBreakdownFrame",
        ),
        "analytics_lines": valuation_frames.analytics_lines_dataframe_frame(
            outputs.get("analytics_lines", pd.DataFrame()),
            operation_id="singleSecurityAnalyticsLinesFrame",
        ),
        "analytics_totals": valuation_frames.analytics_totals_dataframe_frame(
            outputs.get("analytics_totals", pd.DataFrame()),
            operation_id="singleSecurityAnalyticsTotalsFrame",
        ),
        "cashflows": valuation_frames.cashflows_dataframe_frame(
            outputs.get("cashflows", pd.DataFrame()),
            operation_id="singleSecurityCashflowsFrame",
        ),
        "line_impacts": valuation_frames.line_impacts_dataframe_frame(
            outputs.get("line_impacts", pd.DataFrame()),
            operation_id="singleSecurityLineImpactsFrame",
        ),
        "portfolio_impacts": valuation_frames.portfolio_impacts_dataframe_frame(
            outputs.get("portfolio_impacts", pd.DataFrame()),
            operation_id="singleSecurityPortfolioImpactsFrame",
        ),
        "pricing_errors": valuation_frames.errors_dataframe_frame(
            pd.DataFrame(outputs.get("errors", [])),
            operation_id="singleSecurityPricingErrorsFrame",
        ),
    }
    requirements = outputs.get("curve_requirements")
    if requirements is not None:
        frames["curve_requirements"] = curve_controller.curve_requirements_dataframe_frame(
            requirements,
            operation_id="singleSecurityCurveRequirementsFrame",
        )
    return frames


def _serialize_object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "to_json_dict"):
        return value.to_json_dict()
    try:
        payload = {
            key: item
            for key, item in vars(value).items()
            if not key.startswith("_") and isinstance(item, (str, int, float, bool, type(None)))
        }
    except TypeError:
        payload = {}
    return payload or {"repr": repr(value)}
