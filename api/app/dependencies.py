"""FastAPI dependencies and runtime helpers."""

from __future__ import annotations

import logging
import time
from threading import Event, Lock, Thread
from typing import Any

from src.marketsanalytics.platform import runtime

DEFAULT_RUNTIME_TIMEOUT = (5.0, 60.0)
RUNTIME_SCHEMA_BATCH_TIMEOUT = 5.0
# The portfolio and pricing stages attach sequentially and can legitimately take
# several minutes on a cold process. Application requests wait on the shared
# events once instead of forcing browser clients into repeated HTTP retries.
REQUEST_RUNTIME_TIMEOUT = 5 * 60.0
_RUNTIME_LOCK = Lock()
_CORE_RUNTIME_READY = Event()
_RUNTIME_READY = Event()
_RUNTIME_SCHEMA_BATCHES_READY = Event()
_RUNTIME_STARTED = False
_RUNTIME_STARTED_AT: float | None = None
_CORE_RUNTIME_FINISHED_AT: float | None = None
_RUNTIME_FINISHED_AT: float | None = None
_CORE_RUNTIME_ERROR: BaseException | None = None
_RUNTIME_ERROR: BaseException | None = None
_CORE_RUNTIME_RESULT: Any = None
_RUNTIME_RESULT: Any = None
_CORE_RUNTIME_MODEL_NAMES: list[str] = []
_PRICING_RUNTIME_MODEL_NAMES: list[str] = []

LOGGER = logging.getLogger(__name__)


class MarketsRuntimeStarting(RuntimeError):
    """Raised when a route needs markets runtime before startup has completed."""


class MarketsRuntimeFailed(RuntimeError):
    """Raised when markets runtime startup completed with an error."""


def start_markets_runtime_warmup() -> None:
    """Start analytics runtime attachment once, only after analytics is requested."""

    global _RUNTIME_STARTED, _RUNTIME_STARTED_AT
    with _RUNTIME_LOCK:
        if _RUNTIME_STARTED:
            return
        _RUNTIME_STARTED = True
        _RUNTIME_STARTED_AT = time.monotonic()
    Thread(
        target=_attach_markets_runtime,
        name="markets-analytics-runtime-warmup",
        daemon=True,
    ).start()


def require_markets_runtime(*, timeout: float = REQUEST_RUNTIME_TIMEOUT) -> Any:
    """Return the fully attached markets + pricing runtime."""

    if not _RUNTIME_STARTED:
        start_markets_runtime_warmup()
    if not _RUNTIME_READY.wait(timeout=max(float(timeout), 0.0)):
        raise MarketsRuntimeStarting("Markets runtime is still starting; retry in a few seconds.")
    if _RUNTIME_ERROR is not None:
        raise MarketsRuntimeFailed(
            f"Markets runtime failed to start: {_RUNTIME_ERROR}"
        ) from _RUNTIME_ERROR
    return _RUNTIME_RESULT


def require_core_markets_runtime(*, timeout: float = REQUEST_RUNTIME_TIMEOUT) -> Any:
    """Return core portfolio runtime without waiting for pricing attachment."""

    if not _RUNTIME_STARTED:
        start_markets_runtime_warmup()
    if not _CORE_RUNTIME_READY.wait(timeout=max(float(timeout), 0.0)):
        raise MarketsRuntimeStarting("Portfolio runtime is still starting; retry in a few seconds.")
    if _CORE_RUNTIME_ERROR is not None:
        raise MarketsRuntimeFailed(
            f"Portfolio runtime failed to start: {_CORE_RUNTIME_ERROR}"
        ) from _CORE_RUNTIME_ERROR
    return _CORE_RUNTIME_RESULT


def runtime_status(*, start: bool = False) -> dict[str, object]:
    """Return lightweight runtime startup state for health checks and clients."""

    if start and not _RUNTIME_STARTED:
        start_markets_runtime_warmup()
    if start and _RUNTIME_STARTED and not _RUNTIME_SCHEMA_BATCHES_READY.is_set():
        _RUNTIME_SCHEMA_BATCHES_READY.wait(timeout=RUNTIME_SCHEMA_BATCH_TIMEOUT)

    elapsed = runtime_elapsed_seconds()
    core_status = _core_runtime_status()
    if _CORE_RUNTIME_ERROR is not None:
        return _runtime_status_payload(
            status="error",
            core_status=core_status,
            message=str(_CORE_RUNTIME_ERROR),
            elapsed_seconds=elapsed,
        )
    if _RUNTIME_ERROR is not None:
        return _runtime_status_payload(
            status="error",
            core_status=core_status,
            message=str(_RUNTIME_ERROR),
            elapsed_seconds=elapsed,
        )
    if _RUNTIME_READY.is_set():
        return _runtime_status_payload(
            status="ready",
            core_status=core_status,
            message="Portfolio, market-data, pricing, and curve schemas are attached.",
            elapsed_seconds=elapsed,
        )
    if _CORE_RUNTIME_READY.is_set():
        return _runtime_status_payload(
            status="starting",
            core_status=core_status,
            message=(
                "Portfolio and market-data schemas are attached; pricing and curve "
                "schemas are attaching."
            ),
            elapsed_seconds=elapsed,
        )
    if _RUNTIME_STARTED:
        return _runtime_status_payload(
            status="starting",
            core_status=core_status,
            message=(
                "Attaching portfolio, market-data, and Valmer schemas."
                if _CORE_RUNTIME_MODEL_NAMES
                else "Resolving analytics runtime schema batches."
            ),
            elapsed_seconds=elapsed,
        )
    return _runtime_status_payload(
        status="not_started",
        core_status=core_status,
        message="Analytics runtime has not been requested.",
        elapsed_seconds=elapsed,
    )


def runtime_elapsed_seconds() -> float | None:
    if _RUNTIME_STARTED_AT is None:
        return None
    end = _RUNTIME_FINISHED_AT if _RUNTIME_FINISHED_AT is not None else time.monotonic()
    return max(0.0, end - _RUNTIME_STARTED_AT)


def _core_runtime_status() -> str:
    if _CORE_RUNTIME_ERROR is not None:
        return "error"
    if _CORE_RUNTIME_READY.is_set():
        return "ready"
    if _RUNTIME_STARTED:
        return "starting"
    return "not_started"


def _runtime_status_payload(
    *,
    status: str,
    core_status: str,
    message: str,
    elapsed_seconds: float | None,
) -> dict[str, object]:
    return {
        "status": status,
        "core_status": core_status,
        "message": message,
        "elapsed_seconds": elapsed_seconds,
        "stages": _runtime_progress_stages(),
    }


def _runtime_progress_stages() -> list[dict[str, object]]:
    core_status = _core_runtime_status()
    pricing_status = _pricing_runtime_status()
    return [
        {
            "key": "core",
            "label": "Markets and portfolio data",
            "status": core_status,
            "detail": _runtime_stage_detail(
                status=core_status,
                model_count=len(_CORE_RUNTIME_MODEL_NAMES),
                active="Resolving and attaching",
                complete="Attached",
            ),
            "model_count": len(_CORE_RUNTIME_MODEL_NAMES),
            "models": list(_CORE_RUNTIME_MODEL_NAMES),
            "elapsed_seconds": _core_runtime_elapsed_seconds(),
        },
        {
            "key": "pricing",
            "label": "Pricing and curves",
            "status": pricing_status,
            "detail": _runtime_stage_detail(
                status=pricing_status,
                model_count=len(_PRICING_RUNTIME_MODEL_NAMES),
                active="Resolving and attaching",
                complete="Attached",
            ),
            "model_count": len(_PRICING_RUNTIME_MODEL_NAMES),
            "models": list(_PRICING_RUNTIME_MODEL_NAMES),
            "elapsed_seconds": _pricing_runtime_elapsed_seconds(),
        },
    ]


def _pricing_runtime_status() -> str:
    if _RUNTIME_ERROR is not None and _CORE_RUNTIME_ERROR is None:
        return "error"
    if _RUNTIME_READY.is_set() and _RUNTIME_ERROR is None:
        return "ready"
    if _CORE_RUNTIME_READY.is_set() and _CORE_RUNTIME_ERROR is None:
        return "starting"
    return "not_started"


def _runtime_stage_detail(
    *,
    status: str,
    model_count: int,
    active: str,
    complete: str,
) -> str:
    if status == "not_started":
        return "Waiting for the preceding runtime stage."
    if status == "error":
        if model_count == 0:
            return "Failed while resolving the registered MetaTable model batch."
        noun = "MetaTable" if model_count == 1 else "MetaTables"
        return f"Failed while attaching {model_count} registered {noun}."
    if model_count == 0:
        return "Resolving the registered MetaTable model batch."
    noun = "MetaTable" if model_count == 1 else "MetaTables"
    if status == "starting":
        return f"{active} {model_count} registered {noun}."
    if status == "ready":
        return f"{complete} {model_count} registered {noun}."
    raise ValueError(f"Unsupported runtime stage status {status!r}.")


def _core_runtime_elapsed_seconds() -> float | None:
    if _RUNTIME_STARTED_AT is None:
        return None
    end = _CORE_RUNTIME_FINISHED_AT if _CORE_RUNTIME_FINISHED_AT is not None else time.monotonic()
    return max(0.0, end - _RUNTIME_STARTED_AT)


def _pricing_runtime_elapsed_seconds() -> float | None:
    if _CORE_RUNTIME_FINISHED_AT is None:
        return None
    end = _RUNTIME_FINISHED_AT if _RUNTIME_FINISHED_AT is not None else time.monotonic()
    return max(0.0, end - _CORE_RUNTIME_FINISHED_AT)


def _attach_markets_runtime() -> None:
    global _CORE_RUNTIME_ERROR, _CORE_RUNTIME_FINISHED_AT, _CORE_RUNTIME_RESULT
    global _RUNTIME_ERROR, _RUNTIME_RESULT, _RUNTIME_FINISHED_AT
    global _CORE_RUNTIME_MODEL_NAMES, _PRICING_RUNTIME_MODEL_NAMES
    try:
        schema_batches = runtime.markets_analytics_runtime_schema_batches()
        _CORE_RUNTIME_MODEL_NAMES = schema_batches["core"]
        _PRICING_RUNTIME_MODEL_NAMES = schema_batches["pricing"]
        _RUNTIME_SCHEMA_BATCHES_READY.set()
        LOGGER.info(
            "analytics_runtime_stage_started stage=core model_count=%s models=%s",
            len(_CORE_RUNTIME_MODEL_NAMES),
            ",".join(_CORE_RUNTIME_MODEL_NAMES),
        )
        _CORE_RUNTIME_RESULT = runtime.bootstrap_markets_analytics_core(
            timeout=DEFAULT_RUNTIME_TIMEOUT,
        )
    except BaseException as exc:
        _RUNTIME_SCHEMA_BATCHES_READY.set()
        _CORE_RUNTIME_ERROR = exc
        _RUNTIME_ERROR = exc
        LOGGER.exception("analytics_runtime_stage_failed stage=core")
    finally:
        _CORE_RUNTIME_FINISHED_AT = time.monotonic()
        _CORE_RUNTIME_READY.set()

    if _CORE_RUNTIME_ERROR is not None:
        _RUNTIME_FINISHED_AT = time.monotonic()
        _RUNTIME_READY.set()
        return

    LOGGER.info(
        "analytics_runtime_stage_completed stage=core elapsed_seconds=%.3f",
        _core_runtime_elapsed_seconds() or 0.0,
    )
    try:
        LOGGER.info(
            "analytics_runtime_stage_started stage=pricing model_count=%s models=%s",
            len(_PRICING_RUNTIME_MODEL_NAMES),
            ",".join(_PRICING_RUNTIME_MODEL_NAMES),
        )
        _RUNTIME_RESULT = runtime.bootstrap(
            timeout=DEFAULT_RUNTIME_TIMEOUT,
            seed_static_rows=False,
            extra_markets_models=runtime.markets_analytics_models(),
        )
    except BaseException as exc:
        _RUNTIME_ERROR = exc
        LOGGER.exception("analytics_runtime_stage_failed stage=pricing")
    finally:
        _RUNTIME_FINISHED_AT = time.monotonic()
        _RUNTIME_READY.set()
    if _RUNTIME_ERROR is None:
        LOGGER.info(
            "analytics_runtime_stage_completed stage=pricing elapsed_seconds=%.3f",
            _pricing_runtime_elapsed_seconds() or 0.0,
        )
