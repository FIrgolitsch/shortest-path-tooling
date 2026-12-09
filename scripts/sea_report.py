#!/usr/bin/env python3
"""Compares benchmark runs of a sailing tier (see the README's sailing benchmarks).

Usage: sea_report.py COLLISION_MAP_ZIP TAG=REPORT.json [TAG=REPORT.json ...]

For each run: routes reached, total cost against the best any run found for each route, routes more
than 5 ticks worse than that, via routes (whose path leaves the sea and comes back: it docks and
boards again on the way), and route times.

Runs are matched by start, target and account setup rather than by route id, so runs of corpora
written at different times still compare: the generators renumber routes when the set changes.
"""

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sea_target_routes import Tile, sea_codes

# A route this many ticks dearer than the best known is counted as worse
WORSE_BY = 5

type Run = dict[str, Any]
# A run's start (x, y, plane), target (x, y, plane) and account setup
type Key = tuple[int, int, int, int, int, int, str]


def load(path: str) -> dict[Key, Run]:
    """Return a report's runs, by start, target and setup."""
    runs = {}
    for r in json.loads(Path(path).read_text())["runs"]:
        details = {d.split(": ", 1)[0]: d.split(": ", 1)[1] for d in r["details"] if ": " in d}
        cost = details.get("Cost", "")
        start, target, setup = r["start"], r["target"], r["name"].rsplit("/", 1)[-1]
        key = (
            start["x"],
            start["y"],
            start["plane"],
            target["x"],
            target["y"],
            target["plane"],
            setup,
        )
        runs[key] = {
            "name": r["name"],
            "reached": r["reached"],
            "cost": int(cost) if cost.isdigit() else None,
            "ms": r["stats"]["elapsedNanos"] / 1e6,
            "path": [(s["x"], s["y"], s["plane"]) for s in r["path"]],
        }
    return runs


def sea_stretches(path: list[tuple[int, int, int]], sea: dict[Tile, int]) -> int:
    """Return how many separate stretches of the path are at sea."""
    stretches, at_sea = 0, False
    for x, y, plane in path:
        now = plane == 0 and (x, y) in sea
        if now and not at_sea:
            stretches += 1
        at_sea = now
    return stretches


def pct(values: list[float], q: float) -> float:
    """Return the q-th quantile of values, or 0 for none."""
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else 0


def main() -> None:
    """Print each run's reach, cost against the best known, via routes and times."""
    sea = sea_codes(sys.argv[1])
    runs = {}
    for arg in sys.argv[2:]:
        tag, path = arg.split("=", 1)
        runs[tag] = load(path)
    keys = sorted(set.intersection(*(set(r) for r in runs.values())))
    common = [
        k for k in keys if all(r[k]["reached"] and r[k]["cost"] is not None for r in runs.values())
    ]
    best = {k: min(r[k]["cost"] for r in runs.values()) for k in common}
    print(f"{len(keys)} runs; {len(common)} reached by every version; costs below are over those")
    print(
        f"{'version':<14}{'reached':>8}{'total':>9}{'vs best':>9}{'>5 worse':>9}{'via':>6}"
        f"{'p50':>8}{'p95':>8}{'p99':>8}{'max':>8}"
    )
    worst = {}
    for tag, r in runs.items():
        reached = sum(r[k]["reached"] for k in keys)
        total = sum(r[k]["cost"] for k in common)
        best_total = sum(best[k] for k in common) or 1
        gaps = sorted(((r[k]["cost"] - best[k], k) for k in common), reverse=True)
        via = [
            r[k]["name"] for k in keys if r[k]["reached"] and sea_stretches(r[k]["path"], sea) > 1
        ]
        ms = [r[k]["ms"] for k in keys]
        print(
            f"{tag:<14}{reached:>8}{total:>9}{(total - best_total) / best_total:>+9.1%}"
            f"{sum(1 for g, _ in gaps if g > WORSE_BY):>9}{len(via):>6}"
            f"{pct(ms, 0.5):>8.0f}{pct(ms, 0.95):>8.0f}{pct(ms, 0.99):>8.0f}{pct(ms, 1):>8.0f}"
        )
        worst[tag] = (gaps[:6], via[:6])
    for tag, (gaps, via) in worst.items():
        print(f"\n{tag}: worst against best known")
        for gap, k in gaps:
            if gap > 0:
                print(f"  +{gap:<4} {runs[tag][k]['name']} ({runs[tag][k]['cost']} vs {best[k]})")
        if via:
            print(f"  via routes, e.g.: {', '.join(via)}")


if __name__ == "__main__":
    main()
