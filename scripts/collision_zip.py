#!/usr/bin/env python3
"""Shared reader for the plugin's committed collision-map.zip.

Entries are named ``<regionX>_<regionY>`` and hold a trimmed BitSet
byte stream — the same layout ``SplitFlagMap`` decodes via
``BitSet.valueOf`` in the plugin.  Bit index is
``((plane * 64 * 64) + (ly * 64) + lx) * 4 + flag`` with ``FLAG_N`` /
``FLAG_E`` movement bits per ``CollisionMap.java`` and ``FLAG_WALL_N`` /
``FLAG_WALL_E`` marking edges written by walls and doors rather than
object footprints or tile-level floor/seal blocks; ``s()``/``w()`` derive
from the neighbouring tile's ``n()``/``e()``.  Trailing zero bytes are
trimmed by the writer, so blob lengths need not cover a whole plane —
readers treat out-of-range bits as unset, exactly like the Java BitSet.
"""

import re
import zipfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

REGION_SIZE = 64
FLAG_COUNT = 4

# Entry names are ``<regionX>_<regionY>`` — anything else is a stray
# archive member, which the collision-zip structural check reports as
# its own finding. Skipping here keeps the reader usable on the
# well-formed entries instead of crashing on int()/unpack errors.
_ENTRY_NAME_RE = re.compile(r"^\d+_\d+$")

# Order matches CollisionMap.java flags.
FLAG_N = 0
FLAG_E = 1
FLAG_WALL_N = 2
FLAG_WALL_E = 3


def plane_count(data: bytes) -> int:
    """Planes covered by a region blob.

    ``BitSet.toByteArray()`` trims trailing zero bytes, so a region whose
    highest set bit sits on its top plane serializes to a non-plane-aligned
    length — floor division would drop that partial plane. Ceiling matches
    ``SplitFlagMap``: readers treat out-of-range bits as unset.
    """
    scale = REGION_SIZE * REGION_SIZE * FLAG_COUNT
    return (len(data) * 8 + scale - 1) // scale


class CollisionMap:
    """Minimal Python port of FlagMap/SplitFlagMap needed for walkability."""

    def __init__(self, zip_path: Path) -> None:
        """Read every well-formed region entry of the zip."""
        self.regions: dict[tuple[int, int], tuple[bytes, int]] = {}
        with zipfile.ZipFile(zip_path) as z:
            for name in z.namelist():
                if not _ENTRY_NAME_RE.match(name):
                    continue
                rx, ry = (int(n) for n in name.split("_"))
                data = z.read(name)
                self.regions[(rx, ry)] = (data, plane_count(data))

    def _bit(self, data: bytes, index: int) -> bool:
        byte = data[index >> 3]
        return bool((byte >> (index & 7)) & 1)

    def flag(self, x: int, y: int, z: int, flag: int) -> bool:
        """Return one flag bit of a tile; out-of-range bits read as unset."""
        rx, ry = x // REGION_SIZE, y // REGION_SIZE
        region = self.regions.get((rx, ry))
        if region is None:
            return False
        data, plane_count = region
        if z < 0 or z >= plane_count:
            return False
        lx = x - rx * REGION_SIZE
        ly = y - ry * REGION_SIZE
        idx = (z * REGION_SIZE * REGION_SIZE + ly * REGION_SIZE + lx) * FLAG_COUNT + flag
        if idx < 0 or idx >= len(data) * 8:
            return False
        return self._bit(data, idx)

    def n(self, x: int, y: int, z: int) -> bool:
        """Return whether movement north from the tile is open."""
        return self.flag(x, y, z, FLAG_N)

    def e(self, x: int, y: int, z: int) -> bool:
        """Return whether movement east from the tile is open."""
        return self.flag(x, y, z, FLAG_E)

    def s(self, x: int, y: int, z: int) -> bool:
        """Return whether movement south from the tile is open."""
        return self.n(x, y - 1, z)

    def w(self, x: int, y: int, z: int) -> bool:
        """Return whether movement west from the tile is open."""
        return self.e(x - 1, y, z)

    def wall_n(self, x: int, y: int, z: int) -> bool:
        """Return whether the north edge of the tile is a wall or door."""
        return self.flag(x, y, z, FLAG_WALL_N)

    def wall_e(self, x: int, y: int, z: int) -> bool:
        """Return whether the east edge of the tile is a wall or door."""
        return self.flag(x, y, z, FLAG_WALL_E)

    def wall_s(self, x: int, y: int, z: int) -> bool:
        """Return whether the south edge of the tile is a wall or door."""
        return self.wall_n(x, y - 1, z)

    def wall_w(self, x: int, y: int, z: int) -> bool:
        """Return whether the west edge of the tile is a wall or door."""
        return self.wall_e(x - 1, y, z)

    def walkable(self, x: int, y: int, z: int) -> bool:
        """Return whether any outgoing or incoming movement flag touches the tile.

        That is, whether the collision map knows about the tile.
        """
        return self.n(x, y, z) or self.e(x, y, z) or self.s(x, y, z) or self.w(x, y, z)

    def is_blocked(self, x: int, y: int, z: int) -> bool:
        """Return whether the tile is not walkable."""
        return not self.walkable(x, y, z)
