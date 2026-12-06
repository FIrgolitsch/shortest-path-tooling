#!/usr/bin/env python3
"""Compare the deterministic fields of two ``sailingBenchmark`` JSON files.

``./gradlew sailingBenchmark`` writes ``build/reports/sailing-benchmark/<suite>.json`` with one
row per (route, search) in its ``searches`` array.  This script compares two such files, for
example one per plugin checkout (``-PshortestPathDir``), and exits 0 only when every
deterministic field of every row is identical: reached, nodesChecked, pathLength, pathUnit,
legs, distanceTiles, pathSha256, pathCost, closestTile and termination.  Timing fields
(medianMs, fastestMs, medianWallMs, runsMs) are ignored.

Exit status: 0 identical, 1 at least one row differs or is on one side only, 2 unusable input
(a file that cannot be read, has no ``searches`` rows, or has rows without ``pathSha256``).
"""

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

Rows = dict[tuple[Any, Any], dict[str, Any]]

FIELDS = (
    "reached",
    "nodesChecked",
    "pathLength",
    "pathUnit",
    "legs",
    "distanceTiles",
    "pathSha256",
    "pathCost",
    "closestTile",
    "termination",
)


class UnusableError(Exception):
    """The input cannot be compared (exit status 2)."""


def load(path: str) -> Rows:
    """Return the rows of a benchmark file keyed by (route, search).

    Raises UnusableError when the file cannot be used.
    """
    try:
        with Path(path).open(encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as error:
        raise UnusableError(f"{path}: {error}") from error
    searches = document.get("searches") if isinstance(document, dict) else None
    if not isinstance(searches, list) or not searches:
        raise UnusableError(f"{path}: no searches rows")
    rows: Rows = {}
    for row in searches:
        if not isinstance(row, dict) or "route" not in row or "search" not in row:
            raise UnusableError(f"{path}: a searches entry has no route and search")
        if not row.get("pathSha256"):
            raise UnusableError(
                f"{path}: row ({row['route']}, {row['search']}) has no pathSha256 "
                "(an older benchmark?)"
            )
        key = (row["route"], row["search"])
        if key in rows:
            raise UnusableError(f"{path}: duplicate row ({key[0]}, {key[1]})")
        rows[key] = row
    return rows


def compare(old: Rows, new: Rows) -> list[str]:
    """Return human-readable differences between two row maps; empty when identical."""
    differences: list[str] = []
    for key in sorted(old.keys() | new.keys()):
        label = "({}, {})".format(*key)
        if key not in new:
            differences.append(f"{label}: only in old")
        elif key not in old:
            differences.append(f"{label}: only in new")
        else:
            differences.extend(
                f"{label}: {field} {old[key].get(field)!r} -> {new[key].get(field)!r}"
                for field in FIELDS
                if old[key].get(field) != new[key].get(field)
            )
    return differences


def main(argv: Sequence[str] | None = None) -> int:
    """Compare the two files and return the exit status."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("old", help="sailingBenchmark JSON of the old plugin checkout")
    parser.add_argument("new", help="sailingBenchmark JSON of the new plugin checkout")
    args = parser.parse_args(argv)
    try:
        old = load(args.old)
        new = load(args.new)
    except UnusableError as error:
        print(f"sailing_benchmark_compare: {error}", file=sys.stderr)
        return 2
    differences = compare(old, new)
    for difference in differences:
        print(difference)
    if differences:
        print(f"{len(differences)} difference(s) across {len(old.keys() | new.keys())} rows")
        return 1
    print(f"{len(old)} rows identical")
    return 0


if __name__ == "__main__":
    sys.exit(main())
