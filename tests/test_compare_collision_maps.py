"""Tests for ``scripts/compare_collision_maps.py``.

The script is imported by name because pytest puts ``scripts/`` on the import path.
"""

import io
import sys
import zipfile
from typing import TYPE_CHECKING

import collision_zip
import compare_collision_maps as ccm

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

BITS_PER_PLANE = (
    collision_zip.REGION_SIZE * collision_zip.REGION_SIZE * collision_zip.FLAG_COUNT
)  # 16384 bits = 2048 bytes


def _zip_bytes(regions: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in regions.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _map(tmp_path: Path, name: str, regions: dict[str, bytes]) -> collision_zip.CollisionMap:
    path = tmp_path / name
    path.write_bytes(_zip_bytes(regions))
    return collision_zip.CollisionMap(path)


def test_planes_counts_partial_top_plane() -> None:
    # BitSet.toByteArray() trims trailing zero bytes: a region whose
    # highest set bit lands on plane 1 serializes to 1025 bytes, one
    # byte past a plane boundary.  Ceiling semantics — matching
    # SplitFlagMap — must count that top plane or every edge on it
    # goes uncompared.
    blob = bytearray(BITS_PER_PLANE // 8 + 1)
    assert collision_zip.plane_count(bytes(blob)) == 2
    # Exactly-aligned blobs still count exactly.
    assert collision_zip.plane_count(bytes(BITS_PER_PLANE // 8)) == 1
    assert collision_zip.plane_count(b"") == 0


def test_compare_region_detects_partial_top_plane_diff(tmp_path: Path) -> None:
    # Old map has exactly one plane; new map sets the first flag bit of
    # plane 1 (tile (0,0) plane 1, N edge).  Floor-divided plane counts
    # would report no change.
    old = bytes(BITS_PER_PLANE // 8)
    new = bytearray(BITS_PER_PLANE // 8 + 1)
    new[BITS_PER_PLANE // 8] = 0x01
    old_map = _map(tmp_path, "old.zip", {"50_50": old})
    new_map = _map(tmp_path, "new.zip", {"50_50": bytes(new)})
    stats = ccm.compare_region(old_map, new_map, (50, 50))
    assert stats["blocked_to_opened"] == 1
    assert stats["opened_to_blocked"] == 0


def test_compare_region_top_plane_regression(tmp_path: Path) -> None:
    # The reverse direction: a set bit on the partial top plane of the
    # old map that is gone in the new map must count as opened->blocked.
    old = bytearray(BITS_PER_PLANE // 8 + 1)
    old[BITS_PER_PLANE // 8] = 0x02  # E edge of tile (0,0) plane 1
    new = bytes(BITS_PER_PLANE // 8)
    old_map = _map(tmp_path, "old.zip", {"50_50": bytes(old)})
    new_map = _map(tmp_path, "new.zip", {"50_50": new})
    stats = ccm.compare_region(old_map, new_map, (50, 50))
    assert stats["opened_to_blocked"] == 1


def test_main_reports_top_plane_change(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_zip = tmp_path / "old.zip"
    new_zip = tmp_path / "new.zip"
    old = bytes(BITS_PER_PLANE // 8)
    new = bytearray(BITS_PER_PLANE // 8 + 1)
    new[BITS_PER_PLANE // 8] = 0x01
    old_zip.write_bytes(_zip_bytes({"50_50": old}))
    new_zip.write_bytes(_zip_bytes({"50_50": bytes(new)}))
    sys_argv = ["compare_collision_maps.py", str(old_zip), str(new_zip)]
    argv, sys.argv = sys.argv, sys_argv
    try:
        rc = ccm.main()
    finally:
        sys.argv = argv
    assert rc == 0
    out = capsys.readouterr().out
    assert "blocked_to_opened" in out
    # The single flipped edge must appear in the totals, not be dropped
    # with the partial plane.
    totals_line = next(line for line in out.splitlines() if "blocked_to_opened" in line)
    assert totals_line.rstrip().endswith("1")
