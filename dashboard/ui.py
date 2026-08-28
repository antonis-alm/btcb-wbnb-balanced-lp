"""Dashboard for the BTCB/WBNB Uniswap V3 liquidity position."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import streamlit as st

from almanak.framework.dashboard.templates import (
    get_uniswap_v3_config,
    prepare_lp_session_state,
    render_lp_dashboard,
)


_DISPLAY_NAME = "BTCB/WBNB Balanced LP"


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _percent(value: Any) -> str:
    decimal_value = _decimal(value)
    return "Unavailable" if decimal_value is None else f"{decimal_value * Decimal('100'):.2f}%"


def _usd(value: Any) -> str:
    decimal_value = _decimal(value)
    return "Unavailable" if decimal_value is None else f"${decimal_value:,.2f}"


def _apr(value: Any) -> str:
    decimal_value = _decimal(value)
    return "Unavailable" if decimal_value is None else f"{decimal_value:.2f}%"


def _fee_tier(value: Any) -> str:
    decimal_value = _decimal(value)
    return "Unavailable" if decimal_value is None else f"{decimal_value / Decimal('10000'):.2f}%"


def _campaign_status(campaign_ends_at: Any) -> str:
    if not campaign_ends_at:
        return "Unavailable"
    try:
        end_at = datetime.fromisoformat(str(campaign_ends_at).replace("Z", "+00:00"))
        if end_at.tzinfo is None:
            end_at = end_at.replace(tzinfo=UTC)
        return "Ended" if datetime.now(UTC) >= end_at else "Active"
    except ValueError:
        return "Unparseable"


def build_lp_config(strategy_config: dict[str, Any]):
    """Build the verified single-position Uniswap V3 template configuration."""
    config = get_uniswap_v3_config(
        token0=str(strategy_config.get("token0_symbol", "BTCB")),
        token1=str(strategy_config.get("token1_symbol", "WBNB")),
        fee_tier=_fee_tier(strategy_config.get("fee_tier_units", "500")),
        chain=str(strategy_config.get("chain", "bsc")),
    )
    config.pool_address = str(strategy_config.get("pool", "")) or None
    config.token0_address = str(strategy_config.get("token0_address", "")) or None
    config.token1_address = str(strategy_config.get("token1_address", "")) or None
    return config


def _render_strategy_controls(strategy_config: dict[str, Any], session_state: dict[str, Any]) -> None:
    st.subheader("Strategy Controls")
    fee_apr = session_state.get("fee_apr", session_state.get("pool_fee_apr"))
    risk_columns = st.columns(4)
    risk_columns[0].metric("Pool", str(strategy_config.get("pool", "Unavailable")))
    risk_columns[1].metric("Fee tier", _fee_tier(strategy_config.get("fee_tier_units", "500")))
    risk_columns[2].metric("Live fee APR", _apr(fee_apr))
    risk_columns[3].metric("Max slippage", _percent(strategy_config.get("max_slippage")))

    rebalance_columns = st.columns(4)
    rebalance_columns[0].metric("Range width", _percent(strategy_config.get("range_width_pct")))
    rebalance_columns[1].metric("Rebalance trigger", _percent(strategy_config.get("rebalance_trigger_pct")))
    rebalance_columns[2].metric(
        "Rebalance review",
        f"{strategy_config.get('rebalance_check_interval_days', 'Unavailable')} days",
    )
    rebalance_columns[3].metric(
        "Rebalances (30d)",
        f"{session_state.get('rebalance_count_30d', 0)}/{strategy_config.get('max_rebalances_per_30d', 'Unavailable')}",
    )

    campaign_columns = st.columns(3)
    campaign_ends_at = strategy_config.get("campaign_ends_at")
    campaign_columns[0].metric("Campaign", _campaign_status(campaign_ends_at))
    campaign_columns[1].metric("Campaign ends", str(campaign_ends_at or "Unavailable"))
    campaign_columns[2].metric("Pending rebalance", "Yes" if session_state.get("pending_rebalance", False) else "No")
    st.caption(
        f"Allocation cap {_usd(strategy_config.get('max_allocation_usd'))}; "
        f"minimum estimated net rebalance benefit {_usd(strategy_config.get('min_net_rebalance_benefit_usd'))}."
    )


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    """Render live position data and the strategy's configured guardrails."""
    st.title(_DISPLAY_NAME)
    config = build_lp_config(strategy_config)
    try:
        live_session_state = prepare_lp_session_state(
            api_client,
            session_state=session_state,
            config=config,
            deployment_id=deployment_id,
        )
    except Exception:
        live_session_state = dict(session_state)
    _render_strategy_controls(strategy_config, live_session_state)
    render_lp_dashboard(
        deployment_id,
        strategy_config,
        live_session_state,
        config,
        api_client=api_client,
    )
