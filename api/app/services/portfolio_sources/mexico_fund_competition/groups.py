"""Portfolio group and portfolio selection services."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from threading import Lock
from typing import Any

import pandas as pd
from command_center.contracts import TabularFrameResponse

from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    field,
    hidden,
)

DEFAULT_OPERATION_TIMEOUT = (5.0, 20.0)
_GROUP_CONTEXT_LOCK = Lock()
_GROUP_CONTEXT: Any = None


def group_label(row: Any) -> str:
    """Return the display label for a group row or object."""

    value = _get(row, "display_name") or _get(row, "unique_identifier") or _get(row, "group_uid")
    return str(value or "unknown group")


def portfolio_label(row: Any) -> str:
    """Return the display label for a portfolio row or object."""

    value = _get(row, "portfolio") or _get(row, "unique_identifier") or _get(row, "portfolio_uid")
    return str(value or "unknown portfolio")


def search_groups(query: str = "", *, limit: int = 50) -> pd.DataFrame:
    """Search groups through a context attached only to PortfolioGroupTable."""

    statement, models = _portfolio_group_select(query=query, limit=limit)
    rows = _execute_select(statement, models=models, context_row="group_only")
    return _groups_frame_from_rows(rows)


def selected_groups(group_uids: Sequence[str]) -> pd.DataFrame:
    """Resolve selected group UIDs to normalized rows."""

    clean_uids = _uuid_strings(group_uids)
    if not clean_uids:
        return pd.DataFrame(columns=["group_uid", "group", "unique_identifier", "description"])
    statement, models = _portfolio_group_by_uid_select(clean_uids)
    rows = _execute_select(statement, models=models, context_row="group_only")
    frame = _groups_frame_from_rows(rows).rename(columns={"display_name": "group"})
    requested = pd.DataFrame({"group_uid": clean_uids})
    if frame.empty:
        frame = pd.DataFrame(columns=["group_uid", "group", "unique_identifier", "description"])
    return requested.merge(frame, on="group_uid", how="left")


def selected_portfolios(
    group_uids: Sequence[str],
    *,
    portfolio_uids: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Resolve portfolios assigned to selected groups, deduped by PortfolioTable.uid."""

    clean_group_uids = _uuid_strings(group_uids)
    clean_portfolio_uids = _uuid_strings(portfolio_uids or [])
    if not clean_group_uids and not clean_portfolio_uids:
        return pd.DataFrame(
            columns=["portfolio_uid", "portfolio", "portfolio_identifier", "group_uid", "group"]
        )

    statement, models = _selected_portfolios_select(
        group_uids=clean_group_uids,
        portfolio_uids=clean_portfolio_uids,
    )
    rows = _execute_select(statement, models=models, context_row="portfolio")
    frame = _portfolio_frame_from_rows(rows)
    if frame.empty:
        return frame
    return (
        frame.sort_values(["portfolio", "portfolio_uid", "group"])
        .drop_duplicates("portfolio_uid", keep="first")
        .reset_index(drop=True)
    )


def selected_portfolio_memberships(
    group_uids: Sequence[str],
    *,
    portfolio_uids: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Resolve every selected group-to-portfolio membership without deduping provenance."""

    clean_group_uids = _uuid_strings(group_uids)
    clean_portfolio_uids = _uuid_strings(portfolio_uids or [])
    if not clean_group_uids and not clean_portfolio_uids:
        return pd.DataFrame(
            columns=["portfolio_uid", "portfolio", "portfolio_identifier", "group_uid", "group"]
        )
    statement, models = _selected_portfolios_select(
        group_uids=clean_group_uids,
        portfolio_uids=clean_portfolio_uids,
    )
    rows = _execute_select(statement, models=models, context_row="portfolio")
    frame = _portfolio_frame_from_rows(rows)
    if frame.empty:
        return frame
    return frame.sort_values(
        ["group", "portfolio", "portfolio_uid"],
        kind="stable",
    ).reset_index(drop=True)


def search_groups_frame(query: str = "", *, limit: int = 50) -> TabularFrameResponse:
    """Return searched groups as `core.tabular_frame@v1`."""

    return groups_frame(search_groups(query, limit=limit), operation_id="searchPortfolioGroups")


def groups_frame(frame: pd.DataFrame, *, operation_id: str) -> TabularFrameResponse:
    """Return selected/search group rows as a tabular frame."""

    columns = ["group_uid", "unique_identifier", "display_name", "description"]
    normalized = frame.copy()
    if "group" in normalized.columns and "display_name" not in normalized.columns:
        normalized["display_name"] = normalized["group"]
    for column in columns:
        if column not in normalized.columns:
            normalized[column] = pd.NA
    return dataframe_to_tabular_frame(
        normalized[columns],
        frame_id="portfolio_analytics.groups",
        operation_id=operation_id,
        field_specs=[
            field("group_uid", "string", label="Group UID"),
            field("unique_identifier", "string", label="Unique Identifier"),
            field("display_name", "string", label="Display Name"),
            field("description", "string", label="Description"),
        ],
        visual_specs={"group_uid": hidden()},
    )


def selected_groups_frame(group_uids: Sequence[str]) -> TabularFrameResponse:
    """Return selected groups as a Command Center frame."""

    frame = selected_groups(group_uids)
    columns = ["group_uid", "group", "unique_identifier", "description"]
    for column in columns:
        if column not in frame.columns:
            frame[column] = pd.NA
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.selected_groups",
        operation_id="selectedGroupsFrame",
        source_context={"group_count": len(group_uids)},
        field_specs=[
            field("group_uid", "string", label="Group UID"),
            field("group", "string", label="Group"),
            field("unique_identifier", "string", label="Unique Identifier"),
            field("description", "string", label="Description"),
        ],
        visual_specs={"group_uid": hidden()},
    )


def selected_portfolios_frame(
    group_uids: Sequence[str],
    *,
    portfolio_uids: Sequence[str] | None = None,
) -> TabularFrameResponse:
    """Return selected portfolios as a Command Center frame."""

    frame = selected_portfolios(group_uids, portfolio_uids=portfolio_uids)
    columns = ["portfolio_uid", "portfolio", "portfolio_identifier", "group_uid", "group"]
    for column in columns:
        if column not in frame.columns:
            frame[column] = pd.NA
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.selected_portfolios",
        operation_id="selectedPortfoliosFrame",
        source_context={"group_count": len(group_uids)},
        field_specs=[
            field("portfolio_uid", "string", label="Portfolio UID"),
            field("portfolio", "string", label="Portfolio"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("group_uid", "string", label="Group UID"),
            field("group", "string", label="Group"),
        ],
        visual_specs={"portfolio_uid": hidden(), "group_uid": hidden()},
    )


def _portfolio_group_select(*, query: str = "", limit: int = 50) -> tuple[Any, list[Any]]:
    from msm.models import PortfolioGroupTable
    from sqlalchemy import func, or_, select

    statement = select(
        PortfolioGroupTable.uid.label("group_uid"),
        PortfolioGroupTable.unique_identifier.label("unique_identifier"),
        PortfolioGroupTable.display_name.label("display_name"),
        PortfolioGroupTable.description.label("description"),
    )
    text = str(query or "").strip()
    if text:
        needle = text.lower()
        statement = statement.where(
            or_(
                func.lower(PortfolioGroupTable.display_name).contains(needle),
                func.lower(PortfolioGroupTable.unique_identifier).contains(needle),
                func.lower(PortfolioGroupTable.description).contains(needle),
            )
        )
    return statement.order_by(PortfolioGroupTable.display_name).limit(int(limit)), [
        PortfolioGroupTable
    ]


def _portfolio_group_by_uid_select(group_uids: Sequence[str]) -> tuple[Any, list[Any]]:
    from msm.models import PortfolioGroupTable
    from sqlalchemy import select

    statement = (
        select(
            PortfolioGroupTable.uid.label("group_uid"),
            PortfolioGroupTable.unique_identifier.label("unique_identifier"),
            PortfolioGroupTable.display_name.label("display_name"),
            PortfolioGroupTable.description.label("description"),
        )
        .where(PortfolioGroupTable.uid.in_([uuid.UUID(value) for value in group_uids]))
        .order_by(PortfolioGroupTable.display_name)
    )
    return statement, [PortfolioGroupTable]


def _selected_portfolios_select(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str],
) -> tuple[Any, list[Any]]:
    from msm.models import PortfolioGroupMembershipTable, PortfolioGroupTable, PortfolioTable
    from sqlalchemy import select

    statement = (
        select(
            PortfolioTable.uid.label("portfolio_uid"),
            PortfolioTable.unique_identifier.label("portfolio_identifier"),
            PortfolioGroupMembershipTable.portfolio_group_uid.label("group_uid"),
            PortfolioGroupTable.display_name.label("group"),
        )
        .select_from(PortfolioTable)
        .join(
            PortfolioGroupMembershipTable,
            PortfolioGroupMembershipTable.portfolio_uid == PortfolioTable.uid,
        )
        .join(
            PortfolioGroupTable,
            PortfolioGroupTable.uid == PortfolioGroupMembershipTable.portfolio_group_uid,
        )
    )
    if group_uids:
        statement = statement.where(
            PortfolioGroupMembershipTable.portfolio_group_uid.in_(
                [uuid.UUID(value) for value in group_uids]
            )
        )
    if portfolio_uids:
        statement = statement.where(
            PortfolioTable.uid.in_([uuid.UUID(value) for value in portfolio_uids])
        )
    return (
        statement.order_by(PortfolioTable.unique_identifier, PortfolioGroupTable.display_name),
        [PortfolioTable, PortfolioGroupMembershipTable, PortfolioGroupTable],
    )


def _portfolio_group_context() -> Any:
    """Attach the picker table without initializing the global markets runtime."""

    global _GROUP_CONTEXT
    if _GROUP_CONTEXT is not None:
        return _GROUP_CONTEXT
    with _GROUP_CONTEXT_LOCK:
        if _GROUP_CONTEXT is not None:
            return _GROUP_CONTEXT
        from msm.models import PortfolioGroupTable
        from msm.models.registration import resolve_registered_markets_meta_tables
        from msm.repositories.base import MarketsRepositoryContext

        resolve_registered_markets_meta_tables(
            models=[PortfolioGroupTable],
            timeout=DEFAULT_OPERATION_TIMEOUT,
        )
        _GROUP_CONTEXT = MarketsRepositoryContext(timeout=DEFAULT_OPERATION_TIMEOUT)
        return _GROUP_CONTEXT


def _execute_select(
    statement: Any,
    *,
    models: Sequence[Any],
    context_row: str = "portfolio",
    context: Any | None = None,
) -> list[dict[str, Any]]:
    from msm.api.base import operation_result_rows
    from msm.api.portfolios import Portfolio, PortfolioGroup
    from msm.repositories.base import compile_markets_statement, execute_markets_operation

    if context is None and context_row == "group_only":
        context = _portfolio_group_context()
    elif context is None:
        row_class = PortfolioGroup if context_row == "group" else Portfolio
        context = _context_with_timeout(row_class._active_context())
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=list(models),
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    return [dict(row) for row in operation_result_rows(result)]


def _groups_frame_from_rows(rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    out = pd.DataFrame(
        [
            {
                "group_uid": _string_or_none(row.get("group_uid") or row.get("uid")),
                "unique_identifier": _string_or_none(row.get("unique_identifier")),
                "display_name": _string_or_none(row.get("display_name")),
                "description": _string_or_none(row.get("description")),
            }
            for row in rows
        ]
    )
    if out.empty:
        return pd.DataFrame(
            columns=["group_uid", "unique_identifier", "display_name", "description"]
        )
    return out


def _portfolio_frame_from_rows(rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    out = pd.DataFrame(
        [
            {
                "portfolio_uid": _string_or_none(row.get("portfolio_uid") or row.get("uid")),
                "portfolio": _string_or_none(row.get("portfolio_identifier")),
                "portfolio_identifier": _string_or_none(row.get("portfolio_identifier")),
                "group_uid": _string_or_none(row.get("group_uid")),
                "group": _string_or_none(row.get("group")),
            }
            for row in rows
        ]
    )
    if out.empty:
        return pd.DataFrame(
            columns=["portfolio_uid", "portfolio", "portfolio_identifier", "group_uid", "group"]
        )
    return out


def _uuid_strings(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if _is_missing(value) or str(value).strip() == "":
            continue
        try:
            normalized = str(uuid.UUID(str(value)))
        except (TypeError, ValueError):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _context_with_timeout(context: Any, timeout: Any = DEFAULT_OPERATION_TIMEOUT) -> Any:
    if getattr(context, "timeout", None) is not None:
        return context
    return replace(context, timeout=timeout)


def _get(row: Any, key: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    return getattr(row, key, None)


def _string_or_none(value: Any) -> str | None:
    if _is_missing(value) or str(value).strip() == "":
        return None
    return str(value)


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(result) if isinstance(result, bool) else False
