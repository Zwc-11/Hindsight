# Hindsight

[![ci](https://github.com/Zwc-11/Hindsight/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zwc-11/Hindsight/actions/workflows/ci.yml)

Leakage-audited, point-in-time evaluation for Hyperliquid microstructure
research.

Hindsight is a Python backtesting and evaluation harness extracted from
MarketImmune. It focuses on correctness of research evaluation: deterministic
event replay, point-in-time feature access, purged walk-forward folds, leakage
tripwires, execution-cost modeling, and reproducible run manifests.

[![Hindsight flagship audit tearsheet](docs/assets/flagship-tearsheet.png)](https://zwc-11.github.io/Hindsight/benchmarks/2026-07-07-flagship/tearsheet.html)

[View live flagship report](https://zwc-11.github.io/Hindsight/benchmarks/2026-07-07-flagship/tearsheet.html)
· [Open report ledger](https://zwc-11.github.io/Hindsight/)

Every number below links to a hash-stamped, CI-reproduced artifact.

![Actual Hindsight demo CLI output](docs/assets/hindsight-demo.gif)

The capture above starts from actual `python -m hindsight.cli demo` output and
ends on the generated tearsheet verdict. It uses the bundled synthetic sample
data and shows the intended leakage-audit behavior.

Hindsight is an evaluation harness, not an execution-research simulator. Fill
model: market orders fill as takers at the touch when top-of-book is available
with linear impact slippage; the kline-close fallback is flagged
`top_of_book_missing`. A limit order fills as a maker at its limit price only
when a trade prints strictly through it, capped at
`participation_cap * print_size`; one that crosses the first book it meets pays
the taker fee at the touch. Orders can expire (`expires_at`), be cancelled
(`CancelIntent`) or be immediate-or-cancel. There is no queue-position model.
Orders activate after `latency_ms`. Funding is owed by whoever held the position
when it fell due: pass the rates that were charged (`funding_rates`), or a flat
configured rate accrues every `funding_interval_hours` on the UTC clock. Fee bps
are configurable; the default smoke config uses Hyperliquid's published base
perps tier of 1.5 bps maker and 4.5 bps taker, but real accounts can have tier
discounts or maker rebates. No live trading. Bundled data labels live in
[examples/sample_data/data_manifest.json](examples/sample_data/data_manifest.json).

## No strategy can see the future

Four things enforce it, and each has a test that fails without it:

1. **The view holds only the past.** `PointInTimeView` is filled event by event,
   so there is no future inside the object a strategy receives.
2. **A bar is known when it closes.** A `KlineEvent` stamped before its
   `close_time` is refused.
3. **An order trades later than the decision.** It cannot be dated back, cannot
   be filled by the event it reacts to, and cannot use a bar that opened before
   it was active.
4. **The future is changed and the past must not move.** `audit_decisions`
   (for vectorised rules) and `audit_strategy` (for replayed ones) run the same
   code again with everything after a moment removed, then replaced by nonsense.
   Any decision before that moment that changes has used the future. This needs
   no list of known mistakes: it catches whole-sample medians, back-filled gaps,
   centred windows and rules that depend on where the data ends.

```python
from hindsight.evaluation.future_blind import Table, audit_decisions
from hindsight.execution.bars import BarCosts, Orders, fill_orders

audit_decisions(my_rule, {"bars": Table(bars.closed_at, columns)}).raise_for_violations()
trades = fill_orders(bars, orders, BarCosts(maker_bps=2, taker_bps=5, slippage_bps=5))
```

`fill_orders` and `follow_positions` are the fast way for millions of bars; a
test replays the same orders in the event simulator and gets the same trades.

## Economic-information research (Rust + C++)

The new native research path lives in this same repository and preserves the
existing Hyperliquid evaluation commands. It adds point-in-time economic facts
and relationship revisions, daily walk-forward regression, fixed-decimal
long/cash accounting, minute-based execution, and an evidence/replay dashboard.
The bundled demonstration is **entirely synthetic and is not profitability evidence**.

```sh
sh scripts/cargo-local.sh build --locked
python -m hindsight.cli economic demo reports/economic-new-run
# Open reports/economic-new-run/index.html in your browser.
```

Use `cargo build --locked` directly on machines with Rust on PATH. A C++20 compiler
is required. Full commands, implementation boundaries and data-access instructions
are in [Economic research](docs/economic-research.md). Run
`bash scripts/verify-economic.sh` to exercise both the legacy and native paths.
No broker, leverage, options or live-money execution is connected.

## Quick Start

```powershell
python -m pip install -e ".[dev]"
python -m pytest
python -m hindsight.cli demo
python -m hindsight.cli report reports/hindsight-demo
python -m hindsight.cli falsify
python -m hindsight.cli run
python -m hindsight.cli benchmark
python -m hindsight.cli pages --output-dir _site
```

On PowerShell, the same starter demo is:

```powershell
.\make.ps1 install
.\make.ps1 demo
```

On Bash or zsh with GNU Make, use the Makefile:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
make demo
```

After installation, the console entry point is also available:

```powershell
hindsight run
hindsight benchmark
hindsight demo
hindsight report reports/hindsight-demo
hindsight falsify
hindsight pages --output-dir _site
hindsight flagship --coverage-only --dates 20260527..20260625
```

The default commands use tiny synthetic sample lakes under
`examples/sample_data/` and write generated reports under `reports/`.

The flagship demo writes a JSON summary, schema-v2 `report.json`, self-contained
`tearsheet.html`, Markdown report, manifest, and two leaderboards. It first runs
a deliberately unsafe random-split control where the leaky policy wins, then
runs Hindsight's audit path and blocks that same leaky policy.

For local real-data readiness, `hindsight flagship --coverage-only` audits a
Hyperliquid lake for the Phase 0 target before any benchmark numbers are
published. A full `hindsight flagship` run requires at least three symbols,
thirty dates, recorded trades, top-of-book partitions, recorded funding or
asset-context series, eight policy trials, and eight purged folds.

Committed demo artifacts live in [examples/runs/demo](examples/runs/demo):

- [demo.md](examples/runs/demo/demo.md)
- [demo.json](examples/runs/demo/demo.json)
- [leakage.json](examples/runs/demo/leakage.json)
- [manifest.json](examples/runs/demo/manifest.json)

## What Is Included

- `hindsight.core`: canonical event schemas, replay clock, stable hashing.
- `hindsight.pit`: point-in-time data access with lookahead guards.
- `hindsight.evaluation`: purged walk-forward validation, leakage probes,
  markout metrics, deflated Sharpe, and probability of backtest overfit.
- `hindsight.execution`: costed replay simulator with fees, slippage, latency,
  funding, and participation caps.
- `hindsight.strategy.baselines`: simple clean and intentionally leaky baselines.
- `hindsight.reporting`: JSON, Markdown, HTML tearsheet, leaderboard, manifest,
  and curve output.
- `hindsight.data`: standalone parquet readers for the bundled samples and
  Hyperliquid markout lake layout.

## Reproduce

This standalone repo has no `marketimmune` imports and the Hindsight test suite
runs offline:

```powershell
python -m pytest tests/hindsight -q
```

The bundled sample data is synthetic and exists only to make smoke tests and
demo commands reproducible. Use your own Hyperliquid lake for real benchmark
claims.

## Determinism

Every run manifest includes:

- `engine_version`
- `git_sha`
- `data_content_hash`
- `config_hash`
- `seed`
- `run_id`

The committed demo manifest uses the Hyperliquid synthetic sample hash from
`examples/sample_data/data_manifest.json`. CI runs the demo twice and checks that
the two fresh manifests agree on `run_id` and `data_content_hash`, then byte-diffs
the generated `report.json` and `tearsheet.html`.

## Published Reports

The static report archive is generated with:

```powershell
python -m hindsight.cli pages --output-dir _site
```

It publishes the synthetic demo tearsheet at `_site/demo/tearsheet.html`, copies
committed benchmark artifacts under `_site/benchmarks/`, copies publishable
schema-v2 report artifacts from `reports/`, and writes a sortable
`_site/index.html` ledger over the available runs: date, symbol, source, policy
count, top audited lift, DSR, PBO, fold-lift sparkline, verdict, and report
hash. The Pages artifact contains committed reports and hashes only; raw market
data is not copied.

On `main`, [`.github/workflows/pages.yml`](.github/workflows/pages.yml) builds
and deploys the same archive through GitHub Pages.

Application line: built a point-in-time Hyperliquid ML evaluation harness with
a 6/6 falsification suite and a live hash-stamped report:
[zwc-11.github.io/Hindsight](https://zwc-11.github.io/Hindsight/).

## Benchmark Provenance

Benchmark numbers are only valid when linked to committed artifacts. Synthetic
demo artifacts live in [examples/runs/demo](examples/runs/demo). Real or licensed
benchmark artifacts belong in [docs/benchmarks](docs/benchmarks) and must record
the producing command.

The current real-data proof artifact is the local Hyperliquid Phase 0 flagship:
[docs/benchmarks/2026-07-07-flagship](docs/benchmarks/2026-07-07-flagship).
It covers BTC/ETH/SOL over thirty local lake dates and commits benchmark output,
falsification output, report hashes, and source-file hashes only. Raw market data
is not redistributed.

**Correction (24 December 2026).** Three of its eight policies,
`large_trade_filter`, `small_trade_filter` and `price_above_median`, compared
each trade with the median of the whole sample, future included, and the two size
filters used the size of the very trade that filled the quote. Their published
numbers, and the PBO computed over all eight, should not be relied on until the
benchmark has been run again. The code now uses past medians and the size of the
trade before, and the benchmark refuses to run a policy that fails
`audit_quote_policies`. The other five policies are unaffected.

## Related Work

| Tool | Focus | Fill Realism | Venues | ML Evaluation Features | Verdict |
| --- | --- | --- | --- | --- | --- |
| Hindsight | Leakage-audited ML evaluation | Disclosed simple fills | Hyperliquid workflows | PIT access, purged folds, leakage probes, DSR/PBO, manifests | Use for research integrity |
| hftbacktest | High-fidelity execution simulation | Stronger queue/latency modeling | Binance/Bybit-style feeds | Not centered on ML leakage auditing | Use for execution realism |

## Development Gates

```powershell
python -m ruff check .
python -m mypy
python -m coverage run -m pytest tests/hindsight -q
python -m coverage report
python -m hindsight.cli demo
python -m hindsight.cli falsify
python -m hindsight.cli pages --output-dir _site
```

## Docs

- [Data](docs/data.md)
- [Limitations](docs/limitations.md)
- [Related Work](docs/related_work.md)
- [Benchmarks](docs/benchmarks/README.md)
