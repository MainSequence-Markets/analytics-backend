"""Thin application service over the public ms-markets Formula Index APIs."""

from __future__ import annotations

import json
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, Thread
from time import monotonic
from typing import Literal

from msm.analytics.indices import (
    IndexFormulaDefinition,
    canonical_formula,
    validate_formula_contract,
)
from msm.api import Asset, FormulaIndex, Index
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
from mainsequence.client.metatables import MetaTable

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
_FORMULA_SOURCE_CONTEXT_LOCK = Lock()
_FORMULA_SOURCE_CONTEXT = None
_FORMULA_SOURCE_OPERATION_TIMEOUT = (5.0, 20.0)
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
_INDEX_TYPE_CONTEXT_LOCK = Lock()
_INDEX_TYPE_CONTEXT = None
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
    from msm.api.base import operation_result_rows
    from msm.models import IndexTypeTable
    from msm.repositories.base import compile_markets_statement, execute_markets_operation
    from sqlalchemy import select

    context = _index_type_context()
    statement = select(
        IndexTypeTable.index_type,
        IndexTypeTable.display_name,
        IndexTypeTable.description,
    ).order_by(IndexTypeTable.display_name, IndexTypeTable.index_type)
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=[IndexTypeTable],
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    return IndexStudioIndexTypesResponse(
        results=tuple(
            IndexStudioIndexTypeResponse.model_validate(row)
            for row in operation_result_rows(result)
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
    from msm.api.base import operation_result_rows
    from msm.models import AssetTable, IndexTable
    from msm.repositories.base import (
        MarketsRepositoryContext,
        compile_markets_statement,
        execute_markets_operation,
    )
    from sqlalchemy import literal, select, union_all

    from mainsequence.client.metatables import MetaTableOperationLimits

    _formula_source_context()
    statement = union_all(
        select(
            AssetTable.uid.label("uid"),
            AssetTable.unique_identifier.label("identifier"),
            AssetTable.unique_identifier.label("label"),
            literal("asset").label("kind"),
            AssetTable.asset_type.label("type_code"),
        ),
        select(
            IndexTable.uid.label("uid"),
            IndexTable.unique_identifier.label("identifier"),
            IndexTable.display_name.label("label"),
            literal("index").label("kind"),
            IndexTable.index_type.label("type_code"),
        ),
    )
    context = MarketsRepositoryContext(
        timeout=(5.0, 60.0),
        limits=MetaTableOperationLimits(
            max_rows=10_000,
            statement_timeout_ms=30_000,
        ),
    )
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=[AssetTable, IndexTable],
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    rows = [dict(row) for row in operation_result_rows(result)]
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
    """Search Asset and Index identities with bounded concurrent operations.

    Formula authoring needs only identity rows. It must not wait for the portfolio,
    Valmer-vector, or pricing runtime and it must not execute the counted Index
    catalog query. Asset and Index branches execute concurrently, then one ranked
    result limit is applied in memory.
    """

    from msm.models import AssetTable, IndexTable
    from sqlalchemy import case, func, literal, or_, select

    needle = query.strip().lower()
    compact_needle = _compact_search_text(query)
    branches = []

    if kind in {"asset", "all"}:
        asset_identifier = func.lower(AssetTable.unique_identifier)
        compact_asset_identifier = _compact_sql_text(func, asset_identifier)
        asset_rank = case(
            (compact_asset_identifier == compact_needle, 0),
            (compact_asset_identifier.startswith(compact_needle), 1),
            else_=2,
        )
        branches.append(
            (
                (
                    select(
                        AssetTable.uid.label("uid"),
                        AssetTable.unique_identifier.label("identifier"),
                        AssetTable.unique_identifier.label("label"),
                        literal("asset").label("kind"),
                        AssetTable.asset_type.label("type_code"),
                        asset_rank.label("search_rank"),
                    )
                    .where(
                        or_(
                            asset_identifier.contains(needle),
                            compact_asset_identifier.contains(compact_needle),
                        )
                    )
                    .order_by(asset_rank, asset_identifier, AssetTable.uid)
                    .limit(limit)
                ),
                [AssetTable],
            ),
        )

    if kind in {"index", "all"}:
        index_identifier = func.lower(IndexTable.unique_identifier)
        index_name = func.lower(IndexTable.display_name)
        index_description = func.lower(func.coalesce(IndexTable.description, ""))
        compact_index_identifier = _compact_sql_text(func, index_identifier)
        compact_index_name = _compact_sql_text(func, index_name)
        compact_index_description = _compact_sql_text(func, index_description)
        index_rank = case(
            (compact_index_identifier == compact_needle, 0),
            (compact_index_identifier.startswith(compact_needle), 1),
            (compact_index_identifier.contains(compact_needle), 2),
            (compact_index_name.startswith(compact_needle), 3),
            else_=4,
        )
        branches.append(
            (
                (
                    select(
                        IndexTable.uid.label("uid"),
                        IndexTable.unique_identifier.label("identifier"),
                        IndexTable.display_name.label("label"),
                        literal("index").label("kind"),
                        IndexTable.index_type.label("type_code"),
                        index_rank.label("search_rank"),
                    )
                    .where(
                        or_(
                            index_identifier.contains(needle),
                            index_name.contains(needle),
                            index_description.contains(needle),
                            compact_index_identifier.contains(compact_needle),
                            compact_index_name.contains(compact_needle),
                            compact_index_description.contains(compact_needle),
                        )
                    )
                    .order_by(index_rank, index_name, index_identifier, IndexTable.uid)
                    .limit(limit)
                ),
                [IndexTable],
            ),
        )

    if len(branches) == 1:
        rows = _execute_formula_source_search(*branches[0])
    else:
        futures = [
            _FORMULA_SOURCE_SEARCH_EXECUTOR.submit(
                _execute_formula_source_search,
                statement,
                models,
            )
            for statement, models in branches
        ]
        rows = [row for future in futures for row in future.result()]
    rows.sort(
        key=lambda row: (
            int(row.get("search_rank") or 0),
            str(row.get("label") or "").casefold(),
            str(row.get("identifier") or "").casefold(),
            str(row.get("uid") or ""),
        )
    )
    return [
        {
            "uid": row.get("uid"),
            "identifier": row.get("identifier"),
            "label": row.get("label"),
            "kind": row.get("kind"),
            "type_code": row.get("type_code"),
        }
        for row in rows[:limit]
    ]


def _execute_formula_source_search(statement, models) -> list[dict]:
    from msm.api.base import operation_result_rows
    from msm.repositories.base import compile_markets_statement, execute_markets_operation

    context = _formula_source_context()
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=models,
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    return [dict(row) for row in operation_result_rows(result)]


def _compact_search_text(value: str) -> str:
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE).casefold()


def _compact_sql_text(func, expression):
    compact = expression
    for separator in ("_", "-", " ", ".", "/"):
        compact = func.replace(compact, separator, "")
    return compact


def _formula_source_context():
    """Attach only AssetTable and IndexTable for interactive identity search."""

    global _FORMULA_SOURCE_CONTEXT
    if _FORMULA_SOURCE_CONTEXT is not None:
        return _FORMULA_SOURCE_CONTEXT
    with _FORMULA_SOURCE_CONTEXT_LOCK:
        if _FORMULA_SOURCE_CONTEXT is not None:
            return _FORMULA_SOURCE_CONTEXT
        from msm.models import AssetTable, IndexTable
        from msm.models.registration import resolve_registered_markets_meta_tables
        from msm.repositories.base import MarketsRepositoryContext

        resolve_registered_markets_meta_tables(
            models=[AssetTable, IndexTable],
            timeout=_FORMULA_SOURCE_OPERATION_TIMEOUT,
        )
        _FORMULA_SOURCE_CONTEXT = MarketsRepositoryContext(
            timeout=_FORMULA_SOURCE_OPERATION_TIMEOUT
        )
        return _FORMULA_SOURCE_CONTEXT


def _index_type_context():
    """Attach only the open Index type registry for the authoring selector."""

    global _INDEX_TYPE_CONTEXT
    if _INDEX_TYPE_CONTEXT is not None:
        return _INDEX_TYPE_CONTEXT
    with _INDEX_TYPE_CONTEXT_LOCK:
        if _INDEX_TYPE_CONTEXT is not None:
            return _INDEX_TYPE_CONTEXT
        from msm.models import IndexTypeTable
        from msm.models.registration import resolve_registered_markets_meta_tables
        from msm.repositories.base import MarketsRepositoryContext

        resolve_registered_markets_meta_tables(
            models=[IndexTypeTable],
            timeout=_FORMULA_SOURCE_OPERATION_TIMEOUT,
        )
        _INDEX_TYPE_CONTEXT = MarketsRepositoryContext(timeout=_FORMULA_SOURCE_OPERATION_TIMEOUT)
        return _INDEX_TYPE_CONTEXT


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
    formula = _require_formula(identifier, definition_uid).activate()
    return IndexStudioLifecycleResponse(
        status="active",
        index=formula.index,
        definition=formula.definition,
    )


def index_studio_retire(
    identifier: str,
    definition_uid: uuid.UUID,
    *,
    valid_to=None,
) -> IndexStudioLifecycleResponse:
    formula = _require_formula(identifier, definition_uid).retire(valid_to=valid_to)
    return IndexStudioLifecycleResponse(
        status="retired",
        index=formula.index,
        definition=formula.definition,
    )


def index_studio_preview(
    identifier: str,
    definition_uid: uuid.UUID,
    request: IndexStudioPreviewRequest,
) -> IndexStudioPreviewResponse:
    formula = _require_formula(identifier, definition_uid)
    result = formula.calculate_from_sources(start=request.start, end=request.end)
    return IndexStudioPreviewResponse(
        index_identifier=identifier,
        definition_uid=definition_uid,
        values=dataframe_to_tabular_frame(
            result.values,
            frame_id="index_studio.formula_preview.values",
            operation_id="indexStudioPreviewFormula",
            source_context={"index_identifier": identifier, "definition_uid": str(definition_uid)},
            time_series={"timeColumn": "time_index", "valueColumns": ["value"]},
        ),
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


def _require_formula(identifier: str, definition_uid: uuid.UUID) -> FormulaIndex:
    index = _require_index(identifier)
    formula = FormulaIndex.get_by_definition_uid(definition_uid)
    if formula is None or formula.index.uid != index.uid:
        raise LookupError(f"Formula {definition_uid} was not found for {identifier!r}.")
    return formula


def _numeric(value) -> bool:
    normalized = " ".join(str(value or "").strip().lower().replace("_", " ").split())
    return normalized in _NUMERIC_TYPES or normalized.startswith(("numeric(", "decimal("))


__all__ = [name for name in globals() if name.startswith("index_studio_")]
