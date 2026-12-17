"""Evaluate disk capacity rules against daily host histories."""
import argparse
import csv
import json
import logging
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
FIELDS = {"date", "host", "used_gb", "total_gb", "inode_pct"}
PARAMS = {
    "utilization_pct": ("threshold_pct", "hysteresis_pct"),
    "daily_growth_gb": ("min_delta_gb", "streak_days"),
    "days_to_full": ("max_days_left", "lookback_days"),
    "inode_divergence": ("min_gap_pct",),
}


@dataclass(frozen=True)
class Snapshot:
    day: date
    host: str
    used: Fraction
    total: Fraction
    inode: Fraction


@dataclass(frozen=True)
class Rule:
    id: str
    host: str
    kind: str
    params: dict[str, int | Decimal]


@dataclass(frozen=True)
class Alert:
    day: date
    rule: Rule
    explanation: str


def token(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and not any(
        c.isspace() for c in value
    )


def number(value: str, field: str) -> Fraction:
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,3})?", value):
        raise ValueError(f"invalid number for {field}: {value!r}")
    return Fraction(value)


def validate_snapshots(reader: csv.DictReader) -> list[Snapshot]:
    """Check schema and row invariants before evaluating any rule."""
    columns = reader.fieldnames or []
    missing = FIELDS.difference(columns)
    if missing:
        raise ValueError(f"missing columns: {', '.join(sorted(missing))}")
    if len(columns) != len(set(columns)):
        raise ValueError("duplicate column name")
    seen = set()
    result = []
    for row in reader:
        try:
            if None in row or None in row.values():
                raise ValueError("wrong number of fields")
            host = row["host"].strip()
            if not token(host):
                raise ValueError("expected a nonempty host without whitespace")
            raw = row["date"].strip()
            day = date.fromisoformat(raw)
            if raw != day.isoformat():
                raise ValueError("expected date YYYY-MM-DD")
            if (host, day) in seen:
                raise ValueError(f"duplicate snapshot for {host} on {day}")
            seen.add((host, day))
            used, total, inode = (
                number(row[key].strip(), key) for key in ("used_gb", "total_gb", "inode_pct")
            )
            if total <= 0 or not 0 <= used <= total:
                raise ValueError("require total_gb > 0 and 0 <= used_gb <= total_gb")
            if not 0 <= inode <= 100:
                raise ValueError("inode_pct must be in [0, 100]")
            result.append(Snapshot(day, host, used, total, inode))
        except ValueError as exc:
            raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc
    return sorted(result, key=lambda s: (s.host, s.day))


def load_disk_usage(path: Path) -> list[Snapshot]:
    with open(path, encoding="utf-8-sig", newline="") as stream:
        return validate_snapshots(csv.DictReader(stream, strict=True))


def validate_rules(items: object) -> list[Rule]:
    if not isinstance(items, list):
        raise ValueError("expected a JSON array of rules")
    rules = []
    seen = set()
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or not all(token(item.get(k)) for k in ("id", "host", "type")):
            raise ValueError(f"rule #{index}: id, host and type must be nonempty string tokens")
        key, host, kind = item["id"], item["host"], item["type"]
        if key in seen:
            raise ValueError(f"duplicate rule id {key}")
        seen.add(key)
        if kind not in PARAMS:
            raise ValueError(f"rule {key}: unknown type {kind}")
        params = {}
        for name in PARAMS[kind]:
            value = item.get(name)
            if name in ("streak_days", "lookback_days"):
                valid = type(value) is int and value > 0
            else:
                valid = type(value) in (int, Decimal) and value >= 0
                if name.endswith("_pct"):
                    valid = valid and value <= 100
            if not valid:
                raise ValueError(f"rule {key}: missing or invalid {name}")
            params[name] = value
        rules.append(Rule(key, host, kind, params))
    return rules


def reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def load_rules(path: Path) -> list[Rule]:
    with open(path, encoding="utf-8-sig") as stream:
        return validate_rules(json.load(stream, parse_float=Decimal, parse_constant=reject_constant))


def calculate_disk_utilization(s: Snapshot) -> Fraction:
    return 100 * s.used / s.total


def evaluate_utilization_rule(history: list[Snapshot], rule: Rule) -> Iterator[Alert]:
    limit = Fraction(rule.params["threshold_pct"])
    reset = limit - Fraction(rule.params["hysteresis_pct"])
    armed = True
    for s in history:
        usage = calculate_disk_utilization(s)
        if usage < reset:
            armed = True
        if armed and usage >= limit:
            armed = False
            yield Alert(s.day, rule, f"100 * {s.used} / {s.total} = {usage}% >= {limit}%, reset below {reset}%")


def transitions(history: list[Snapshot]) -> Iterator[tuple[Snapshot, Snapshot, int]]:
    for i in range(1, len(history)):
        prev, cur = history[i - 1], history[i]
        yield prev, cur, (cur.day - prev.day).days


def evaluate_daily_growth_rule(history: list[Snapshot], rule: Rule) -> Iterator[Alert]:
    limit = rule.params["min_delta_gb"]
    streak = 0
    for prev, cur, days in transitions(history):
        delta = cur.used - prev.used
        streak = streak + 1 if days == 1 and delta >= limit else 0
        if streak == rule.params["streak_days"]:
            yield Alert(cur.day, rule, f"{cur.used} - {prev.used} = {delta} GB >= {limit} GB for {streak} days")


def evaluate_days_to_full_rule(history: list[Snapshot], rule: Rule) -> Iterator[Alert]:
    """Maintain a rolling sum of elapsed-day-normalized transition rates."""
    size = rule.params["lookback_days"]
    limit = rule.params["max_days_left"]
    rates = deque()
    total = Fraction(0)
    active = False
    for prev, cur, days in transitions(history):
        rate = (cur.used - prev.used) / days
        rates.append(rate)
        total += rate
        if len(rates) > size:
            total -= rates.popleft()
        if len(rates) < size:
            continue
        mean = total / size
        remaining = cur.total - cur.used
        qualifies = mean > 0 and remaining / mean <= limit
        if qualifies and not active:
            yield Alert(cur.day, rule, f"mean = {total} / {size} = {mean} GB/day, "
                        f"{remaining} GB / ({mean}) = {remaining / mean} days <= {limit}")
        active = qualifies


def evaluate_inode_divergence_rule(history: list[Snapshot], rule: Rule) -> Iterator[Alert]:
    limit = rule.params["min_gap_pct"]
    for prev, cur, days in transitions(history):
        before = prev.inode - calculate_disk_utilization(prev)
        usage = calculate_disk_utilization(cur)
        gap = cur.inode - usage
        if days == 1 and before < limit <= gap:
            yield Alert(cur.day, rule, f"previous gap {before} < {limit}, "
                        f"today {cur.inode} - {usage} = {gap} >= {limit} percentage points")


EVALUATORS = {
    "utilization_pct": evaluate_utilization_rule,
    "daily_growth_gb": evaluate_daily_growth_rule,
    "days_to_full": evaluate_days_to_full_rule,
    "inode_divergence": evaluate_inode_divergence_rule,
}


def alert_key(alert: Alert) -> tuple:
    key = alert.rule.id
    numeric = key.isascii() and key.isdecimal()
    digits = key.lstrip("0") if numeric else ""
    return alert.day, not numeric, len(digits), digits, key


def generate_alerts(snapshots: list[Snapshot], rules: list[Rule]) -> list[Alert]:
    """Group even unsorted caller input and isolate state per rule invocation."""
    groups = defaultdict(list)
    for snapshot in snapshots:
        groups[snapshot.host].append(snapshot)
    for history in groups.values():
        history.sort(key=lambda s: s.day)
    alerts = []
    for rule in rules:
        alerts.extend(EVALUATORS[rule.kind](groups.get(rule.host, []), rule))
    return sorted(alerts, key=alert_key)


def format_alert(alert: Alert) -> str:
    r = alert.rule
    value = format(Decimal(r.params[PARAMS[r.kind][0]]), "f")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    if r.kind == "daily_growth_gb":
        detail = f">= {value}GB ({r.params['streak_days']}d)"
    elif r.kind == "days_to_full":
        detail = f"<= {value}d ({r.params['lookback_days']}d)"
    else:
        detail = f">= {value}%"
    return f"{alert.day} {r.id} {r.host} {r.kind} {detail}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", nargs="?", type=Path)
    parser.add_argument("rules_path", nargs="?", type=Path)
    parser.add_argument("--csv", type=Path, help="override snapshot path")
    parser.add_argument("--rules", type=Path, help="override JSON path")
    parser.add_argument("--validate", action="store_true", help="check inputs only")
    parser.add_argument("--summary", action="store_true", help="write counts to stderr")
    parser.add_argument("--explain", action="store_true", help="write calculations to stderr")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        snapshots = load_disk_usage(args.csv or args.csv_path or ROOT / "data/disk_usage.csv")
        rules = load_rules(args.rules or args.rules_path or ROOT / "config/rules.json")
        alerts = [] if args.validate else generate_alerts(snapshots, rules)
        for alert in alerts:
            print(format_alert(alert))
            if args.explain:
                logging.info("%s %s %s: %s", alert.day, alert.rule.id, alert.rule.host, alert.explanation)
        if args.validate:
            logging.info("Inputs valid")
        if args.summary:
            logging.info("Snapshots: %d | Hosts: %d | Rules evaluated: %d | Alerts: %d",
                         len(snapshots), len({s.host for s in snapshots}),
                         0 if args.validate else len(rules), len(alerts))
        return 0
    except (OSError, ValueError, csv.Error, ArithmeticError, RecursionError) as exc:
        logging.error("Error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
