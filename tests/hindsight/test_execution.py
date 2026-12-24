from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import pytest

from hindsight.core.clock import ReplayClock
from hindsight.core.events import (
    AggTradeEvent,
    BookDepthEvent,
    BookTickerEvent,
    CanonicalEvent,
    KlineEvent,
    Side,
)
from hindsight.core.types import CancelIntent, Fill, OrderIntent, OrderType, TimeInForce
from hindsight.execution.config import ExecConfig
from hindsight.execution.funding import FundingRate, funding_payment, next_funding_time
from hindsight.execution.simulator import ExecutionSimulator
from hindsight.execution.slippage import apply_slippage
from hindsight.pit.view import LookaheadError, PointInTimeView
from hindsight.portfolio.accounting import Portfolio
from hindsight.strategy.base import Intent, NoopStrategy
from hindsight.strategy.baselines.momentum import MomentumStrategy

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class EmitOnceStrategy:
    order_type: OrderType
    side: Side
    quantity: float
    limit_price: float | None = None
    name: str = "emit_once"
    fills_seen: list[Fill] = field(default_factory=list)
    emitted: bool = False

    def on_start(self) -> None:
        self.emitted = False
        self.fills_seen.clear()

    def on_event(self, event: CanonicalEvent, view: PointInTimeView) -> Sequence[OrderIntent]:
        if self.emitted or not isinstance(event, KlineEvent):
            return ()
        self.emitted = True
        return (
            OrderIntent(
                order_id="order-1",
                symbol="BTCUSDT",
                timestamp=event.timestamp,
                side=self.side,
                quantity=self.quantity,
                order_type=self.order_type,
                time_in_force=(
                    TimeInForce.GTC if self.order_type is OrderType.LIMIT else TimeInForce.IOC
                ),
                limit_price=self.limit_price,
                strategy_name=self.name,
            ),
        )

    def on_fill(self, fill: Fill) -> None:
        self.fills_seen.append(fill)

    def on_finish(self) -> None:
        return None


def config(
    *,
    latency_ms: int = 0,
    participation_cap: float = 1.0,
    funding_rate_bps: float | None = 0.0,
    funding_interval_hours: int = 8,
) -> ExecConfig:
    return ExecConfig(
        engine_version="0.1.0",
        initial_cash=100_000,
        maker_fee_bps=2.0,
        taker_fee_bps=10.0,
        slippage_impact_bps=1.0,
        latency_ms=latency_ms,
        funding_rate_bps=funding_rate_bps,
        funding_interval_hours=funding_interval_hours,
        participation_cap=participation_cap,
        seed=0,
    )


def kline(minutes: int, close: float) -> KlineEvent:
    timestamp = NOW + timedelta(minutes=minutes)
    return KlineEvent(
        symbol="BTCUSDT",
        timestamp=timestamp,
        sequence=minutes,
        interval="1m",
        open_time=timestamp,
        close_time=timestamp,
        open_price=close,
        high_price=close + 1,
        low_price=close - 1,
        close_price=close,
        volume=1,
        trade_count=1,
    )


def agg_trade(seconds: int, price: float, quantity: float, sequence: int) -> AggTradeEvent:
    return AggTradeEvent(
        symbol="BTCUSDT",
        timestamp=NOW + timedelta(seconds=seconds),
        sequence=sequence,
        aggregate_trade_id=sequence,
        price=price,
        quantity=quantity,
        first_trade_id=sequence,
        last_trade_id=sequence,
        is_buyer_maker=True,
    )


def book(minutes: int) -> BookTickerEvent:
    timestamp = NOW + timedelta(minutes=minutes)
    return BookTickerEvent(
        symbol="BTCUSDT",
        timestamp=timestamp,
        sequence=100 + minutes,
        update_id=minutes,
        bid_price=99,
        bid_quantity=1,
        ask_price=101,
        ask_quantity=1,
    )


def test_slippage_and_funding_helpers_validate_and_sign_values() -> None:
    assert apply_slippage(price=100, side=Side.BUY, quantity=2, impact_bps_per_unit=5) == 100.1
    assert apply_slippage(price=100, side=Side.SELL, quantity=2, impact_bps_per_unit=5) == 99.9
    assert funding_payment(position_quantity=2, mark_price=100, funding_rate_bps=10).payment == 0.2
    short_funding = funding_payment(position_quantity=-2, mark_price=100, funding_rate_bps=10)
    assert short_funding.payment == -0.2
    missing = funding_payment(position_quantity=2, mark_price=100, funding_rate_bps=None)
    assert missing.payment == 0
    assert missing.warning == "funding_missing"
    with pytest.raises(ValueError, match="price"):
        apply_slippage(price=0, side=Side.BUY, quantity=1, impact_bps_per_unit=1)
    with pytest.raises(ValueError, match="quantity"):
        apply_slippage(price=100, side=Side.BUY, quantity=0, impact_bps_per_unit=1)
    with pytest.raises(ValueError, match="impact"):
        apply_slippage(price=100, side=Side.BUY, quantity=1, impact_bps_per_unit=-1)
    with pytest.raises(ValueError, match="mark_price"):
        funding_payment(position_quantity=1, mark_price=0, funding_rate_bps=1)


def test_portfolio_accounts_for_fills_fees_realized_pnl_and_funding() -> None:
    portfolio = Portfolio(initial_cash=1_000, symbol="BTCUSDT")
    buy = Fill("f1", "o1", "BTCUSDT", NOW, Side.BUY, 100, 2, 1, "taker", ())
    sell = Fill("f2", "o2", "BTCUSDT", NOW, Side.SELL, 110, 1, 1, "maker", ())
    portfolio.apply_fill(buy)
    portfolio.apply_fill(sell)
    portfolio.apply_funding(0.5)
    state = portfolio.mark(timestamp=NOW, mark_price=120)
    assert state.position.quantity == 1
    assert state.realized_pnl == 10
    assert state.unrealized_pnl == 20
    assert state.fees_paid == 2
    assert state.funding_paid == 0.5
    assert portfolio.cash == pytest.approx(907.5)
    assert portfolio.quantity == 1
    point = portfolio.equity_point(timestamp=NOW, mark_price=120)
    assert point.equity == state.equity
    assert portfolio.state().equity == point.equity
    with pytest.raises(ValueError, match="initial_cash"):
        Portfolio(initial_cash=0, symbol="BTCUSDT")
    with pytest.raises(ValueError, match="uppercase"):
        Portfolio(initial_cash=1_000, symbol="btcusdt")
    with pytest.raises(ValueError, match="symbol"):
        portfolio.apply_fill(Fill("f3", "o3", "ETHUSDT", NOW, Side.BUY, 100, 1, 0, "taker", ()))
    with pytest.raises(ValueError, match="mark_price"):
        portfolio.mark(timestamp=NOW, mark_price=0)
    with pytest.raises(ValueError, match="marked"):
        Portfolio(initial_cash=1_000, symbol="BTCUSDT").state()


def test_portfolio_handles_short_cover_and_reversal() -> None:
    portfolio = Portfolio(initial_cash=1_000, symbol="BTCUSDT")
    portfolio.apply_fill(Fill("s1", "o1", "BTCUSDT", NOW, Side.SELL, 100, 2, 0, "maker", ()))
    portfolio.apply_fill(Fill("b1", "o2", "BTCUSDT", NOW, Side.BUY, 90, 1, 0, "taker", ()))
    state = portfolio.mark(timestamp=NOW, mark_price=95)
    assert state.realized_pnl == 10
    assert state.position.quantity == -1
    portfolio.apply_fill(Fill("b2", "o3", "BTCUSDT", NOW, Side.BUY, 80, 2, 0, "taker", ()))
    reversed_state = portfolio.mark(timestamp=NOW, mark_price=85)
    assert reversed_state.position.quantity == 1
    assert reversed_state.position.average_entry_price == 80


def test_market_order_fills_after_latency_using_kline_fallback_flag() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    result = ExecutionSimulator(config(latency_ms=30_000)).run(
        events=[kline(0, 100), kline(1, 101)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert len(result.fills) == 1
    fill = result.fills[0]
    assert fill.timestamp == NOW + timedelta(minutes=1)
    assert fill.price > 101
    assert fill.liquidity == "taker"
    assert fill.flags == ("top_of_book_missing",)
    assert strategy.fills_seen == [fill]
    assert "top_of_book_missing" in result.warnings


def test_order_does_not_fill_before_active_time() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    result = ExecutionSimulator(config(latency_ms=90_000)).run(
        events=[kline(0, 100), kline(1, 101)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert result.fills == ()
    assert result.orders_emitted == 1


def test_market_order_uses_book_ticker_touch_when_available() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.SELL, quantity=1)
    result = ExecutionSimulator(config(latency_ms=30_000)).run(
        events=[kline(0, 100), book(1)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert len(result.fills) == 1
    assert result.fills[0].price < 99
    assert result.fills[0].flags == ()


def test_market_order_ignores_trade_events_until_price_source_available() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    result = ExecutionSimulator(config(latency_ms=30_000)).run(
        events=[kline(0, 100), agg_trade(60, price=99, quantity=1, sequence=10), kline(2, 101)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert len(result.fills) == 1
    assert result.fills[0].timestamp == NOW + timedelta(minutes=2)


def test_limit_order_trade_through_partials_accumulate_with_maker_fee() -> None:
    strategy = EmitOnceStrategy(
        order_type=OrderType.LIMIT,
        side=Side.BUY,
        quantity=1,
        limit_price=100,
    )
    result = ExecutionSimulator(config(participation_cap=0.25)).run(
        events=[
            kline(0, 100),
            agg_trade(60, price=101, quantity=2, sequence=10),
            agg_trade(120, price=99, quantity=2, sequence=11),
            agg_trade(180, price=98, quantity=2, sequence=12),
        ],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert [fill.quantity for fill in result.fills] == [0.5, 0.5]
    assert all(fill.price == 100 for fill in result.fills)
    assert all(fill.liquidity == "maker" for fill in result.fills)
    assert result.final_state.fees_paid == pytest.approx(0.02)


def test_limit_order_waits_for_print_and_sell_cross() -> None:
    strategy = EmitOnceStrategy(
        order_type=OrderType.LIMIT,
        side=Side.SELL,
        quantity=1,
        limit_price=100,
    )
    result = ExecutionSimulator(config()).run(
        events=[
            kline(0, 100),
            kline(1, 99),
            agg_trade(120, price=99, quantity=1, sequence=11),
            agg_trade(180, price=101, quantity=1, sequence=12),
        ],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert len(result.fills) == 1
    assert result.fills[0].price == 100


def test_funding_missing_warning_is_reported_when_rate_is_absent() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    result = ExecutionSimulator(
        config(latency_ms=30_000, funding_rate_bps=None, funding_interval_hours=1)
    ).run(
        events=[kline(0, 100), kline(1, 101), kline(61, 102)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert "funding_missing" in result.warnings


def test_positive_funding_rate_accrues_without_warning() -> None:
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    result = ExecutionSimulator(
        config(latency_ms=30_000, funding_rate_bps=10.0, funding_interval_hours=1)
    ).run(
        events=[kline(0, 100), kline(1, 101), kline(61, 102)],
        strategy=strategy,
        symbol="BTCUSDT",
    )
    assert result.final_state.funding_paid > 0
    assert "funding_missing" not in result.warnings


def test_simulator_requires_events_and_price_bearing_events() -> None:
    with pytest.raises(ValueError, match="at least one"):
        ExecutionSimulator(config()).run(
            events=[],
            strategy=EmitOnceStrategy(OrderType.MARKET, Side.BUY, 1),
            symbol="BTCUSDT",
        )
    with pytest.raises(ValueError, match="price-bearing"):
        ExecutionSimulator(config()).run(
            events=[
                BookDepthEvent(
                    symbol="BTCUSDT",
                    timestamp=NOW,
                    sequence=1,
                    percentage=0.1,
                    depth=1,
                    notional=100,
                )
            ],
            strategy=EmitOnceStrategy(OrderType.MARKET, Side.BUY, 1),
            symbol="BTCUSDT",
        )


def test_momentum_strategy_emits_on_kline_breakout() -> None:
    strategy = MomentumStrategy(symbol="BTCUSDT", quantity=1, lookback_bars=1, threshold_bps=1)
    events = [kline(0, 100), kline(1, 101)]
    clock = ReplayClock()
    view = PointInTimeView(clock, events)
    strategy.on_start()
    clock.advance(events[0].timestamp)
    assert strategy.on_event(events[0], view) == ()
    clock.advance(events[1].timestamp)
    orders = strategy.on_event(events[1], view)
    assert len(orders) == 1
    assert orders[0].side == Side.BUY
    sell_strategy = MomentumStrategy(symbol="BTCUSDT", quantity=1, lookback_bars=1, threshold_bps=1)
    sell_events = [kline(0, 100), kline(1, 99)]
    sell_clock = ReplayClock()
    sell_view = PointInTimeView(sell_clock, sell_events)
    sell_strategy.on_start()
    sell_clock.advance(sell_events[0].timestamp)
    assert sell_strategy.on_event(sell_events[0], sell_view) == ()
    sell_clock.advance(sell_events[1].timestamp)
    sell_orders = sell_strategy.on_event(sell_events[1], sell_view)
    assert sell_orders[0].side == Side.SELL
    quiet_strategy = MomentumStrategy(
        symbol="BTCUSDT",
        quantity=1,
        lookback_bars=1,
        threshold_bps=10_000,
    )
    quiet_strategy.on_start()
    clock = ReplayClock()
    quiet_view = PointInTimeView(clock, events)
    clock.advance(events[0].timestamp)
    quiet_strategy.on_event(events[0], quiet_view)
    clock.advance(events[1].timestamp)
    assert quiet_strategy.on_event(events[1], quiet_view) == ()
    assert quiet_strategy.on_event(book(2), quiet_view) == ()
    quiet_strategy.on_fill(Fill("f", "o", "BTCUSDT", NOW, Side.BUY, 1, 1, 0, "taker", ()))
    quiet_strategy.on_finish()
    noop = NoopStrategy()
    noop.on_fill(Fill("f", "o", "BTCUSDT", NOW, Side.BUY, 1, 1, 0, "taker", ()))
    with pytest.raises(ValueError, match="lookback"):
        MomentumStrategy(symbol="BTCUSDT", quantity=1, lookback_bars=0, threshold_bps=1)
    with pytest.raises(ValueError, match="uppercase"):
        MomentumStrategy(symbol="btcusdt", quantity=1, lookback_bars=1, threshold_bps=1)
    with pytest.raises(ValueError, match="quantity"):
        MomentumStrategy(symbol="BTCUSDT", quantity=0, lookback_bars=1, threshold_bps=1)
    with pytest.raises(ValueError, match="threshold"):
        MomentumStrategy(symbol="BTCUSDT", quantity=1, lookback_bars=1, threshold_bps=-1)


@dataclass(slots=True)
class Script:
    """Sends the given orders after the event with that sequence number."""

    orders: dict[int, list[Intent]]
    name: str = "script"
    visible: list[tuple[int, int]] = field(default_factory=list)

    def on_start(self) -> None:
        return None

    def on_event(self, event: CanonicalEvent, view: PointInTimeView) -> Sequence[Intent]:
        held = sum(len(x) for x in (view._trades, view._books, view._klines))
        self.visible.append((event.sequence, held))
        assert not view._pending
        return self.orders.get(event.sequence, [])

    def on_fill(self, fill: Fill) -> None:
        return None

    def on_finish(self) -> None:
        return None


def limit(
    side: Side,
    price: float,
    *,
    seconds: int = 0,
    tif: TimeInForce = TimeInForce.GTC,
    expires: int | None = None,
) -> OrderIntent:
    return OrderIntent(
        order_id="L",
        symbol="BTCUSDT",
        timestamp=NOW + timedelta(seconds=seconds),
        side=side,
        quantity=1,
        order_type=OrderType.LIMIT,
        time_in_force=tif,
        limit_price=price,
        strategy_name="script",
        expires_at=None if expires is None else NOW + timedelta(seconds=expires),
    )


def fills_of(
    orders: dict[int, list[Intent]], events: list[CanonicalEvent], latency_ms: int = 0
) -> tuple[Fill, ...]:
    result = ExecutionSimulator(config(latency_ms=latency_ms)).run(
        events=events, strategy=Script(orders), symbol="BTCUSDT"
    )
    return result.fills


def bar(minute: int, low: float, high: float) -> KlineEvent:
    """A bar that really lasts a minute, known when it closes."""
    opened = NOW + timedelta(minutes=minute)
    closed = opened + timedelta(milliseconds=59_999)
    middle = (low + high) / 2
    return KlineEvent(
        symbol="BTCUSDT",
        timestamp=closed,
        sequence=minute,
        interval="1m",
        open_time=opened,
        close_time=closed,
        open_price=middle,
        high_price=high,
        low_price=low,
        close_price=middle,
        volume=5,
        trade_count=1,
    )


def test_a_strategy_is_handed_one_event_at_a_time() -> None:
    strategy = Script({})
    events: list[CanonicalEvent] = [kline(0, 100), agg_trade(10, 100, 1, 1), book(1)]
    ExecutionSimulator(config()).run(events=events, strategy=strategy, symbol="BTCUSDT")
    assert strategy.visible == [(0, 1), (1, 2), (101, 3)]
    view = PointInTimeView(ReplayClock(NOW))
    with pytest.raises(LookaheadError, match="before it happens"):
        view.observe(kline(1, 100))


def test_a_bar_cannot_be_known_before_it_closes() -> None:
    with pytest.raises(ValueError, match="close_time"):
        KlineEvent(
            symbol="BTCUSDT",
            timestamp=NOW,
            sequence=0,
            interval="1m",
            open_time=NOW,
            close_time=NOW + timedelta(minutes=1),
            open_price=1,
            high_price=1,
            low_price=1,
            close_price=1,
            volume=1,
            trade_count=1,
        )


def test_an_order_cannot_be_dated_back() -> None:
    events: list[CanonicalEvent] = [kline(0, 100), kline(1, 90), kline(2, 95)]
    with pytest.raises(LookaheadError, match="dated before"):
        fills_of({1: [limit(Side.BUY, 95, seconds=0)]}, events)


def test_a_trade_at_the_limit_does_not_fill_and_one_beyond_it_does() -> None:
    order: dict[int, list[Intent]] = {0: [limit(Side.BUY, 99)]}
    at_limit = agg_trade(60, price=99, quantity=1, sequence=10)
    beyond = agg_trade(70, price=98.9, quantity=1, sequence=11)
    assert fills_of(order, [kline(0, 100), at_limit]) == ()
    (fill,) = fills_of(order, [kline(0, 100), at_limit, beyond])
    assert (fill.timestamp, fill.price) == (beyond.timestamp, 99)


def test_orders_expire_and_can_be_cancelled_after_latency() -> None:
    late = agg_trade(61, price=90, quantity=1, sequence=10)
    assert fills_of({0: [limit(Side.BUY, 99, expires=60)]}, [kline(0, 100), late]) == ()
    assert len(fills_of({0: [limit(Side.BUY, 99, expires=61)]}, [kline(0, 100), late])) == 1
    note = agg_trade(10, price=100, quantity=1, sequence=5)
    stop = CancelIntent(order_id="L", timestamp=note.timestamp)
    orders: dict[int, list[Intent]] = {0: [limit(Side.BUY, 99)], 5: [stop, stop]}
    events: list[CanonicalEvent] = [kline(0, 100), note, late]
    assert fills_of(orders, events, latency_ms=1_000) == ()
    # The cancel is still on its way when the price arrives, so the order fills.
    assert len(fills_of(orders, events, latency_ms=51_500)) == 1
    assert len(fills_of(orders, [*events[:2], agg_trade(12, 90, 1, 6)], latency_ms=3_000)) == 1
    with pytest.raises(ValueError, match="expires_at"):
        limit(Side.BUY, 99, seconds=5, expires=5)


def test_a_limit_order_that_crosses_the_book_pays_the_taker_fee_at_the_touch() -> None:
    (buy,) = fills_of({0: [limit(Side.BUY, 105)]}, [kline(0, 100), book(1)])
    assert (buy.liquidity, buy.price) == ("taker", pytest.approx(101 * 1.0001))
    (sell,) = fills_of({0: [limit(Side.SELL, 98.995)]}, [kline(0, 100), book(1)])
    assert (sell.liquidity, sell.price) == ("taker", 98.995)  # slippage stops at the limit
    # One that did not cross on arrival rests, and a later quote cannot fill it.
    resting: dict[int, list[Intent]] = {0: [limit(Side.BUY, 100)]}
    lower = book(2).model_copy(update={"bid_price": 90.0, "ask_price": 91.0})
    assert fills_of(resting, [kline(0, 100), book(1), lower]) == ()


def test_an_immediate_order_fills_at_once_or_not_at_all() -> None:
    ioc = TimeInForce.IOC
    near: dict[int, list[Intent]] = {0: [limit(Side.BUY, 100, tif=ioc)]}
    print_below = agg_trade(200, price=90, quantity=1, sequence=300)
    assert fills_of(near, [kline(0, 100), book(1), print_below]) == ()
    (taken,) = fills_of({0: [limit(Side.BUY, 102, tif=ioc)]}, [kline(0, 100), book(1)])
    assert taken.liquidity == "taker"


def test_a_bar_fills_a_limit_order_only_if_it_opened_after_the_order() -> None:
    order = limit(Side.BUY, 95, seconds=60)
    events: list[CanonicalEvent] = [bar(0, 99, 101), bar(1, 90, 101), bar(2, 94, 101)]
    # Sent as bar 0 closes, active from 1:00.000, the moment bar 1 opens.
    (fill,) = fills_of({0: [order]}, events)
    assert (fill.timestamp, fill.price, fill.flags) == (
        events[1].timestamp,
        95,
        ("filled_inside_bar",),
    )
    # With latency the order arrives inside bar 1, whose low may be older than the order.
    (later,) = fills_of({0: [order]}, events, latency_ms=250)
    assert later.timestamp == events[2].timestamp
    assert fills_of({0: [limit(Side.SELL, 101, seconds=60)]}, events) == ()


def test_funding_is_owed_by_whoever_held_the_position_when_it_fell_due() -> None:
    assert next_funding_time(NOW, 8) == NOW + timedelta(hours=8)
    assert next_funding_time(NOW + timedelta(hours=9), 8) == NOW + timedelta(hours=16)
    strategy = EmitOnceStrategy(order_type=OrderType.MARKET, side=Side.BUY, quantity=1)
    rates = [
        FundingRate(NOW + timedelta(seconds=30), 1_000),  # before the order fills
        FundingRate(NOW + timedelta(minutes=2), 10),
        FundingRate(NOW + timedelta(minutes=9), 1_000),  # after the last event
    ]
    result = ExecutionSimulator(config(latency_ms=30_000)).run(
        events=[kline(0, 100), kline(1, 101), kline(3, 150)],
        strategy=strategy,
        symbol="BTCUSDT",
        funding_rates=rates,
    )
    # Charged at 2:00 on the last price known then, 101, not on the 150 that came later.
    assert result.final_state.funding_paid == pytest.approx(101 * 0.001)


def test_funding_before_the_first_price_is_skipped() -> None:
    depth = BookDepthEvent(
        symbol="BTCUSDT", timestamp=NOW, sequence=1, percentage=0.1, depth=1, notional=100
    )
    result = ExecutionSimulator(config(funding_rate_bps=None, funding_interval_hours=1)).run(
        events=[depth, kline(90, 100)], strategy=NoopStrategy(), symbol="BTCUSDT"
    )
    assert result.warnings == ()


def test_what_one_print_traded_is_shared_between_our_orders() -> None:
    @dataclass
    class Twice(EmitOnceStrategy):
        def on_event(self, event: CanonicalEvent, view: PointInTimeView) -> Sequence[OrderIntent]:
            orders = super().on_event(event, view)
            return [*orders, *(replace(order, order_id="order-2") for order in orders)]

    result = ExecutionSimulator(config()).run(
        events=[kline(0, 100), agg_trade(60, price=99, quantity=1.5, sequence=10)],
        strategy=Twice(OrderType.LIMIT, Side.BUY, quantity=1, limit_price=100),
        symbol="BTCUSDT",
    )
    assert [fill.quantity for fill in result.fills] == [1.0, 0.5]
