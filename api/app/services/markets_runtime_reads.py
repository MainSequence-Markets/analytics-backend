"""Markets reads that still run on the local Markets runtime (ms-markets ADR 0047).

Every other Markets read of the portfolio, Index Studio and pricing-registry routes goes
through the Markets API. This one has no Markets API capability yet, so it keeps its
compiled statements on the attached runtime, as the process's own identity, and needs the
core runtime (``require_core_markets_runtime``) and Reader on ``mainsequence.markets``:

- ``portfolio_values_beyond_frame_limit``: portfolio values for a request above the 5,000
  rows ``GET /portfolio/values/`` returns, which has no paging. It reads the portfolio
  dataset catalog like the Markets API does, so a catalogued portfolio's provider instance
  needs Reader for this process too.

The holders reverse lookup (``portfolio_analytics.holdings``) is the other such read. Each
moves to the Markets API when Markets offers it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

DEFAULT_OPERATION_TIMEOUT = (5.0, 60.0)


def portfolio_values_beyond_frame_limit(
    portfolio_identifiers: Sequence[str],
    *,
    start: dt.datetime | None,
    end: dt.datetime | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Portfolio value rows for a request larger than the Markets values frame returns."""

    from msm_portfolios.services import portfolio_values

    return [
        dict(row)
        for row in portfolio_values(
            list(portfolio_identifiers),
            start=start,
            end=end,
            limit=int(limit),
            executor=_executor(),
        )
    ]


def _executor():
    def _run(statement: Any) -> list[dict[str, Any]]:
        return _execute_select(statement)

    return _run


def _execute_select(statement: Any) -> list[dict[str, Any]]:
    from msm.api.base import operation_result_rows
    from msm.api.portfolios import Portfolio
    from msm.repositories.base import compile_markets_statement, execute_markets_operation

    context = Portfolio._active_context()
    if getattr(context, "timeout", None) is None:
        context = replace(context, timeout=DEFAULT_OPERATION_TIMEOUT)
    operation = compile_markets_statement(statement, context=context, operation="select")
    result = execute_markets_operation(operation, context=context)
    return [dict(row) for row in operation_result_rows(result)]


__all__ = ["portfolio_values_beyond_frame_limit"]
