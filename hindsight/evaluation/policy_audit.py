"""Do quote policies decide without knowing the trade that fills them, or anything after it?"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import numpy as np

from hindsight.data.hyperliquid_adapter import HyperliquidMarkoutRecord
from hindsight.evaluation.benchmark import QuotePolicy
from hindsight.evaluation.leakage import LeakageViolation

type BuildPolicies = Callable[[list[HyperliquidMarkoutRecord]], tuple[QuotePolicy, ...]]


def audit_quote_policies(
    build: BuildPolicies,
    records: list[HyperliquidMarkoutRecord],
    *,
    horizon: timedelta,
    cuts: int = 20,
    seed: int = 0,
) -> tuple[LeakageViolation, ...]:
    """Build the policies again with other futures and compare each quote up to the cut.

    At a cut the later records are replaced, and so are the numbers nobody could have at that
    moment: the size of the trade that is about to fill the quote, and every markout whose horizon
    had not ended.
    """
    if not records or cuts < 1:
        raise ValueError("an audit needs records and at least one cut")
    rng = np.random.default_rng(seed)
    full = {policy.name: policy.quote_mask for policy in build(records)}
    at = sorted(rng.choice(len(records), min(cuts, len(records)), replace=False).tolist())
    peeked: dict[str, list[int]] = {}
    for cut in at:
        for policy in build(_other_future(records, cut, horizon, rng)):
            if policy.quote_mask[: cut + 1] != full[policy.name][: cut + 1]:
                peeked.setdefault(policy.name, []).append(cut)
    return tuple(
        LeakageViolation(
            probe="future_dependence",
            severity="hard",
            message=f"quotes of {name} change when only later data changes",
            indices=tuple(where),
        )
        for name, where in sorted(peeked.items())
    )


def _other_future(
    records: list[HyperliquidMarkoutRecord],
    cut: int,
    horizon: timedelta,
    rng: np.random.Generator,
) -> list[HyperliquidMarkoutRecord]:
    now = records[cut].timestamp
    out: list[HyperliquidMarkoutRecord] = []
    for index, record in enumerate(records):
        if record.timestamp + horizon > now:
            markouts = {name: float(rng.normal(0, 50)) for name in record.markout_bps}
            record = replace(record, markout_bps=markouts)
        if index >= cut:
            record = replace(record, quantity=record.quantity * float(np.exp(rng.normal(0, 2))))
        if index > cut:
            record = replace(record, price=record.price * float(np.exp(rng.normal(0, 0.1))))
        out.append(record)
    return out
