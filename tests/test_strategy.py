import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from almanak.framework.data.models import DataClassification, DataEnvelope, DataMeta
from almanak.framework.data.pools.analytics import PoolAnalytics
from almanak.framework.data.pools.reader import PoolPrice
from almanak.framework.market.models import TokenBalance
from almanak.framework.market.testing import seeded
from almanak.framework.valuation.lp_repricer import LPPositionValueResult
from strategy import BtcbWbnbBalancedLpStrategy

T0 = datetime(2026, 8, 28, 10, 0, tzinfo=UTC)
POOL_SPOT = Decimal("20")


def load_config():
    return json.loads((Path(__file__).parent.parent / "config.json").read_text())


def make_strategy(config=None):
    config = config or load_config()
    return BtcbWbnbBalancedLpStrategy(
        config=config,
        chain="bsc",
        wallet_address="0x" + "1" * 40,
    )


def envelope(value, timestamp=T0, classification=DataClassification.INFORMATIONAL):
    return DataEnvelope(
        value=value,
        meta=DataMeta(source="unit-test", observed_at=timestamp),
        classification=classification,
    )


def make_market(timestamp=T0, btcb_balance=Decimal("9"), wbnb_balance=Decimal("9")):
    return seeded(
        chain="bsc",
        wallet_address="0x" + "1" * 40,
        prices={
            load_config()["token0_address"]: Decimal("100000"),
            load_config()["token1_address"]: Decimal("5000"),
        },
        balances={
            load_config()["token0_address"]: TokenBalance("BTCB", btcb_balance, btcb_balance),
            load_config()["token1_address"]: TokenBalance("WBNB", wbnb_balance, wbnb_balance),
        },
        timestamp=timestamp,
    )


def seed_pool_price(monkeypatch, market, price=POOL_SPOT):
    pool_price = PoolPrice(
        price=price,
        tick=0,
        liquidity=1,
        fee_tier=500,
        block_number=1,
        timestamp=market.timestamp,
        pool_address=load_config()["pool"],
        token0_decimals=18,
        token1_decimals=18,
    )
    monkeypatch.setattr(
        market,
        "pool_price",
        lambda pool_address, chain=None: envelope(
            pool_price, market.timestamp, DataClassification.EXECUTION_GRADE
        ),
    )


def seed_rebalance_data(monkeypatch, market, *, total_usd=Decimal("6"), fees_usd=Decimal("0"), fee_apr=40.0):
    position = LPPositionValueResult(
        value_usd=total_usd - fees_usd,
        fees_usd=fees_usd,
        total_usd=total_usd,
        amount0=Decimal("1"),
        amount1=Decimal("1"),
        in_range=False,
        position_id="42",
        liquidity=1,
        token0_symbol="BTCB",
        token1_symbol="WBNB",
    )
    analytics = PoolAnalytics(
        pool_address=load_config()["pool"],
        chain="bsc",
        protocol="uniswap_v3",
        tvl_usd=Decimal("1000"),
        volume_24h_usd=Decimal("1000"),
        volume_7d_usd=Decimal("7000"),
        fee_apr=fee_apr,
        fee_apy=fee_apr,
    )
    monkeypatch.setattr(market, "lp_position_value", lambda *args, **kwargs: position)
    monkeypatch.setattr(
        market,
        "pool_analytics",
        lambda *args, **kwargs: envelope(analytics, market.timestamp),
    )


def open_position(strategy, market):
    intent = strategy.decide(market)
    strategy.on_intent_executed(intent, True, SimpleNamespace(position_id="42"))
    return intent


def test_initial_open_uses_exact_pool_range_and_cap(monkeypatch):
    strategy = make_strategy()
    market = make_market()
    seed_pool_price(monkeypatch, market)

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_OPEN"
    assert intent.pool == load_config()["pool"]
    assert intent.fee_tier_units == 500
    assert intent.range_lower == Decimal("17")
    assert intent.range_upper == Decimal("23")
    assert intent.max_slippage == Decimal("0.01")
    assert intent.require_two_sided_minimums is True
    assert intent.amount0 == Decimal("3")
    assert intent.amount1 == Decimal("3")


def test_low_capital_holds(monkeypatch):
    strategy = make_strategy()
    market = make_market(btcb_balance=Decimal("0.2"), wbnb_balance=Decimal("0.2"))
    seed_pool_price(monkeypatch, market)

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_rebalance_review_cadence_blocks_early_review(monkeypatch):
    strategy = make_strategy()
    market = make_market()
    seed_pool_price(monkeypatch, market)
    open_position(strategy, market)
    strategy._last_rebalance_check_at = T0

    later = make_market(T0 + timedelta(days=6), Decimal("9"), Decimal("9"))
    seed_pool_price(monkeypatch, later, Decimal("23"))

    assert strategy.decide(later).intent_type.value == "HOLD"


@pytest.mark.parametrize("fee_apr,expected", [(10000.0, "LP_CLOSE"), (1.0, "HOLD")])
def test_rebalance_requires_minimum_net_benefit(monkeypatch, fee_apr, expected):
    config = load_config()
    config["max_rebalances_per_30d"] = 2
    strategy = make_strategy(config)
    market = make_market()
    seed_pool_price(monkeypatch, market)
    open_position(strategy, market)

    review = make_market(T0 + timedelta(days=7), Decimal("9"), Decimal("9"))
    seed_pool_price(monkeypatch, review, Decimal("22.4"))
    seed_rebalance_data(monkeypatch, review, fee_apr=fee_apr)

    assert strategy.decide(review).intent_type.value == expected


def test_third_rebalance_in_window_is_blocked(monkeypatch):
    strategy = make_strategy()
    market = make_market()
    seed_pool_price(monkeypatch, market)
    open_position(strategy, market)
    strategy._rebalance_completed_at = [T0 - timedelta(days=1), T0 - timedelta(days=2)]

    review = make_market(T0 + timedelta(days=7), Decimal("9"), Decimal("9"))
    seed_pool_price(monkeypatch, review, Decimal("22.4"))

    assert strategy.decide(review).intent_type.value == "HOLD"


def test_campaign_end_closes_even_when_review_is_not_due(monkeypatch):
    strategy = make_strategy()
    market = make_market()
    seed_pool_price(monkeypatch, market)
    open_position(strategy, market)
    strategy._last_rebalance_check_at = T0

    campaign_end = make_market(datetime(2026, 11, 26, 10, 26, 21, tzinfo=UTC))
    intent = strategy.decide(campaign_end)

    assert intent.intent_type.value == "LP_CLOSE"
    assert intent.collect_fees is True
    assert intent.pool == load_config()["pool"]


def test_teardown_closes_and_keeps_both_outputs(monkeypatch):
    strategy = make_strategy()
    strategy._position_id = "42"

    profile = strategy.get_teardown_profile()
    intents = strategy.generate_teardown_intents()

    assert profile.preferred_asset_policy.value == "keep_outputs"
    assert profile.natural_exit_assets == ["BTCB", "WBNB"]
    assert [intent.intent_type.value for intent in intents] == ["LP_CLOSE"]
    assert intents[0].collect_fees is True


def test_rebalance_state_only_counts_after_successful_reopen(monkeypatch):
    strategy = make_strategy()
    market = make_market()
    seed_pool_price(monkeypatch, market)
    open_position(strategy, market)
    strategy._pending_rebalance = True
    close = strategy._create_close_intent("42")
    strategy.on_intent_executed(close, True, SimpleNamespace())
    assert strategy._pending_rebalance is True
    assert strategy._rebalance_completed_at == []

    reopen = strategy._create_open_intent(POOL_SPOT, Decimal("1"), Decimal("1"))
    strategy.on_intent_executed(reopen, True, SimpleNamespace(position_id="43"))
    state = strategy.get_persistent_state()
    restored = make_strategy()
    restored.load_persistent_state(state)

    assert len(restored._rebalance_completed_at) == 1
    assert restored._position_id == "43"
    assert restored._pending_rebalance is False


def test_forced_actions_cover_open_and_close(monkeypatch):
    config = load_config()
    config["force_action"] = "open"
    strategy = make_strategy(config)
    market = make_market()
    seed_pool_price(monkeypatch, market)
    assert strategy.decide(market).intent_type.value == "LP_OPEN"

    config["force_action"] = "close"
    config["force_position_id"] = "99"
    strategy = make_strategy(config)
    assert strategy.decide(make_market()).intent_type.value == "LP_CLOSE"
