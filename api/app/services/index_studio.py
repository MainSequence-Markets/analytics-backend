"""Thin application service over the public ms-markets Formula Index APIs.

Index Studio reads and writes Markets through the Markets API (ms-markets ADR 0047): index
types, indexes, assets and formula indexes are ``msm.api`` row calls on the remote backend,
and the formula lifecycle (activate, retire) and the stored-formula preview are the Markets
API's index formula routes, called with the process's ``MarketsClient``. The Markets preview
frame sends epoch-millisecond times; this service returns them as ISO times, as the Index
Studio wire contract always has.

Two reads still need more than Markets offers: the observable picker reads each related
table's columns from the MetaTables catalog, and the formula-source search matches
identifiers ignoring separators only in the cached source catalog, because the Markets row
filter matches plain substrings.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, Thread
from time import monotonic
from typing import Any, Literal

import pandas as pd
from metatables import MetaTable
from msm.analytics.indices import (
    IndexFormulaDefinition,
    canonical_formula,
    validate_formula_contract,
)
from msm.api import Asset, FormulaIndex, Index, IndexType
from msm.client.client import API_PREFIX
from msm.constants import INDEX_TYPE_INTEREST_RATE_DEFINITION
from msm.services.indices import IndexFormulaDetail, IndexListRequest

from api.app.contracts.index_studio import (
    IndexStudioCatalogResponse,
    IndexStudioDraftRequest,
    IndexStudioFormulaSourceOption,
    IndexStudioFormulaSourceSearchResponse,
    IndexStudioIndexDetailResponse,
    IndexStudioIndexTypeResponse,
    IndexStudioIndexTypesResponse,
    IndexStudioLifecycleResponse,
    IndexStudioObservableOption,
    IndexStudioObservablesResponse,
    IndexStudioPreviewRequest,
    IndexStudioPreviewResponse,
    IndexStudioSaveResponse,
    IndexStudioValidationResponse,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
)
from src.marketsanalytics.platform.markets_api import filter_all, markets_client

_NUMERIC_TYPES = {
    "smallint",
    "integer",
    "bigint",
    "real",
    "float",
    "double precision",
    "numeric",
    "decimal",
    "int16",
    "int32",
    "int64",
    "float32",
    "float64",
}
_FORMULA_SOURCE_CATALOG_MAX_ROWS = 10_000
_FORMULA_SOURCE_SEARCH_CANDIDATES = 100
"""Rows each search filter asks for before ranking; more than a page holds."""
_FORMULA_SOURCE_SEARCH_CACHE_SECONDS = 5 * 60.0
_FORMULA_SOURCE_SEARCH_CACHE_MAX_ENTRIES = 256
_FORMULA_SOURCE_SEARCH_CACHE_LOCK = Lock()
_FORMULA_SOURCE_SEARCH_CACHE: dict[tuple[str, str, int], tuple[float, tuple[dict, ...]]] = {}
_FORMULA_SOURCE_SEARCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="index-studio-identity-search",
)
_FORMULA_SOURCE_CATALOG_CACHE_SECONDS = 30 * 60.0
_FORMULA_SOURCE_CATALOG_LOCK = Lock()
_FORMULA_SOURCE_CATALOG_CACHE: tuple[float, tuple[dict, ...]] | None = None
_INDEX_TYPE_CACHE_SECONDS = 30 * 60.0
_INDEX_TYPE_CACHE_LOCK = Lock()
_INDEX_TYPE_CACHE: tuple[float, IndexStudioIndexTypesResponse] | None = None
_INDEX_TYPE_REFRESHING = False
_LOGGER = logging.getLogger(__name__)
# Current project registry seed. The open MetaTable registry replaces it asynchronously.
_INDEX_TYPE_FALLBACK = (
    IndexStudioIndexTypeResponse(**INDEX_TYPE_INTEREST_RATE_DEFINITION.as_payload()),
    IndexStudioIndexTypeResponse(
        index_type="portfolio",
        display_name="Portfolio",
        description="Indexes that represent portfolio-level values or calculations.",
    ),
)


def index_studio_index_types() -> IndexStudioIndexTypesResponse:
    now = monotonic()
    cached = _INDEX_TYPE_CACHE
    if cached is not None and now - cached[0] < _INDEX_TYPE_CACHE_SECONDS:
        return cached[1]
    _start_index_type_refresh()
    return IndexStudioIndexTypesResponse(
        results=_INDEX_TYPE_FALLBACK,
        refreshing=True,
    )


def _start_index_type_refresh() -> None:
    global _INDEX_TYPE_REFRESHING
    with _INDEX_TYPE_CACHE_LOCK:
        if _INDEX_TYPE_REFRESHING:
            return
        _INDEX_TYPE_REFRESHING = True
    Thread(
        target=_refresh_index_type_cache,
        name="index-studio-index-types",
        daemon=True,
    ).start()


def _refresh_index_type_cache() -> None:
    global _INDEX_TYPE_CACHE, _INDEX_TYPE_REFRESHING
    try:
        response = _load_registered_index_types()
        with _INDEX_TYPE_CACHE_LOCK:
            _INDEX_TYPE_CACHE = (monotonic(), response)
    except Exception:
        _LOGGER.exception("Index Studio could not refresh the Index type registry")
    finally:
        with _INDEX_TYPE_CACHE_LOCK:
            _INDEX_TYPE_REFRESHING = False


def _load_registered_index_types() -> IndexStudioIndexTypesResponse:
    rows = filter_all(IndexType.filter, order_by=["display_name", "index_type"])
    return IndexStudioIndexTypesResponse(
        results=tuple(
            IndexStudioIndexTypeResponse(
                index_type=row.index_type,
                display_name=row.display_name,
                description=row.description,
            )
            for row in rows
        )
    )


def index_studio_catalog(
    *,
    search: str = "",
    index_type: str | None = None,
    calculation_method: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> IndexStudioCatalogResponse:
    if calculation_method:
        rows = Index.filter(
            calculation_method=calculation_method,
            index_type=index_type,
            limit=500,
        )
        query = search.strip().lower()
        if query:
            rows = [
                row
                for row in rows
                if query
                in " ".join(
                    [
                        row.unique_identifier,
                        row.display_name,
                        row.description or "",
                    ]
                ).lower()
            ]
        rows.sort(key=lambda row: (row.display_name.lower(), row.unique_identifier.lower()))
        return IndexStudioCatalogResponse(
            count=len(rows),
            limit=limit,
            offset=offset,
            results=tuple(rows[offset : offset + limit]),
        )
    page = Index.list_page(
        IndexListRequest(
            search=search,
            index_type=index_type,
            limit=limit,
            offset=offset,
        )
    )
    return IndexStudioCatalogResponse(
        count=page.count,
        limit=page.limit,
        offset=page.offset,
        results=page.results,
    )


def index_studio_detail(identifier: str) -> IndexStudioIndexDetailResponse:
    index = _require_index(identifier)
    formulas = Index.list_formulas(index.uid) if index.calculation_method == "formula" else ()
    active_formula: IndexFormulaDetail | None = None
    active = (
        FormulaIndex.get_by_identifier(identifier)
        if index.calculation_method == "formula"
        else None
    )
    if active is not None and active.definition.uid is not None:
        active_formula = Index.get_formula(index.uid, active.definition.uid)
    return IndexStudioIndexDetailResponse(
        index=index,
        formulas=formulas,
        active_formula=active_formula,
    )


def index_studio_formula(identifier: str, definition_uid: uuid.UUID) -> IndexFormulaDetail:
    index = _require_index(identifier)
    detail = Index.get_formula(index.uid, definition_uid)
    if detail is None:
        raise LookupError(f"Formula {definition_uid} was not found for {identifier!r}.")
    return detail


def index_studio_formula_source_search(
    *,
    kind: Literal["asset", "index", "all"],
    query: str,
    limit: int = 20,
) -> IndexStudioFormulaSourceSearchResponse:
    normalized = query.strip()
    if len(normalized) < 2:
        return IndexStudioFormulaSourceSearchResponse(results=())

    catalog = _cached_formula_source_catalog()
    if catalog is not None:
        catalog_rows = _filter_formula_source_catalog(
            catalog,
            kind=kind,
            query=normalized,
            limit=limit,
        )
        if catalog_rows:
            return _formula_source_response(catalog_rows)

    cache_key = (kind, normalized.casefold(), limit)
    now = monotonic()
    cache_hit = False
    with _FORMULA_SOURCE_SEARCH_CACHE_LOCK:
        cached = _FORMULA_SOURCE_SEARCH_CACHE.get(cache_key)
        if cached is not None and now - cached[0] <= _FORMULA_SOURCE_SEARCH_CACHE_SECONDS:
            rows = cached[1]
            cache_hit = True
        else:
            rows = ()
    if not cache_hit:
        resolved_rows = _formula_source_search_rows(kind=kind, query=normalized, limit=limit)
        rows = tuple(dict(row) for row in resolved_rows)
        with _FORMULA_SOURCE_SEARCH_CACHE_LOCK:
            if len(_FORMULA_SOURCE_SEARCH_CACHE) >= _FORMULA_SOURCE_SEARCH_CACHE_MAX_ENTRIES:
                oldest_key = min(
                    _FORMULA_SOURCE_SEARCH_CACHE,
                    key=lambda key: _FORMULA_SOURCE_SEARCH_CACHE[key][0],
                )
                _FORMULA_SOURCE_SEARCH_CACHE.pop(oldest_key, None)
            _FORMULA_SOURCE_SEARCH_CACHE[cache_key] = (monotonic(), rows)
    return _formula_source_response(rows)


def index_studio_formula_source_catalog() -> IndexStudioFormulaSourceSearchResponse:
    """Return the small canonical identity catalog used by the browser picker."""

    global _FORMULA_SOURCE_CATALOG_CACHE
    cached = _cached_formula_source_catalog()
    if cached is not None:
        return _formula_source_response(cached)
    with _FORMULA_SOURCE_CATALOG_LOCK:
        cached = _cached_formula_source_catalog()
        if cached is not None:
            return _formula_source_response(cached)
        rows = tuple(_formula_source_catalog_rows())
        _FORMULA_SOURCE_CATALOG_CACHE = (monotonic(), rows)
        return _formula_source_response(rows)


def _formula_source_response(rows) -> IndexStudioFormulaSourceSearchResponse:
    return IndexStudioFormulaSourceSearchResponse(
        results=tuple(
            IndexStudioFormulaSourceOption(
                uid=row["uid"],
                identifier=str(row["identifier"]),
                label=str(row["label"]),
                kind=row["kind"],
                type_code=(str(row["type_code"]) if row.get("type_code") else None),
            )
            for row in rows
        )
    )


def _cached_formula_source_catalog() -> tuple[dict, ...] | None:
    cached = _FORMULA_SOURCE_CATALOG_CACHE
    if cached is None or monotonic() - cached[0] > _FORMULA_SOURCE_CATALOG_CACHE_SECONDS:
        return None
    return cached[1]


def _filter_formula_source_catalog(
    rows,
    *,
    kind: Literal["asset", "index", "all"],
    query: str,
    limit: int,
) -> list[dict]:
    needle = _compact_search_text(query)
    matches = []
    for row in rows:
        if kind != "all" and row.get("kind") != kind:
            continue
        identifier = _compact_search_text(str(row.get("identifier") or ""))
        label = _compact_search_text(str(row.get("label") or ""))
        type_code = _compact_search_text(str(row.get("type_code") or ""))
        if needle not in identifier and needle not in label and needle not in type_code:
            continue
        rank = (
            0
            if identifier == needle
            else 1
            if identifier.startswith(needle)
            else 2
            if needle in identifier
            else 3
            if label.startswith(needle)
            else 4
        )
        matches.append((rank, label, identifier, str(row.get("uid") or ""), row))
    matches.sort(key=lambda item: item[:4])
    return [dict(item[4]) for item in matches[:limit]]


def _formula_source_catalog_rows() -> list[dict]:
    """Every Index and Asset identity, at most ``_FORMULA_SOURCE_CATALOG_MAX_ROWS``.

    Indexes are few and read first; assets fill the rest of the bound in identifier order.
    """

    indexes = filter_all(
        Index.filter,
        order_by="unique_identifier",
        max_rows=_FORMULA_SOURCE_CATALOG_MAX_ROWS,
    )
    assets = filter_all(
        Asset.filter,
        order_by="unique_identifier",
        max_rows=_FORMULA_SOURCE_CATALOG_MAX_ROWS - len(indexes),
    )
    rows = [*(_asset_source_row(asset) for asset in assets), *map(_index_source_row, indexes)]
    rows.sort(
        key=lambda row: (
            str(row.get("kind") or ""),
            str(row.get("label") or "").casefold(),
            str(row.get("identifier") or "").casefold(),
        )
    )
    return rows


def _formula_source_search_rows(
    *,
    kind: Literal["asset", "index", "all"],
    query: str,
    limit: int,
) -> list[dict]:
    """Search Asset and Index identities with bounded concurrent row filters.

    Formula authoring needs only identity rows. It must not wait for the portfolio,
    Valmer-vector, or pricing runtime and it must not run the counted Index catalog query.
    The Markets row filter matches a case-insensitive substring of one column, so the asset
    branch filters identifiers and the index branch identifiers, names and descriptions;
    both run concurrently, and the candidates are ranked here as the catalog ranks them.
    """

    needle = query.strip()
    candidates = max(int(limit), _FORMULA_SOURCE_SEARCH_CANDIDATES)
    branches = []
    if kind in {"asset", "all"}:
        branches.append(
            _FORMULA_SOURCE_SEARCH_EXECUTOR.submit(_asset_source_candidates, needle, candidates)
        )
    if kind in {"index", "all"}:
        branches.append(
            _FORMULA_SOURCE_SEARCH_EXECUTOR.submit(_index_source_candidates, needle, candidates)
        )
    rows = [row for branch in branches for row in branch.result()]
    compact_needle = _compact_search_text(query)
    ranked = sorted(
        rows,
        key=lambda row: (
            _source_search_rank(row, compact_needle),
            str(row.get("label") or "").casefold(),
            str(row.get("identifier") or "").casefold(),
            str(row.get("uid") or ""),
        ),
    )
    return ranked[:limit]


def _asset_source_candidates(needle: str, limit: int) -> list[dict]:
    return [
        _asset_source_row(asset)
        for asset in Asset.filter(
            unique_identifier_contains=needle,
            limit=limit,
            order_by="unique_identifier",
        )
    ]


def _index_source_candidates(needle: str, limit: int) -> list[dict]:
    found: dict[str, Any] = {}
    for column in ("unique_identifier", "display_name", "description"):
        for index in Index.filter(
            limit=limit,
            order_by="unique_identifier",
            **{f"{column}_contains": needle},
        ):
            found.setdefault(str(index.uid), index)
    return [_index_source_row(index) for index in found.values()]


def _source_search_rank(row: Mapping[str, Any], compact_needle: str) -> int:
    identifier = _compact_search_text(str(row.get("identifier") or ""))
    if identifier == compact_needle:
        return 0
    if identifier.startswith(compact_needle):
        return 1
    if row.get("kind") == "asset":
        return 2
    if compact_needle in identifier:
        return 2
    if _compact_search_text(str(row.get("label") or "")).startswith(compact_needle):
        return 3
    return 4


def _asset_source_row(asset: Any) -> dict:
    return {
        "uid": asset.uid,
        "identifier": asset.unique_identifier,
        "label": asset.unique_identifier,
        "kind": "asset",
        "type_code": asset.asset_type,
    }


def _index_source_row(index: Any) -> dict:
    return {
        "uid": index.uid,
        "identifier": index.unique_identifier,
        "label": index.display_name,
        "kind": "index",
        "type_code": index.index_type,
    }


def _compact_search_text(value: str) -> str:
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE).casefold()


def index_studio_formula_observables(
    *,
    kind: Literal["asset", "index"],
    source_uid: uuid.UUID,
) -> IndexStudioObservablesResponse:
    source = Asset.get_by_uid(source_uid) if kind == "asset" else Index.get_by_uid(source_uid)
    if source is None:
        raise LookupError(f"{kind.title()} {source_uid} was not found.")
    source_option = IndexStudioFormulaSourceOption(
        uid=source.uid,
        identifier=source.unique_identifier,
        label=(source.display_name if kind == "index" else source.unique_identifier),
        kind=kind,
        type_code=(source.index_type if kind == "index" else source.asset_type),
    )
    related = (
        Asset.list_related_meta_tables(source.uid, numeric=True, timestamped=True)
        if kind == "asset"
        else Index.list_related_meta_tables(source.uid, numeric=True, timestamped=True)
    )
    identity_column = "asset_identifier" if kind == "asset" else "index_identifier"
    options: list[IndexStudioObservableOption] = []
    for relation in related:
        if relation.meta_table_uid is None:
            continue
        table = MetaTable.get_by_uid(relation.meta_table_uid)
        if table is None or table.time_indexed is not True:
            continue
        column_names = {column.name for column in table.columns}
        if identity_column not in column_names:
            continue
        for column in table.columns:
            if column.name in {"time_index", identity_column} or not _numeric(column.data_type):
                continue
            expression = (
                f"{kind}[{json.dumps(source.unique_identifier, ensure_ascii=True)}].{column.name}"
            )
            options.append(
                IndexStudioObservableOption(
                    meta_table_uid=uuid.UUID(str(table.uid)),
                    table_identifier=table.identifier or table.physical_table_name,
                    table_label=relation.label,
                    observable=column.name,
                    data_type=str(column.data_type),
                    reference_expression=expression,
                )
            )
    options.sort(key=lambda item: (item.table_label.lower(), item.observable.lower()))
    return IndexStudioObservablesResponse(source=source_option, results=tuple(options))


def index_studio_validate(request: IndexStudioDraftRequest) -> IndexStudioValidationResponse:
    if request.identity.calculation_method == "custom":
        return IndexStudioValidationResponse()
    definition = _definition(request)
    digest = validate_formula_contract(definition, request.inputs)
    return IndexStudioValidationResponse(
        canonical_formula=canonical_formula(definition.formula),
        definition_hash=digest,
        definition=definition.model_copy(update={"definition_hash": digest}),
        inputs=request.inputs,
    )


def index_studio_save(request: IndexStudioDraftRequest) -> IndexStudioSaveResponse:
    identity = request.identity
    if identity.calculation_method == "custom":
        index = Index.upsert(**identity.model_dump())
        return IndexStudioSaveResponse(index=index)

    definition = _definition(request)
    existing = Index.get_by_unique_identifier(identity.unique_identifier)
    prior_hashes = (
        {item.definition_hash for item in Index.list_formulas(existing.uid)}
        if existing is not None and existing.calculation_method == "formula"
        else set()
    )
    digest = validate_formula_contract(definition, request.inputs)
    saved = FormulaIndex.upsert(
        unique_identifier=identity.unique_identifier,
        index_type=identity.index_type,
        display_name=identity.display_name,
        definition=definition,
        inputs=request.inputs,
        value_format=identity.value_format,
        value_suffix=identity.value_suffix,
        description=identity.description,
        metadata_json=identity.metadata_json,
    )
    return IndexStudioSaveResponse(
        index=saved.index,
        definition=saved.definition,
        inputs=saved.inputs,
        reused_existing_definition=digest in prior_hashes,
    )


def index_studio_activate(
    identifier: str, definition_uid: uuid.UUID
) -> IndexStudioLifecycleResponse:
    """Activate a draft through ``POST /index/{uid}/formulas/{definition_uid}/activate/``."""

    index = _require_index(identifier)
    detail = _index_formula_route(index, identifier, definition_uid, "activate")
    return IndexStudioLifecycleResponse(
        status="active",
        index=index,
        definition=_definition_from_detail(detail),
    )


def index_studio_retire(
    identifier: str,
    definition_uid: uuid.UUID,
    *,
    valid_to=None,
) -> IndexStudioLifecycleResponse:
    """Retire a version through ``POST /index/{uid}/formulas/{definition_uid}/retire/``."""

    index = _require_index(identifier)
    detail = _index_formula_route(
        index,
        identifier,
        definition_uid,
        "retire",
        body={"valid_to": None if valid_to is None else pd.Timestamp(valid_to).isoformat()},
    )
    return IndexStudioLifecycleResponse(
        status="retired",
        index=index,
        definition=_definition_from_detail(detail),
    )


def index_studio_preview(
    identifier: str,
    definition_uid: uuid.UUID,
    request: IndexStudioPreviewRequest,
) -> IndexStudioPreviewResponse:
    """Calculate a stored formula through the Markets preview route, persisting nothing.

    ``POST /index/{uid}/formulas/{definition_uid}/preview/`` reads the pinned sources as the
    Markets workload and returns epoch-millisecond times; they are returned here as ISO times.
    """

    index = _require_index(identifier)
    frame = _index_formula_route(
        index,
        identifier,
        definition_uid,
        "preview",
        body={"start": request.start.isoformat(), "end": request.end.isoformat()},
    )
    return IndexStudioPreviewResponse(
        index_identifier=identifier,
        definition_uid=definition_uid,
        values=dataframe_to_tabular_frame(
            _preview_values(frame),
            frame_id="index_studio.formula_preview.values",
            operation_id="indexStudioPreviewFormula",
            source_context={"index_identifier": identifier, "definition_uid": str(definition_uid)},
            # The canonical long time-series meta; the previous ``timeColumn``/``valueColumns``
            # keys are not part of ``core.tabular_frame@v1`` and failed validation.
            time_series={
                "shape": "long",
                "timeField": "time_index",
                "valueField": "value",
                "seriesField": "index_identifier",
                "sorted": True,
            },
        ),
    )


_PREVIEW_COLUMNS = (
    "time_index",
    "index_identifier",
    "value",
    "definition_uid",
    "observation_status",
    "source_as_of",
    "metadata_json",
)
_PREVIEW_EPOCH_MS_COLUMNS = ("time_index", "source_as_of")


def _preview_values(frame: Mapping[str, Any]) -> pd.DataFrame:
    """The Markets preview frame as the formula result values: UTC times, float values."""

    columns = list(frame.get("columns") or _PREVIEW_COLUMNS)
    values = pd.DataFrame(list(frame.get("rows") or []))
    for column in columns:
        if column not in values.columns:
            values[column] = None
    values = values[columns]
    for column in _PREVIEW_EPOCH_MS_COLUMNS:
        if column in values.columns:
            values[column] = pd.to_datetime(values[column], unit="ms", utc=True)
    if "value" in values.columns:
        values["value"] = pd.to_numeric(values["value"], errors="coerce").astype(float)
    return values


def _index_formula_route(
    index: Index,
    identifier: str,
    definition_uid: uuid.UUID,
    action: Literal["activate", "retire", "preview"],
    *,
    body: Mapping[str, Any] | None = None,
) -> Any:
    try:
        return markets_client().request(
            "POST",
            f"{API_PREFIX}/index/{index.uid}/formulas/{definition_uid}/{action}/",
            json=None if body is None else dict(body),
        )
    except LookupError as exc:
        raise LookupError(f"Formula {definition_uid} was not found for {identifier!r}.") from exc


def _definition_from_detail(detail: Mapping[str, Any]) -> IndexFormulaDefinition:
    """The formula definition fields of a Markets ``IndexFormulaDetail`` response."""

    fields = IndexFormulaDefinition.model_fields
    return IndexFormulaDefinition.model_validate(
        {key: value for key, value in detail.items() if key in fields}
    )


def _definition(request: IndexStudioDraftRequest) -> IndexFormulaDefinition:
    if request.formula is None:
        raise ValueError("formula definition is required")
    return IndexFormulaDefinition(status="draft", **request.formula.model_dump())


def _require_index(identifier: str) -> Index:
    index = Index.get_by_unique_identifier(identifier)
    if index is None:
        raise LookupError(f"Index {identifier!r} was not found.")
    return index


def _numeric(value) -> bool:
    normalized = " ".join(str(value or "").strip().lower().replace("_", " ").split())
    return normalized in _NUMERIC_TYPES or normalized.startswith(("numeric(", "decimal("))


__all__ = [name for name in globals() if name.startswith("index_studio_")]
