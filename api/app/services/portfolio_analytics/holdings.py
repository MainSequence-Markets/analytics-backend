"""Efficient reverse lookup from canonical assets to current portfolio holders."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from msm.models import (
    AssetTable,
    PortfolioGroupMembershipTable,
    PortfolioGroupTable,
    PortfolioTable,
)
from msm_portfolios.data_nodes.portfolios.storage import PortfolioWeightsStorage
from sqlalchemy import and_, func, select

from api.app.contracts.portfolio_analytics.holdings import (
    PortfolioHolder,
    PortfolioHolderGroup,
    PortfolioHoldersResponse,
)

DEFAULT_OPERATION_TIMEOUT = (5.0, 60.0)
MAX_HOLDER_QUERY_ROWS = 50_000
PortfolioHolderReadExecutor = Callable[
    [Any, Sequence[type[Any]]],
    Mapping[str, Any] | list[Any] | None,
]


class PortfolioHolderResultTooLarge(ValueError):
    """Raised when one reverse-holdings lookup exceeds its safe response bound."""


def portfolio_holders_by_asset_uids(
    asset_uids: Sequence[uuid.UUID],
    *,
    executor: PortfolioHolderReadExecutor | None = None,
) -> PortfolioHoldersResponse:
    """Return current non-zero holders without loading complete portfolio snapshots."""

    requested = tuple(dict.fromkeys(asset_uids))
    if not requested:
        return PortfolioHoldersResponse(
            requested_asset_count=0,
            matched_asset_count=0,
            portfolio_count=0,
            holdings=[],
        )
    statement = portfolio_holders_statement(requested)
    rows = _execute_rows(statement, executor=executor)
    if len(rows) > MAX_HOLDER_QUERY_ROWS:
        raise PortfolioHolderResultTooLarge(
            "The selected instruments match more than "
            f"{MAX_HOLDER_QUERY_ROWS:,} portfolio/group rows. Narrow the Bond Comparison "
            "result before finding portfolio holders."
        )
    holdings = _normalize_holders(rows)
    return PortfolioHoldersResponse(
        requested_asset_count=len(requested),
        matched_asset_count=len({holder.asset_uid for holder in holdings}),
        portfolio_count=len({holder.portfolio_uid for holder in holdings}),
        holdings=holdings,
    )


def portfolio_holders_statement(asset_uids: Sequence[uuid.UUID]) -> Any:
    """Build one bounded query that tests requested assets at each portfolio's latest snapshot."""

    weights = PortfolioWeightsStorage.__table__
    assets = AssetTable.__table__
    portfolios = PortfolioTable.__table__
    memberships = PortfolioGroupMembershipTable.__table__
    groups = PortfolioGroupTable.__table__

    target_assets = (
        select(
            assets.c.uid.label("asset_uid"),
            assets.c.unique_identifier.label("asset_identifier"),
        )
        .where(assets.c.uid.in_(list(asset_uids)))
        .cte("target_assets")
    )
    candidate_portfolios = (
        select(weights.c.portfolio_identifier)
        .select_from(
            weights.join(
                target_assets,
                weights.c.asset_identifier == target_assets.c.asset_identifier,
            )
        )
        .distinct()
        .cte("candidate_portfolios")
    )
    latest_snapshots = (
        select(
            weights.c.portfolio_identifier.label("portfolio_identifier"),
            func.max(weights.c.time_index).label("weights_at"),
        )
        .select_from(
            weights.join(
                candidate_portfolios,
                weights.c.portfolio_identifier == candidate_portfolios.c.portfolio_identifier,
            )
        )
        .group_by(weights.c.portfolio_identifier)
        .cte("latest_snapshots")
    )
    return (
        select(
            target_assets.c.asset_uid,
            target_assets.c.asset_identifier,
            portfolios.c.uid.label("portfolio_uid"),
            portfolios.c.unique_identifier.label("portfolio_identifier"),
            weights.c.weight,
            weights.c.time_index.label("weights_at"),
            groups.c.uid.label("group_uid"),
            groups.c.display_name.label("group_name"),
        )
        .select_from(
            weights.join(
                latest_snapshots,
                and_(
                    weights.c.portfolio_identifier == latest_snapshots.c.portfolio_identifier,
                    weights.c.time_index == latest_snapshots.c.weights_at,
                ),
            )
            .join(
                target_assets,
                weights.c.asset_identifier == target_assets.c.asset_identifier,
            )
            .join(
                portfolios,
                portfolios.c.unique_identifier == weights.c.portfolio_identifier,
            )
            .outerjoin(
                memberships,
                memberships.c.portfolio_uid == portfolios.c.uid,
            )
            .outerjoin(groups, groups.c.uid == memberships.c.portfolio_group_uid)
        )
        .where(weights.c.weight.is_not(None), weights.c.weight != 0)
        .order_by(
            target_assets.c.asset_identifier,
            portfolios.c.unique_identifier,
            groups.c.display_name,
        )
        .limit(MAX_HOLDER_QUERY_ROWS + 1)
    )


def _normalize_holders(rows: Sequence[Mapping[str, Any]]) -> list[PortfolioHolder]:
    by_holding: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        asset_uid = uuid.UUID(str(row["asset_uid"]))
        portfolio_uid = uuid.UUID(str(row["portfolio_uid"]))
        key = (str(asset_uid), str(portfolio_uid))
        holding = by_holding.setdefault(
            key,
            {
                "asset_uid": asset_uid,
                "asset_identifier": str(row["asset_identifier"]),
                "portfolio_uid": portfolio_uid,
                "portfolio_identifier": str(row["portfolio_identifier"]),
                "weight": float(row["weight"]),
                "side": "long" if float(row["weight"]) > 0 else "short",
                "weights_at": row["weights_at"],
                "groups": {},
            },
        )
        if row.get("group_uid") is not None:
            group_uid = uuid.UUID(str(row["group_uid"]))
            holding["groups"][str(group_uid)] = PortfolioHolderGroup(
                group_uid=group_uid,
                display_name=str(row.get("group_name") or group_uid),
            )

    normalized: list[PortfolioHolder] = []
    for holding in by_holding.values():
        groups = sorted(
            holding.pop("groups").values(),
            key=lambda group: (group.display_name.lower(), str(group.group_uid)),
        )
        normalized.append(PortfolioHolder(**holding, groups=groups))
    return sorted(
        normalized,
        key=lambda holder: (
            holder.asset_identifier,
            holder.portfolio_identifier,
            str(holder.portfolio_uid),
        ),
    )


def _execute_rows(
    statement: Any,
    *,
    executor: PortfolioHolderReadExecutor | None,
) -> list[dict[str, Any]]:
    models = [
        AssetTable,
        PortfolioTable,
        PortfolioWeightsStorage,
        PortfolioGroupMembershipTable,
        PortfolioGroupTable,
    ]
    if executor is not None:
        return _operation_rows(executor(statement, models))

    from msm.api.base import operation_result_rows
    from msm.api.portfolios import Portfolio
    from msm.repositories.base import (
        compile_markets_statement,
        execute_markets_operation,
    )

    context = Portfolio._active_context()
    if getattr(context, "timeout", None) is None:
        context = replace(context, timeout=DEFAULT_OPERATION_TIMEOUT)
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=models,
        access="read",
    )
    return [
        dict(row)
        for row in operation_result_rows(execute_markets_operation(operation, context=context))
    ]


def _operation_rows(
    result: Mapping[str, Any] | list[Any] | None,
) -> list[dict[str, Any]]:
    if result is None:
        return []
    if isinstance(result, list):
        return [dict(row) for row in result if isinstance(row, Mapping)]
    for key in ("rows", "results"):
        rows = result.get(key)
        if isinstance(rows, list):
            return [dict(row) for row in rows if isinstance(row, Mapping)]
    return []


__all__ = [
    "MAX_HOLDER_QUERY_ROWS",
    "PortfolioHolderResultTooLarge",
    "portfolio_holders_by_asset_uids",
    "portfolio_holders_statement",
]
