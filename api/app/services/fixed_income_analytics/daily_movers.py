"""Valmer reads and frame composition for the Daily Movers shell."""

from __future__ import annotations

import datetime as dt

import pandas as pd
from command_center.contracts import TabularFrameResponse
from msm.api.base import operation_result_rows
from msm.repositories.base import compile_markets_statement, execute_markets_operation
from sqlalchemy import select
from valmer_connectors.meta_tables.valmer_asset_details import (
    ValmerAssetDetailsTable,
    ensure_valmer_asset_detail_runtime,
)
from valmer_connectors.queries.vector_quotes import (
    normalize_valmer_quote_frame,
    valmer_vector_node,
)

from api.app.services.portfolio_sources.mexico_fund_competition.asset_universe import (
    PortfolioAssetUniverse,
    resolve_portfolio_asset_universe,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    field,
    number,
)
from src.marketsanalytics.fixed_income.daily_movers import build_daily_movers

RECENT_LOOKBACK_DAYS = 45
STATIC_ROW_LIMIT = 20_000


def daily_movers_frame(
    *,
    top_n: int,
    group_uids: list[str] | None = None,
    portfolio_uids: list[str] | None = None,
) -> TabularFrameResponse:
    """Read Valmer inputs and return a canonical ranked mover frame."""

    vector = _read_recent_vector()
    details = _read_asset_details()
    portfolio_scope: PortfolioAssetUniverse | None = None
    if group_uids or portfolio_uids:
        portfolio_scope = resolve_portfolio_asset_universe(
            group_uids or [],
            portfolio_uids=portfolio_uids,
        )
        identifiers = set(portfolio_scope.asset_identifiers)
        vector = vector.loc[vector["asset_identifier"].isin(identifiers)]
        details = details.loc[details["asset_identifier"].isin(identifiers)]
    result = build_daily_movers(vector, details, top_n=top_n)
    result_frame = result.frame.copy()
    if portfolio_scope:
        for column in (
            "portfolio_names",
            "group_names",
            "portfolio_count",
            "group_count",
        ):
            result_frame[column] = result_frame["asset_identifier"].map(
                lambda identifier: portfolio_scope.provenance.get(str(identifier), {}).get(column)
            )
    return dataframe_to_tabular_frame(
        result_frame,
        frame_id="fixed_income_analytics.daily_movers",
        operation_id="debtAnalysisDailyMovers",
        source_context={
            "provider": "Valmer",
            "current_date": result.current_date.isoformat(),
            "previous_date": result.previous_date.isoformat(),
            "current_instruments": result.current_instruments,
            "previous_instruments": result.previous_instruments,
            "compared_instruments": result.compared_instruments,
            "increases": result.increases,
            "decreases": result.decreases,
            "fixed_rate_instruments": result.fixed_rate_instruments,
            "floating_rate_instruments": result.floating_rate_instruments,
            "top_n": top_n,
            "scope": "portfolio_universe" if portfolio_scope else "market",
            "portfolio_count": portfolio_scope.portfolio_count if portfolio_scope else 0,
            "group_count": portfolio_scope.group_count if portfolio_scope else 0,
        },
        field_specs=[
            field("asset_identifier", "string", label="Instrument", nullable=False),
            field("security_type", "string", label="Security Type"),
            field("issuer", "string", label="Issuer"),
            field("series", "string", label="Series"),
            field("name", "string", label="Name"),
            field("market_segment", "string", label="Market Segment", nullable=False),
            field("rate_type", "string", label="Rate Type", nullable=False),
            field("metric", "string", label="Metric", nullable=False),
            field("previous_value", "number", label="Previous (%)", nullable=False),
            field("current_value", "number", label="Current (%)", nullable=False),
            field("delta_bp", "number", label="Change (bp)", nullable=False),
            field("delta_percent", "number", label="Change (%)"),
            field("direction", "string", label="Direction", nullable=False),
            field("rank_all", "integer", label="Overall Rank", nullable=False),
            field("rank_segment", "integer", label="Segment Rank", nullable=False),
            field(
                "rank_security_type",
                "integer",
                label="Security-Type Rank",
                nullable=False,
            ),
            field("previous_date", "datetime", label="Previous Date", nullable=False),
            field("current_date", "datetime", label="Current Date", nullable=False),
            field("portfolio_names", "string", label="Portfolios"),
            field("group_names", "string", label="Portfolio Groups"),
            field("portfolio_count", "integer", label="Portfolio Count"),
            field("group_count", "integer", label="Group Count"),
        ],
        visual_specs={
            "previous_value": number(4),
            "current_value": number(4),
            "delta_bp": number(2),
            "delta_percent": number(2),
        },
    )


def _read_recent_vector() -> pd.DataFrame:
    end_date = dt.datetime.now(dt.UTC)
    start_date = end_date - dt.timedelta(days=RECENT_LOOKBACK_DAYS)
    frame = valmer_vector_node().get_df_between_dates(
        start_date=start_date,
        end_date=end_date,
        columns=["time_index", "asset_identifier", "yield_rate", "spread"],
    )
    return normalize_valmer_quote_frame(frame)


def _read_asset_details() -> pd.DataFrame:
    context = ensure_valmer_asset_detail_runtime()
    statement = (
        select(
            ValmerAssetDetailsTable.valmer_unique_identifier.label("asset_identifier"),
            ValmerAssetDetailsTable.security_type,
            ValmerAssetDetailsTable.issuer,
            ValmerAssetDetailsTable.series,
            ValmerAssetDetailsTable.full_name,
            ValmerAssetDetailsTable.coupon_rule,
            ValmerAssetDetailsTable.underlying,
        )
        .order_by(ValmerAssetDetailsTable.valmer_unique_identifier)
        .limit(STATIC_ROW_LIMIT)
    )
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=[ValmerAssetDetailsTable],
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    return pd.DataFrame([dict(row) for row in operation_result_rows(result)])


__all__ = ["daily_movers_frame"]
