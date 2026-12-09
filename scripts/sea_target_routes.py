#!/usr/bin/env python3
"""Writes the canonical corpus's `sailing-sea` routes: one to every sea-charting spot on the sea.

Each sea-charting task's place that the plugin's sailing layer counts as sea (sailing/flags, area
code not 0) becomes a route's target. Starts cycle through a fixed set of land places, so routes
reach their boat by different walks, teleports and charters. Routes already tagged `sailing-sea` are
replaced; the rest of the corpus is kept as it is.

Usage:
  sea_target_routes.py CHARTING_TSV COLLISION_MAP_ZIP [ROUTES_JSON]

CHARTING_TSV is best-path's src/main/resources/com/bestpath/data/charting.tsv.
"""

import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

TIER = "sailing-sea"
CHARTING_TSV = "src/main/resources/com/bestpath/data/charting.tsv"
# The optional ROUTES_JSON argument's place in argv, and the corpus it defaults to
ROUTES_ARG = 3
ROUTES_JSON = "corpus/corpus/routes-v1.json"
# The low bits of a sailing layer number: the tile's area code, 0 off the sea
AREA_BITS = 7
# Land starts the routes cycle through: varied places, so each reaches a boat its own way
STARTS = [
    ("Lumbridge Swamp", (3230, 3155, 0)),
    ("South Falador Farm", (3038, 3294, 0)),
    ("Castle Wars", (2440, 3092, 0)),
    ("Feldip Hills", (2540, 2920, 0)),
    ("White Wolf Mountain", (2849, 3491, 0)),
    ("Kourend Castle", (1627, 3675, 0)),
    ("Shantay Pass", (3304, 3126, 0)),
    ("Fossil Island", (3740, 3805, 0)),
    ("Civitas illa Fortis Anvil", (1777, 3057, 0)),
    ("Shayzien", (1520, 3592, 0)),
]

type Tile = tuple[int, int]
type Place = tuple[int, int, str, str, int, int, int]


def sea_codes(zip_path: str) -> dict[Tile, int]:
    """Return each sea tile's area code from the sailing layer's flags, by (x, y)."""
    return {tile: number & AREA_BITS for tile, number in sea_numbers(zip_path).items()}


def sea_numbers(zip_path: str) -> dict[Tile, int]:
    """Return each sea tile's number in the sailing layer's flags, by (x, y).

    The number holds the area code, then the fits and wide bits for each boat kind.
    """
    with zipfile.ZipFile(zip_path) as z:
        data = z.read("sailing/flags")
    count, at = struct.unpack_from(">i", data, 0)[0], 4
    codes: dict[Tile, int] = {}
    for _ in range(count):
        rx, ry = struct.unpack_from(">HH", data, at)
        at += 4
        fmt = data[at]
        if fmt == 0:
            number = struct.unpack_from(">i", data, at + 1)[0]
            bits = data[at + 5 : at + 5 + 512]
            numbers = [number if bits[i >> 3] & (1 << (i & 7)) else 0 for i in range(4096)]
            at += 1 + 4 + 512
        elif fmt == 1:
            n = data[at + 1]
            palette = struct.unpack_from(f">{n}i", data, at + 2)
            places = data[at + 2 + 4 * n : at + 2 + 4 * n + 4096]
            numbers = [palette[p - 1] if p else 0 for p in places]
            at += 2 + 4 * n + 4096
        else:
            numbers = struct.unpack_from(">4096i", data, at + 1)
            at += 1 + 4 * 4096
        for i, number in enumerate(numbers):
            if number & AREA_BITS:
                codes[(rx * 64 + (i & 63), ry * 64 + (i >> 6))] = number
    return codes


def charting_places(tsv: str) -> Iterator[Place]:
    """Yield (line, task, text, sea, x, y, plane) for each charting task's place."""
    header = None
    for line_no, line in enumerate(Path(tsv).read_text().splitlines(), 1):
        if line.startswith(("#", "set\t")):
            continue
        cols = line.split("\t")
        if header is None:
            header = cols
            continue
        row = dict(zip(header, cols, strict=False))
        for place in row.get("places", "").split():
            x, y, plane = map(int, place.split(","))
            # A task names its sea, or the set of tasks (one per sea) it belongs to
            yield line_no, int(row["task"]), row["text"], row["sea"] or row["set"], x, y, plane


def by_task(places: Iterator[Place]) -> list[Place]:
    """Return the places in task order, then by x and y."""
    return sorted(places, key=lambda p: (p[1], p[4], p[5]))


def best_path_commit(tsv: str) -> str:
    """Return the short commit of the best-path checkout the charting table is read from."""
    git = ["git", "-C", str(Path(tsv).parent), "rev-parse", "--short=7", "HEAD"]
    return (
        subprocess.run(git, capture_output=True, text=True, check=False).stdout.strip() or "unknown"
    )


def charting_source(commit: str, line_no: int, task: int, text: str) -> str:
    """Return where a sea-charting place comes from, for a route's start or target source."""
    return f"best-path@{commit}:{CHARTING_TSV}:{line_no} (sea charting task {task}: {text})"


def routes_path(argv: Sequence[str]) -> Path:
    """Return the corpus the routes are written to: ROUTES_JSON if given, else the default."""
    return Path(argv[ROUTES_ARG] if len(argv) > ROUTES_ARG else ROUTES_JSON)


def main() -> None:
    """Replace the corpus's `sailing-sea` routes with one to each sea-charting spot at sea."""
    tsv, zip_path, path = sys.argv[1], sys.argv[2], routes_path(sys.argv)
    commit = best_path_commit(tsv)
    sea = sea_codes(zip_path)
    routes = [r for r in json.loads(path.read_text()) if TIER not in r.get("tiers", [])]
    added = 0
    for line_no, task, text, sea_name, x, y, plane in by_task(charting_places(tsv)):
        if plane != 0 or (x, y) not in sea:
            continue
        start_name, start = STARTS[added % len(STARTS)]
        added += 1
        routes.append(
            {
                "id": f"sailing-sea-{added:04d}",
                "name": f"{start_name} → {sea_name}: {text} (sea charting)",
                "start": list(start),
                "target": [x, y, plane],
                "startName": start_name,
                "targetName": f"{sea_name} sea charting task {task}",
                "startSource": "corpus start, reused for sea targets",
                "targetSource": charting_source(commit, line_no, task, text),
                "allowTransports": True,
                "tiers": [TIER],
            }
        )
    path.write_text(json.dumps(routes, indent=2, ensure_ascii=False) + "\n")
    print(f"{added} sea routes written to {path}")


if __name__ == "__main__":
    main()
