"""Deterministic execution simulator."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from hindsight.core.clock import ReplayClock
from hindsight.core.cursor import CursorEvent, EventCursor
from hindsight.core.events import (
    AggTradeEvent,
    BookTickerEvent,
    CanonicalEvent,
    HyperliquidFillEvent,
    KlineEvent,
    Side,
    TradeEvent,
)
from hindsight.core.hashing import run_hash
from hindsight.core.types import (
    CancelIntent,
    EquityPoint,
    Fill,
    Liquidity,
    OrderIntent,
    OrderType,
    PortfolioState,
    TimeInForce,
)
from hindsight.execution.config import ExecConfig
from hindsight.execution.funding import FundingRate, funding_payment, next_funding_time
from hindsight.execution.slippage import apply_slippage
from hindsight.pit.view import LookaheadError, PointInTimeView
from hindsight.portfolio.accounting import Portfolio
from hindsight.strategy.base import Intent, Strategy


@dataclass(frozen=True, slots=True)
class _Due:
    timestamp: datetime
    rate_bps: float | None


@dataclass(slots=True)
class _ActiveOrder:
    intent: OrderIntent
    active_at: datetime
    remaining_quantity: float
    cancel_at: datetime | None = None
    rests: bool = False  # it has met a book that did not fill it on arrival

    def is_over(self, now: datetime) -> bool:
        expires_at = self.intent.expires_at
        return (expires_at is not None and now > expires_at) or (
            self.cancel_at is not None and now >= self.cancel_at
        )


@dataclass(frozen=True, slots=True)
class SimulationResult:
    """Outputs from one simulated run."""

    events_processed: int
    orders_emitted: int
    fills: tuple[Fill, ...]
    equity_curve: tuple[EquityPoint, ...]
    final_state: PortfolioState
    warnings: tuple[str, ...]
    run_hash: str
    intents: tuple[Intent, ...] = ()


class ExecutionSimulator:
    """Runs one strategy against a canonical event stream.

    What a strategy can never do here:

    - read an event before it happens: the view is filled event by event;
    - be filled by the event it reacts to, or by any earlier one: an order is tried against later
      events only, once its latency has passed;
    - date an order back to a moment before the event that caused it;
    - be filled by a bar that opened before its order was active, because part of that bar's range
      was traded before the order existed.
    """

    def __init__(self, config: ExecConfig) -> None:
        self._config = config

    def run(
        self,
        *,
        events: Sequence[CanonicalEvent],
        strategy: Strategy,
        symbol: str,
        funding_rates: Sequence[FundingRate] | None = None,
    ) -> SimulationResult:
        if not events:
            raise ValueError("execution simulation requires at least one market event")
        ordered_events = cast(
            list[CanonicalEvent],
            list(EventCursor(cast(Sequence[CursorEvent], events))),
        )
        clock = ReplayClock()
        view = PointInTimeView(clock)
        portfolio = Portfolio(initial_cash=self._config.initial_cash, symbol=symbol)
        funding = self._funding_schedule(
            ordered_events[0].timestamp, ordered_events[-1].timestamp, funding_rates
        )
        active_orders: list[_ActiveOrder] = []
        fills: list[Fill] = []
        equity_curve: list[EquityPoint] = []
        warnings: list[str] = []
        intents: list[Intent] = []
        orders_emitted = 0
        last_mark: float | None = None

        strategy.on_start()
        for event in ordered_events:
            clock.advance(event.timestamp)
            view.observe(event)
            mark_price = _mark_price(event)
            # Funding falls due before this event, so it is owed on the position held until now.
            while funding and funding[0].timestamp <= event.timestamp:
                self._charge_funding(portfolio, funding.popleft(), last_mark, warnings)
            if mark_price is not None:
                last_mark = mark_price
            new_fills = self._fill_active_orders(
                event=event,
                active_orders=active_orders,
            )
            for fill in new_fills:
                portfolio.apply_fill(fill)
                strategy.on_fill(fill)
                fills.append(fill)
                warnings.extend(fill.flags)
            if mark_price is not None:
                equity_curve.append(
                    portfolio.equity_point(timestamp=event.timestamp, mark_price=mark_price)
                )
            for intent in strategy.on_event(event, view):
                if intent.timestamp < event.timestamp:
                    raise LookaheadError("an order cannot be dated before the event that caused it")
                intents.append(intent)
                acts_at = intent.timestamp + timedelta(milliseconds=self._config.latency_ms)
                if isinstance(intent, CancelIntent):
                    for order in active_orders:
                        if order.intent.order_id == intent.order_id and order.cancel_at is None:
                            order.cancel_at = acts_at
                    continue
                orders_emitted += 1
                active_orders.append(
                    _ActiveOrder(
                        intent=intent,
                        active_at=acts_at,
                        remaining_quantity=intent.quantity,
                    )
                )
        strategy.on_finish()
        if last_mark is None:
            raise ValueError("execution simulation requires at least one price-bearing event")
        final_state = portfolio.mark(timestamp=ordered_events[-1].timestamp, mark_price=last_mark)
        trace: list[dict[str, object]] = [
            {
                "event_id": event.event_id,
                "timestamp": event.timestamp.isoformat(),
            }
            for event in ordered_events
        ]
        trace.extend(
            {
                "fill_id": fill.fill_id,
                "timestamp": fill.timestamp.isoformat(),
                "quantity": fill.quantity,
                "price": fill.price,
            }
            for fill in fills
        )
        return SimulationResult(
            events_processed=len(ordered_events),
            orders_emitted=orders_emitted,
            fills=tuple(fills),
            equity_curve=tuple(equity_curve),
            final_state=final_state,
            warnings=tuple(warnings),
            run_hash=run_hash(trace),
            intents=tuple(intents),
        )

    def _fill_active_orders(
        self,
        *,
        event: CanonicalEvent,
        active_orders: list[_ActiveOrder],
    ) -> list[Fill]:
        fills: list[Fill] = []
        remaining_orders: list[_ActiveOrder] = []
        # What the event traded can be shared out once, however many of our orders it crosses.
        left = _traded(event) * self._config.participation_cap
        for order in active_orders:
            if order.is_over(event.timestamp):
                continue
            if event.timestamp < order.active_at:
                remaining_orders.append(order)
                continue
            fill = self._fill_order(order=order, event=event, left=left)
            if fill is not None:
                fills.append(fill)
                order.remaining_quantity -= fill.quantity
                if fill.liquidity == "maker":
                    left -= fill.quantity
            tried = fill is not None or isinstance(event, BookTickerEvent | KlineEvent)
            if tried and order.intent.time_in_force is TimeInForce.IOC:
                continue  # whatever did not fill at once is cancelled
            order.rests = order.rests or isinstance(event, BookTickerEvent)
            if order.remaining_quantity > 0:
                remaining_orders.append(order)
        active_orders[:] = remaining_orders
        return fills

    def _fill_order(
        self, *, order: _ActiveOrder, event: CanonicalEvent, left: float
    ) -> Fill | None:
        if order.intent.order_type == OrderType.MARKET:
            return self._market_fill(order=order, event=event)
        return self._limit_fill(order=order, event=event, left=left)

    def _market_fill(self, *, order: _ActiveOrder, event: CanonicalEvent) -> Fill | None:
        flags: tuple[str, ...] = ()
        if isinstance(event, BookTickerEvent):
            touch_price = event.ask_price if order.intent.side == Side.BUY else event.bid_price
        elif isinstance(event, KlineEvent):
            # Fallback reason: M1 explicitly permits market fills at kline close
            # when bookTicker is absent, and requires the fill to be flagged.
            touch_price = event.close_price
            flags = ("top_of_book_missing",)
        else:
            return None
        return self._take(order=order, touch_price=touch_price, event=event, flags=flags)

    def _limit_fill(
        self, *, order: _ActiveOrder, event: CanonicalEvent, left: float
    ) -> Fill | None:
        limit_price = cast(float, order.intent.limit_price)
        flags: tuple[str, ...] = ()
        buys = order.intent.side == Side.BUY
        if isinstance(event, BookTickerEvent):
            # A limit order that crosses the first book it meets takes liquidity at the touch. One
            # that rests is filled by prints only, never by a quote.
            touch_price = event.ask_price if buys else event.bid_price
            if order.rests or (touch_price > limit_price if buys else touch_price < limit_price):
                return None
            return self._take(order=order, touch_price=touch_price, event=event, flags=())
        if order.intent.time_in_force is TimeInForce.IOC:
            return None  # it takes from a book at once or not at all
        # Trading exactly at our price proves nothing about our place in the queue, so a fill needs
        # a trade strictly beyond the limit.
        if isinstance(event, KlineEvent):
            if event.open_time < order.active_at:
                return None
            reached = event.low_price if buys else event.high_price
            flags = ("filled_inside_bar",)
        elif isinstance(event, AggTradeEvent | TradeEvent | HyperliquidFillEvent):
            reached = event.price
        else:
            return None
        if reached >= limit_price if buys else reached <= limit_price:
            return None
        fill_quantity = min(order.remaining_quantity, left)
        if fill_quantity <= 0:
            return None
        return self._fill(
            order=order,
            price=limit_price,
            quantity=fill_quantity,
            event_time=event.timestamp,
            liquidity="maker",
            flags=flags,
        )

    def _take(
        self,
        *,
        order: _ActiveOrder,
        touch_price: float,
        event: CanonicalEvent,
        flags: tuple[str, ...],
    ) -> Fill:
        price = apply_slippage(
            price=touch_price,
            side=order.intent.side,
            quantity=order.remaining_quantity,
            impact_bps_per_unit=self._config.slippage_impact_bps,
        )
        if order.intent.limit_price is not None:  # never worse than the order allows
            worst = order.intent.limit_price
            price = min(price, worst) if order.intent.side == Side.BUY else max(price, worst)
        return self._fill(
            order=order,
            price=price,
            quantity=order.remaining_quantity,
            event_time=event.timestamp,
            liquidity="taker",
            flags=flags,
        )

    def _fill(
        self,
        *,
        order: _ActiveOrder,
        price: float,
        quantity: float,
        event_time: datetime,
        liquidity: Liquidity,
        flags: tuple[str, ...],
    ) -> Fill:
        fee_bps = self._config.maker_fee_bps if liquidity == "maker" else self._config.taker_fee_bps
        fee = price * quantity * fee_bps / 10_000
        return Fill(
            fill_id=f"{order.intent.order_id}:{event_time.isoformat()}:{quantity:.12g}",
            order_id=order.intent.order_id,
            symbol=order.intent.symbol,
            timestamp=event_time,
            side=order.intent.side,
            price=price,
            quantity=quantity,
            fee=fee,
            liquidity=liquidity,
            flags=flags,
        )

    def _funding_schedule(
        self,
        first: datetime,
        last: datetime,
        charged: Sequence[FundingRate] | None,
    ) -> deque[_Due]:
        """Funding times in the run: the ones that were charged, or a flat rate on the UTC clock."""
        if charged is not None:
            ordered = sorted(charged, key=lambda rate: rate.timestamp)
            return deque(_Due(r.timestamp, r.rate_bps) for r in ordered if r.timestamp > first)
        hours = self._config.funding_interval_hours
        due: deque[_Due] = deque()
        at = next_funding_time(first, hours)
        while at <= last:
            due.append(_Due(at, self._config.funding_rate_bps))
            at += timedelta(hours=hours)
        return due

    def _charge_funding(
        self, portfolio: Portfolio, due: _Due, mark_price: float | None, warnings: list[str]
    ) -> None:
        if mark_price is None:
            return
        accrual = funding_payment(
            position_quantity=portfolio.quantity,
            mark_price=mark_price,
            funding_rate_bps=due.rate_bps,
        )
        portfolio.apply_funding(accrual.payment)
        if accrual.warning is not None:
            warnings.append(accrual.warning)


def _traded(event: CanonicalEvent) -> float:
    if isinstance(event, KlineEvent):
        return event.volume
    if isinstance(event, AggTradeEvent | TradeEvent | HyperliquidFillEvent):
        return event.quantity
    return 0.0


def _mark_price(event: CanonicalEvent) -> float | None:
    if isinstance(event, KlineEvent):
        return event.close_price
    if isinstance(event, BookTickerEvent):
        return (event.bid_price + event.ask_price) / 2
    if isinstance(event, AggTradeEvent | TradeEvent | HyperliquidFillEvent):
        return event.price
    return None
