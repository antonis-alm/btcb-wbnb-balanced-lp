"""BTCB/WBNB concentrated-liquidity strategy on BSC Uniswap V3."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from almanak.framework.intents import AnyIntent, Intent
from almanak.framework.market import MarketSnapshot
from almanak.framework.market.errors import (
    PoolAnalyticsUnavailableError,
    PoolPriceUnavailableError,
)
from almanak.framework.strategies import IntentStrategy, almanak_strategy


@almanak_strategy(
    name="btcb_wbnb_balanced_lp",
    description="Single-position BTCB/WBNB concentrated liquidity with capped rebalances",
    version="1.0.0",
    author="Almanak",
    tags=["concentrated-liquidity", "btcb", "wbnb"],
    supported_chains=["bsc"],
    supported_protocols=["uniswap_v3"],
    intent_types=["LP_OPEN", "LP_CLOSE", "HOLD"],
    default_chain="bsc",
    quote_asset="USD",
)
class BtcbWbnbBalancedLpStrategy(IntentStrategy):
    """Manage one BTCB/WBNB V3 LP position without inventory or exit swaps."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        def config_value(key: str, default: Any) -> Any:
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default)

        self.pool = str(config_value("pool", ""))
        self.protocol = str(config_value("protocol", "uniswap_v3"))
        self.fee_tier_units = int(config_value("fee_tier_units", 500))
        self.token0_symbol = str(config_value("token0_symbol", "BTCB"))
        self.token0_address = str(config_value("token0_address", ""))
        self.token1_symbol = str(config_value("token1_symbol", "WBNB"))
        self.token1_address = str(config_value("token1_address", ""))
        self.token_decimals = int(config_value("token_decimals", 18))
        self.max_allocation_usd = Decimal(str(config_value("max_allocation_usd", "6")))
        self.max_position_pct = Decimal(str(config_value("max_position_pct", "1")))
        self.range_width_pct = Decimal(str(config_value("range_width_pct", "0.15")))
        self.rebalance_check_interval_days = int(config_value("rebalance_check_interval_days", 7))
        self.rebalance_trigger_pct = Decimal(str(config_value("rebalance_trigger_pct", "0.12")))
        self.max_rebalances_per_30d = int(config_value("max_rebalances_per_30d", 2))
        self.rebalance_window_days = int(config_value("rebalance_window_days", 30))
        self.min_net_rebalance_benefit_usd = Decimal(
            str(config_value("min_net_rebalance_benefit_usd", "0.50"))
        )
        self.estimated_rebalance_cost_pct_of_position = Decimal(
            str(config_value("estimated_rebalance_cost_pct_of_position", "0.05"))
        )
        self.min_deploy_fraction_of_max = Decimal(
            str(config_value("min_deploy_fraction_of_max", "0.10"))
        )
        self.max_slippage = Decimal(str(config_value("max_slippage", "0.01")))
        self.campaign_ends_at = self._parse_timestamp(config_value("campaign_ends_at", ""))
        self.force_action = str(config_value("force_action", ""))
        force_position_id = config_value("force_position_id", None)
        self.force_position_id = str(force_position_id) if force_position_id else None

        if not self.pool.startswith("0x"):
            raise ValueError("pool must be the approved exact V3 pool address")
        if self.protocol != "uniswap_v3" or self.fee_tier_units != 500:
            raise ValueError("strategy is approved only for Uniswap V3 fee tier 500")
        if not self.token0_address.startswith("0x") or not self.token1_address.startswith("0x"):
            raise ValueError("BTCB and WBNB must use approved contract addresses")
        if self.token_decimals != 18:
            raise ValueError("BTCB and WBNB are approved only with 18 decimals")
        if not (Decimal("0") < self.range_width_pct < Decimal("1")):
            raise ValueError("range_width_pct must be a fraction between 0 and 1")
        if not (Decimal("0") < self.max_slippage < self.range_width_pct):
            raise ValueError("max_slippage must be positive and narrower than the LP range")

        self._position_id: str | None = None
        self._range_lower: Decimal | None = None
        self._range_upper: Decimal | None = None
        self._range_center: Decimal | None = None
        self._last_rebalance_check_at: datetime | None = None
        self._rebalance_completed_at: list[datetime] = []
        self._pending_rebalance = False

    def decide(self, market: MarketSnapshot) -> AnyIntent:
        now = self._market_time(market)

        if self.force_action == "close":
            position_id = self.force_position_id or self._position_id
            if position_id is None:
                raise ValueError("force_action='close' requires force_position_id or an open position")
            return self._create_close_intent(position_id)

        if now >= self.campaign_ends_at:
            if self._position_id is None:
                return Intent.hold(reason="Campaign ended; no position to close")
            return self._create_close_intent(self._position_id)

        try:
            pool_spot = Decimal(str(market.pool_price(self.pool, chain=self.chain).value.price))
        except (PoolPriceUnavailableError, ValueError):
            return Intent.hold(reason="Exact pool spot unavailable")
        if pool_spot <= 0:
            return Intent.hold(reason="Exact pool spot is non-positive")

        if self.force_action == "open":
            return self._open_from_wallet(market, pool_spot)
        if self.force_action:
            raise ValueError(f"Unknown force_action: {self.force_action!r}")

        if self._position_id is not None:
            return self._manage_existing_position(market, now, pool_spot)
        return self._open_from_wallet(market, pool_spot)

    def _manage_existing_position(
        self, market: MarketSnapshot, now: datetime, pool_spot: Decimal
    ) -> AnyIntent:
        if self._last_rebalance_check_at is not None:
            next_check = self._last_rebalance_check_at + timedelta(
                days=self.rebalance_check_interval_days
            )
            if now < next_check:
                return Intent.hold(reason="Rebalance review is not due")
        self._last_rebalance_check_at = now

        if self._range_center is None or self._range_center <= 0:
            return Intent.hold(reason="Open LP range center is unavailable")
        self._prune_rebalance_history(now)
        if len(self._rebalance_completed_at) >= self.max_rebalances_per_30d:
            return Intent.hold(reason="Rolling 30-day rebalance limit reached")

        deviation = abs(pool_spot / self._range_center - Decimal("1"))
        if deviation < self.rebalance_trigger_pct:
            return Intent.hold(reason="Pool spot has not reached the rebalance trigger")

        try:
            position = market.lp_position_value(
                self._position_id,
                self.protocol,
                pool_address=self.pool,
                token0_symbol=self.token0_symbol,
                token1_symbol=self.token1_symbol,
            )
            analytics = market.pool_analytics(self.pool, chain=self.chain, protocol=self.protocol).value
        except (PoolAnalyticsUnavailableError, PoolPriceUnavailableError, ValueError):
            return Intent.hold(reason="Rebalance valuation or fee analytics unavailable")
        if position is None or "fee_apr" in analytics.unmeasured_fields:
            return Intent.hold(reason="Rebalance fee analytics unavailable")

        projected_fees = (
            Decimal(str(position.total_usd))
            * Decimal(str(analytics.fee_apr))
            * Decimal(self.rebalance_check_interval_days)
            / Decimal("365")
        )
        net_benefit = (
            projected_fees
            - Decimal(str(position.fees_usd))
            - Decimal(str(position.total_usd)) * self.estimated_rebalance_cost_pct_of_position
        )
        if net_benefit < self.min_net_rebalance_benefit_usd:
            return Intent.hold(reason="Estimated net rebalance benefit is below minimum")

        self._pending_rebalance = True
        return self._create_close_intent(self._position_id)

    def _open_from_wallet(self, market: MarketSnapshot, pool_spot: Decimal) -> AnyIntent:
        try:
            token0 = market.balance(self.token0_address)
            token1 = market.balance(self.token1_address)
            token0_usd = Decimal(str(token0.balance_usd))
            token1_usd = Decimal(str(token1.balance_usd))
        except ValueError:
            return Intent.hold(reason="BTCB/WBNB balances unavailable")
        total_usd = token0_usd + token1_usd
        minimum_deploy_usd = self.max_allocation_usd * self.min_deploy_fraction_of_max
        if total_usd < minimum_deploy_usd:
            return Intent.hold(reason="BTCB/WBNB capital is below the minimum deploy threshold")

        scale = min(self.max_position_pct, self.max_allocation_usd / total_usd)
        amount0 = Decimal(str(token0.balance)) * scale
        amount1 = Decimal(str(token1.balance)) * scale
        if amount0 <= 0 or amount1 <= 0:
            return Intent.hold(reason="Balanced LP requires positive BTCB and WBNB balances")
        return self._create_open_intent(pool_spot, amount0, amount1)

    def _create_open_intent(
        self, pool_spot: Decimal, amount0: Decimal, amount1: Decimal
    ) -> AnyIntent:
        return Intent.lp_open(
            pool=self.pool,
            amount0=amount0,
            amount1=amount1,
            range_lower=pool_spot * (Decimal("1") - self.range_width_pct),
            range_upper=pool_spot * (Decimal("1") + self.range_width_pct),
            protocol=self.protocol,
            chain=self.chain,
            fee_tier_units=self.fee_tier_units,
            max_slippage=self.max_slippage,
            require_two_sided_minimums=True,
        )

    def _create_close_intent(self, position_id: str) -> AnyIntent:
        return Intent.lp_close(
            position_id=position_id,
            pool=self.pool,
            collect_fees=True,
            protocol=self.protocol,
            chain=self.chain,
        )

    def on_intent_executed(self, intent: AnyIntent, success: bool, result: Any) -> None:
        if not success:
            return
        intent_type = intent.intent_type.value
        if intent_type == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            if position_id is None:
                return
            self._position_id = str(position_id)
            self._range_lower = Decimal(str(intent.range_lower))
            self._range_upper = Decimal(str(intent.range_upper))
            self._range_center = (self._range_lower + self._range_upper) / Decimal("2")
            if self._pending_rebalance:
                self._rebalance_completed_at.append(datetime.now(UTC))
                self._pending_rebalance = False
        elif intent_type == "LP_CLOSE":
            self._position_id = None
            self._range_lower = None
            self._range_upper = None
            self._range_center = None

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "range_center": str(self._range_center) if self._range_center is not None else None,
            "last_rebalance_check_at": self._last_rebalance_check_at.isoformat() if self._last_rebalance_check_at else None,
            "rebalance_completed_at": [item.isoformat() for item in self._rebalance_completed_at],
            "pending_rebalance": self._pending_rebalance,
        }

    def load_persistent_state(self, state: dict[str, Any]) -> None:
        self._position_id = str(state["position_id"]) if state.get("position_id") else None
        self._range_lower = self._decimal_or_none(state.get("range_lower"))
        self._range_upper = self._decimal_or_none(state.get("range_upper"))
        self._range_center = self._decimal_or_none(state.get("range_center"))
        self._last_rebalance_check_at = self._parse_timestamp(state.get("last_rebalance_check_at")) if state.get("last_rebalance_check_at") else None
        self._rebalance_completed_at = [
            self._parse_timestamp(value) for value in state.get("rebalance_completed_at", [])
        ]
        self._pending_rebalance = bool(state.get("pending_rebalance", False))

    def get_open_positions(self):
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions = []
        if self._position_id is not None:
            details: dict[str, Any] = {
                "pool": self.pool,
                "token0": self.token0_symbol,
                "token1": self.token1_symbol,
                "fee_tier_units": self.fee_tier_units,
            }
            value_usd = Decimal("0")
            try:
                value = self.create_market_snapshot().lp_position_value(
                    self._position_id,
                    self.protocol,
                    pool_address=self.pool,
                    token0_symbol=self.token0_symbol,
                    token1_symbol=self.token1_symbol,
                )
                if value is None:
                    details["valuation_status"] = "no_path"
                    details["value_usd_unknown"] = True
                else:
                    value_usd = Decimal(str(value.total_usd))
            except (PoolPriceUnavailableError, ValueError):
                details["valuation_status"] = "no_path"
                details["value_usd_unknown"] = True
            positions.append(PositionInfo(
                position_type=PositionType.LP,
                position_id=self._position_id,
                chain=self.chain,
                protocol=self.protocol,
                value_usd=value_usd,
                details=details,
            ))
        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "btcb_wbnb_balanced_lp"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def get_teardown_profile(self):
        from almanak.framework.teardown import TeardownAssetPolicy, TeardownProfile

        return TeardownProfile(
            natural_exit_assets=[self.token0_symbol, self.token1_symbol],
            has_lp_positions=True,
            preferred_asset_policy=TeardownAssetPolicy.KEEP_OUTPUTS,
        )

    def generate_teardown_intents(self, mode: Any = None, market: MarketSnapshot | None = None) -> list[AnyIntent]:
        if self._position_id is None:
            return []
        return [self._create_close_intent(self._position_id)]

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": "btcb_wbnb_balanced_lp",
            "chain": self.chain,
            "pool": self.pool,
            "position_id": self._position_id,
            "range_center": str(self._range_center) if self._range_center is not None else None,
            "rebalance_count_30d": len(self._rebalance_completed_at),
            "pending_rebalance": self._pending_rebalance,
            "campaign_ends_at": self.campaign_ends_at.isoformat(),
        }

    def _prune_rebalance_history(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self.rebalance_window_days)
        self._rebalance_completed_at = [item for item in self._rebalance_completed_at if item >= cutoff]

    @staticmethod
    def _decimal_or_none(value: Any) -> Decimal | None:
        return Decimal(str(value)) if value not in (None, "") else None

    @staticmethod
    def _parse_timestamp(value: Any) -> datetime:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    @staticmethod
    def _market_time(market: MarketSnapshot) -> datetime:
        timestamp = market.timestamp
        return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
