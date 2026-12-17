# Server Disk Capacity Monitor

Disk space or inode exhaustion can stop writes. This offline CLI turns unordered daily readings into dated warnings, suppressing repeats until each rule resets.

## Run from the extracted project root

Install Python 3.10+ with Python on PATH. No pip setup is needed.

```sh
python alerts.py data/disk_usage.csv config/rules.json
python alerts.py --csv data/disk_usage.csv --rules config/rules.json --validate
python alerts.py --explain --summary
python -m unittest discover -s tests -v
```

With no paths the bundled files are used. Named paths override positional paths. Validation skips evaluation. Calculations, counts and errors go to stderr. Invalid input exits with code 2. No alerts means empty stdout.

## Input and rules

CSV example from the bundled fixture (UTF-8, unique host and date)

```csv
date,host,used_gb,total_gb,inode_pct
2026-09-03,db-prod-01,865,1000,66.5
```

Use YYYY-MM-DD, positive total, used between zero and total, and inode usage from 0 to 100. Copy config/rules.json and edit its array. Each object needs a unique string id, exact host, type and the parameters below. Use nonnegative numbers, percentages up to 100 and positive integer window lengths.

| Type | Trigger |
|---|---|
| utilization_pct | U = 100 × used / total ≥ threshold_pct. Rearm only when U < threshold_pct − hysteresis_pct. |
| daily_growth_gb | Today’s used minus yesterday’s ≥ min_delta_gb. Fire when the count first reaches streak_days. A miss or gap resets it. |
| days_to_full | Average the last lookback_days rates (change / elapsed days). Require a full window plus its starting snapshot so gaps count at their daily rate and each transition has equal weight. Fire on entry when mean > 0 and (total − used) / mean ≤ max_days_left. |
| inode_divergence | G = inode_pct − U. Require yesterday’s G < min_gap_pct ≤ today’s G. |

## Expected stdout for the complete sample

```text
2026-09-03 1 db-prod-01 utilization_pct >= 85%
2026-09-05 2 app-node-02 daily_growth_gb >= 40GB (2d)
2026-09-06 3 db-prod-01 days_to_full <= 5d (4d)
2026-09-08 4 app-node-02 inode_divergence >= 25%
```

## Design and verification

alerts.py uses argparse, csv, json and datetime to validate, group and sort in memory. It evaluates each rule independently and orders alerts by date then ID (numeric IDs first, by value). State lasts one run. See [design and assumptions](docs/architecture.md) and tests/ for unittest cases.

## AI assistance

Codex generated the implementation, fixtures, tests and documentation from a request for four configurable rules, CLI validation and test coverage. Codex ran the commands above. **Complete before submission** — My prompt summary [add]. What the assistant missed or got wrong [add evidence]. My changes and reasons [add]. My own checks and results [add].
