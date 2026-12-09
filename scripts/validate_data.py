#!/usr/bin/env python3
"""Deterministic data-validation checks for committed plugin data.

Inputs (all read-only):
- tracked plugin TSVs (the shortest-path submodule, or the checkout given
  with ``--plugin``), enumerated via
  ``git -C <plugin> ls-files src/main/resources`` — never a
  filesystem glob, so gitignored scratch can never leak into a check.
  The listing comes from the index but the content is read from the
  working tree, so a tracked file modified on disk is linted as modified
- curated league-region bboxes at src/test/resources/leagues_regions.tsv
- the committed collision-map.zip

Outputs: ``file:line`` findings on stdout, a ``Summary:`` trailer, and
an exit code that is nonzero only when a ran hard check produced
findings — advisory checks report but never move the exit code.

Run standalone::

    python3 scripts/validate_data.py [--plugin DIR] [check ...]

DIR is a plugin checkout or worktree whose tracked files are checked
instead of the submodule.
"""

import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from collision_zip import FLAG_COUNT, REGION_SIZE, CollisionMap
from verify_seasonal_regions import (
    classify_chunk,
    classify_tile,
    load_bboxes,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

TsvRows = list[tuple[int, list[str]]]
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PLUGIN = REPO / "shortest-path"
RESOURCES = "src/main/resources"
BBOX_TSV = REPO / "src" / "test" / "resources" / "leagues_regions.tsv"
DESTINATION_EXCEPTIONS = (
    REPO / "src" / "test" / "resources" / "destination_walkability_exceptions.tsv"
)
ANCHOR_EXCEPTIONS = REPO / "src" / "test" / "resources" / "transport_anchor_exceptions.tsv"
WALKABILITY_EXCEPTIONS = (
    REPO / "src" / "test" / "resources" / "transport_walkability_exceptions.tsv"
)
BBOX_EXCEPTIONS = REPO / "src" / "test" / "resources" / "seasonal_bbox_exceptions.tsv"
COLLISION_ZIP = PLUGIN / RESOURCES / "collision-map.zip"

GIT_TIMEOUT_SECONDS = 120
MAX_PLANES = 4  # a region blob decodes to 1 to MAX_PLANES planes of bits
MIN_ANCHOR_TOKENS = 2  # <menuOption> <menuTarget...> <objectID>
REGION_ROW_FIELDS = 2  # region id, region name
ANCHOR_EXCEPTION_FIELDS = 3  # tsv relpath, cell text, reason
COORD_RE = re.compile(r"^\d+ \d+ \d+$")
REGION_NAME_RE = re.compile(r"^\d+_\d+$")
BITS_PER_PLANE = REGION_SIZE * REGION_SIZE * FLAG_COUNT
# The committed map covers thousands of regions; a handful of entries
# means a truncated artifact, not a healthy map.
MIN_REGION_COUNT = 1000

# Canonical transport TSV column names — mirrors
# TransportRecord.Fields in the plugin's Java parser.  The loader maps
# columns by name, so an unknown header cell is silently dropped
# data, not an error — which is exactly what this check must catch.
TRANSPORT_FIELDS = frozenset(
    {
        "Origin",
        "Destination",
        "Skills",
        "Items",
        "Quests",
        "Duration",
        "Display info",
        "Consumable",
        "Wilderness level",
        "menuOption menuTarget objectID",
        "Varbits",
        "VarPlayers",
        "Region override",
    }
)

# Canonical destination TSV column names — mirrors DOCUMENTED_COLUMNS
# in DestinationDataLintTest.  The Java lint only covers a few
# hard-coded resources, so this lint applies the set to every
# committed destinations/ file; a typo'd column name is silently
# dropped by the loader otherwise.
DESTINATION_FIELDS = frozenset(
    {
        "Destination",
        "Info",
        "Skills",
        "Quests",
        "Varbits",
        "VarPlayers",
    }
)

# Files skipped entirely (git path basenames): generated family->id map
# resource, not a transport TSV — its familyName/displayItemId/
# memberItemIds/memberLabels columns are not transport columns and it
# carries no Origin/Destination endpoints.  Mirrors SKIP_FILES in the
# submodule's scripts/check_tsv.py.
SKIP_FILES = frozenset(
    {
        "teleport_restrictions.tsv",
    }
)

# League region enum names — mirrors the LeagueRegion enum in
# shortest-path/src/main/java/shortestpath/leagues/LeagueRegion.java.
# The plugin resolves `Region override` cells via
# LeagueRegion.valueOf and swallows IllegalArgumentException, so a
# typo'd cell silently becomes NEUTRAL (always-unlocked) — exact
# case-sensitive matching is the point of the check.
LEAGUE_REGIONS = frozenset(
    {
        "VARLAMORE",
        "KARAMJA",
        "ASGARNIA",
        "KANDARIN",
        "FREMENNIK",
        "KOUREND",
        "WILDERNESS",
        "MORYTANIA",
        "DESERT",
        "TIRANNWN",
        "MISTHALIN",
        "NEUTRAL",
    }
)

# Git exports these into hook environments (pre-push quarantine, worktree
# overrides). Inherited by our git subprocesses they redirect even
# `-C`-rooted calls at the hook's repository, silently emptying the
# committed-file listings every check enumerates.
_GIT_HOOK_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_HOOK_ENV_VARS}


def _git_ls_files(*pathspecs: str) -> list[str]:
    """Return the tracked submodule files matching the given pathspecs.

    The leaf's own subprocess seam — monkeypatched in tests.  Only
    tracked paths come back; an untracked or gitignored scratch TSV can
    never enter a check.  The paths are read from the working tree, so
    uncommitted edits to a tracked file are seen.
    """
    proc = subprocess.run(  # noqa: PLW1510 - the return code is checked below
        ["git", "-C", str(PLUGIN), "ls-files", *pathspecs],
        cwd=REPO,
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        sys.exit(
            f"git -C {PLUGIN} ls-files failed: " + (tail[-1] if tail else f"exit {proc.returncode}")
        )
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _parse_tsv(path: Path) -> tuple[list[str] | None, int, TsvRows]:
    """Parse a plugin TSV into (headers, header_lineno, rows).

    The first non-blank line is the header — ``#``-prefixed by
    convention.  Later ``#`` lines and blank lines are comments.
    Data rows come back as (lineno, fields) pairs.  Trailing-empty
    handling differs by loader — the transport parser splits with
    ``-1`` and keeps them, the destinations loader splits without
    ``-1`` and drops them, and Python's ``str.split`` keeps them —
    but the checks below only index the columns they assert on, so
    the difference is immaterial here.
    """
    headers: list[str] | None = None
    header_lineno = 0
    rows: TsvRows = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        if headers is None:
            headers = line.lstrip("#").strip().split("\t")
            header_lineno = lineno
            continue
        if line.startswith("#"):
            continue
        rows.append((lineno, line.split("\t")))
    return headers, header_lineno, rows


def check_tsv_structure() -> list[str]:
    """Run the format lint over committed transports/ + destinations/ TSVs.

    Asserts per file: header cells drawn from the canonical
    TransportRecord.Fields set (transports) or the documented
    destination columns (destinations); every data row reaching its
    file's coordinate columns; every non-empty Origin/Destination
    cell in ``x y z`` form; and permutation rows present on both
    sides or neither — a one-sided set is dead data the loader never
    turns into an edge.  Transport files carrying a
    ``menuOption menuTarget objectID`` column additionally get the
    anchor-cell shape lint: every non-empty cell must parse as
    ``<menuOption> <menuTarget...> <objectID>`` — the same grammar
    the transportAnchorDrift detector's parseAnchor applies — with
    the committed no-id menu-text cells carried in the curated
    exceptions file.
    """
    findings = []
    anchor_exceptions = _load_anchor_exceptions(ANCHOR_EXCEPTIONS)
    rels = _git_ls_files(f"{RESOURCES}/transports", f"{RESOURCES}/destinations")
    for rel in sorted(
        r for r in rels if r.endswith(".tsv") and r.rsplit("/", 1)[-1] not in SKIP_FILES
    ):
        headers, hln, rows = _parse_tsv(PLUGIN / rel)
        if headers is None:
            findings.append(f"{rel}:1: no header line")
            continue
        if rel.startswith(f"{RESOURCES}/transports/"):
            canonical = TRANSPORT_FIELDS
        elif rel.startswith(f"{RESOURCES}/destinations/"):
            canonical = DESTINATION_FIELDS
        else:
            canonical = None
        if canonical is not None:
            findings.extend(
                f"{rel}:{hln}: unknown header cell {cell!r}"
                for cell in headers
                if cell not in canonical
            )
        if "Destination" not in headers:
            findings.append(f"{rel}:{hln}: missing Destination column")
            continue
        di = headers.index("Destination")
        oi = headers.index("Origin") if "Origin" in headers else -1
        # A row that stops short of a coordinate column parses to a
        # permutation marker or an undefined endpoint — silent loader
        # degradation rather than the intended transport.
        required = max(oi, di) + 1
        perm_origins = 0
        perm_destinations = 0
        for lineno, fields in rows:
            if len(fields) < required:
                findings.append(
                    f"{rel}:{lineno}: row has {len(fields)} fields, "
                    f"needs {required} to cover coordinate columns"
                )
                continue
            origin = fields[oi].strip() if oi >= 0 else ""
            destination = fields[di].strip()
            for label, cell in (("Origin", origin), ("Destination", destination)):
                if cell and not COORD_RE.match(cell):
                    findings.append(f"{rel}:{lineno}: malformed {label} coordinate {cell!r}")
            if oi >= 0:
                if origin and not destination:
                    perm_origins += 1
                elif destination and not origin:
                    perm_destinations += 1
        # A concrete-Origin/blank-Destination row is a permutation
        # anchor that only emits edges when paired with a
        # blank-Origin/concrete-Destination row in the same file (and
        # vice versa) — a one-sided set is dead anchor data.  Files
        # without an Origin column are usable-anywhere teleport lists
        # by design, so the pair rule does not apply to them.
        if oi >= 0 and (perm_origins > 0) != (perm_destinations > 0):
            findings.append(
                f"{rel}:{hln}: one-sided permutation set "
                f"({perm_origins} origin rows, "
                f"{perm_destinations} destination rows)"
            )
        # Anchor-cell shape — mirrors parseAnchor in the drift
        # detector: a non-empty cell must split into >=2 whitespace
        # tokens with an all-digit trailing token (the object id).
        # Empty cells are legitimate no-anchor rows; the committed
        # no-id menu-text cells are curated in the exceptions file.
        ai = (
            headers.index("menuOption menuTarget objectID")
            if "menuOption menuTarget objectID" in headers
            else -1
        )
        if ai >= 0:
            for lineno, fields in rows:
                if ai >= len(fields):
                    continue
                cell = fields[ai].strip()
                if not cell or (rel, cell) in anchor_exceptions:
                    continue
                tokens = cell.split()
                if len(tokens) < MIN_ANCHOR_TOKENS or not tokens[-1].isdigit():
                    findings.append(
                        f"{rel}:{lineno}: anchor cell {cell!r} has no trailing object id"
                    )
    return findings


def check_collision_zip() -> list[str]:
    """Apply structural heuristics to the committed collision-map.zip.

    Every entry outside a folder must be ``<int>_<int>`` — the plugin's
    loader ``Integer.parseInt``s both halves, so a stray entry would
    crash map loading outright.  Entries in a folder (``sea/``,
    ``sailing/``) are layers, which the loader keeps by name.  Each
    blob must decode to 1-4 planes worth of bits (blobs are trimmed
    BitSet streams, so any byte length in that range is legal) and
    carry at least one set bit.  The region
    count itself must be plausibly non-trivial — a handful of entries
    means a truncated artifact.
    """
    findings = []
    if not COLLISION_ZIP.exists():
        return [f"{COLLISION_ZIP}: collision-map.zip missing"]
    with zipfile.ZipFile(COLLISION_ZIP) as z:
        names = [name for name in z.namelist() if "/" not in name]
        for name in names:
            if not REGION_NAME_RE.match(name):
                findings.append(f"collision-map.zip: entry {name!r} does not match <int>_<int>")
                continue
            data = z.read(name)
            planes = (len(data) * 8 + BITS_PER_PLANE - 1) // BITS_PER_PLANE
            if not 1 <= planes <= MAX_PLANES:
                findings.append(
                    f"collision-map.zip:{name}: blob yields {planes} planes ({len(data)} bytes)"
                )
            elif not any(data):
                findings.append(f"collision-map.zip:{name}: blob has no set bits")
    if len(names) < MIN_REGION_COUNT:
        findings.append(f"collision-map.zip: only {len(names)} region entries — truncated artifact")
    return findings


def _concrete(cell: str) -> bool:
    return COORD_RE.match(cell) is not None


def _walkable_neighbour(cmap: CollisionMap, x: int, y: int, z: int) -> bool:
    return any(cmap.walkable(x + dx, y + dy, z) for dx, dy in ((0, 1), (0, -1), (1, 0), (-1, 0)))


def _load_collision_map() -> tuple[CollisionMap | None, list[str]]:
    """Return the CollisionMap for the committed zip, or a finding naming why not.

    Returns ``(cmap, findings)`` — exactly one element is meaningful:
    a usable reader with no findings, or no reader and a fail-closed
    diagnostic in the same ``file:line`` style as the other checks.  A missing or corrupt zip
    must degrade to a finding, not a traceback mid-check.
    """
    if not COLLISION_ZIP.exists():
        return None, [f"{COLLISION_ZIP}: collision-map.zip missing"]
    try:
        return CollisionMap(COLLISION_ZIP), []
    except (OSError, zipfile.BadZipFile) as exc:
        return None, [f"{COLLISION_ZIP}: unreadable collision-map.zip ({exc})"]


def check_walkability() -> list[str]:
    """Check that transport endpoints must be live in the plugin's pathing model.

    The plugin does not require an endpoint tile to be walkable —
    transport origins are frequently the object tile itself and the
    pathfinder reaches them from a walkable neighbour (the documented
    blocked-adjacent mechanic, e.g. fairy rings), or lands on them via
    another transport's destination (stepping-stone chains), or sits
    in instanced content the committed map never covers.  The dead
    cases this check exists to catch are therefore:

    - an Origin that is flagless, has no walkable 4-neighbour, and is
      no row's Destination (nothing can deliver the player to it)
    - a Destination that is flagless, has no walkable 4-neighbour, and
      is no row's Origin (the player is stranded on arrival)

    Endpoints in regions absent from the zip are skipped — instanced
    interiors are outside the committed map's coverage, not findings.
    Files without an Origin column are usable-anywhere teleport lists;
    their destinations are reachable and re-usable by construction.
    """
    cmap, load_findings = _load_collision_map()
    if cmap is None:
        return load_findings
    exceptions = _load_exceptions(WALKABILITY_EXCEPTIONS)
    rels = _git_ls_files(f"{RESOURCES}/transports")
    origins: set[tuple[int, ...]] = set()
    destinations: set[tuple[int, ...]] = set()
    parsed: list[tuple[str, int, list[str], list[str]]] = []  # (rel, lineno, headers, fields)
    for rel in sorted(r for r in rels if r.endswith(".tsv")):
        headers, _, rows = _parse_tsv(PLUGIN / rel)
        if headers is None:
            continue
        for lineno, fields in rows:
            parsed.append((rel, lineno, headers, fields))
            for col in ("Origin", "Destination"):
                if col not in headers:
                    continue
                idx = headers.index(col)
                if idx >= len(fields):
                    continue
                cell = fields[idx].strip()
                if _concrete(cell):
                    coord = tuple(int(p) for p in cell.split())
                    (origins if col == "Origin" else destinations).add(coord)

    findings = []
    for rel, lineno, headers, fields in parsed:
        has_origin = "Origin" in headers
        for label, other in (("Origin", destinations), ("Destination", origins)):
            if label not in headers:
                continue
            idx = headers.index(label)
            if idx >= len(fields):
                continue
            cell = fields[idx].strip()
            if not _concrete(cell):
                continue
            if label == "Destination" and not has_origin:
                continue  # usable-anywhere teleport list
            x, y, z = (int(p) for p in cell.split())
            if (x // REGION_SIZE, y // REGION_SIZE) not in cmap.regions:
                continue  # instanced content — outside committed coverage
            if (x, y, z) in exceptions:
                continue  # curated known-unreachable transport tile
            if cmap.walkable(x, y, z) or _walkable_neighbour(cmap, x, y, z) or (x, y, z) in other:
                continue
            findings.append(
                f"{rel}:{lineno}: {label.lower()} {cell} is unreachable in the collision map"
            )
    return findings


def check_bbox() -> list[str]:
    """Check that seasonal transport endpoints must classify to a league region.

    LeagueRegionChecker packs a tile to its chunk region id and
    defaults unmapped chunks to NEUTRAL — which is always unlocked, so
    a seasonal row landing outside every curated bbox silently works
    for everyone.  Every concrete Origin/Destination tile in
    seasonal_transports.tsv must classify through the curated bboxes
    or carry an explicit ``Region override``.
    """
    bboxes = load_bboxes(BBOX_TSV)
    exceptions = _load_exceptions(BBOX_EXCEPTIONS)
    findings = []
    rels = _git_ls_files(f"{RESOURCES}/transports/seasonal_transports.tsv")
    for rel in rels:
        headers, _, rows = _parse_tsv(PLUGIN / rel)
        if headers is None:
            continue
        ri = headers.index("Region override") if "Region override" in headers else -1
        for lineno, fields in rows:
            override = fields[ri].strip() if 0 <= ri < len(fields) else ""
            for label in ("Origin", "Destination"):
                if label not in headers:
                    continue
                idx = headers.index(label)
                if idx >= len(fields):
                    continue
                cell = fields[idx].strip()
                if not _concrete(cell):
                    continue
                x, y, z = (int(p) for p in cell.split())
                if (x, y, z) in exceptions:
                    continue  # curated known-NEUTRAL seasonal tile
                region = classify_tile(x, y, bboxes)
                if region == "NEUTRAL" and not override:
                    findings.append(
                        f"{rel}:{lineno}: {label} {cell} classifies NEUTRAL (no Region override)"
                    )
    return findings


def check_regions() -> list[str]:
    """Check that the generated leagues/regions.tsv agrees with the zip and bboxes.

    LeagueRegionChecker resolves a region id to NEUTRAL when it is
    absent from the generated file — so a zip surface region that the
    curated classifier says belongs to a league but is missing from
    the file is silently NEUTRAL (the authoring bug this phase
    exists to catch), and a generated row that disagrees with the
    classifier is a stale artifact.
    """
    bboxes = load_bboxes(BBOX_TSV)
    findings = []
    generated: dict[int, str] = {}
    rels = _git_ls_files(f"{RESOURCES}/leagues/regions.tsv")
    if not rels:
        findings.append(f"{RESOURCES}/leagues/regions.tsv: not committed")
    for rel in rels:
        for lineno, line in enumerate((PLUGIN / rel).read_text().splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) != REGION_ROW_FIELDS:
                findings.append(f"{rel}:{lineno}: malformed region row {s!r}")
                continue
            try:
                generated[int(parts[0])] = parts[1]
            except ValueError:
                findings.append(f"{rel}:{lineno}: malformed region id {parts[0]!r}")
    if not COLLISION_ZIP.exists():
        findings.append(f"{COLLISION_ZIP}: collision-map.zip missing")
        return findings
    with zipfile.ZipFile(COLLISION_ZIP) as z:
        for name in z.namelist():
            if not REGION_NAME_RE.match(name):
                continue  # reported by the collision-zip check
            rx, ry = (int(p) for p in name.split("_"))
            rid = (rx << 8) | ry
            expected = classify_chunk(rx, ry, bboxes)
            if expected != "NEUTRAL" and rid not in generated:
                findings.append(
                    f"leagues/regions.tsv: zip region id {rid} "
                    f"({rx}_{ry}) absent — classifier expects "
                    f"{expected}"
                )
    for rid, region in generated.items():
        expected = classify_chunk(rid >> 8, rid & 0xFF, bboxes)
        if region != expected:
            findings.append(
                f"leagues/regions.tsv: region id {rid} is {region} "
                f"but classifier expects {expected}"
            )
    return findings


def _load_exceptions(path: Path) -> set[tuple[int, ...]]:
    """Return the curated (x, y, z) suppression set for the destinations check.

    Rows are ``X Y Z<TAB>reason``; ``#`` and blank lines are comments.
    A malformed row fails closed — a suppression that might be a typo
    must never silently apply.
    """
    tiles: set[tuple[int, ...]] = set()
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        sys.exit(f"cannot read {path}: {exc.strerror or exc}")
    for lineno, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cell, _, reason = s.partition("\t")
        if not COORD_RE.match(cell.strip()) or not reason.strip():
            sys.exit(f"{path}:{lineno}: malformed exception row {s!r}")
        tiles.add(tuple(int(p) for p in cell.split()))
    return tiles


def _load_anchor_exceptions(path: Path) -> set[tuple[str, str]]:
    """Return the curated (rel, cell) suppression set for the anchor-cell lint.

    Rows are ``<tsv relpath><TAB><cell text><TAB>reason``; ``#`` and
    blank lines are comments.  The key is the file plus the exact
    cell text — tighter than a coordinate key, so a *different*
    malformed cell on the same row still flags.  A malformed row
    fails closed — a suppression that might be a typo must never
    silently apply.
    """
    cells: set[tuple[str, str]] = set()
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        sys.exit(f"cannot read {path}: {exc.strerror or exc}")
    for lineno, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) != ANCHOR_EXCEPTION_FIELDS or not all(p.strip() for p in parts):
            sys.exit(f"{path}:{lineno}: malformed anchor exception row {s!r}")
        cells.add((parts[0].strip(), parts[1].strip()))
    return cells


def check_region_override() -> list[str]:
    """Check that every `Region override` cell is a LeagueRegion enum name.

    TransportBuilder resolves the cell via ``LeagueRegion.valueOf``
    and swallows ``IllegalArgumentException`` — a typo'd override
    silently drops to NEUTRAL, which is always-unlocked in league
    mode.  Files without the column are skipped; empty cells mean
    "classify by bbox" and are legitimate.
    """
    findings = []
    rels = _git_ls_files(f"{RESOURCES}/transports")
    for rel in sorted(r for r in rels if r.endswith(".tsv")):
        headers, _, rows = _parse_tsv(PLUGIN / rel)
        if headers is None or "Region override" not in headers:
            continue
        ri = headers.index("Region override")
        for lineno, fields in rows:
            if ri >= len(fields):
                continue
            cell = fields[ri].strip()
            if cell and cell not in LEAGUE_REGIONS:
                findings.append(
                    f"{rel}:{lineno}: Region override {cell!r} is not a LeagueRegion enum name"
                )
    return findings


def check_destinations() -> list[str]:
    """Report destination TSV targets that are blocked on the committed zip (advisory).

    Flags every committed destinations/**/*.tsv row whose Destination
    tile has no cardinal movement flags — the drift surface for moved
    or deleted content — minus the curated exceptions list.  Advisory
    by design: by-design unreachable tiles (NPC-serviced banks,
    adjacent-interaction objects) are legitimate, so findings triage
    into the exceptions file rather than gating.
    """
    cmap, load_findings = _load_collision_map()
    if cmap is None:
        return load_findings
    exceptions = _load_exceptions(DESTINATION_EXCEPTIONS)
    findings = []
    rels = _git_ls_files(f"{RESOURCES}/destinations")
    for rel in sorted(r for r in rels if r.endswith(".tsv")):
        headers, hln, rows = _parse_tsv(PLUGIN / rel)
        if headers is None:
            continue
        if "Destination" not in headers:
            findings.append(f"{rel}:{hln}: missing Destination column")
            continue
        di = headers.index("Destination")
        ii = headers.index("Info") if "Info" in headers else -1
        for lineno, fields in rows:
            if di >= len(fields):
                continue
            cell = fields[di].strip()
            if not _concrete(cell):
                continue
            x, y, z = (int(p) for p in cell.split())
            if (x, y, z) in exceptions or not cmap.is_blocked(x, y, z):
                continue
            info = fields[ii].strip() if 0 <= ii < len(fields) else ""
            findings.append(f"{rel}:{lineno}: {cell} {info}".rstrip())
    return findings


# name -> check function returning a list of finding strings.
CHECKS: dict[str, Callable[[], list[str]]] = {
    "tsv-structure": check_tsv_structure,
    "collision-zip": check_collision_zip,
    "walkability": check_walkability,
    "bbox": check_bbox,
    "regions": check_regions,
    "destinations": check_destinations,
    "region-override": check_region_override,
}

# Checks whose findings are reported but never move the exit code.
ADVISORY_CHECKS = frozenset({"destinations"})

# Section titles for advisory check output.
SECTION_TITLES = {"destinations": "Destination walkability"}


def _take_plugin_option(args: list[str]) -> tuple[list[str], str | None]:
    """Return `args` without `--plugin DIR` / `--plugin=DIR`, and the DIR or None."""
    rest: list[str] = []
    plugin: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--plugin":
            if i + 1 >= len(args):
                sys.exit("--plugin needs an existing plugin directory: no value given")
            plugin = args[i + 1]
            i += 2
            continue
        if arg.startswith("--plugin="):
            plugin = arg[len("--plugin=") :]
            i += 1
            continue
        rest.append(arg)
        i += 1
    return rest, plugin


def main(argv: Sequence[str] | None = None) -> int:
    """Run the named checks (all by default) and return the exit status."""
    global PLUGIN, COLLISION_ZIP  # noqa: PLW0603 - the check functions read these module paths
    args = list(sys.argv[1:] if argv is None else argv)
    args, plugin = _take_plugin_option(args)
    if plugin is not None:
        resolved = Path(plugin).resolve()
        if not plugin or not resolved.is_dir():
            sys.exit(f"--plugin needs an existing plugin directory: {plugin}")
        PLUGIN = resolved
        COLLISION_ZIP = PLUGIN / RESOURCES / "collision-map.zip"
    names = args or list(CHECKS)
    unknown = [n for n in names if n not in CHECKS]
    if unknown:
        sys.exit(f"unknown check {unknown[0]!r} — valid checks: " + ", ".join(CHECKS))
    total = 0
    hard_fail = False
    for name in names:
        findings = CHECKS[name]()
        total += len(findings)
        if name in ADVISORY_CHECKS:
            title = SECTION_TITLES.get(name, name)
            print(f"=== {title} ({len(findings)} findings) ===")
            for finding in findings:
                print(f"  {finding}")
        else:
            for finding in findings:
                print(f"FAIL {finding}")
            if findings:
                hard_fail = True
    print(f"Summary: {total} findings across {len(names)} checks")
    return 1 if hard_fail else 0


if __name__ == "__main__":
    sys.exit(main())
