#!/usr/bin/env python3
"""Writes the canonical corpus's `sailing-aboard` routes: the `sailing-sea` routes reversed.

For each sea-charting spot the `sailing-sea` routes sail to, a route starts there aboard a boat and
goes to the land place that route started from. Each account setup starts aboard the smallest of its
boats that could be there: one whose hull fits on a tile near the spot (the sailing layer's fits bit
for its kind) and that has the part the water needs. A setup with no such boat gets no route there,
as its player couldn't be there.

The parts each setup has are the best its Sailing and Construction levels build (CanonicalAccounts,
and AccountPathfinderConfig.PART_LEVELS). A raft takes no part for fetid or crystal-flecked water:
it has no room for an inoculation station and no keel. It can carry the eternal brazier, for icy
water.

Routes already tagged `sailing-aboard` are replaced; the rest of the corpus is kept as it is.

Usage:
  aboard_start_routes.py CHARTING_TSV COLLISION_MAP_ZIP [ROUTES_JSON]
"""

import json
import math
import sys

from sea_target_routes import (
    AREA_BITS,
    STARTS,
    Tile,
    best_path_commit,
    by_task,
    charting_places,
    charting_source,
    routes_path,
    sea_numbers,
)

TIER = "sailing-aboard"
# Area codes in the sailing layer: 1 open water, then 2 + each SeaArea's ordinal
OPEN, TEMPOR_TANTRUM, FETID, CRYSTALLINE, KELP, NORTHERN = 1, 2, 3, 4, 5, 6
KINDS = ["raft", "skiff", "sloop"]
FITS_SHIFT = 3
# The restricted areas each setup's parts let its boats enter
SETUP_AREAS = {
    "early": {TEMPOR_TANTRUM, FETID},
    "mid": {TEMPOR_TANTRUM, FETID, CRYSTALLINE, KELP},
    "end": {TEMPOR_TANTRUM, FETID, CRYSTALLINE, KELP, NORTHERN},
    "maxed": {TEMPOR_TANTRUM, FETID, CRYSTALLINE, KELP, NORTHERN},
}
# The restricted areas a raft can never take a part for
NO_RAFT_PART = {FETID, CRYSTALLINE}
# How far from the spot a boat's tile may be, in tiles
REACH = 8


def can_enter(kind: str, setup: str, area: int) -> bool:
    """Return whether the setup's boat of this kind may be in water of this area code."""
    if area == OPEN:
        return True
    return area in SETUP_AREAS[setup] and not (kind == "raft" and area in NO_RAFT_PART)


def start_tile(numbers: dict[Tile, int], kind: str, setup: str, spot: Tile) -> Tile | None:
    """Return the tile nearest spot that the setup's boat of this kind could be on, or None."""
    best = None
    for dx in range(-REACH, REACH + 1):
        for dy in range(-REACH, REACH + 1):
            tile = (spot[0] + dx, spot[1] + dy)
            n = numbers.get(tile, 0)
            fits = n & (1 << (FITS_SHIFT + KINDS.index(kind)))
            if not fits or not can_enter(kind, setup, n & AREA_BITS):
                continue
            d = math.hypot(dx, dy)
            if d <= REACH and (best is None or d < best[0]):
                best = (d, tile)
    return None if best is None else best[1]


def aboard_starts(
    numbers: dict[Tile, int], spot: Tile, skipped: dict[str, int]
) -> dict[tuple[str, Tile], list[str]]:
    """Return the setups by the boat and tile each starts on at spot; setups alike share one.

    Each setup starts aboard its smallest boat that could be there. One with none is counted in
    skipped.
    """
    starts = {}
    for setup in SETUP_AREAS:
        for kind in KINDS:
            tile = start_tile(numbers, kind, setup, spot)
            if tile is not None:
                starts.setdefault((kind, tile), []).append(setup)
                break
        else:
            skipped[setup] += 1
    return starts


def skipped_note(skipped: dict[str, int]) -> str:
    """Return how many spots each setup had no boat for."""
    return ", ".join(f"{setup} {n}" for setup, n in skipped.items())


def main() -> None:
    """Replace the corpus's `sailing-aboard` routes with one from each sea-charting spot at sea."""
    tsv, zip_path, path = sys.argv[1], sys.argv[2], routes_path(sys.argv)
    commit = best_path_commit(tsv)
    numbers = sea_numbers(zip_path)
    routes = [r for r in json.loads(path.read_text()) if TIER not in r.get("tiers", [])]
    spots, written, skipped = 0, 0, dict.fromkeys(SETUP_AREAS, 0)
    for line_no, task, text, sea_name, x, y, plane in by_task(charting_places(tsv)):
        if plane != 0 or not numbers.get((x, y), 0) & AREA_BITS:
            continue
        # The land place the sailing-sea route to this spot starts from
        land_name, land = STARTS[spots % len(STARTS)]
        spots += 1
        for (kind, tile), setups in aboard_starts(numbers, (x, y), skipped).items():
            written += 1
            source = charting_source(commit, line_no, task, text)
            route = {
                "id": f"sailing-aboard-{written:04d}",
                "name": f"{sea_name} (aboard a {kind}) → {land_name}: from {text} (sea charting)",
                "start": [tile[0], tile[1], 0],
                "target": list(land),
                "startName": f"{sea_name} sea charting task {task}, aboard a {kind}",
                "targetName": land_name,
                "startSource": f"{source}, nearest tile a {kind} fits",
                "targetSource": "corpus start, reused as the sailing-sea route's start",
                "allowTransports": True,
                "tiers": [TIER],
                "aboard": kind,
            }
            if len(setups) < len(SETUP_AREAS):
                route["profiles"] = setups
            routes.append(route)
    path.write_text(json.dumps(routes, indent=2, ensure_ascii=False) + "\n")
    print(
        f"{written} routes from {spots} spots written to {path}; "
        f"setups with no boat that could be there: {skipped_note(skipped)}"
    )


if __name__ == "__main__":
    main()
