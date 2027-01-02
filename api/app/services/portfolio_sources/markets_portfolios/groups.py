"""Portfolio group and portfolio selection services.

Groups, memberships and portfolios are Markets registries, read through the Markets API with
set-based ``msm.api`` row calls (ms-markets ADR 0047): one call per filter, uid batches of at
most ``ROW_BATCH_SIZE``, and the joins done here in memory. No statement is built on a Markets
table.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import pandas as pd

from api.app.contracts.tabular_frame import TabularFrameResponse
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    field,
    hidden,
)
from src.marketsanalytics.platform.markets_api import batched, filter_all

GROUP_SEARCH_FIELDS = ("display_name", "unique_identifier", "description")


def group_label(row: Any) -> str:
    """Return the display label for a group row or object."""

    value = _get(row, "display_name") or _get(row, "unique_identifier") or _get(row, "group_uid")
    return str(value or "unknown group")


def portfolio_label(row: Any) -> str:
    """Return the display label for a portfolio row or object."""

    value = _get(row, "portfolio") or _get(row, "unique_identifier") or _get(row, "portfolio_uid")
    return str(value or "unknown portfolio")


def search_groups(query: str = "", *, limit: int = 50) -> pd.DataFrame:
    """Search groups by name, identifier or description, ordered by display name.

    The Markets row API filters one column per ``_contains`` filter, so a text query is one
    bounded call per searched column; their union is ordered and cut to ``limit`` here.
    """

    from msm.api.portfolios import PortfolioGroup

    text = str(query or "").strip()
    limit = int(limit)
    if not text:
        rows = PortfolioGroup.filter(limit=limit, order_by="display_name")
    else:
        found: dict[str, Any] = {}
        for column in GROUP_SEARCH_FIELDS:
            for row in PortfolioGroup.filter(
                limit=limit,
                order_by="display_name",
                **{f"{column}_contains": text},
            ):
                found.setdefault(str(row.uid), row)
        rows = sorted(
            found.values(),
            key=lambda row: (str(row.display_name).casefold(), str(row.uid)),
        )
    return _groups_frame_from_rows([_group_row(row) for row in rows[:limit]])


def selected_groups(group_uids: Sequence[str]) -> pd.DataFrame:
    """Resolve selected group UIDs to normalized rows."""

    clean_uids = _uuid_strings(group_uids)
    if not clean_uids:
        return pd.DataFrame(columns=["group_uid", "group", "unique_identifier", "description"])
    rows = [_group_row(row) for row in _groups_by_uid(clean_uids).values()]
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

    rows = _selected_membership_rows(
        group_uids=clean_group_uids,
        portfolio_uids=clean_portfolio_uids,
    )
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
    rows = _selected_membership_rows(
        group_uids=clean_group_uids,
        portfolio_uids=clean_portfolio_uids,
    )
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


def _selected_membership_rows(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str],
) -> list[dict[str, Any]]:
    """Group-to-portfolio membership rows, joined with their portfolios and groups.

    Only portfolios that belong to a group are returned, filtered by the selected groups
    and portfolios: memberships in one paged filter, then their portfolios and groups in uid
    batches, joined here in memory.
    """

    from msm.api.portfolios import PortfolioGroupMembership

    filters: dict[str, Any] = {}
    if group_uids:
        filters["portfolio_group_uid__in"] = list(group_uids)
    if portfolio_uids:
        filters["portfolio_uid__in"] = list(portfolio_uids)
    memberships = filter_all(PortfolioGroupMembership.filter, **filters)
    if not memberships:
        return []
    portfolios = _portfolios_by_uid(
        list(dict.fromkeys(str(row.portfolio_uid) for row in memberships))
    )
    groups = _groups_by_uid(
        list(dict.fromkeys(str(row.portfolio_group_uid) for row in memberships))
    )
    rows: list[dict[str, Any]] = []
    for membership in memberships:
        portfolio = portfolios.get(str(membership.portfolio_uid))
        group = groups.get(str(membership.portfolio_group_uid))
        if portfolio is None or group is None:
            continue
        rows.append(
            {
                "portfolio_uid": str(portfolio.uid),
                "portfolio_identifier": portfolio.unique_identifier,
                "group_uid": str(group.uid),
                "group": group.display_name,
            }
        )
    return sorted(
        rows,
        key=lambda row: (str(row["portfolio_identifier"]), str(row["group"] or "")),
    )


def _groups_by_uid(group_uids: Sequence[str]) -> dict[str, Any]:
    from msm.api.portfolios import PortfolioGroup

    return {
        str(row.uid): row
        for batch in batched(group_uids)
        for row in PortfolioGroup.filter(uid__in=batch, limit=len(batch))
    }


def _portfolios_by_uid(portfolio_uids: Sequence[str]) -> dict[str, Any]:
    from msm.api.portfolios import Portfolio

    return {
        str(row.uid): row
        for batch in batched(portfolio_uids)
        for row in Portfolio.filter(uid__in=batch, limit=len(batch))
    }


def _group_row(row: Any) -> dict[str, Any]:
    return {
        "group_uid": str(row.uid),
        "unique_identifier": row.unique_identifier,
        "display_name": row.display_name,
        "description": row.description,
    }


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
