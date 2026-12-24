"""Funding accrual helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class FundingAccrual:
    """One funding calculation."""

    payment: float
    warning: str | None


@dataclass(frozen=True, slots=True)
class FundingRate:
    """A rate that was actually charged, at the moment it was charged."""

    timestamp: datetime
    rate_bps: float


def next_funding_time(after: datetime, interval_hours: int) -> datetime:
    """The next multiple of the interval on the UTC clock, strictly after `after`."""

    interval = timedelta(hours=interval_hours)
    return _EPOCH + ((after - _EPOCH) // interval + 1) * interval


def funding_payment(
    *,
    position_quantity: float,
    mark_price: float,
    funding_rate_bps: float | None,
) -> FundingAccrual:
    """Return signed funding payment; positive means paid by the account."""

    if mark_price <= 0:
        raise ValueError("mark_price must be positive")
    # Fallback reason: the M1 spec explicitly requires a funding_missing WARN
    # path. Missing funding rates accrue zero and surface a warning in the run.
    if funding_rate_bps is None:
        return FundingAccrual(payment=0.0, warning="funding_missing")
    return FundingAccrual(
        payment=position_quantity * mark_price * funding_rate_bps / 10_000,
        warning=None,
    )
