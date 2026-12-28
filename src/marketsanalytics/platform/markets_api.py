"""The Markets API as this application's boundary to Markets (ms-markets ADR 0047).

Markets Analytics is a pure consumer of Markets. Its ``msm.api`` row calls (portfolios,
portfolio groups and their memberships, assets, index types, indexes, formula indexes and
the ``msm_pricing.api`` composites) run on the Markets API through ms-markets' remote row
backend, which ``use_markets_api()`` selects at the composition root (``create_app()``).
Portfolio time series and the routes that have no row operation (formula lifecycle and
preview) are called with the process's ``MarketsClient`` (``markets_client()``).

The backend is found on the first remote call, as the process's own identity: deployed, the
release's workload User, which finds the Markets API, the ``api`` release of the
``ms-markets-backend`` repository, through ``reader`` on that repository's branch.
``MARKETS_API_URL`` (and ``MARKETS_API_TOKEN``) select a Markets API for local development.

Routes that still need the local Markets runtime (the CETE and TIIE relative-value screens,
maturity and diagnostics sections, curve scenarios and single security) run their row calls
inside ``runtime_row_calls()``, so they keep their pre-ADR path until Markets offers what they
read. Valmer data comes from the Valmer data API (``valmer_api``), never from this runtime.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

T = TypeVar("T")

ROW_BATCH_SIZE = 500
"""Largest set one row call asks for: ``uid__in`` batches and filter pages."""
MAX_ROW_PAGES = 200
"""Safety bound on paging one filter (100,000 rows)."""


def use_markets_api() -> None:
    """Send this process's Markets row calls to the Markets API (once per process).

    The API is discovered on the first remote row call, so starting the application never
    needs it. Calling this again keeps the backend already selected.
    """

    from msm.api.remote import active_remote_backend, use_remote_backend
    from msm.client import LazyRemoteBackend

    if active_remote_backend() is None:
        use_remote_backend(LazyRemoteBackend())


def markets_client() -> Any:
    """Return the ``MarketsClient`` behind the process's remote row backend."""

    from msm.api.remote import active_remote_backend

    backend = active_remote_backend()
    if backend is None:
        use_markets_api()
        backend = active_remote_backend()
    client = getattr(backend, "client", None)
    if client is None:
        raise RuntimeError(
            "The selected ms-markets remote backend exposes no MarketsClient; select it with "
            "use_markets_api()."
        )
    return client


@contextmanager
def runtime_row_calls() -> Iterator[None]:
    """Run the enclosed Markets row calls on the local runtime, as before ADR 0047.

    Only routes that still require the attached Markets runtime use this, so their whole
    read path stays unchanged until Markets offers what they need.
    """

    from msm.api.remote import runtime_backend_only

    with runtime_backend_only():
        yield


def batched(values: Sequence[T], size: int = ROW_BATCH_SIZE) -> Iterator[list[T]]:
    """Split ``values`` into lists of at most ``size`` items."""

    items = list(values)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def filter_all(
    fetch: Callable[..., list[T]],
    *,
    page_size: int = ROW_BATCH_SIZE,
    max_rows: int | None = None,
    **filters: Any,
) -> list[T]:
    """Read every row a ``filter`` call matches, one bounded page per call.

    Pages are ordered by ``uid`` unless ``order_by`` is given, so offsets are stable. With
    ``max_rows`` the read stops there; without it, more than ``MAX_ROW_PAGES`` pages fail.
    """

    filters.setdefault("order_by", "uid")
    rows: list[T] = []
    for page in range(MAX_ROW_PAGES):
        size = page_size if max_rows is None else min(page_size, max_rows - len(rows))
        if size <= 0:
            return rows
        batch = list(fetch(limit=size, offset=len(rows), **filters))
        rows.extend(batch)
        if len(batch) < size:
            return rows
    if max_rows is not None:
        return rows
    raise ValueError(
        f"More than {MAX_ROW_PAGES * page_size:,} Markets rows match one request; narrow it."
    )


__all__ = [
    "MAX_ROW_PAGES",
    "ROW_BATCH_SIZE",
    "batched",
    "filter_all",
    "markets_client",
    "runtime_row_calls",
    "use_markets_api",
]
