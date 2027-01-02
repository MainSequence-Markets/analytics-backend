"""Analytics API Command Center tabular-frame helpers."""

from __future__ import annotations

import datetime as dt
import decimal
import math
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import pandas as pd

from api.app.contracts.tabular_frame import (
    TabularFrameFieldResponse,
    TabularFrameMetaResponse,
    TabularFrameResponse,
    TabularFrameSourceResponse,
    build_tabular_field,
    build_tabular_frame,
)

FieldSpec = Mapping[str, Any] | TabularFrameFieldResponse
VisualSpec = Mapping[str, Any]
MAX_TABLE_VISUAL_DECIMALS = 6


def dataframe_to_tabular_frame(
    frame: pd.DataFrame | None,
    *,
    frame_id: str,
    operation_id: str,
    source_context: Mapping[str, Any] | None = None,
    field_specs: Sequence[FieldSpec] | Mapping[str, FieldSpec] | None = None,
    visual_specs: Mapping[str, VisualSpec] | None = None,
    time_series: Mapping[str, Any] | None = None,
    status: str = "ready",
    error: str | None = None,
) -> TabularFrameResponse:
    """Convert a dataframe into the canonical Command Center tabular-frame response."""

    normalized = pd.DataFrame() if frame is None else frame.copy()
    columns = [str(column) for column in normalized.columns]
    rows = [
        {str(key): _jsonable(value) for key, value in row.items()}
        for row in normalized.to_dict(orient="records")
    ]
    fields = _field_responses(normalized, field_specs)
    meta_payload: dict[str, Any] = {}
    if time_series:
        meta_payload["timeSeries"] = dict(time_series)
    if visual_specs:
        normalized_visual_specs = _table_visual_specs(visual_specs)
        if normalized_visual_specs:
            meta_payload["tableVisuals"] = {"columns": normalized_visual_specs}
    meta = TabularFrameMetaResponse.model_validate(meta_payload) if meta_payload else None
    context = {"frame_id": frame_id, "operation_id": operation_id}
    if source_context:
        context.update({str(key): _jsonable(value) for key, value in source_context.items()})
    return build_tabular_frame(
        rows=rows,
        columns=columns,
        fields=fields,
        status=status,
        error=error,
        meta=meta,
        source=TabularFrameSourceResponse(
            kind="api",
            id=operation_id,
            label=frame_id,
            context=context,
        ),
    )


def empty_frame(
    *,
    columns: Sequence[str],
    frame_id: str,
    operation_id: str,
    field_specs: Sequence[FieldSpec] | Mapping[str, FieldSpec] | None = None,
    visual_specs: Mapping[str, VisualSpec] | None = None,
    time_series: Mapping[str, Any] | None = None,
    source_context: Mapping[str, Any] | None = None,
) -> TabularFrameResponse:
    """Build an empty but schema-carrying tabular frame."""

    return dataframe_to_tabular_frame(
        pd.DataFrame(columns=list(columns)),
        frame_id=frame_id,
        operation_id=operation_id,
        field_specs=field_specs,
        visual_specs=visual_specs,
        time_series=time_series,
        source_context=source_context,
    )


def frame_to_dataframe(response: Mapping[str, Any] | TabularFrameResponse | None) -> pd.DataFrame:
    """Normalize a canonical tabular-frame response back into a dataframe."""

    if response is None:
        return pd.DataFrame()
    payload = (
        response.model_dump(mode="json", by_alias=True)
        if hasattr(response, "model_dump")
        else response
    )
    rows = payload.get("rows") or []
    columns = payload.get("columns") or []
    frame = pd.DataFrame(rows)
    for column in columns:
        if column not in frame.columns:
            frame[column] = pd.NA
    if columns:
        frame = frame[list(columns)]
    for column in frame.columns:
        lowered = str(column).lower()
        if (
            lowered.endswith("_date")
            or lowered.endswith("_time")
            or lowered
            in {
                "time_index",
                "weights_date",
                "valuation_date",
                "quote_time_index",
                "cashflow_date",
            }
        ):
            converted = pd.to_datetime(frame[column], utc=True, errors="coerce")
            if converted.notna().any():
                frame[column] = converted
    return frame


def hidden() -> dict[str, Any]:
    return {"visible": False}


def percent(decimals: int = 4) -> dict[str, Any]:
    return {"format": "percent", "decimals": _visual_decimals(decimals)}


def number(decimals: int = 4) -> dict[str, Any]:
    return {"format": "number", "decimals": _visual_decimals(decimals)}


def currency(decimals: int = 2) -> dict[str, Any]:
    return {"format": "currency", "decimals": _visual_decimals(decimals)}


def _visual_decimals(decimals: int) -> int:
    if not isinstance(decimals, int) or isinstance(decimals, bool):
        raise TypeError("Table visual decimals must be an integer.")
    if not 0 <= decimals <= MAX_TABLE_VISUAL_DECIMALS:
        raise ValueError(
            f"Table visual decimals must be between 0 and {MAX_TABLE_VISUAL_DECIMALS}."
        )
    return decimals


def datetime_visual() -> dict[str, Any]:
    # Datetime display belongs to the field type. Older Command Center SDK table
    # visual contracts reject `format="datetime"`, so keep this visual spec empty.
    return {}


def _table_visual_specs(
    visual_specs: Mapping[str, VisualSpec],
) -> dict[str, VisualSpec]:
    """Keep table visuals within the SDK-supported display contract."""

    normalized: dict[str, VisualSpec] = {}
    for column, spec in visual_specs.items():
        cleaned = dict(spec)
        if cleaned:
            normalized[str(column)] = cleaned
    return normalized


def field(
    key: str,
    field_type: str,
    *,
    label: str | None = None,
    nullable: bool | None = True,
    description: str | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "type": field_type,
        "label": label,
        "nullable": nullable,
        "description": description,
        "provenance": "backend",
    }


def _field_responses(
    frame: pd.DataFrame,
    field_specs: Sequence[FieldSpec] | Mapping[str, FieldSpec] | None,
) -> list[TabularFrameFieldResponse]:
    if field_specs is None:
        return [
            build_tabular_field(
                str(column),
                label=str(column).replace("_", " ").title(),
                field_type=_infer_field_type(frame[column]) if column in frame else "unknown",
                provenance="inferred",
            )
            for column in frame.columns
        ]
    specs = list(field_specs.values()) if isinstance(field_specs, Mapping) else list(field_specs)
    fields: list[TabularFrameFieldResponse] = []
    for spec in specs:
        if isinstance(spec, TabularFrameFieldResponse):
            fields.append(spec)
        else:
            fields.append(TabularFrameFieldResponse.model_validate(dict(spec)))
    return fields


def _infer_field_type(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "integer"
    if pd.api.types.is_float_dtype(series) or pd.api.types.is_numeric_dtype(series):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"
    sample = next((value for value in series.tolist() if not _is_missing(value)), None)
    if isinstance(sample, bool):
        return "boolean"
    if isinstance(sample, int) and not isinstance(sample, bool):
        return "integer"
    if isinstance(sample, float):
        return "number"
    if isinstance(sample, dt.datetime):
        return "datetime"
    if isinstance(sample, dt.date):
        return "date"
    if isinstance(sample, (dict, list, tuple)):
        return "json"
    return "string"


def _jsonable(value: Any) -> Any:
    if _is_missing(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "item"):
        try:
            return _jsonable(value.item())
        except (TypeError, ValueError):
            pass
    return value


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    if isinstance(result, bool):
        return result
    return False
