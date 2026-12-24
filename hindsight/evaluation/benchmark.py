"""Benchmark quote policies over markout-labelled opportunities."""

from __future__ import annotations

from bisect import insort
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import groupby

from hindsight.core.hashing import run_hash
from hindsight.data.hyperliquid_adapter import HyperliquidMarkoutRecord
from hindsight.evaluation.leakage import LeakageError, probe_target_leakage
from hindsight.evaluation.metrics import (
    deflated_sharpe_probability,
    markout_lift,
    probability_of_backtest_overfit,
)
from hindsight.evaluation.walk_forward import LabelInterval, WalkForwardFold


@dataclass(frozen=True, slots=True)
class QuotePolicy:
    """Deterministic quote/skip decisions for one benchmark policy."""

    name: str
    quote_mask: tuple[bool, ...]
    feature_names: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("policy name cannot be empty")


@dataclass(frozen=True, slots=True)
class BenchmarkRow:
    """One policy's fold-level benchmark result."""

    fold_id: int
    policy_name: str
    rows: int
    quote_rate: float
    average_markout_bps: float
    baseline_average_markout_bps: float
    markout_lift_bps: float
    markout_lift_ci_lower_bps: float
    markout_lift_ci_upper_bps: float
    deflated_sharpe_probability: float | str


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    """Deterministic benchmark result and content hash."""

    rows: tuple[BenchmarkRow, ...]
    pbo: float | str
    run_hash: str


def label_intervals(
    records: list[HyperliquidMarkoutRecord],
    *,
    horizon: timedelta,
) -> list[LabelInterval]:
    if horizon <= timedelta(0):
        raise ValueError("horizon must be positive")
    return [
        LabelInterval(
            index=index,
            start=record.timestamp,
            end=record.timestamp + horizon,
        )
        for index, record in enumerate(records)
    ]


def benchmark_quote_policies(
    *,
    records: list[HyperliquidMarkoutRecord],
    folds: tuple[WalkForwardFold, ...],
    policies: tuple[QuotePolicy, ...],
    baseline_policy_name: str,
    horizon_key: str,
    target_name: str,
    fail_on_leakage: bool,
) -> BenchmarkResult:
    if not records:
        raise ValueError("benchmark requires at least one markout record")
    if not folds:
        raise ValueError("benchmark requires at least one fold")
    policy_by_name = {policy.name: policy for policy in policies}
    if len(policy_by_name) != len(policies):
        raise ValueError("policy names must be unique")
    if baseline_policy_name not in policy_by_name:
        raise ValueError("baseline policy is missing")
    for policy in policies:
        if len(policy.quote_mask) != len(records):
            raise ValueError(f"policy {policy.name} mask length does not match records")
        violations = probe_target_leakage(policy.feature_names, target_name)
        if fail_on_leakage and violations:
            raise LeakageError(f"policy {policy.name} failed leakage probe")

    baseline = policy_by_name[baseline_policy_name]
    rows: list[BenchmarkRow] = []
    for fold in folds:
        test_indices = _validated_test_indices(fold, len(records))
        baseline_values = _policy_values(
            records,
            baseline,
            test_indices=test_indices,
            horizon_key=horizon_key,
        )
        baseline_average = sum(baseline_values) / len(baseline_values)
        for policy in policies:
            values = _policy_values(
                records,
                policy,
                test_indices=test_indices,
                horizon_key=horizon_key,
            )
            lift = markout_lift(values, baseline_values)
            quoted = sum(1 for index in test_indices if policy.quote_mask[index])
            rows.append(
                BenchmarkRow(
                    fold_id=fold.fold_id,
                    policy_name=policy.name,
                    rows=len(test_indices),
                    quote_rate=quoted / len(test_indices),
                    average_markout_bps=sum(values) / len(values),
                    baseline_average_markout_bps=baseline_average,
                    markout_lift_bps=lift.value,
                    markout_lift_ci_lower_bps=lift.lower,
                    markout_lift_ci_upper_bps=lift.upper,
                    deflated_sharpe_probability="pending",
                )
            )
    ordered_rows = tuple(sorted(rows, key=lambda row: (row.fold_id, row.policy_name)))
    pbo = _pbo_value(ordered_rows)
    dsr_by_policy = _policy_dsr_values(ordered_rows, policy_count=len(policies))
    rows_with_dsr = tuple(
        replace(row, deflated_sharpe_probability=dsr_by_policy[row.policy_name])
        for row in ordered_rows
    )
    return BenchmarkResult(
        rows=rows_with_dsr,
        pbo=pbo,
        run_hash=_benchmark_hash(rows_with_dsr, pbo),
    )


def quote_all_policy(record_count: int, *, name: str = "ofi_quote") -> QuotePolicy:
    return QuotePolicy(
        name=name,
        quote_mask=tuple(True for _ in range(record_count)),
        feature_names=("maker_side",),
    )


def maker_side_policy(records: list[HyperliquidMarkoutRecord]) -> QuotePolicy:
    return QuotePolicy(
        name="maker_side_filter",
        quote_mask=tuple(record.maker_side > 0 for record in records),
        feature_names=("maker_side",),
    )


def phase0_policy_suite(records: list[HyperliquidMarkoutRecord]) -> tuple[QuotePolicy, ...]:
    """Eight non-leaky policy trials for flagship PBO/DSR diagnostics."""

    if not records:
        raise ValueError("phase0 policy suite requires at least one record")
    # A quote is placed before the trade that fills it, so a rule may know the size of the trade
    # before, never of its own, and may compare only with what had been seen by then.
    sizes = _size_before(records)
    usual_size = _medians_before(records, lambda record: record.quantity)
    usual_price = _medians_before(records, lambda record: record.price)
    return (
        quote_all_policy(len(records)),
        maker_side_policy(records),
        QuotePolicy(
            name="maker_side_negative",
            quote_mask=tuple(record.maker_side < 0 for record in records),
            feature_names=("maker_side",),
        ),
        QuotePolicy(
            name="buy_only",
            quote_mask=tuple(record.side.value == "buy" for record in records),
            feature_names=("side",),
        ),
        QuotePolicy(
            name="sell_only",
            quote_mask=tuple(record.side.value == "sell" for record in records),
            feature_names=("side",),
        ),
        QuotePolicy(
            name="large_trade_filter",
            quote_mask=tuple(
                size is not None and usual is not None and size >= usual
                for size, usual in zip(sizes, usual_size, strict=True)
            ),
            feature_names=("previous_quantity",),
        ),
        QuotePolicy(
            name="small_trade_filter",
            quote_mask=tuple(
                size is not None and usual is not None and size < usual
                for size, usual in zip(sizes, usual_size, strict=True)
            ),
            feature_names=("previous_quantity",),
        ),
        QuotePolicy(
            name="price_above_median",
            quote_mask=tuple(
                usual is not None and record.price >= usual
                for record, usual in zip(records, usual_price, strict=True)
            ),
            feature_names=("price",),
        ),
    )


def leaky_markout_policy(
    records: list[HyperliquidMarkoutRecord],
    *,
    horizon_key: str,
) -> QuotePolicy:
    return QuotePolicy(
        name="leaky",
        quote_mask=tuple(record.markout_bps[horizon_key] >= 0 for record in records),
        feature_names=(f"markout_bps_{horizon_key}",),
    )


def _validated_test_indices(fold: WalkForwardFold, record_count: int) -> tuple[int, ...]:
    if not fold.test_indices:
        raise ValueError(f"fold {fold.fold_id} has no test rows")
    for index in fold.test_indices:
        if index < 0 or index >= record_count:
            raise ValueError(f"fold {fold.fold_id} references unknown row {index}")
    return fold.test_indices


def _policy_values(
    records: list[HyperliquidMarkoutRecord],
    policy: QuotePolicy,
    *,
    test_indices: tuple[int, ...],
    horizon_key: str,
) -> list[float]:
    values: list[float] = []
    for index in test_indices:
        record = records[index]
        if horizon_key not in record.markout_bps:
            raise ValueError(f"record {index} missing markout horizon {horizon_key}")
        values.append(record.markout_bps[horizon_key] if policy.quote_mask[index] else 0.0)
    return values


def _policy_dsr_values(
    rows: tuple[BenchmarkRow, ...],
    *,
    policy_count: int,
) -> dict[str, float | str]:
    scores_by_policy: dict[str, list[float]] = {}
    for row in rows:
        scores_by_policy.setdefault(row.policy_name, []).append(row.markout_lift_bps)
    return {
        policy_name: _deflated_sharpe_value(scores, trials=policy_count)
        for policy_name, scores in sorted(scores_by_policy.items())
    }


def _deflated_sharpe_value(scores: list[float], *, trials: int) -> float | str:
    if len(scores) < 3:
        return "n/a (requires >=3 trials)"
    try:
        return deflated_sharpe_probability(scores, trials=trials)
    except ValueError as exc:
        message = str(exc)
        if "zero-variance" in message:
            return "n/a (requires nonzero variance)"
        if "variance term" in message:
            return "n/a (requires positive variance term)"
        raise


def _pbo_value(rows: tuple[BenchmarkRow, ...]) -> float | str:
    scores_by_policy: dict[str, list[float]] = {}
    for row in rows:
        scores_by_policy.setdefault(row.policy_name, []).append(row.markout_lift_bps)
    if len(scores_by_policy) < 2:
        return "n/a (requires >=2 trials)"
    fold_counts = {len(scores) for scores in scores_by_policy.values()}
    if len(fold_counts) != 1:
        raise ValueError("all policies must have the same number of fold scores")
    fold_count = fold_counts.pop()
    if fold_count < 4:
        return "n/a (requires >=4 trials)"
    if fold_count % 2 != 0:
        return "n/a (requires even trial count)"
    return probability_of_backtest_overfit(scores_by_policy)


type _Read = Callable[[HyperliquidMarkoutRecord], float]


def _size_before(records: list[HyperliquidMarkoutRecord]) -> list[float | None]:
    """For each record, the size of the last trade of the same symbol at an earlier moment."""
    return _from_the_past(records, lambda record: record.quantity, lambda seen, last: last)


def _medians_before(records: list[HyperliquidMarkoutRecord], read: _Read) -> list[float | None]:
    """For each record, the median over the same symbol's records of earlier moments."""
    return _from_the_past(records, read, lambda seen, last: _median(seen))


def _from_the_past(
    records: list[HyperliquidMarkoutRecord],
    read: _Read,
    summary: Callable[[list[float], float], float],
) -> list[float | None]:
    """`summary` of the sorted earlier values and the latest one; None before there are any."""
    out: list[float | None] = [None] * len(records)
    order = sorted(range(len(records)), key=lambda index: records[index].timestamp)
    seen: dict[str, list[float]] = {}
    last: dict[str, float] = {}
    for _, moment in groupby(order, key=lambda index: records[index].timestamp):
        now = list(moment)  # records of one moment do not know each other
        for index in now:
            symbol = records[index].symbol
            if symbol in seen:
                out[index] = summary(seen[symbol], last[symbol])
        for index in now:
            symbol = records[index].symbol
            last[symbol] = read(records[index])
            insort(seen.setdefault(symbol, []), last[symbol])
    return out


def _median(ordered: list[float]) -> float:
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / 2


def _benchmark_hash(rows: tuple[BenchmarkRow, ...], pbo: float | str) -> str:
    return run_hash([
        {
            "fold_id": row.fold_id,
            "policy_name": row.policy_name,
            "rows": row.rows,
            "quote_rate": row.quote_rate,
            "average_markout_bps": row.average_markout_bps,
            "baseline_average_markout_bps": row.baseline_average_markout_bps,
            "markout_lift_bps": row.markout_lift_bps,
            "markout_lift_ci_lower_bps": row.markout_lift_ci_lower_bps,
            "markout_lift_ci_upper_bps": row.markout_lift_ci_upper_bps,
            "deflated_sharpe_probability": row.deflated_sharpe_probability,
            "run_pbo": pbo,
        }
        for row in rows
    ])
