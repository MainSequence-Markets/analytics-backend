"""Asset, instrument, and quote loading for analytics valuation."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

import pandas as pd

from src.marketsanalytics.local_valmer.vector_quotes import (
    normalize_quote_frame,
    read_latest_valuation_quotes,
)
from src.marketsanalytics.settings import VALUATION_COLUMN

AssetResolver = Callable[[Sequence[str]], Mapping[str, Any] | Sequence[Any]]
InstrumentLoader = Callable[[Sequence[Any]], Mapping[uuid.UUID, Any]]
QuoteReader = Callable[[Sequence[str], dt.datetime | None], pd.DataFrame]


def resolve_assets_by_identifier(
    asset_identifiers: Iterable[str],
    *,
    resolver: AssetResolver | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Resolve asset rows by Valmer/project asset identifier in one query."""

    identifiers = _clean_identifiers(asset_identifiers)
    if not identifiers:
        return {}, []
    resolver_fn = resolver or _default_asset_resolver()
    assets_by_identifier = _assets_by_identifier(resolver_fn(identifiers))

    errors = [
        _error("asset_resolution", identifier, f"asset identifier {identifier!r} was not found")
        for identifier in identifiers
        if identifier not in assets_by_identifier
    ]
    return assets_by_identifier, errors


def load_current_instruments(
    assets: Sequence[Any],
    *,
    loader: InstrumentLoader | None = None,
    batch_size: int = 1000,
) -> tuple[dict[uuid.UUID, Any], list[dict[str, Any]]]:
    """Load current pricing instruments for assets through the batch API."""

    unique_assets = _dedupe_assets(assets)
    if not unique_assets:
        return {}, []

    try:
        instruments_by_asset_uid = _load_current_instruments_by_asset_uid(
            unique_assets,
            loader=loader,
            batch_size=batch_size,
        )
    except Exception as exc:
        return {}, [
            _error(
                "pricing_details",
                _asset_identifier(asset),
                f"batch instrument loading failed: {exc}",
                asset_uid=getattr(asset, "uid", None),
            )
            for asset in unique_assets
        ]

    errors = []
    for asset in unique_assets:
        asset_uid = _uuid_key(getattr(asset, "uid", None))
        if asset_uid not in instruments_by_asset_uid:
            errors.append(
                _error(
                    "pricing_details",
                    _asset_identifier(asset),
                    "current pricing details are missing",
                    asset_uid=asset_uid,
                )
            )
    return instruments_by_asset_uid, errors


def read_latest_valmer_quotes(
    asset_identifiers: Iterable[str],
    *,
    as_of: dt.datetime | pd.Timestamp | None = None,
    reader: QuoteReader | None = None,
    valuation_column: str = VALUATION_COLUMN,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Read latest Valmer quote rows and return errors for missing dirty quotes."""

    identifiers = _clean_identifiers(asset_identifiers)
    if not identifiers:
        return pd.DataFrame(), []
    as_of_dt = _to_datetime(as_of)
    reader_fn = reader or (
        lambda identifiers, target: read_latest_valuation_quotes(
            identifiers,
            target,
            valuation_column=valuation_column,
        )
    )
    try:
        frame = reader_fn(identifiers, as_of_dt)
    except Exception as exc:
        return pd.DataFrame(), [
            _error("valmer_quote", identifier, f"Valmer quote read failed: {exc}")
            for identifier in identifiers
        ]

    quotes = normalize_quote_frame(frame, valuation_column=valuation_column)
    available = set(quotes["asset_identifier"].dropna().astype(str)) if not quotes.empty else set()
    errors: list[dict[str, Any]] = []
    for identifier in identifiers:
        if identifier not in available:
            errors.append(_error("valmer_quote", identifier, "latest Valmer quote is missing"))
            continue
        dirty = quotes.loc[quotes["asset_identifier"] == identifier, valuation_column]
        if dirty.empty or pd.isna(dirty.iloc[-1]):
            errors.append(
                _error(
                    "valmer_quote",
                    identifier,
                    f"latest Valmer {valuation_column!r} quote is missing",
                )
            )
    return quotes, errors


def _assets_by_identifier(resolved_assets: Mapping[str, Any] | Sequence[Any]) -> dict[str, Any]:
    if isinstance(resolved_assets, Mapping):
        return {str(identifier): asset for identifier, asset in resolved_assets.items()}

    out: dict[str, Any] = {}
    for asset in resolved_assets:
        identifier = _asset_identifier(asset)
        if identifier is not None:
            out.setdefault(identifier, asset)
    return out


def _default_asset_resolver() -> AssetResolver:
    def _resolver(asset_identifiers: Sequence[str]) -> Mapping[str, Any]:
        from msm.api.assets import Asset

        return Asset.get_many_by_unique_identifier(asset_identifiers)

    return _resolver


def _load_current_instruments_by_asset_uid(
    assets: Sequence[Any],
    *,
    loader: InstrumentLoader | None = None,
    batch_size: int = 1000,
) -> dict[uuid.UUID, Any]:
    unique_assets = _dedupe_assets(assets)
    if not unique_assets:
        return {}
    if loader is None:
        from msm_pricing.api.instruments import load_instruments_from_assets

        loaded = load_instruments_from_assets(
            unique_assets,
            batch_size=batch_size,
            allow_missing=True,
        )
    else:
        loaded = loader(unique_assets)
    return {
        asset_uid: value
        for key, value in dict(loaded).items()
        if (asset_uid := _uuid_key(key)) is not None
    }


def _dedupe_assets(assets: Sequence[Any]) -> list[Any]:
    seen: set[uuid.UUID] = set()
    out: list[Any] = []
    for asset in assets:
        asset_uid = _uuid_key(getattr(asset, "uid", None))
        if asset_uid is None or asset_uid in seen:
            continue
        seen.add(asset_uid)
        out.append(asset)
    return out


def _clean_identifiers(asset_identifiers: Iterable[str]) -> list[str]:
    identifiers: list[str] = []
    seen: set[str] = set()
    for value in asset_identifiers:
        if value is None:
            continue
        identifier = str(value).strip()
        if not identifier or identifier.lower() in {"nan", "none"} or identifier in seen:
            continue
        seen.add(identifier)
        identifiers.append(identifier)
    return identifiers


def _asset_identifier(asset: Any) -> str | None:
    value = getattr(asset, "unique_identifier", None) or getattr(asset, "asset_identifier", None)
    if value in (None, ""):
        return None
    return str(value)


def _uuid_key(value: Any) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    return uuid.UUID(str(value))


def _to_datetime(value: dt.datetime | pd.Timestamp | None) -> dt.datetime | None:
    if value is None:
        return None
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


def _error(
    stage: str,
    asset_identifier: Any,
    message: str,
    *,
    asset_uid: Any = None,
) -> dict[str, Any]:
    return {
        "stage": stage,
        "asset_identifier": None if asset_identifier in (None, "") else str(asset_identifier),
        "asset_uid": None if asset_uid in (None, "") else str(asset_uid),
        "message": message,
    }
