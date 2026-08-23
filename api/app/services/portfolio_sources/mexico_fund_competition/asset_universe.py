"""Reusable portfolio/group resolution for asset-scoped analytical surfaces."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import pandas as pd

from api.app.services.portfolio_sources.mexico_fund_competition import (
    groups,
    snapshot,
)


@dataclass(frozen=True)
class PortfolioAssetUniverse:
    asset_identifiers: tuple[str, ...]
    provenance: dict[str, dict[str, Any]]
    group_count: int
    portfolio_count: int

    @property
    def asset_count(self) -> int:
        return len(self.asset_identifiers)


def resolve_portfolio_asset_universe(
    group_uids: Sequence[str],
    *,
    portfolio_uids: Sequence[str] | None = None,
) -> PortfolioAssetUniverse:
    """Resolve non-zero latest holdings and retain their group/portfolio membership."""

    memberships = groups.selected_portfolio_memberships(
        group_uids,
        portfolio_uids=portfolio_uids,
    )
    portfolios = memberships.drop_duplicates("portfolio_uid", keep="first").reset_index(drop=True)
    weights = snapshot.load_latest_weights(portfolios, include_asset_detail=False)
    group_count = int(memberships["group_uid"].nunique()) if not memberships.empty else 0
    if weights.empty:
        return PortfolioAssetUniverse((), {}, group_count, len(portfolios))

    weights = weights.copy()
    weights["weight"] = pd.to_numeric(weights["weight"], errors="coerce")
    weights = weights.loc[
        weights["asset_identifier"].notna() & weights["weight"].notna() & weights["weight"].ne(0)
    ]
    expanded = weights.merge(
        memberships[["portfolio_uid", "group_uid", "group"]],
        on="portfolio_uid",
        how="left",
    )
    provenance: dict[str, dict[str, Any]] = {}
    for asset_identifier, asset_rows in expanded.groupby("asset_identifier", sort=True):
        portfolio_identifiers = _unique_strings(asset_rows["portfolio_uid"])
        group_identifiers = _unique_strings(asset_rows["group_uid"])
        provenance[str(asset_identifier)] = {
            "portfolio_uids": ", ".join(portfolio_identifiers),
            "portfolio_names": _joined_unique(asset_rows["portfolio_name"]),
            "group_uids": ", ".join(group_identifiers),
            "group_names": _joined_unique(asset_rows["group"]),
            "portfolio_count": len(portfolio_identifiers),
            "group_count": len(group_identifiers),
        }
    return PortfolioAssetUniverse(
        tuple(sorted(provenance)),
        provenance,
        group_count,
        len(portfolios),
    )


def _unique_strings(values: pd.Series) -> list[str]:
    return sorted(
        {str(value).strip() for value in values if pd.notna(value) and str(value).strip()}
    )


def _joined_unique(values: pd.Series) -> str:
    return ", ".join(_unique_strings(values))


__all__ = ["PortfolioAssetUniverse", "resolve_portfolio_asset_universe"]
