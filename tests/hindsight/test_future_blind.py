from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hindsight.core.events import AggTradeEvent, CanonicalEvent, KlineEvent, Side
from hindsight.core.types import Fill, OrderIntent, OrderType, TimeInForce
from hindsight.data.hyperliquid_adapter import HyperliquidMarkoutRecord
from hindsight.evaluation.benchmark import QuotePolicy, leaky_markout_policy, phase0_policy_suite
from hindsight.evaluation.future_blind import Data, Table, audit_decisions, audit_strategy
from hindsight.evaluation.leakage import LeakageError
from hindsight.evaluation.policy_audit import audit_quote_policies
from hindsight.execution.config import ExecConfig
from hindsight.pit.view import PointInTimeView

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MINUTE = 60_000


def prices(n: int = 400, seed: int = 1) -> dict[str, Table]:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    closed_at = (np.arange(n, dtype=np.int64) + 1) * MINUTE
    return {"bars": Table(closed_at, {"close": close, "traded": np.ones(n, dtype=np.int64)})}


def crossings(level: np.ndarray, data: Data) -> Table:
    bars = data["bars"]
    long = bars.columns["close"] > level
    return Table(bars.known_at, {"long": long, "level": np.broadcast_to(level, long.shape)})


def past_mean(data: Data) -> Table:
    close = data["bars"].columns["close"]
    return crossings(np.cumsum(close) / np.arange(1, len(close) + 1), data)


def whole_mean(data: Data) -> Table:
    return crossings(np.asarray(data["bars"].columns["close"].mean()), data)


def next_close(data: Data) -> Table:
    close = data["bars"].columns["close"]
    return crossings(np.append(close[1:], close[-1:]) * 0.999, data)


def not_near_the_end(data: Data) -> Table:
    bars = data["bars"]
    return Table(bars.known_at[:-5], {"long": bars.columns["close"][:-5] > 0})


def test_a_rule_that_uses_the_past_alone_passes() -> None:
    report = audit_decisions(past_mean, prices(), cuts=12)
    assert report.violations == ()
    assert len(report.moments) >= 6
    assert report.decisions == 400
    report.raise_for_violations()


@pytest.mark.parametrize("rule", [whole_mean, next_close, not_near_the_end])
def test_rules_that_use_the_future_are_caught(rule: object) -> None:
    report = audit_decisions(rule, prices(), cuts=12)  # type: ignore[arg-type]
    assert report.violations
    with pytest.raises(LeakageError, match="use the future"):
        report.raise_for_violations()


def test_bars_stamped_with_their_opening_time_are_caught() -> None:
    """The classic: the close is there, but the row claims to be known when the bar opened."""
    one_minute = prices()["bars"]

    def five_minute_rule(data: Data) -> Table:
        minute = data["minutes"]
        n = len(minute.known_at) // 5 * 5
        close = minute.columns["close"][:n].reshape(-1, 5)[:, -1]
        opened = minute.known_at[:n:5] - MINUTE
        return Table(opened, {"close": close})

    report = audit_decisions(five_minute_rule, {"minutes": one_minute}, cuts=10)
    assert report.violations


def test_tables_and_audits_reject_bad_input() -> None:
    with pytest.raises(ValueError, match="one value per row"):
        Table(np.arange(3), {"x": np.zeros(2)})
    with pytest.raises(ValueError, match="order"):
        Table(np.array([2, 1]), {})
    with pytest.raises(ValueError, match="cuts"):
        audit_decisions(past_mean, prices(), cuts=0)
    with pytest.raises(ValueError, match="two moments"):
        audit_decisions(lambda data: data["x"], {"x": Table(np.array([1]), {})}, cuts=1)


def test_every_kind_of_difference_is_named() -> None:
    base = prices()

    def flaky(kind: str):  # type: ignore[no-untyped-def]
        def rule(data: Data) -> Table:
            bars, full = data["bars"], len(data["bars"].known_at) == 400
            scrambled = not np.array_equal(
                bars.columns["close"][-5:], base["bars"].columns["close"][-5:]
            )
            if full and not scrambled:
                return Table(bars.known_at, {"x": np.zeros(len(bars.known_at), dtype=np.int64)})
            if kind == "time":
                return Table(bars.known_at - 1, {"x": np.zeros(len(bars.known_at))})
            if kind == "columns":
                return Table(bars.known_at, {"y": np.zeros(len(bars.known_at))})
            return Table(bars.known_at, {"x": np.ones(len(bars.known_at), dtype=np.int64)})

        return rule

    for kind, words in (("time", "moved"), ("columns", "other columns"), ("x", "became")):
        found = audit_decisions(flaky(kind), base, cuts=4).violations
        assert any(words in violation.detail for violation in found), kind


# --- strategies in the event simulator ---------------------------------------


def config() -> ExecConfig:
    return ExecConfig(
        engine_version="t", initial_cash=1e5, maker_fee_bps=1, taker_fee_bps=4,
        slippage_impact_bps=0, latency_ms=0, funding_rate_bps=0.0, funding_interval_hours=8,
        participation_cap=1, seed=0,
    )  # fmt: skip


def stream(n: int = 80) -> list[CanonicalEvent]:
    rng = np.random.default_rng(3)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    out: list[CanonicalEvent] = []
    for i, c in enumerate(close.tolist()):
        opened = NOW + timedelta(minutes=i)
        closed = opened + timedelta(milliseconds=MINUTE - 1)
        out.append(
            KlineEvent(
                symbol="BTCUSDT",
                timestamp=closed,
                sequence=2 * i,
                interval="1m",
                open_time=opened,
                close_time=closed,
                open_price=c,
                high_price=c * 1.01,
                low_price=c * 0.99,
                close_price=c,
                volume=5,
                trade_count=1,
            )  # fmt: skip
        )
        out.append(
            AggTradeEvent(
                symbol="BTCUSDT",
                timestamp=closed,
                sequence=2 * i + 1,
                aggregate_trade_id=i,
                price=c,
                quantity=1,
                first_trade_id=i,
                last_trade_id=i,
                is_buyer_maker=True,
            )  # fmt: skip
        )
    return out


@dataclass(slots=True)
class Above:
    """Buys one unit whenever a bar closes above a level fixed before the start."""

    level: float
    name: str = "above"
    seen: list[float] = field(default_factory=list)

    def on_start(self) -> None:
        self.seen.clear()

    def on_event(self, event: CanonicalEvent, view: PointInTimeView) -> Sequence[OrderIntent]:
        if not isinstance(event, KlineEvent):
            return ()
        self.seen.append(event.close_price)
        level = self.level if self.level > 0 else sum(self.seen) / len(self.seen)
        if event.close_price <= level:
            return ()
        return (
            OrderIntent(
                f"o{len(self.seen)}", "BTCUSDT", event.timestamp, Side.BUY, 1, OrderType.MARKET,
                TimeInForce.IOC, None, self.name,
            ),
        )  # fmt: skip

    def on_fill(self, fill: Fill) -> None:
        return None

    def on_finish(self) -> None:
        return None


def average_close(events: Sequence[CanonicalEvent]) -> float:
    closes = [event.close_price for event in events if isinstance(event, KlineEvent)]
    return sum(closes) / len(closes)


def test_a_replayed_strategy_is_audited_with_other_futures() -> None:
    honest = audit_strategy(
        events=stream(), strategy_factory=lambda events: Above(0), config=config(),
        symbol="BTCUSDT", cuts=6,
    )  # fmt: skip
    assert honest.violations == ()
    assert honest.decisions > 10
    prepared = audit_strategy(
        events=stream(), strategy_factory=lambda events: Above(average_close(events)),
        config=config(), symbol="BTCUSDT", cuts=6,
    )  # fmt: skip
    assert prepared.violations
    with pytest.raises(ValueError, match="cuts"):
        audit_strategy(
            events=stream(), strategy_factory=lambda e: Above(0), config=config(),
            symbol="BTCUSDT", cuts=0,
        )  # fmt: skip
    with pytest.raises(ValueError, match="two moments"):
        audit_strategy(
            events=stream()[:1], strategy_factory=lambda e: Above(0), config=config(),
            symbol="BTCUSDT",
        )  # fmt: skip


def test_an_order_that_only_changes_its_size_is_caught() -> None:
    def sized(events: Sequence[CanonicalEvent]) -> Above:
        strategy = Above(0)
        strategy.name = f"{average_close(events):.6f}"
        return strategy

    report = audit_strategy(
        events=stream(), strategy_factory=sized, config=config(), symbol="BTCUSDT", cuts=4
    )
    assert any("became" in violation.detail for violation in report.violations)


# --- quote policies ----------------------------------------------------------


def records(n: int = 120) -> list[HyperliquidMarkoutRecord]:
    rng = np.random.default_rng(5)
    return [
        HyperliquidMarkoutRecord(
            symbol=("SOL-PERP", "BTC-PERP")[i % 2],
            timestamp=NOW + timedelta(seconds=i // 3),
            price=float(100 + rng.normal(0, 5)),
            quantity=float(np.exp(rng.normal(0, 1))),
            side=Side.BUY if rng.random() < 0.5 else Side.SELL,
            maker_side=1 if rng.random() < 0.5 else -1,
            trade_id=i,
            markout_bps={"10s": float(rng.normal(0, 5))},
        )
        for i in range(n)
    ]


def test_the_published_policies_do_not_know_the_future_or_their_own_fill() -> None:
    horizon = timedelta(seconds=10)
    assert audit_quote_policies(phase0_policy_suite, records(), horizon=horizon, cuts=60) == ()
    quoted = {policy.name: sum(policy.quote_mask) for policy in phase0_policy_suite(records())}
    assert quoted["large_trade_filter"] > 20
    assert quoted["small_trade_filter"] > 20
    assert quoted["price_above_median"] > 20


def test_policies_that_peek_are_named_whatever_their_features_are_called() -> None:
    def build(rows: list[HyperliquidMarkoutRecord]) -> tuple[QuotePolicy, ...]:
        middle = sorted(row.quantity for row in rows)[len(rows) // 2]
        own_size = tuple(row.quantity > 1.0 for row in rows)
        return (
            QuotePolicy("whole_sample", tuple(r.quantity >= middle for r in rows), ("quantity",)),
            QuotePolicy("own_fill", own_size, ("quantity",)),
            leaky_markout_policy(rows, horizon_key="10s"),
        )

    found = audit_quote_policies(build, records(), horizon=timedelta(seconds=10), cuts=40)
    assert [violation.message.split()[2] for violation in found] == [
        "leaky",
        "own_fill",
        "whole_sample",
    ]
    assert all(violation.probe == "future_dependence" for violation in found)
    with pytest.raises(ValueError, match="records"):
        audit_quote_policies(build, [], horizon=timedelta(seconds=10))
