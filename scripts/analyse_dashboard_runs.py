#!/usr/bin/env python3
"""Compare two sets of dashboard report.json files per route.

Emits per-route user-experience metrics.

Plugin use case: a user clicks a destination and waits for the path. They
plan paths infrequently, not in batches. The metric that matters is
per-route latency (median for the common case, p95/max for the worst case),
split by reachable vs unreachable routes (the latter are the dominant
worst-case pain point because the search runs until the cutoff).

Usage:
    analyse_dashboard_runs.py BASELINE_DIR CANDIDATE_DIR [--label-baseline X] [--label-candidate Y]

Each DIR may be either a dashboard output root — whose bundles live under
bundles/<name>/report.json with a bundles/index.json registry — or a bare
directory of <bundle>/report.json files, e.g.:
    /tmp/dashboard-runs/master/routes/report.json
    /tmp/dashboard-runs/master/unit-tests/report.json
    ...

When the output root's bundles/index.json is present, its entry titles are
used as the bundle labels in the comparison output.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

Run = dict[str, Any]
Row = tuple[str, float, float, float, bool, bool]

NS_PER_MS = 1_000_000.0
WHOLE_MS_FROM = 100  # latencies at or above this print without decimals
ONE_DECIMAL_MS_FROM = 10  # latencies at or above this print with one decimal
REGRESSION_PCT = 5  # per-route change that counts as a regression or improvement
TOP_LISTED = 5
TOP_UNREACHABLE_LISTED = 10


def load_runs(report_path: Path) -> list[Run]:
    """Return the runs of a report.json, or an empty list when it is missing or corrupt."""
    if not report_path.is_file():
        return []
    try:
        data = json.loads(report_path.read_text())
    except json.JSONDecodeError:
        # A corrupt report degrades like a missing one — the comparison
        # treats the bundle as empty rather than crashing the whole run.
        return []
    runs: list[Run] = data.get("runs", []) or []
    return runs


def find_bundles(root: Path) -> dict[str, Path]:
    """Map bundle name to its report.json under a dashboard root or bare directory."""
    # A dashboard output root nests its bundles under bundles/; prefer that
    # real layout when it exists, else accept a bare <bundle>/report.json dir.
    search = root / "bundles"
    if not search.is_dir():
        search = root
    return {p.parent.name: p for p in sorted(search.glob("*/report.json"))}


def index_titles(root: Path) -> dict[str, str]:
    """Bundle name -> title map from ``root/bundles/index.json``.

    Returns an empty map when the index is absent or unreadable, so callers
    fall back to directory names.
    """
    index_path = root / "bundles" / "index.json"
    if not index_path.is_file():
        return {}
    try:
        data = json.loads(index_path.read_text())
    except json.JSONDecodeError, OSError:
        return {}
    out: dict[str, str] = {}
    for entry in data.get("bundles", []) or []:
        name = entry.get("name")
        if name:
            out[name] = entry.get("title") or name
    return out


def index_by_name(runs: list[Run]) -> dict[str, Run]:
    """Index runs by their name (missing names index as the empty string)."""
    out: dict[str, Run] = {}
    for r in runs:
        name = r.get("name") or ""
        out[name] = r
    return out


def elapsed_ms(run: Run) -> float:
    """Return a run's elapsed time in milliseconds, NaN when it has none."""
    stats = run.get("stats") or {}
    ns = stats.get("elapsedNanos")
    if ns is None:
        return float("nan")
    return float(ns / NS_PER_MS)


def pct(p: float, xs: list[float]) -> float:
    """Return the p-quantile of xs by linear interpolation, NaN when xs is empty."""
    if not xs:
        return float("nan")
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * p
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    if f == c:
        return xs[f]
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def fmt_ms(x: float) -> str:
    """Format a latency in milliseconds with precision that shrinks as it grows."""
    if math.isnan(x):
        return "—"
    if x >= WHOLE_MS_FROM:
        return f"{x:.0f}"
    if x >= ONE_DECIMAL_MS_FROM:
        return f"{x:.1f}"
    return f"{x:.2f}"


def fmt_pct(x: float) -> str:
    """Format a signed percentage change."""
    if math.isnan(x):
        return "—"
    sign = "+" if x >= 0 else ""
    return f"{sign}{x:.1f}%"


def per_route_deltas(
    baseline_runs: list[Run], candidate_runs: list[Run]
) -> tuple[list[Row], list[str]]:
    """Return rows and warnings for the runs of two sides.

    Each row is (name, baseline_ms, candidate_ms, pct_change, baseline_reached,
    candidate_reached).
    """
    b = index_by_name(baseline_runs)
    c = index_by_name(candidate_runs)
    warnings: list[str] = []
    rows: list[Row] = []
    for name in b:
        if name not in c:
            warnings.append(f"scenario in baseline but not candidate: {name}")
            continue
        br = b[name]
        cr = c[name]
        bms = elapsed_ms(br)
        cms = elapsed_ms(cr)
        b_reached = bool(br.get("reached"))
        c_reached = bool(cr.get("reached"))
        if b_reached != c_reached:
            warnings.append(
                f"reachability mismatch: {name} baseline={b_reached} candidate={c_reached}"
            )
        # assertionPassed covers expect_reachable, expected_length and
        # minimum_length: a reached route can still be a failing
        # regression, and an expected-unreachable row reached by both
        # sides fails on both.  None means no assertion was configured.
        b_assert = br.get("assertionPassed")
        c_assert = cr.get("assertionPassed")
        if b_assert is False or c_assert is False:
            detail = next(
                (m for m in (cr.get("assertionMessage"), br.get("assertionMessage")) if m), ""
            )
            warnings.append(
                f"assertion failure: {name} baseline={b_assert} "
                f"candidate={c_assert}" + (f" ({detail})" if detail else "")
            )
        bp = br.get("pathLength") or len(br.get("path") or [])
        cp = cr.get("pathLength") or len(cr.get("path") or [])
        if b_reached and c_reached and bp != cp:
            warnings.append(f"path length mismatch: {name} baseline={bp} candidate={cp}")
        pct_change = (cms - bms) / bms * 100.0 if bms > 0 else float("nan")
        rows.append((name, bms, cms, pct_change, b_reached, c_reached))
    warnings.extend(
        f"scenario in candidate but not baseline: {name}" for name in c if name not in b
    )
    return rows, warnings


def summarise(rows: list[Row], *, reachable: bool) -> dict[str, float]:
    """Summarise the rows whose reachability matches on both sides."""
    sub = [r for r in rows if r[4] == reachable and r[5] == reachable]
    bms = [r[1] for r in sub]
    cms = [r[2] for r in sub]
    pcts = [r[3] for r in sub if not math.isnan(r[3])]
    return {
        "count": len(sub),
        "baseline_median_ms": pct(0.5, bms),
        "candidate_median_ms": pct(0.5, cms),
        "baseline_p95_ms": pct(0.95, bms),
        "candidate_p95_ms": pct(0.95, cms),
        "baseline_max_ms": max(bms) if bms else float("nan"),
        "candidate_max_ms": max(cms) if cms else float("nan"),
        "median_pct": pct(0.5, pcts),
        "mean_pct": statistics.fmean(pcts) if pcts else float("nan"),
        "p95_pct": pct(0.95, pcts),
    }


def emit_dataset(name: str, rows: list[Row], lab_b: str, lab_c: str) -> str:
    """Render the markdown section for one bundle."""
    r_reach = summarise(rows, reachable=True)
    r_unreach = summarise(rows, reachable=False)
    out: list[str] = []
    out.append(
        f"### `{name}`  ({len(rows)} scenarios: {r_reach['count']} reachable, "
        f"{r_unreach['count']} unreachable)"
    )
    out.append("")
    out.append("**Reachable routes (the common case):**")
    out.append("")
    out.append(f"| Metric | {lab_b} | {lab_c} | Delta |")
    out.append("|---|---:|---:|---:|")
    out.append(
        f"| Median latency | {fmt_ms(r_reach['baseline_median_ms'])} ms "
        f"| {fmt_ms(r_reach['candidate_median_ms'])} ms | {fmt_pct(r_reach['median_pct'])} |"
    )
    out.append(
        f"| p95 latency | {fmt_ms(r_reach['baseline_p95_ms'])} ms "
        f"| {fmt_ms(r_reach['candidate_p95_ms'])} ms | — |"
    )
    out.append(
        f"| Max latency | {fmt_ms(r_reach['baseline_max_ms'])} ms "
        f"| {fmt_ms(r_reach['candidate_max_ms'])} ms | — |"
    )
    out.append(f"| Median per-route % | — | — | {fmt_pct(r_reach['median_pct'])} |")
    out.append("")
    if r_unreach["count"] > 0:
        out.append("**Unreachable routes (worst-case latency dominates):**")
        out.append("")
        out.append(f"| Metric | {lab_b} | {lab_c} | Delta |")
        out.append("|---|---:|---:|---:|")
        out.append(
            f"| Median latency | {fmt_ms(r_unreach['baseline_median_ms'])} ms "
            f"| {fmt_ms(r_unreach['candidate_median_ms'])} ms "
            f"| {fmt_pct(r_unreach['median_pct'])} |"
        )
        out.append(
            f"| Max latency | {fmt_ms(r_unreach['baseline_max_ms'])} ms "
            f"| {fmt_ms(r_unreach['candidate_max_ms'])} ms | — |"
        )
        out.append("")
        # Per-route unreachable list
        unreach = [r for r in rows if not r[4] and not r[5]]
        unreach.sort(key=lambda r: -r[1])
        out.append("| Scenario | " + lab_b + " | " + lab_c + " | Delta |")
        out.append("|---|---:|---:|---:|")
        for name_, b_, c_, p_, _, _ in unreach[:TOP_UNREACHABLE_LISTED]:
            out.append(f"| {name_} | {fmt_ms(b_)} ms | {fmt_ms(c_)} ms | {fmt_pct(p_)} |")
        out.append("")
    # Worst regressions reachable
    regressions = [
        r for r in rows if r[4] and r[5] and not math.isnan(r[3]) and r[3] > REGRESSION_PCT
    ]
    regressions.sort(key=lambda r: -r[3])
    if regressions[:TOP_LISTED]:
        out.append("**Top reachable-route regressions (>+5%):**")
        out.append("")
        out.append("| Scenario | " + lab_b + " | " + lab_c + " | Delta |")
        out.append("|---|---:|---:|---:|")
        for name_, b_, c_, p_, _, _ in regressions[:TOP_LISTED]:
            out.append(f"| {name_} | {fmt_ms(b_)} ms | {fmt_ms(c_)} ms | {fmt_pct(p_)} |")
        out.append("")
    # Top improvements reachable
    improves = [
        r for r in rows if r[4] and r[5] and not math.isnan(r[3]) and r[3] < -REGRESSION_PCT
    ]
    improves.sort(key=lambda r: r[3])
    if improves[:TOP_LISTED]:
        out.append("**Top reachable-route improvements (<-5%):**")
        out.append("")
        out.append("| Scenario | " + lab_b + " | " + lab_c + " | Delta |")
        out.append("|---|---:|---:|---:|")
        for name_, b_, c_, p_, _, _ in improves[:TOP_LISTED]:
            out.append(f"| {name_} | {fmt_ms(b_)} ms | {fmt_ms(c_)} ms | {fmt_pct(p_)} |")
        out.append("")
    return "\n".join(out)


def main() -> int:
    """Print the comparison of two dashboard output roots."""
    ap = argparse.ArgumentParser()
    ap.add_argument("baseline_dir", type=Path)
    ap.add_argument("candidate_dir", type=Path)
    ap.add_argument("--label-baseline", default="Baseline")
    ap.add_argument("--label-candidate", default="Candidate")
    args = ap.parse_args()

    b_bundles = find_bundles(args.baseline_dir)
    c_bundles = find_bundles(args.candidate_dir)
    b_titles = index_titles(args.baseline_dir)
    c_titles = index_titles(args.candidate_dir)
    common = sorted(set(b_bundles) & set(c_bundles))
    if not common:
        print(
            f"No shared bundles between {args.baseline_dir} and {args.candidate_dir}",
            file=sys.stderr,
        )
        return 1

    all_rows: list[Row] = []
    print(f"# Per-route UX comparison: {args.label_baseline} vs {args.label_candidate}\n")
    for name in common:
        # Prefer the candidate's index title so the freshest registry labels
        # the section; directory name is the fallback for index-less roots.
        label = c_titles.get(name) or b_titles.get(name) or name
        b_runs = load_runs(b_bundles[name])
        c_runs = load_runs(c_bundles[name])
        rows, warnings = per_route_deltas(b_runs, c_runs)
        for w in warnings:
            print(f"<!-- WARN [{label}]: {w} -->")
        print(emit_dataset(label, rows, args.label_baseline, args.label_candidate))
        all_rows.extend(rows)

    print("### Combined across all bundles")
    print()
    r_reach = summarise(all_rows, reachable=True)
    r_unreach = summarise(all_rows, reachable=False)
    print(
        f"- Reachable routes: {r_reach['count']} total — median latency "
        f"{fmt_ms(r_reach['baseline_median_ms'])} ms → "
        f"{fmt_ms(r_reach['candidate_median_ms'])} ms "
        f"({fmt_pct(r_reach['median_pct'])} per route median); "
        f"p95 {fmt_ms(r_reach['baseline_p95_ms'])} ms → "
        f"{fmt_ms(r_reach['candidate_p95_ms'])} ms; "
        f"max {fmt_ms(r_reach['baseline_max_ms'])} ms → "
        f"{fmt_ms(r_reach['candidate_max_ms'])} ms."
    )
    print(
        f"- Unreachable routes: {r_unreach['count']} total — median latency "
        f"{fmt_ms(r_unreach['baseline_median_ms'])} ms → "
        f"{fmt_ms(r_unreach['candidate_median_ms'])} ms; "
        f"max {fmt_ms(r_unreach['baseline_max_ms'])} ms → "
        f"{fmt_ms(r_unreach['candidate_max_ms'])} ms."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
