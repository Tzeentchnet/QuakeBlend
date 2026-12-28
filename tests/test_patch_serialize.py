"""Round-trip tests for the patchDef2 serializer."""

from __future__ import annotations

import math

import pytest

from quakeblend.formats import patch as patch_mod
from quakeblend.formats.common import Vec3


PATCH_BLOCK = """
common/clip
( 3 3 0 0 0 )
(
( ( 0 0 0 0 0 ) ( 1 0 0 0.5 0 ) ( 2 0 0 1 0 ) )
( ( 0 1 0 0 0.5 ) ( 1 1 1 0.5 0.5 ) ( 2 1 0 1 0.5 ) )
( ( 0 2 0 0 1 ) ( 1 2 0 0.5 1 ) ( 2 2 0 1 1 ) )
)
"""


def test_patch_def2_round_trip() -> None:
    name, p = patch_mod.parse_patch_def2_block(PATCH_BLOCK)
    serialized = patch_mod.serialize_patch_def2(name, p)
    # Strip outer ``patchDef2 { ... }`` wrapper for re-parse.
    inner = "\n".join(serialized.splitlines()[2:-1])
    name2, p2 = patch_mod.parse_patch_def2_block(inner)
    assert name == name2 == "common/clip"
    assert p.width == p2.width == 3
    assert p.height == p2.height == 3
    for c1, c2 in zip(p.controls, p2.controls):
        assert math.isclose(c1.pos.x, c2.pos.x, abs_tol=1e-4)
        assert math.isclose(c1.pos.y, c2.pos.y, abs_tol=1e-4)
        assert math.isclose(c1.pos.z, c2.pos.z, abs_tol=1e-4)
        assert math.isclose(c1.uv[0], c2.uv[0], abs_tol=1e-4)
        assert math.isclose(c1.uv[1], c2.uv[1], abs_tol=1e-4)


def test_non_square_patch_round_trip_writes_columns() -> None:
    controls = [
        patch_mod.Control(Vec3(x * 8.0, y * 16.0, x * y / 3), (x / 4, y / 2))
        for y in range(3) for x in range(5)
    ]
    block = patch_mod.serialize_patch_def2("common/clip", patch_mod.Patch(5, 3, controls))
    groups = [line for line in block.splitlines() if line.startswith("    ( (")]
    assert len(groups) == 5
    assert all(line.count("(") == 4 for line in groups)
    _, again = patch_mod.parse_patch_def2_block(block.partition("\n")[2])
    assert (again.width, again.height) == (5, 3)
    for before, after in zip(controls, again.controls):
        assert after.pos.as_tuple() == pytest.approx(before.pos.as_tuple(), abs=1e-5)
        assert after.uv == before.uv
