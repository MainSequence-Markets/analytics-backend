"""Workspace routes for Index identity and formula authoring."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Body, HTTPException, Path, Query
from fastapi.concurrency import run_in_threadpool
from msm.services.indices import IndexFormulaDetail

from api.app.contracts.index_studio import (
    IndexStudioCatalogResponse,
    IndexStudioDraftRequest,
    IndexStudioFormulaSourceSearchResponse,
    IndexStudioIndexDetailResponse,
    IndexStudioIndexTypesResponse,
    IndexStudioLifecycleRequest,
    IndexStudioLifecycleResponse,
    IndexStudioObservablesResponse,
    IndexStudioPreviewRequest,
    IndexStudioPreviewResponse,
    IndexStudioSaveResponse,
    IndexStudioValidationResponse,
)
from api.app.dependencies import (
    MarketsRuntimeFailed,
    MarketsRuntimeStarting,
    require_core_markets_runtime,
)
from api.app.services.index_studio import (
    index_studio_activate,
    index_studio_catalog,
    index_studio_detail,
    index_studio_formula,
    index_studio_formula_observables,
    index_studio_formula_source_catalog,
    index_studio_formula_source_search,
    index_studio_index_types,
    index_studio_preview,
    index_studio_retire,
    index_studio_save,
    index_studio_validate,
)

router = APIRouter(prefix="/workspace/index-studio", tags=["index-studio"])
RUNTIME_RETRY_AFTER_SECONDS = 30


@router.get(
    "/index-types",
    response_model=IndexStudioIndexTypesResponse,
    operation_id="indexStudioIndexTypes",
)
async def get_index_studio_index_types() -> IndexStudioIndexTypesResponse:
    return await run_in_threadpool(_call_service, index_studio_index_types)


@router.get(
    "/indexes", response_model=IndexStudioCatalogResponse, operation_id="indexStudioCatalog"
)
async def get_index_studio_catalog(
    search: Annotated[str, Query(max_length=255)] = "",
    index_type: Annotated[str | None, Query(max_length=64)] = None,
    calculation_method: Annotated[Literal["formula", "custom"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> IndexStudioCatalogResponse:
    return await run_in_threadpool(
        _with_runtime,
        index_studio_catalog,
        search=search,
        index_type=index_type,
        calculation_method=calculation_method,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/indexes/{identifier}",
    response_model=IndexStudioIndexDetailResponse,
    operation_id="indexStudioIndexDetail",
)
async def get_index_studio_detail(
    identifier: Annotated[str, Path(min_length=1, max_length=255)],
) -> IndexStudioIndexDetailResponse:
    return await run_in_threadpool(_with_runtime, index_studio_detail, identifier)


@router.get(
    "/indexes/{identifier}/formulas/{definition_uid}",
    response_model=IndexFormulaDetail,
    operation_id="indexStudioFormulaDetail",
)
async def get_index_studio_formula(
    identifier: Annotated[str, Path(min_length=1, max_length=255)],
    definition_uid: uuid.UUID,
) -> IndexFormulaDetail:
    return await run_in_threadpool(_with_runtime, index_studio_formula, identifier, definition_uid)


@router.get(
    "/formula-sources/catalog",
    response_model=IndexStudioFormulaSourceSearchResponse,
    operation_id="indexStudioFormulaSourceCatalog",
)
async def get_index_studio_formula_source_catalog() -> IndexStudioFormulaSourceSearchResponse:
    return await run_in_threadpool(_call_service, index_studio_formula_source_catalog)


@router.get(
    "/formula-sources/search",
    response_model=IndexStudioFormulaSourceSearchResponse,
    operation_id="indexStudioFormulaSourceSearch",
)
async def get_index_studio_formula_sources(
    query: Annotated[str, Query(min_length=2, max_length=120)],
    kind: Annotated[Literal["asset", "index", "all"], Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> IndexStudioFormulaSourceSearchResponse:
    return await run_in_threadpool(
        _call_service,
        index_studio_formula_source_search,
        kind=kind,
        query=query,
        limit=limit,
    )


@router.get(
    "/formula-sources/{kind}/{source_uid}/observables",
    response_model=IndexStudioObservablesResponse,
    operation_id="indexStudioFormulaSourceObservables",
)
async def get_index_studio_formula_observables(
    kind: Literal["asset", "index"],
    source_uid: uuid.UUID,
) -> IndexStudioObservablesResponse:
    return await run_in_threadpool(
        _with_runtime,
        index_studio_formula_observables,
        kind=kind,
        source_uid=source_uid,
    )


@router.post(
    "/formulas/validate",
    response_model=IndexStudioValidationResponse,
    operation_id="indexStudioValidateFormula",
)
async def post_index_studio_validate(
    request: Annotated[IndexStudioDraftRequest, Body()],
) -> IndexStudioValidationResponse:
    return await run_in_threadpool(_call_service, index_studio_validate, request)


@router.post(
    "/formulas/save",
    response_model=IndexStudioSaveResponse,
    operation_id="indexStudioSaveFormula",
)
async def post_index_studio_save(
    request: Annotated[IndexStudioDraftRequest, Body()],
) -> IndexStudioSaveResponse:
    return await run_in_threadpool(_with_runtime, index_studio_save, request)


@router.post(
    "/indexes/{identifier}/formulas/{definition_uid}/activate",
    response_model=IndexStudioLifecycleResponse,
    operation_id="indexStudioActivateFormula",
)
async def post_index_studio_activate(
    identifier: str, definition_uid: uuid.UUID
) -> IndexStudioLifecycleResponse:
    return await run_in_threadpool(_with_runtime, index_studio_activate, identifier, definition_uid)


@router.post(
    "/indexes/{identifier}/formulas/{definition_uid}/retire",
    response_model=IndexStudioLifecycleResponse,
    operation_id="indexStudioRetireFormula",
)
async def post_index_studio_retire(
    identifier: str,
    definition_uid: uuid.UUID,
    request: Annotated[IndexStudioLifecycleRequest, Body()],
) -> IndexStudioLifecycleResponse:
    return await run_in_threadpool(
        _with_runtime,
        index_studio_retire,
        identifier,
        definition_uid,
        valid_to=request.valid_to,
    )


@router.post(
    "/indexes/{identifier}/formulas/{definition_uid}/preview",
    response_model=IndexStudioPreviewResponse,
    operation_id="indexStudioPreviewFormula",
)
async def post_index_studio_preview(
    identifier: str,
    definition_uid: uuid.UUID,
    request: Annotated[IndexStudioPreviewRequest, Body()],
) -> IndexStudioPreviewResponse:
    return await run_in_threadpool(
        _with_runtime,
        index_studio_preview,
        identifier,
        definition_uid,
        request,
    )


def _with_runtime(function, *args, **kwargs):
    _require_core_runtime()
    return _call_service(function, *args, **kwargs)


def _call_service(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _require_core_runtime() -> None:
    try:
        require_core_markets_runtime()
    except MarketsRuntimeStarting as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(RUNTIME_RETRY_AFTER_SECONDS)},
        ) from exc
    except MarketsRuntimeFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


__all__ = ["router"]
