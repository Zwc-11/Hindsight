"""Point-in-time access to replay events."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import cast

from hindsight.core.clock import ReplayClock
from hindsight.core.cursor import CursorEvent, EventCursor
from hindsight.core.events import (
    AggTradeEvent,
    BookTickerEvent,
    CanonicalEvent,
    KlineEvent,
    TradeEvent,
)


class LookaheadError(RuntimeError):
    """Raised when code asks for data beyond the replay clock."""


TradeLikeEvent = AggTradeEvent | TradeEvent


class PointInTimeView:
    """Read-only event view that holds nothing but the past.

    The simulator hands events over one by one with `observe`, so an object given to a strategy
    never contains an event that has not happened yet: there is no future to find in it, by any
    route. Events passed to the constructor are for notebooks and tests; they are revealed as the
    clock reaches them.
    """

    def __init__(self, clock: ReplayClock, events: Iterable[CanonicalEvent] = ()) -> None:
        self._clock = clock
        self._pending = deque(
            cast(list[CanonicalEvent], list(EventCursor(cast(Iterable[CursorEvent], events))))
        )
        self._trades: list[TradeLikeEvent] = []
        self._trade_times: list[datetime] = []
        self._books: list[BookTickerEvent] = []
        self._book_times: list[datetime] = []
        self._klines: list[KlineEvent] = []
        self._kline_times: list[datetime] = []

    @property
    def now(self) -> datetime:
        if self._clock.current is None:
            raise LookaheadError("point-in-time view cannot be read before the clock starts")
        return self._clock.current

    def observe(self, event: CanonicalEvent) -> None:
        """Add one event that has just happened."""
        if event.timestamp > self.now:
            raise LookaheadError("an event cannot be observed before it happens")
        if isinstance(event, AggTradeEvent | TradeEvent):
            self._trades.append(event)
            self._trade_times.append(event.timestamp)
        elif isinstance(event, BookTickerEvent):
            self._books.append(event)
            self._book_times.append(event.timestamp)
        elif isinstance(event, KlineEvent):
            self._klines.append(event)
            self._kline_times.append(event.timestamp)

    def recent_trades(
        self,
        *,
        window: timedelta,
        end: datetime | None = None,
    ) -> tuple[TradeLikeEvent, ...]:
        effective_end = self._checked_end(end)
        first = bisect_left(self._trade_times, effective_end - window)
        return tuple(self._trades[first : bisect_right(self._trade_times, effective_end)])

    def top_of_book(self, *, at: datetime | None = None) -> BookTickerEvent | None:
        seen = bisect_right(self._book_times, self._checked_end(at))
        return self._books[seen - 1] if seen else None

    def klines(self, *, end: datetime | None = None) -> tuple[KlineEvent, ...]:
        return tuple(self._klines[: bisect_right(self._kline_times, self._checked_end(end))])

    def _checked_end(self, end: datetime | None) -> datetime:
        now = self.now
        while self._pending and self._pending[0].timestamp <= now:
            self.observe(self._pending.popleft())
        effective_end = now if end is None else end
        if effective_end > now:
            raise LookaheadError("point-in-time access requested future data")
        return effective_end
