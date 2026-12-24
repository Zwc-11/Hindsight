"""Orders and positions against closed bars, for studies too large to replay event by event.

One rule carries everything here: **a decision made at T can only trade in a bar that opens at T or
later.** The bar whose close was read is over, so its open, low and high are out of reach. Inside a
bar the order of prices is unknown, and each doubt is settled against the account:

- a limit order fills only if the bar trades strictly beyond the limit, and at the limit even when
  the bar opened at a better price;
- a target cannot be reached in the bar of the entry;
- if a bar reaches both the stop and the target, the stop came first;
- a stop that the bar opened beyond is filled at that open.

`tests/hindsight/test_bars.py` replays the same orders in the event simulator and gets the same
trades.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray

type I64 = NDArray[np.int64]
type F64 = NDArray[np.float64]
_NONE = -1


@dataclass(frozen=True, slots=True)
class Bars:
    """Bars of one symbol, oldest first. `traded` is the value that changed hands; 0 = no trade."""

    open_at: I64
    interval: int  # in the unit of open_at
    open: F64
    high: F64
    low: F64
    close: F64
    traded: F64

    def __post_init__(self) -> None:
        if self.interval <= 0:
            raise ValueError("interval must be positive")
        columns = (self.open, self.high, self.low, self.close, self.traded)
        if any(len(column) != len(self.open_at) for column in columns):
            raise ValueError("every column needs one value per bar")
        if len(self.open_at) > 1 and int(np.diff(self.open_at).min()) < self.interval:
            raise ValueError("bars overlap or are out of order")

    def __len__(self) -> int:
        return len(self.open_at)

    @property
    def closed_at(self) -> I64:
        """The moment from which a bar may be used."""
        return self.open_at + self.interval


@dataclass(frozen=True, slots=True)
class BarCosts:
    """Per side, in basis points of the value traded."""

    maker_bps: float
    taker_bps: float
    slippage_bps: float

    def __post_init__(self) -> None:
        if min(self.maker_bps, self.taker_bps, self.slippage_bps) < 0:
            raise ValueError("costs cannot be negative")

    @property
    def market(self) -> float:
        return (self.taker_bps + self.slippage_bps) / 1e4

    @property
    def resting(self) -> float:
        return self.maker_bps / 1e4


@dataclass(frozen=True, slots=True)
class Funding:
    """Rates that were charged: a long pays rate * value at each moment, a short receives it."""

    at: I64
    rate: F64


@dataclass(frozen=True, slots=True)
class Orders:
    """One row per order, oldest first. NaN in `limit` = at market, in `target` or `stop` = none."""

    placed_at: I64
    side: I64  # 1 buys, -1 sells
    limit: F64
    good_for: int  # bars in which it may fill
    hold: int  # bars until it is closed at market, the bar of the entry included
    target: F64 | None = None
    stop: F64 | None = None

    def __post_init__(self) -> None:
        if self.good_for < 1 or self.hold < 1:
            raise ValueError("good_for and hold must be at least one bar")
        columns = (self.side, self.limit, self.target, self.stop)
        if any(c is not None and len(c) != len(self.placed_at) for c in columns):
            raise ValueError("every column needs one value per order")
        if len(self.placed_at) > 1 and int(np.diff(self.placed_at).min()) < 0:
            raise ValueError("orders must be in the order in which they were placed")


@dataclass(frozen=True, slots=True)
class Trades:
    """Filled orders. Times are bar openings; `net` is per unit of value, costs and funding paid."""

    order: I64
    side: I64
    entry_bar: I64
    exit_bar: I64
    entry: F64
    exit: F64
    gross: F64
    net: F64
    reason: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.order)


def fill_orders(
    bars: Bars,
    orders: Orders,
    costs: BarCosts,
    *,
    funding: Funding | None = None,
    one_at_a_time: bool = True,
    least_traded: float = 0.0,
) -> Trades:
    """Every order that filled. With `one_at_a_time` an order placed while a position is open is
    ignored, because the rule would not have placed it. A bar in which no more than `least_traded`
    changed hands is too thin to fill an order."""
    entries = _entry_bars(bars, orders, least_traded)
    rows: list[tuple[int, int, int, int, float, float, float, float]] = []
    reasons: list[str] = []
    paid = None if funding is None else np.append(0.0, np.cumsum(funding.rate))
    busy_until = np.iinfo(np.int64).min
    for i in np.flatnonzero(entries != _NONE).tolist():
        if one_at_a_time and orders.placed_at[i] < busy_until:
            continue
        side, a = int(orders.side[i]), int(entries[i])
        at_market = bool(np.isnan(orders.limit[i]))
        entry = float(bars.open[a] if at_market else orders.limit[i])
        z, price, reason = _exit(bars, orders, i, a, at_market)
        cost = costs.market if at_market else costs.resting
        cost += costs.resting if reason == "target" else costs.market
        if funding is not None and paid is not None:
            # The entry happened somewhere in its bar, so a rate charged as the bar opened is not
            # owed; one charged as the bar of the exit closes is.
            first, last = np.searchsorted(
                funding.at, (bars.open_at[a], bars.open_at[z] + bars.interval), side="right"
            )
            cost += side * float(paid[last] - paid[first])
        gross = side * (price / entry - 1.0)
        rows.append((i, side, a, z, entry, price, gross, gross - cost))
        reasons.append(reason)
        busy_until = int(bars.open_at[z]) + bars.interval
    t = np.array(rows, dtype=np.float64).reshape(len(rows), 8).T
    order, sides, first_bar, last_bar = (column.astype(np.int64) for column in t[:4])
    return Trades(order, sides, first_bar, last_bar, t[4], t[5], t[6], t[7], reasons)


def _entry_bars(bars: Bars, orders: Orders, least_traded: float) -> I64:
    """The bar in which each order fills, or -1."""
    first = np.searchsorted(bars.open_at, orders.placed_at, side="left")
    out = np.full(len(first), _NONE, dtype=np.int64)
    market, buys = np.isnan(orders.limit), orders.side > 0
    if not len(bars):
        return out
    for step in range(orders.good_for):
        at = np.minimum(first + step, len(bars) - 1)
        beyond = np.where(buys, bars.low[at] < orders.limit, bars.high[at] > orders.limit)
        open_order = (out == _NONE) & (first + step < len(bars)) & (bars.traded[at] > least_traded)
        out = np.where(open_order & (market | beyond), at, out)
    return out


def _exit(bars: Bars, orders: Orders, i: int, a: int, at_market: bool) -> tuple[int, float, str]:
    """Bar, price and reason of the way out."""
    side, last = int(orders.side[i]), min(a + orders.hold, len(bars)) - 1
    ends = "time" if a + orders.hold <= len(bars) else "end of data"
    worst, best = (bars.low, bars.high) if side > 0 else (bars.high, bars.low)
    stop = np.nan if orders.stop is None else float(orders.stop[i])
    target = np.nan if orders.target is None else float(orders.target[i])
    span = slice(a, last + 1)
    live = bars.traded[span] > 0
    stopped = live & (side * (worst[span] - stop) < 0)
    reached = live & (side * (best[span] - target) > 0)
    reached[0] = False
    hit = np.flatnonzero(stopped | reached)
    if not len(hit):
        return last, float(bars.close[last]), ends
    z = a + int(hit[0])
    if not stopped[hit[0]]:
        return z, target, "target"
    gapped = z > a or at_market
    worse = min if side > 0 else max
    return z, worse(stop, float(bars.open[z])) if gapped else stop, "stop"


def follow_positions(
    bars: Bars,
    decided_at: I64,
    position: F64,
    costs: BarCosts,
    *,
    funding: Funding | None = None,
) -> F64:
    """Net return of each bar for an account that holds `position` (a share of its value, negative
    = short) from the open of the first bar at or after each decision. Bars are measured from open
    to open, the last one to its close; the share is restored at every open and pays for it."""
    if len(decided_at) != len(position):
        raise ValueError("every decision needs a position")
    if len(decided_at) > 1 and int(np.diff(decided_at).min()) < 0:
        raise ValueError("decisions must be in the order in which they were made")
    latest = np.searchsorted(decided_at, bars.open_at, side="right") - 1
    held = np.where(latest >= 0, np.append(position, 0.0)[latest], 0.0)
    until = np.append(bars.open[1:], bars.close[-1:])
    move = until / bars.open - 1.0
    before = np.append(0.0, held[:-1] * (1 + move[:-1]) / (1 + held[:-1] * move[:-1]))
    net = held * move - np.abs(held - before) * costs.market
    if funding is not None:
        bar = np.searchsorted(bars.open_at, funding.at, side="left") - 1
        known = bar >= 0  # a rate charged at an open is owed on what was held until then
        net -= held * np.bincount(bar[known], funding.rate[known], minlength=len(bars))
    return np.asarray(net, dtype=np.float64)
