from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hindsight.core.events import CanonicalEvent, KlineEvent, Side
from hindsight.core.types import Fill, OrderIntent, OrderType, TimeInForce
from hindsight.execution.bars import (
    BarCosts,
    Bars,
    Funding,
    Orders,
    fill_orders,
    follow_positions,
)
from hindsight.execution.config import ExecConfig
from hindsight.execution.simulator import ExecutionSimulator
from hindsight.pit.view import PointInTimeView

NOW = datetime(2026, 1, 1, tzinfo=UTC)
FREE = BarCosts(0, 0, 0)
NAN = float("nan")


def bars(rows: list[tuple[float, float, float, float]], traded: list[float] | None = None) -> Bars:
    o, h, low, c = (np.array(column, dtype=np.float64) for column in zip(*rows, strict=True))
    value = np.ones(len(rows)) if traded is None else np.array(traded, dtype=np.float64)
    return Bars(np.arange(len(rows), dtype=np.int64) * 10, 10, o, h, low, c, value)


def order(
    placed_at: list[int], side: int, limit: float, good_for: int = 1, hold: int = 3,
    target: float | None = None, stop: float | None = None,
) -> Orders:  # fmt: skip
    n = len(placed_at)
    extra = {
        name: None if value is None else np.full(n, value)
        for name, value in (("target", target), ("stop", stop))
    }
    return Orders(
        np.array(placed_at, dtype=np.int64), np.full(n, side), np.full(n, limit), good_for, hold,
        **extra,
    )  # fmt: skip


def test_an_order_cannot_trade_in_the_bar_whose_close_it_read() -> None:
    b = bars([(100, 101, 80, 100), (100, 101, 99, 100), (100, 101, 90, 95), (95, 97, 94, 96)])
    # Decided at the close of bar 0 (time 10): bar 0's low of 80 is out of reach.
    late = fill_orders(b, order([10], 1, 95.0, good_for=1), FREE)
    assert len(late) == 0
    waits = fill_orders(b, order([10], 1, 95.0, good_for=2, hold=2), FREE)
    assert waits.entry_bar.tolist() == [2]
    assert waits.exit_bar.tolist() == [3]
    assert waits.entry.tolist() == [95.0]
    assert waits.exit.tolist() == [96.0]
    # Decided in the middle of bar 1: the first bar that opens afterwards is bar 2.
    assert fill_orders(b, order([11], 1, NAN), FREE).entry_bar.tolist() == [2]


def test_touching_the_limit_is_not_a_fill_and_a_quiet_bar_fills_nothing() -> None:
    b = bars([(100, 101, 99, 100)] * 4, traded=[1, 0, 1, 1])
    assert len(fill_orders(b, order([10], 1, 99.0, good_for=3), FREE)) == 0
    assert fill_orders(b, order([10], 1, 99.5, good_for=3), FREE).entry_bar.tolist() == [2]
    assert fill_orders(b, order([10], -1, 100.5, good_for=3), FREE).entry_bar.tolist() == [2]
    assert len(fill_orders(b, order([10], 1, 99.5, good_for=3), FREE, least_traded=1)) == 0


def test_target_stop_and_the_end_of_the_data() -> None:
    b = bars([(100, 101, 99, 100), (100, 106, 94, 100), (100, 106, 99, 100), (100, 101, 80, 85)])
    # The target is touched in the bar of the entry, but may have been touched before the fill.
    t = fill_orders(b, order([10], 1, 95.0, target=105.0), FREE)
    assert (t.exit_bar.tolist(), t.exit.tolist(), t.reason) == ([2], [105.0], ["target"])
    # Whoever bought at 95 was also there when it traded at 94.
    s = fill_orders(b, order([10], 1, 95.0, target=105.0, stop=94.5), FREE)
    assert (s.exit_bar.tolist(), s.exit.tolist(), s.reason) == ([1], [94.5], ["stop"])
    gap = bars([(100, 101, 99, 100), (100, 101, 99, 100), (90, 91, 89, 90)])
    g = fill_orders(gap, order([10], 1, NAN, stop=95.0), FREE)
    assert (g.exit.tolist(), g.reason) == ([90.0], ["stop"])
    short = fill_orders(gap, order([10], -1, NAN, target=92.0), FREE)
    assert (short.exit.tolist(), short.reason) == ([92.0], ["target"])
    assert short.gross[0] == pytest.approx(0.08)
    # A coin that stops trading is sold at its last price instead of disappearing.
    ends = fill_orders(gap, order([20], 1, NAN, hold=50), FREE)
    assert (ends.exit_bar.tolist(), ends.reason) == ([2], ["end of data"])


def test_costs_funding_and_one_position_at_a_time() -> None:
    b = bars([(100, 102, 98, 100)] * 8)
    costs = BarCosts(maker_bps=2, taker_bps=5, slippage_bps=3)
    funding = Funding(np.array([10, 30, 90]), np.array([0.5, 0.01, 0.5]))
    t = fill_orders(b, order([10, 20, 40], 1, 99.0, hold=3), costs, funding=funding)
    assert t.order.tolist() == [0, 2]  # the second was placed while the first was held
    # Entered in the bar 10-20, out as 30-40 closes: only the rate of time 30 is owed.
    assert t.net[0] == pytest.approx(100 / 99 - 1 - 0.0002 - 0.0008 - 0.01)
    assert t.net[1] == pytest.approx(100 / 99 - 1 - 0.0002 - 0.0008)
    short = fill_orders(b, order([10], -1, 101.0, hold=3), costs, funding=funding)
    assert short.net[0] == pytest.approx(1 - 100 / 101 - 0.0002 - 0.0008 + 0.01)
    both = fill_orders(b, order([10, 20], 1, 99.0, hold=3), FREE, one_at_a_time=False)
    assert len(both) == 2


def test_positions_start_at_the_next_open_and_pay_for_every_change() -> None:
    b = bars(
        [(100, 111, 99, 110), (110, 111, 109, 110), (121, 122, 120, 121), (121, 133, 121, 133.1)]
    )
    # Known at time 10, the close of bar 0; its rise to 110 is not earned.
    net = follow_positions(b, np.array([10]), np.array([1.0]), FREE)
    assert net == pytest.approx([0.0, 0.1, 0.0, 0.1])
    paid = follow_positions(b, np.array([10, 30]), np.array([1.0, 0.0]), BarCosts(0, 10, 0))
    assert paid == pytest.approx([0.0, 0.1 - 0.001, 0.0, -0.001])
    charged = Funding(np.array([0, 20]), np.array([9, 0.02]))
    funded = follow_positions(b, np.array([10]), np.array([1.0]), FREE, funding=charged)
    assert funded == pytest.approx([0.0, 0.08, 0.0, 0.1])
    with pytest.raises(ValueError, match="position"):
        follow_positions(b, np.array([1]), np.array([]), FREE)
    with pytest.raises(ValueError, match="order"):
        follow_positions(b, np.array([2, 1]), np.array([1.0, 0.0]), FREE)


def test_bad_input_is_refused() -> None:
    good = bars([(1, 1, 1, 1), (1, 1, 1, 1)])
    fields = (good.open, good.high, good.low, good.close, good.traded)
    with pytest.raises(ValueError, match="interval"):
        Bars(good.open_at, 0, *fields)
    with pytest.raises(ValueError, match="one value per bar"):
        Bars(good.open_at[:1], 10, *fields)
    with pytest.raises(ValueError, match="overlap"):
        Bars(good.open_at, 11, *fields)
    with pytest.raises(ValueError, match="at least one bar"):
        order([1], 1, 1.0, hold=0)
    with pytest.raises(ValueError, match="one value per order"):
        Orders(np.array([1]), np.array([1, 1]), np.array([1.0]), 1, 1)
    with pytest.raises(ValueError, match="placed"):
        order([2, 1], 1, 1.0)
    with pytest.raises(ValueError, match="negative"):
        BarCosts(-1, 0, 0)
    empty = Bars(good.open_at[:0], 10, *(column[:0] for column in fields))
    assert len(fill_orders(empty, order([1], 1, 1.0), FREE)) == 0


# --- the event simulator gets the same trades --------------------------------


@dataclass(slots=True)
class OneBarOrders:
    """After every bar: a buy order below the close, good for one bar; out after `hold` bars."""

    gap: float
    hold: int
    name: str = "one_bar"
    index: int = -1
    entered: int | None = None
    fills: list[tuple[int, Fill]] = field(default_factory=list)

    def on_start(self) -> None:
        return None

    def on_fill(self, fill: Fill) -> None:
        self.fills.append((self.index + 1, fill))  # it fills in the bar after the last one seen
        self.entered = self.index + 1 if fill.side == Side.BUY else None

    def on_event(self, event: CanonicalEvent, view: PointInTimeView) -> Sequence[OrderIntent]:
        assert isinstance(event, KlineEvent)
        self.index += 1
        if self.entered is not None:
            if self.index < self.entered + self.hold - 2:
                return ()
            if self.index > self.entered + self.hold - 2:
                return ()
            return (self._order(event, Side.SELL, None),)
        return (self._order(event, Side.BUY, event.close_price * (1 - self.gap)),)

    def _order(self, event: KlineEvent, side: Side, limit: float | None) -> OrderIntent:
        return OrderIntent(
            order_id=f"{side}{self.index}", symbol="BTCUSDT", timestamp=event.timestamp, side=side,
            quantity=1, order_type=OrderType.MARKET if limit is None else OrderType.LIMIT,
            time_in_force=TimeInForce.GTC, limit_price=limit, strategy_name=self.name,
            expires_at=None if limit is None else event.timestamp + timedelta(minutes=1),
        )  # fmt: skip

    def on_finish(self) -> None:
        return None


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_bars_and_events_give_the_same_trades(seed: int) -> None:
    rng, n, hold, gap = np.random.default_rng(seed), 600, 5, 0.004
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n)))
    opened = np.append(100.0, close[:-1])
    high = np.maximum(opened, close) * (1 + rng.exponential(0.002, n))
    low = np.minimum(opened, close) * (1 - rng.exponential(0.002, n))
    ms = np.arange(n, dtype=np.int64) * 60_000
    b = Bars(ms, 60_000, opened, high, low, close, np.full(n, 1e6))
    placed = Orders(b.closed_at, np.ones(n, dtype=np.int64), close * (1 - gap), 1, hold)
    ours = fill_orders(b, placed, FREE)
    events = [
        KlineEvent(
            symbol="BTCUSDT",
            timestamp=NOW + timedelta(minutes=i + 1),
            sequence=i,
            interval="1m",
            open_time=NOW + timedelta(minutes=i),
            close_time=NOW + timedelta(minutes=i + 1),
            open_price=float(opened[i]),
            high_price=float(high[i]),
            low_price=float(low[i]),
            close_price=float(close[i]),
            volume=1e6,
            trade_count=1,
        )  # fmt: skip
        for i in range(n)
    ]
    strategy = OneBarOrders(gap=gap, hold=hold)
    config = ExecConfig(
        engine_version="t", initial_cash=1e6, maker_fee_bps=0, taker_fee_bps=0,
        slippage_impact_bps=0, latency_ms=0, funding_rate_bps=0.0, funding_interval_hours=8,
        participation_cap=1, seed=0,
    )  # fmt: skip
    ExecutionSimulator(config).run(events=events, strategy=strategy, symbol="BTCUSDT")
    entries = [(bar, fill.price) for bar, fill in strategy.fills if fill.side == Side.BUY]
    exits = [(bar, fill.price) for bar, fill in strategy.fills if fill.side == Side.SELL]
    whole = [i for i, reason in enumerate(ours.reason) if reason == "time"]
    assert len(whole) > 25
    assert entries[: len(whole)] == list(
        zip(ours.entry_bar[whole].tolist(), ours.entry[whole].tolist(), strict=True)
    )
    assert exits == list(zip(ours.exit_bar[whole].tolist(), ours.exit[whole].tolist(), strict=True))
