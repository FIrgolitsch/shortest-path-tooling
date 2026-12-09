#!/usr/bin/env python3
"""Writes the canonical corpus's `sailing-sea-to-sea` routes: from one sea-charting spot to another.

Pairs are drawn from the sea-charting spots the `sailing-sea` routes sail to, a third each with the
spots under 200 tiles apart, 200 to 600, and 600 or more, so routes range from a short sail to
docking, travelling on land and boarding another boat. The draw is seeded, so the same corpus gives
the same pairs. Each account setup starts aboard the smallest of its boats that could be at the
first spot, as the `sailing-aboard` routes do; a setup with none gets no route.

Routes already tagged `sailing-sea-to-sea` are replaced; the rest of the corpus is kept as it is.

Usage:
  sea_to_sea_routes.py CHARTING_TSV COLLISION_MAP_ZIP [ROUTES_JSON]
"""

import json
import math
import random
import sys

from aboard_start_routes import SETUP_AREAS, aboard_starts, skipped_note
from sea_target_routes import (
    AREA_BITS,
    Place,
    best_path_commit,
    by_task,
    charting_places,
    charting_source,
    routes_path,
    sea_numbers,
)

TIER = "sailing-sea-to-sea"
PAIRS = 500
SEED = 20261208
# Distance bands, in tiles, each a third of the pairs
BANDS = [(10, 200), (200, 600), (600, 10**9)]


def draw_pairs(spots: list[Place]) -> list[tuple[int, int]]:
    """Return PAIRS seeded pairs of indices into spots, a third from each distance band."""
    rng = random.Random(SEED)  # noqa: S311 - a repeatable draw, not a secret
    pairs: list[tuple[int, int]] = []
    for band, (low, high) in enumerate(BANDS):
        candidates = [
            (a, b)
            for a in range(len(spots))
            for b in range(len(spots))
            if a != b
            and low <= math.hypot(spots[a][4] - spots[b][4], spots[a][5] - spots[b][5]) < high
        ]
        want = PAIRS // len(BANDS) + (1 if band < PAIRS % len(BANDS) else 0)
        pairs += rng.sample(candidates, want)
    return pairs


def main() -> None:
    """Replace the corpus's `sailing-sea-to-sea` routes with ones between seeded pairs of spots."""
    tsv, zip_path, path = sys.argv[1], sys.argv[2], routes_path(sys.argv)
    commit = best_path_commit(tsv)
    numbers = sea_numbers(zip_path)
    spots = [
        p
        for p in by_task(charting_places(tsv))
        if p[6] == 0 and numbers.get((p[4], p[5]), 0) & AREA_BITS
    ]
    pairs = draw_pairs(spots)
    routes = [r for r in json.loads(path.read_text()) if TIER not in r.get("tiers", [])]
    written, skipped = 0, dict.fromkeys(SETUP_AREAS, 0)
    for a, b in pairs:
        _, task_a, text_a, sea_a, xa, ya, _ = spots[a]
        line_b, task_b, text_b, sea_b, xb, yb, _ = spots[b]
        for (kind, tile), setups in aboard_starts(numbers, (xa, ya), skipped).items():
            written += 1
            route = {
                "id": f"sailing-sea-to-sea-{written:04d}",
                "name": f"{sea_a} (aboard a {kind}) → {sea_b}: {text_b} (sea charting)",
                "start": [tile[0], tile[1], 0],
                "target": [xb, yb, 0],
                "startName": f"{sea_a} sea charting task {task_a}, aboard a {kind}",
                "targetName": f"{sea_b} sea charting task {task_b}",
                "startSource": f"sea charting task {task_a} ({text_a}), nearest tile a {kind} fits",
                "targetSource": charting_source(commit, line_b, task_b, text_b),
                "allowTransports": True,
                "tiers": [TIER],
                "aboard": kind,
            }
            if len(setups) < len(SETUP_AREAS):
                route["profiles"] = setups
            routes.append(route)
    path.write_text(json.dumps(routes, indent=2, ensure_ascii=False) + "\n")
    print(
        f"{written} routes from {len(pairs)} pairs written to {path}; "
        f"setups with no boat that could be at the start: {skipped_note(skipped)}"
    )


if __name__ == "__main__":
    main()
