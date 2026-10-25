"""Candidate ``msm_pricing`` APIs for attached discount-curve storage reads."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pandas as pd


def binding_storage_table_uid(binding: Any) -> str:
    """Return the storage-table uid a pricing market-data binding points at, or ``""``.

    ms-markets 3.0 renamed the binding field ``data_node_uid`` to ``storage_table_uid``;
    3.x keeps the old name as a deprecated alias and 4.0 removes it. Reading the new name
    first works on 2.x, 3.x and 4.x, where a ``getattr`` default on the old name would
    silently return ``""`` under 4.0.
    """

    if binding is None:
        return ""
    for field_name in ("storage_table_uid", "data_node_uid"):
        value = getattr(binding, field_name, None)
        if value not in (None, ""):
            return str(value)
    return ""


def discount_curve_data_interface(source_binding: Any) -> Any:
    """Reuse attached curve storage when it matches the selected source binding."""

    from metatables import TimeIndexTableRef
    from msm_pricing.data_interface import MSDataInterface
    from msm_pricing.data_nodes.curves.storage import DiscountCurvesStorage
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    configuration = {
        "data_node_uids": {
            PRICING_CONCEPT_DISCOUNT_CURVES: source_binding.data_node_uid,
        }
    }
    attached_meta_table = DiscountCurvesStorage.get_meta_table()
    attached_uid = DiscountCurvesStorage.get_meta_table_uid()
    if attached_meta_table is None or str(attached_uid or "") != str(source_binding.data_node_uid):
        return MSDataInterface(market_data_configuration=configuration)

    attached_table_ref = TimeIndexTableRef.from_meta_table(attached_meta_table)

    class AttachedDiscountCurveDataInterface(MSDataInterface):
        def _data_node_for_concept(self, concept_key: str, *, market_data_set=None):
            if concept_key == PRICING_CONCEPT_DISCOUNT_CURVES:
                return attached_table_ref
            return super()._data_node_for_concept(concept_key, market_data_set=market_data_set)

    return AttachedDiscountCurveDataInterface(market_data_configuration=configuration)


def latest_discount_curve_observations(
    interface: Any,
    curve_identifiers: Sequence[str],
) -> dict[str, tuple[Mapping[str, Any], dt.datetime]]:
    """Read exact latest curve rows using per-identity update statistics."""

    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    requested = list(dict.fromkeys(str(value) for value in curve_identifiers if str(value)))
    if not requested:
        return {}
    data_node = interface._data_node_for_concept(PRICING_CONCEPT_DISCOUNT_CURVES)
    update_statistics = data_node.get_update_statistics()
    latest_dates = {
        identifier: update_statistics.get_last_update_for_identity(identifier)
        for identifier in requested
    }
    available = [
        (identifier, target_date)
        for identifier, target_date in latest_dates.items()
        if target_date is not None
    ]
    if not available:
        return {}

    def read_latest(identifier: str, target_date: dt.datetime) -> pd.DataFrame:
        return data_node.get_df_between_dates(
            start_date=target_date,
            end_date=target_date + dt.timedelta(days=1),
            great_or_equal=True,
            less_or_equal=False,
            dimension_filters={"curve_identifier": [identifier]},
        )

    with ThreadPoolExecutor(max_workers=min(8, len(available))) as executor:
        frames = dict(
            zip(
                (identifier for identifier, _ in available),
                executor.map(lambda item: read_latest(*item), available),
                strict=True,
            )
        )

    observations: dict[str, tuple[Mapping[str, Any], dt.datetime]] = {}
    for identifier in requested:
        curve_frame = frames.get(identifier)
        if curve_frame is None or curve_frame.empty:
            continue
        rows = curve_frame.reset_index()
        identity_rows = rows.loc[rows["curve_identifier"].astype(str).eq(identifier)]
        if identity_rows.empty:
            continue
        row = identity_rows.sort_values("time_index").iloc[-1].to_dict()
        effective_date = to_utc_datetime(row.get("time_index"))
        if effective_date is None:
            continue
        observation = interface._discount_curve_observation_from_row(
            row=row,
            curve_name=identifier,
        )
        observations[identifier] = (observation, effective_date)
    return observations


def to_utc_datetime(value: Any) -> dt.datetime | None:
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


__all__ = [
    "discount_curve_data_interface",
    "latest_discount_curve_observations",
]
