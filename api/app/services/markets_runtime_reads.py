"""Markets reads that still run on the local Markets runtime (ms-markets ADR 0047).

Every other Markets read of the portfolio, Index Studio and pricing-registry routes goes
through the Markets API. These two have no Markets API capability yet, so they keep their
compiled statements on the attached runtime, as the process's own identity, and need the
core runtime (``require_core_markets_runtime``) and Reader on ``mainsequence.markets``:

- ``asset_display_details``: asset names and tickers from each asset's latest
  ``AssetSnapshotsStorage`` row. The Markets API returns asset identity in batch
  (``Asset.filter``) but the current snapshot only for one asset at a time
  (``GET /asset/{uid}/``), and this application must not call it once per asset.
- ``portfolio_values_beyond_frame_limit``: portfolio values for a request above the 5,000
  rows ``GET /portfolio/values/`` returns, which has no paging. It reads the portfolio
  dataset catalog like the Markets API does, so a catalogued portfolio's provider instance
  needs Reader for this process too.

The holders reverse lookup (``portfolio_analytics.holdings``) is the third such read. Each
moves to the Markets API when Markets offers it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

DEFAULT_OPERATION_TIMEOUT = (5.0, 60.0)


def asset_display_details(asset_identifiers: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Identity, name and ticker of each asset, keyed by its unique identifier."""

    from msm.services.assets import asset_reference_details

    rows = asset_reference_details(
        list(asset_identifiers),
        latest_snapshot=True,
        executor=_executor("asset"),
    )
    return {
        str(row.get("asset_identifier")): {
            "asset_uid": _string_or_none(row.get("asset_uid")),
            "asset_identifier": _string_or_none(row.get("asset_identifier")),
            "asset_type": _string_or_none(row.get("asset_type")),
            "asset_name": _string_or_none(row.get("name")),
            "asset_ticker": _string_or_none(row.get("ticker")),
        }
        for row in rows
        if row.get("asset_identifier") not in (None, "")
    }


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
            executor=_executor("portfolio"),
        )
    ]


def _executor(context_row: str):
    def _run(statement: Any) -> list[dict[str, Any]]:
        return _execute_select(statement, context_row=context_row)

    return _run


def _execute_select(statement: Any, *, context_row: str) -> list[dict[str, Any]]:
    from msm.api.assets import Asset
    from msm.api.base import operation_result_rows
    from msm.api.portfolios import Portfolio
    from msm.repositories.base import compile_markets_statement, execute_markets_operation

    row_class = Asset if context_row == "asset" else Portfolio
    context = row_class._active_context()
    if getattr(context, "timeout", None) is None:
        context = replace(context, timeout=DEFAULT_OPERATION_TIMEOUT)
    operation = compile_markets_statement(statement, context=context, operation="select")
    result = execute_markets_operation(operation, context=context)
    return [dict(row) for row in operation_result_rows(result)]


def _string_or_none(value: Any) -> str | None:
    if value is None or str(value).strip() == "" or value != value:
        return None
    return str(value)


__all__ = ["asset_display_details", "portfolio_values_beyond_frame_limit"]
