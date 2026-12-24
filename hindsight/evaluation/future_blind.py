"""Does a decision change when the future changes? If it does, it has seen the future.

Every other probe looks for a known mistake. This one needs to know nothing about the strategy: it
runs the same code again on data in which everything after a moment T is either gone or replaced by
nonsense, and compares what was decided up to T. A decision that depends on the past alone is
identical in all three runs. Statistics over the whole sample, bars stamped with their opening time,
back-filled gaps, centred windows, labels used as features, and rules that depend on where the data
ends all fail it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

from hindsight.core.events import CanonicalEvent, parse_event
from hindsight.evaluation.leakage import LeakageError
from hindsight.execution.config import ExecConfig
from hindsight.execution.simulator import ExecutionSimulator, SimulationResult
from hindsight.strategy.base import Strategy

Change = Literal["cut short", "scrambled"]
CHANGES: tuple[Change, ...] = ("cut short", "scrambled")
_TOLERANCE = 1e-9  # relative; running sums may round differently, nothing else may differ


@dataclass(frozen=True, slots=True)
class Table:
    """Rows, each with the moment from which it could be used (any whole-number clock)."""

    known_at: NDArray[np.int64]
    columns: Mapping[str, NDArray[Any]]

    def __post_init__(self) -> None:
        rows = len(self.known_at)
        if any(len(column) != rows for column in self.columns.values()):
            raise ValueError("every column needs one value per row")
        if rows > 1 and int(np.diff(self.known_at).min()) < 0:
            raise ValueError("rows must be in the order in which they became known")

    def up_to(self, moment: int) -> Table:
        n = int(np.searchsorted(self.known_at, moment, side="right"))
        return Table(self.known_at[:n], {name: c[:n] for name, c in self.columns.items()})

    def scrambled_after(self, moment: int, rng: np.random.Generator) -> Table:
        """The same past; the later rows in random order, each scaled by a random factor."""
        n = int(np.searchsorted(self.known_at, moment, side="right"))
        order = n + rng.permutation(len(self.known_at) - n)
        factor = np.exp(rng.normal(0.0, 0.1, len(order)))
        columns: dict[str, NDArray[Any]] = {}
        for name, column in self.columns.items():
            later = column[order]
            if column.dtype.kind == "f":
                later = (later * factor).astype(column.dtype)
            columns[name] = np.concatenate([column[:n], later])
        return Table(self.known_at, columns)


type Data = Mapping[str, Table]
type Decide = Callable[[Data], Table]


@dataclass(frozen=True, slots=True)
class FutureUse:
    """Decisions up to `moment` differ although only later data was changed."""

    moment: int
    change: Change
    detail: str


@dataclass(frozen=True, slots=True)
class FutureBlindReport:
    """What was compared, and every difference found."""

    moments: tuple[int, ...]
    decisions: int
    violations: tuple[FutureUse, ...]

    def raise_for_violations(self) -> None:
        if self.violations:
            first = self.violations[0]
            raise LeakageError(
                f"decisions use the future in {len(self.violations)} of "
                f"{len(self.moments) * len(CHANGES)} checks; first at {first.moment} "
                f"with later data {first.change}: {first.detail}"
            )


def audit_decisions(
    decide: Decide, data: Data, *, cuts: int = 10, seed: int = 0
) -> FutureBlindReport:
    """Run `decide` again with the data after each of `cuts` moments removed, then scrambled.

    Half of the moments are those of decisions, where a peek matters most; the rest are spread at
    random over the data.
    """
    if cuts < 1:
        raise ValueError("cuts must be positive")
    rng = np.random.default_rng(seed)
    full = decide(data)
    moments = _moments(full, data, cuts, rng)
    found: list[FutureUse] = []
    for moment in moments:
        for change in CHANGES:
            altered = {
                name: table.up_to(moment)
                if change == "cut short"
                else table.scrambled_after(moment, rng)
                for name, table in data.items()
            }
            detail = _difference(full.up_to(moment), decide(altered).up_to(moment))
            if detail is not None:
                found.append(FutureUse(moment, change, detail))
    return FutureBlindReport(tuple(moments), len(full.known_at), tuple(found))


def _moments(full: Table, data: Data, cuts: int, rng: np.random.Generator) -> list[int]:
    decided = np.unique(full.known_at)
    known = np.unique(np.concatenate([table.known_at for table in data.values()]))
    known = known[:-1]  # after the last row there is no future to change
    decided = decided[np.isin(decided, known)]
    if not len(known):
        raise ValueError("an audit needs at least two moments of data")
    at_decisions = min(len(decided), (cuts + 1) // 2)
    chosen = rng.choice(decided, at_decisions, replace=False) if at_decisions else decided[:0]
    others = rng.choice(known, min(len(known), cuts - at_decisions), replace=False)
    return sorted({int(moment) for moment in np.concatenate([chosen, others])})


def _difference(before: Table, after: Table) -> str | None:
    if len(before.known_at) != len(after.known_at):
        return f"{len(before.known_at)} decisions became {len(after.known_at)}"
    if not np.array_equal(before.known_at, after.known_at):
        return "decisions moved in time"
    if set(before.columns) != set(after.columns):
        return "decisions have other columns"
    for name, column in before.columns.items():
        other = after.columns[name]
        if column.dtype.kind == "f":
            same = np.isclose(column, other, rtol=_TOLERANCE, atol=0.0, equal_nan=True)
        else:
            same = column == other
        if not np.all(same):
            row = int(np.flatnonzero(~same)[0])
            return f"{name} at {int(before.known_at[row])}: {column[row]} became {other[row]}"
    return None


# --------------------------------------------------------------------------- #
# The same question for a strategy that runs in the event simulator           #
# --------------------------------------------------------------------------- #


def audit_strategy(
    *,
    events: Sequence[CanonicalEvent],
    strategy_factory: Callable[[Sequence[CanonicalEvent]], Strategy],
    config: ExecConfig,
    symbol: str,
    cuts: int = 5,
    seed: int = 0,
) -> FutureBlindReport:
    """Replay a strategy with other futures and compare its orders and fills up to each cut.

    The factory receives the events, so that anything prepared from them beforehand (a fitted
    model, a threshold, a list of days) is prepared again from the altered events.
    """
    if cuts < 1:
        raise ValueError("cuts must be positive")
    ordered = sorted(events, key=lambda e: (e.timestamp, e.sequence, e.event_id or ""))
    times = sorted({event.timestamp for event in ordered})[:-1]
    if not times:
        raise ValueError("an audit needs at least two moments of data")
    rng = np.random.default_rng(seed)

    def play(stream: Sequence[CanonicalEvent]) -> SimulationResult:
        return ExecutionSimulator(config).run(
            events=stream, strategy=strategy_factory(stream), symbol=symbol
        )

    full = play(ordered)
    acted = sorted({intent.timestamp for intent in full.intents} & set(times))
    at_decisions = min(len(acted), (cuts + 1) // 2)
    chosen = (
        {acted[i] for i in rng.choice(len(acted), at_decisions, replace=False)} if acted else set()
    )
    chosen |= {
        times[i] for i in rng.choice(len(times), min(len(times), cuts - at_decisions), False)
    }
    found: list[FutureUse] = []
    for moment in sorted(chosen):
        past = [event for event in ordered if event.timestamp <= moment]
        later = [_nonsense(event, rng) for event in ordered[len(past) :]]
        for change, stream in (("cut short", past), ("scrambled", past + later)):
            detail = _run_difference(full, play(stream), moment)
            if detail is not None:
                label: Change = "cut short" if change == "cut short" else "scrambled"
                found.append(FutureUse(_ms(moment), label, detail))
    return FutureBlindReport(
        tuple(_ms(moment) for moment in sorted(chosen)), len(full.intents), tuple(found)
    )


def _run_difference(
    full: SimulationResult, other: SimulationResult, moment: datetime
) -> str | None:
    pairs = (("order", full.intents, other.intents), ("fill", full.fills, other.fills))
    for name, before, after in pairs:
        ours = [item for item in before if item.timestamp <= moment]
        theirs = [item for item in after if item.timestamp <= moment]
        if len(ours) != len(theirs):
            return f"{len(ours)} {name}s became {len(theirs)}"
        for ours_item, theirs_item in zip(ours, theirs, strict=True):
            if ours_item != theirs_item:
                return f"{ours_item} became {theirs_item}"
    return None


def _nonsense(event: CanonicalEvent, rng: np.random.Generator) -> CanonicalEvent:
    """The same kind of event at the same time, with other prices and sizes."""
    price, size = np.exp(rng.normal(0.0, 0.1, 2))
    payload = event.model_dump()
    payload["event_id"] = None
    for name, value in payload.items():
        if not isinstance(value, float):
            continue
        payload[name] = value * float(price if name.endswith("price") else size)
    return parse_event(payload)


def _ms(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)
