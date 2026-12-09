"""Tests for ``scripts/validate_data.py`` and ``scripts/collision_zip.py``.

The leaf is loaded through importlib, once per test: ``main`` rebinds the
module-level ``PLUGIN`` and ``COLLISION_ZIP``, so every test needs its own
copy.  Fixtures build mini TSV trees and collision zips
under ``tmp_path``; ``vd._git_ls_files`` (the leaf's own seam) and the
module path constants are monkeypatched — no test touches the real
submodule, git, or the committed zip.
"""

import importlib.util
import re
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import collision_zip
import rebuild_bank_tsv

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from types import ModuleType

    from conftest import GitRepo

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load_vd() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_data", SCRIPTS / "validate_data.py")
    assert spec is not None
    assert spec.loader is not None
    vd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vd)
    return vd


def _write_tsv(root: Path, rel: str, header_cells: list[str], rows: list[str]) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# " + "\t".join(header_cells) + "\n" + "\n".join(rows) + "\n")
    return rel


def _mini_zip(path: Path, entries: dict[str, Iterable[tuple[int, int, int, int]]]) -> Path:
    """Build a collision zip.

    ``entries`` maps ``"rx_ry"`` to an iterable of ``(lx, ly, plane, flag)``
    bits to set.
    """
    with zipfile.ZipFile(path, "w") as z:
        for name, bits in entries.items():
            # one plane's worth of bits
            data = bytearray(64 * 64 * collision_zip.FLAG_COUNT // 8)
            for lx, ly, plane, flag in bits:
                idx = ((plane * 64 * 64) + (ly * 64) + lx) * collision_zip.FLAG_COUNT + flag
                data[idx >> 3] |= 1 << (idx & 7)
            z.writestr(name, bytes(data))
    return path


# ---------- collision_zip shared reader ----------


def test_collision_zip_round_trip(tmp_path: Path) -> None:
    # Region (30,40): set N flag at (2,3,p0) and E flag at (5,3,p0).
    zp = _mini_zip(
        tmp_path / "collision-map.zip",
        {"30_40": [(2, 3, 0, collision_zip.FLAG_N), (5, 3, 0, collision_zip.FLAG_E)]},
    )
    cmap = collision_zip.CollisionMap(zp)
    wx, wy = 30 * 64 + 2, 40 * 64 + 3
    assert cmap.n(wx, wy, 0)
    assert not cmap.e(wx, wy, 0)
    # s() reads the northern flag of the tile below; w() the eastern
    # flag of the tile to the left.
    assert cmap.s(wx, wy + 1, 0)
    assert not cmap.s(wx, wy, 0)
    assert cmap.w(30 * 64 + 6, wy, 0)
    assert not cmap.w(30 * 64 + 5, wy, 0)
    assert cmap.walkable(wx, wy, 0)
    assert not cmap.is_blocked(wx, wy, 0)
    assert cmap.is_blocked(wx + 10, wy + 10, 0)
    # A plane with no data is blocked, not an error.
    assert cmap.is_blocked(wx, wy, 3)


def test_rebuild_uses_shared_reader() -> None:
    assert rebuild_bank_tsv.CollisionMap is collision_zip.CollisionMap
    # The rebuild keeps no diverging copy of the reader's constants.
    for name in ("FLAG_N", "FLAG_E", "REGION_SIZE"):
        shared = getattr(collision_zip, name)
        assert getattr(rebuild_bank_tsv, name, shared) == shared


# ---------- collision-zip structural check ----------


def _patch_leaf(
    vd: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    plugin: Path,
    *,
    ls_files: Sequence[str] = (),
    zip_path: Path | None = None,
) -> None:
    monkeypatch.setattr(vd, "PLUGIN", plugin)
    monkeypatch.setattr(vd, "_git_ls_files", lambda *_ps: list(ls_files))
    if zip_path is not None:
        monkeypatch.setattr(vd, "COLLISION_ZIP", zip_path)


def test_collision_zip_structure_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    zp = _mini_zip(
        tmp_path / "collision-map.zip",
        {"30_40": [(2, 3, 0, 0)], "not_a_region": [], "31_40": [(1, 1, 0, 0)]},
    )
    _patch_leaf(vd, monkeypatch, tmp_path / "sp", zip_path=zp)
    findings = vd.CHECKS["collision-zip"]()
    # The non-<int>_<int> entry is a finding; the conforming entries
    # are not — but the tiny region count is itself suspicious.
    assert any("not_a_region" in f for f in findings)
    assert any(
        "truncat" in f.lower() or ("region" in f.lower() and "entries" in f) for f in findings
    )


def test_collision_zip_structure_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(2, 3, 0, 0)]})
    _patch_leaf(vd, monkeypatch, tmp_path / "sp", zip_path=zp)
    monkeypatch.setattr(vd, "MIN_REGION_COUNT", 1)
    findings = vd.CHECKS["collision-zip"]()
    assert findings == []


def test_collision_zip_structure_committed_zip_passes() -> None:
    # The real committed zip is the healthy-data case: conforming
    # names, plausible count, plane counts in range.
    vd = load_vd()
    findings = vd.CHECKS["collision-zip"]()
    assert findings == []


def test_collision_zip_bad_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    zp = tmp_path / "collision-map.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("30_40", bytes(5000))  # yields 5+ planes
        z.writestr("31_40", b"")  # empty blob
    _patch_leaf(vd, monkeypatch, tmp_path / "sp", zip_path=zp)
    findings = vd.CHECKS["collision-zip"]()
    assert any("30_40" in f for f in findings)
    assert any("31_40" in f for f in findings)


# ---------- walkability check ----------


def test_walkability_flags_blocked_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1921 2561 0\t1950 2570 0\tOpen Door 1", "1922 2561 0\t1921 2561 0\tOpen Door 2"],
    )
    # Only (1,1) and (2,1) of region (30,40) are walkable: world tiles
    # (1921,2561) and (1922,2561).  The destination (1950,2570) has no
    # flags and no walkable neighbour.
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0), (2, 1, 0, 0)]})
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    findings = vd.CHECKS["walkability"]()
    assert findings
    assert any(f.startswith(f"{rel}:2") and "1950 2570 0" in f for f in findings)
    # The walkable endpoints are not findings.
    assert not any("1921 2561 0" in f or "1922 2561 0" in f for f in findings)


def test_walkability_origin_adjacent_interaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    # Origin (1950,2570) is flagless but sits next to walkable
    # (1921,2561)-style tile (3,1) — the plugin's blocked-adjacent
    # interaction, not a dead endpoint.
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1924 2561 0\t1921 2561 0\tUse Object 1"],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(3, 1, 0, 0), (1, 1, 0, 0)]})
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    # (1924,2561) = local (4,1): flagless but adjacent to walkable (3,1).
    assert vd.CHECKS["walkability"]() == []


def test_walkability_skips_absent_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["5000 5000 0\t5001 5000 0\tUse Object 1"],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    # Region (78,78) is absent from the zip — instanced content the
    # committed map does not cover; not a finding.
    assert vd.CHECKS["walkability"]() == []


# ---------- bbox check ----------


def _bbox_file(path: Path, rows: Sequence[Sequence[object]]) -> None:
    path.write_text(
        "# curated league region bboxes\n" + "\n".join("\t".join(map(str, r)) for r in rows) + "\n"
    )


def _seasonal_fixture(plugin: Path, rows: list[str]) -> str:
    return _write_tsv(
        plugin,
        "src/main/resources/transports/seasonal_transports.tsv",
        [
            "Destination",
            "menuOption menuTarget objectID",
            "Skills",
            "Items",
            "Quests",
            "Duration",
            "Display info",
            "Consumable",
            "Wilderness level",
            "Varbits",
            "VarPlayers",
            "Region override",
        ],
        rows,
    )


def test_bbox_flags_silent_neutral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    bboxes = tmp_path / "leagues_regions.tsv"
    # One KANDARIN bbox covering chunk (0,0) only — tiles at
    # (100,100) classify NEUTRAL.
    _bbox_file(bboxes, [("KANDARIN", 0, 63, 0, 63)])
    rel = _seasonal_fixture(
        plugin,
        [
            "100 100 0\t\t\t\t\t4\tEvil Eye: somewhere\tF\t60\t\t\t",
            "30 30 0\t\t\t\t\t4\tEvil Eye: covered\tF\t60\t\t\t",
            "100 100 0\t\t\t\t\t4\tEvil Eye: overridden\tF\t60\t\t\tMORYTANIA",
        ],
    )
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    findings = vd.CHECKS["bbox"]()
    # Row 2 lands NEUTRAL with no override -> finding naming the row.
    assert any(f.startswith(f"{rel}:2") and "NEUTRAL" in f for f in findings)
    # Row 3 classifies KANDARIN; row 4 carries an override.
    assert not any(f.startswith(f"{rel}:3") for f in findings)
    assert not any(f.startswith(f"{rel}:4") for f in findings)


def test_bbox_flags_neutral_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    bboxes = tmp_path / "leagues_regions.tsv"
    _bbox_file(bboxes, [("KANDARIN", 0, 63, 0, 63)])
    # A seasonal file with an Origin column gets both endpoints
    # classified.
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/seasonal_transports.tsv",
        ["Origin", "Destination", "Region override"],
        ["100 100 0\t30 30 0\t"],
    )
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    findings = vd.CHECKS["bbox"]()
    assert any(f.startswith(f"{rel}:2") and "Origin" in f for f in findings)


# ---------- regions consistency check ----------


def _regions_file(path: Path, rows: Sequence[tuple[int, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# regionId\tLeagueRegion\n" + "\n".join(f"{rid}\t{reg}" for rid, reg in rows) + "\n"
    )


def test_regions_consistency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    bboxes = tmp_path / "leagues_regions.tsv"
    # Chunk (30,40) fully inside the KANDARIN bbox; chunk (31,40)
    # outside every bbox -> NEUTRAL expectation.
    _bbox_file(bboxes, [("KANDARIN", 30 * 64, 30 * 64 + 63, 40 * 64, 40 * 64 + 63)])
    rid_kandarin = (30 << 8) | 40
    rid_neutral = (31 << 8) | 40
    zp = _mini_zip(
        tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)], "31_40": [(2, 2, 0, 0)]}
    )
    regions = plugin / "src/main/resources/leagues/regions.tsv"
    # Generated file is missing rid_kandarin entirely and mislabels
    # rid_neutral as MORYTANIA.
    _regions_file(regions, [(rid_neutral, "MORYTANIA")])
    _patch_leaf(
        vd, monkeypatch, plugin, zip_path=zp, ls_files=["src/main/resources/leagues/regions.tsv"]
    )
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    findings = vd.CHECKS["regions"]()
    assert any(str(rid_kandarin) in f and "absent" in f.lower() for f in findings)
    assert any(str(rid_neutral) in f and "MORYTANIA" in f for f in findings)


def test_regions_consistency_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    bboxes = tmp_path / "leagues_regions.tsv"
    _bbox_file(bboxes, [("KANDARIN", 30 * 64, 30 * 64 + 63, 40 * 64, 40 * 64 + 63)])
    rid_kandarin = (30 << 8) | 40
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    regions = plugin / "src/main/resources/leagues/regions.tsv"
    _regions_file(regions, [(rid_kandarin, "KANDARIN")])
    _patch_leaf(
        vd, monkeypatch, plugin, zip_path=zp, ls_files=["src/main/resources/leagues/regions.tsv"]
    )
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    assert vd.CHECKS["regions"]() == []


# ---------- destinations advisory check ----------


def _exceptions_file(path: Path, rows: list[str]) -> None:
    path.write_text(
        "# destination walkability exceptions\n" + "\n".join(rows) + ("\n" if rows else "")
    )


def _destination_fixture(plugin: Path, rows: list[str]) -> str:
    return _write_tsv(
        plugin,
        "src/main/resources/destinations/game_features/bank.tsv",
        ["Destination", "Info", "Skills", "Quests", "Varbits", "VarPlayers"],
        rows,
    )


def test_destinations_advisory_lists_blocked_tiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _destination_fixture(
        plugin,
        [
            "1950 2570 0\tBlocked Bank\t\t\t\t",
            "1921 2561 0\tOpen Bank\t\t\t\t",
        ],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    exc = tmp_path / "exceptions.tsv"
    _exceptions_file(exc, [])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    monkeypatch.setattr(vd, "DESTINATION_EXCEPTIONS", exc)
    findings = vd.CHECKS["destinations"]()
    # The blocked tile is a finding naming file:line, tile and Info;
    # the walkable tile is not.
    assert any(
        f.startswith(f"{rel}:2") and "1950 2570 0" in f and "Blocked Bank" in f for f in findings
    )
    assert not any("Open Bank" in f for f in findings)


def test_destinations_exceptions_suppress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _destination_fixture(
        plugin,
        [
            "1950 2570 0\tBlocked Bank\t\t\t\t",
        ],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    exc = tmp_path / "exceptions.tsv"
    _exceptions_file(exc, ["1950 2570 0\tarrival animation relocates the player"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    monkeypatch.setattr(vd, "DESTINATION_EXCEPTIONS", exc)
    assert vd.CHECKS["destinations"]() == []


def test_destinations_never_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _destination_fixture(
        plugin,
        [
            "1950 2570 0\tBlocked Bank\t\t\t\t",
        ],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    exc = tmp_path / "exceptions.tsv"
    _exceptions_file(exc, [])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    monkeypatch.setattr(vd, "DESTINATION_EXCEPTIONS", exc)
    rc = vd.main(["destinations"])
    out = capsys.readouterr().out
    # Advisory findings print under their own section and the leaf
    # still exits 0 — the gate is the orchestrator's hard checks.
    assert rc == 0
    assert "Destination walkability" in out
    assert "Summary:" in out


def test_exceptions_file_malformed_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _destination_fixture(plugin, ["1950 2570 0\tB\t\t\t\t"])
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    for bad in (
        "not-a-coord\tsome reason",
        "1950 2570 0",  # no reason cell
        "1950 2570 0\t",
    ):  # empty reason
        exc = tmp_path / "exceptions.tsv"
        _exceptions_file(exc, [bad])
        monkeypatch.setattr(vd, "DESTINATION_EXCEPTIONS", exc)
        with pytest.raises(SystemExit):
            vd.CHECKS["destinations"]()


# ---------- region-override check ----------


def _region_override_fixture(plugin: Path, rows: list[str]) -> str:
    return _write_tsv(
        plugin,
        "src/main/resources/transports/seasonal_transports.tsv",
        ["Destination", "Region override"],
        rows,
    )


def test_region_override_flags_typo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _region_override_fixture(
        plugin,
        [
            "100 100 0\tKARAMAJ",  # typo — finding
            "100 100 0\tKARAMJA",  # exact enum name — pass
            "100 100 0\tNEUTRAL",  # NEUTRAL is a real enum member
            "100 100 0\t",  # empty cell — pass
        ],
    )
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    findings = vd.CHECKS["region-override"]()
    assert any(f.startswith(f"{rel}:2") and "KARAMAJ" in f for f in findings)
    assert not any(f.startswith(f"{rel}:3") for f in findings)
    assert not any(f.startswith(f"{rel}:4") for f in findings)
    assert not any(f.startswith(f"{rel}:5") for f in findings)


def test_region_override_case_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    # The plugin resolves overrides via LeagueRegion.valueOf — exact
    # case only; a lowercase value silently drops to NEUTRAL.
    rel = _region_override_fixture(plugin, ["100 100 0\tkaramja"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    findings = vd.CHECKS["region-override"]()
    assert any("karamja" in f for f in findings)


def test_region_override_skips_files_without_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1 2 0\t3 4 0\tOpen Door 9398"],
    )
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    assert vd.CHECKS["region-override"]() == []


# The committed transports stay green under every check that gates them.
@pytest.mark.parametrize(
    "check",
    [
        # Every Region override cell today is an exact LeagueRegion name.
        pytest.param("region-override", id="region_override"),
        # The 15 upstream no-id anchor cells are covered by the curated
        # exceptions file.
        pytest.param("tsv-structure", id="tsv_structure"),
        # Every baseline finding is covered by a curated exception row.
        pytest.param("walkability", id="walkability"),
        pytest.param("bbox", id="bbox"),
    ],
)
def test_committed_transports_pass_check(check: str) -> None:
    vd = load_vd()
    assert vd.CHECKS[check]() == []


def test_region_override_registered() -> None:
    vd = load_vd()
    assert "region-override" in vd.CHECKS


# ---------- anchor-cell shape (tsv-structure extension) ----------


def _anchor_fixture(plugin: Path, cells: list[str]) -> str:
    rows = ["1 2 0\t3 4 0\t" + c for c in cells]
    return _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        rows,
    )


def _anchor_exceptions(path: Path, rows: list[str]) -> None:
    path.write_text("# anchor exceptions\n" + "\n".join(rows) + ("\n" if rows else ""))


def test_tsv_structure_anchor_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _anchor_fixture(
        plugin,
        [
            "Climb-over Rocks 4038",  # canonical anchored cell — pass
            "Climb-over",  # single token — finding
            "Open Door abc",  # non-numeric trailing — finding
            " Open Door 9398 ",  # whitespace-tolerant — pass
            "",  # empty cell — no anchor, pass
        ],
    )
    exc = tmp_path / "anchor_ex.tsv"
    _anchor_exceptions(exc, [])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    monkeypatch.setattr(vd, "ANCHOR_EXCEPTIONS", exc)
    findings = vd.CHECKS["tsv-structure"]()
    assert any(f.startswith(f"{rel}:3") and "Climb-over" in f for f in findings)
    assert any(f.startswith(f"{rel}:4") and "Open Door abc" in f for f in findings)
    assert not any(f.startswith(f"{rel}:2") for f in findings)
    assert not any(f.startswith(f"{rel}:5") for f in findings)
    assert not any(f.startswith(f"{rel}:6") for f in findings)


def test_tsv_structure_anchor_exceptions_suppress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _anchor_fixture(
        plugin,
        [
            "Climb-up Staircase",  # curated no-id cell — suppressed
            "Open Door abc",  # not curated — still a finding
        ],
    )
    exc = tmp_path / "anchor_ex.tsv"
    _anchor_exceptions(
        exc,
        [
            (
                "src/main/resources/transports/transports.tsv\t"
                "Climb-up Staircase\tMarim staircase menu text has no "
                "object id upstream"
            )
        ],
    )
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    monkeypatch.setattr(vd, "ANCHOR_EXCEPTIONS", exc)
    findings = vd.CHECKS["tsv-structure"]()
    assert not any(f.startswith(f"{rel}:2") for f in findings)
    assert any(f.startswith(f"{rel}:3") and "Open Door abc" in f for f in findings)


def test_anchor_exceptions_malformed_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _anchor_fixture(plugin, ["Open Door abc"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    for bad in (
        "src/main/resources/transports/transports.tsv\tClimb-up Staircase",  # no reason
        "transports.tsv\t\treason",  # empty cell
        "\tClimb-up Staircase\treason",
    ):  # empty rel
        exc = tmp_path / "anchor_ex.tsv"
        _anchor_exceptions(exc, [bad])
        monkeypatch.setattr(vd, "ANCHOR_EXCEPTIONS", exc)
        with pytest.raises(SystemExit):
            vd.CHECKS["tsv-structure"]()
    # An unreadable file fails closed too.
    monkeypatch.setattr(vd, "ANCHOR_EXCEPTIONS", tmp_path / "missing.tsv")
    with pytest.raises(SystemExit):
        vd.CHECKS["tsv-structure"]()


# ---------- curated walkability / bbox exceptions ----------


def test_walkability_exceptions_suppress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1921 2561 0\t1950 2570 0\tOpen Door 1", "1921 2561 0\t1949 2570 0\tOpen Door 2"],
    )
    # Only (1,1) of region 30_40 is walkable; both destinations are
    # flagless with no walkable neighbour and are no row's origin.
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    exc = tmp_path / "walk_ex.tsv"
    _exceptions_file(exc, ["1950 2570 0\ttransport arrival tile — unreachable on foot by design"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    monkeypatch.setattr(vd, "WALKABILITY_EXCEPTIONS", exc)
    findings = vd.CHECKS["walkability"]()
    # The curated tile is suppressed; the unlisted unreachable
    # destination still produces a finding.
    assert not any("1950 2570 0" in f for f in findings)
    assert any("1949 2570 0" in f for f in findings)


def test_bbox_exceptions_suppress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    bboxes = tmp_path / "leagues_regions.tsv"
    _bbox_file(bboxes, [("KANDARIN", 0, 63, 0, 63)])
    rel = _seasonal_fixture(
        plugin,
        [
            "100 100 0\t\t\t\t\t4\tEvil Eye: curated\tF\t60\t\t\t",
            "101 100 0\t\t\t\t\t4\tEvil Eye: still flagged\tF\t60\t\t\t",
        ],
    )
    exc = tmp_path / "bbox_ex.tsv"
    _exceptions_file(exc, ["100 100 0\tchunk region absent from generated regions.tsv"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel])
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    monkeypatch.setattr(vd, "BBOX_EXCEPTIONS", exc)
    findings = vd.CHECKS["bbox"]()
    assert not any(f.startswith(f"{rel}:2") for f in findings)
    assert any(f.startswith(f"{rel}:3") and "101 100 0" in f for f in findings)


def test_new_exceptions_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    plugin = tmp_path / "sp"
    rel = _write_tsv(
        plugin,
        "src/main/resources/transports/transports.tsv",
        ["Origin", "Destination", "menuOption menuTarget objectID"],
        ["1921 2561 0\t1950 2570 0\tOpen Door 1"],
    )
    zp = _mini_zip(tmp_path / "collision-map.zip", {"30_40": [(1, 1, 0, 0)]})
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel], zip_path=zp)
    for bad in (
        "1950 2570\tsome reason",  # two-part coordinate
        "1950 2570 0",  # no reason cell
        "x y z\treason",  # non-numeric
        "1950 2570 0\t",
    ):  # empty reason
        exc = tmp_path / "walk_ex.tsv"
        _exceptions_file(exc, [bad])
        monkeypatch.setattr(vd, "WALKABILITY_EXCEPTIONS", exc)
        with pytest.raises(SystemExit):
            vd.CHECKS["walkability"]()
    # The same fail-closed loader backs the bbox check.
    bboxes = tmp_path / "leagues_regions.tsv"
    _bbox_file(bboxes, [("KANDARIN", 0, 63, 0, 63)])
    rel2 = _seasonal_fixture(plugin, ["100 100 0\t\t\t\t\t4\tEvil Eye\tF\t60\t\t\t"])
    _patch_leaf(vd, monkeypatch, plugin, ls_files=[rel2])
    monkeypatch.setattr(vd, "BBOX_TSV", bboxes)
    exc = tmp_path / "bbox_ex.tsv"
    _exceptions_file(exc, ["100 100 0"])  # no reason cell
    monkeypatch.setattr(vd, "BBOX_EXCEPTIONS", exc)
    with pytest.raises(SystemExit):
        vd.CHECKS["bbox"]()


# ---------- --plugin DIR ----------


SUMMARY_RE = re.compile(r"^Summary: (\d+) findings across (\d+) checks$")


def _summary(out: str) -> tuple[int, int]:
    last = [ln for ln in out.splitlines() if ln.strip()][-1]
    m = SUMMARY_RE.match(last)
    assert m, f"no Summary line in {out!r}"
    return int(m.group(1)), int(m.group(2))


def test_plugin_flag_rebinds_plugin_and_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vd = load_vd()
    plugin = tmp_path / "wt"
    plugin.mkdir()
    monkeypatch.setattr(vd, "_git_ls_files", lambda *_ps: [])
    assert vd.main(["--plugin", str(plugin), "tsv-structure"]) == 0
    assert plugin.resolve() == vd.PLUGIN
    assert (plugin.resolve() / "src/main/resources" / "collision-map.zip") == vd.COLLISION_ZIP
    assert _summary(capsys.readouterr().out) == (0, 1)


def test_plugin_flag_alone_runs_every_check(
    tmp_git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_git_repo
    repo.commit(
        "Add data",
        {"src/main/resources/transports/ok.tsv": "# Origin\tDestination\n1 2 0\t3 4 0\n"},
    )
    vd = load_vd()
    assert len(vd.CHECKS) > 0
    rc = vd.main(["--plugin", str(repo.path)])
    assert rc in (0, 1)
    _findings, checks = _summary(capsys.readouterr().out)
    assert checks == len(vd.CHECKS)
    assert checks > 0


def test_plugin_flag_lints_committed_files_of_given_tree(
    tmp_git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_git_repo
    bad = ["Origin", "menuOption menuTarget objectID"]
    committed = _write_tsv(
        repo.path, "src/main/resources/transports/committed.tsv", bad, ["1 2 0\tOpen Door 100"]
    )
    repo.commit("Add committed data", {committed: (repo.path / committed).read_text()})
    uncommitted = _write_tsv(
        repo.path, "src/main/resources/transports/uncommitted.tsv", bad, ["1 2 0\tOpen Door 100"]
    )
    vd = load_vd()
    assert vd.main(["--plugin", str(repo.path), "tsv-structure"]) == 1
    out = capsys.readouterr().out
    assert any(ln.startswith("FAIL ") and committed in ln for ln in out.splitlines())
    assert uncommitted not in out


def test_plugin_flag_equals_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vd = load_vd()
    plugin = tmp_path / "wt"
    plugin.mkdir()
    monkeypatch.setattr(vd, "_git_ls_files", lambda *_ps: [])
    assert vd.main([f"--plugin={plugin}", "tsv-structure"]) == 0
    assert plugin.resolve() == vd.PLUGIN
    assert _summary(capsys.readouterr().out) == (0, 1)


def test_plugin_flag_requires_directory(tmp_path: Path) -> None:
    vd = load_vd()
    missing = tmp_path / "nope"
    with pytest.raises(SystemExit) as e:
        vd.main(["--plugin", str(missing), "tsv-structure"])
    assert "--plugin needs an existing plugin directory" in str(e.value)
    with pytest.raises(SystemExit) as e:
        vd.main(["tsv-structure", "--plugin"])
    assert "--plugin needs an existing plugin directory" in str(e.value)
    assert vd.PLUGIN == vd.REPO / "shortest-path"


def test_default_plugin_unchanged_without_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: object) -> object:
        calls.append(argv)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(vd.subprocess, "run", fake_run)
    assert vd.PLUGIN == vd.REPO / "shortest-path"
    assert vd._git_ls_files("src") == []
    assert calls[0][:4] == ["git", "-C", str(vd.REPO / "shortest-path"), "ls-files"]


def test_collision_zip_skips_layer_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vd = load_vd()
    zip_path = _mini_zip(
        tmp_path / "collision-map.zip", {"30_40": [(0, 0, 0, collision_zip.FLAG_N)]}
    )
    with zipfile.ZipFile(zip_path, "a") as z:
        z.writestr("sea/30_40", b"\x01")
        z.writestr("sailing/flags", b"\x00")
        z.writestr("stray", b"\x00")
    monkeypatch.setattr(vd, "COLLISION_ZIP", zip_path)
    monkeypatch.setattr(vd, "MIN_REGION_COUNT", 1)
    assert vd.check_collision_zip() == [
        "collision-map.zip: entry 'stray' does not match <int>_<int>"
    ]
