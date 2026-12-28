"""Tests for the brushDef/brushDef3 parser, serializer and conversion."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from quakeblend.formats import brushdef3, csg, map_q1
from quakeblend.formats.common import Plane, Vec3


CUBE_BRUSHDEF3 = """
( 0 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
( 0 0 -1 -16 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
( 1 0 0 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
( -1 0 0 -16 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
( 0 1 0 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
( 0 -1 0 -16 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
"""


def test_parse_brushdef3_six_faces() -> None:
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef3")
    assert brush.raw_kind == "brushDef3"
    assert len(brush.faces) == 6
    for face in brush.faces:
        assert face.tex.name == "common/caulk"
        assert face.tex.is_brush_primitive
        assert face.tex.tex_matrix is not None


def test_parse_brushdef3_plane_normals_match() -> None:
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef3")
    expected = [
        Vec3(0, 0, 1), Vec3(0, 0, -1),
        Vec3(1, 0, 0), Vec3(-1, 0, 0),
        Vec3(0, 1, 0), Vec3(0, -1, 0),
    ]
    for face, want in zip(brush.faces, expected):
        got = face.plane.normal
        assert math.isclose(got.x, want.x, abs_tol=1e-4), got
        assert math.isclose(got.y, want.y, abs_tol=1e-4), got
        assert math.isclose(got.z, want.z, abs_tol=1e-4), got


def test_serialize_brushdef3_round_trip() -> None:
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef3")
    text = brushdef3.serialize_primitive_brush(brush)
    # Strip outer ``brushDef3 { ... }`` wrapper for re-parse.
    inner = "\n".join(text.splitlines()[2:-1])
    again = brushdef3.parse_primitive_block(inner, "brushDef3")
    assert len(again.faces) == 6
    for f1, f2 in zip(brush.faces, again.faces):
        assert f1.tex.name == f2.tex.name
        assert f1.tex.tex_matrix == f2.tex.tex_matrix
        # Plane equation should match.
        n1, n2 = f1.plane.normal, f2.plane.normal
        assert math.isclose(n1.x, n2.x, abs_tol=1e-4)
        assert math.isclose(n1.y, n2.y, abs_tol=1e-4)
        assert math.isclose(n1.z, n2.z, abs_tol=1e-4)
        assert math.isclose(f1.plane.dist, f2.plane.dist, abs_tol=1e-4)


def test_parse_primitive_brush_reads_raw_payload_once() -> None:
    """The top-level parser only sets ``raw_payload``; parsed brushes pass through."""
    raw = map_q1.MapBrush(raw_kind="brushDef3", raw_payload=CUBE_BRUSHDEF3)
    parsed = brushdef3.parse_primitive_brush(raw)
    assert len(parsed.faces) == 6
    assert brushdef3.parse_primitive_brush(parsed) is parsed


def test_brushdef3_planes_enclose_the_solid() -> None:
    """Doom 3 planes are ``n.p + d = 0``; the other sign turns brushes inside out."""
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef3")
    rings = csg.brush_faces_from_planes([face.plane for face in brush.faces])
    corners = {vertex.as_tuple() for ring in rings for vertex in ring}
    assert corners == {(x, y, z) for x in (-16, 0) for y in (-16, 0) for z in (-16, 0)}


# Written the way Radiant saves a brush with "brush primitives" enabled.
CUBE_BRUSHDEF = """
{
( -64 64 32 ) ( 64 64 32 ) ( 64 -64 32 ) ( ( 0.0078125 0 0.25 ) ( 0 0.0078125 0.5 ) ) base_floor/concrete 0 0 0
( -64 64 32 ) ( -64 64 0 ) ( 64 64 0 ) ( ( 0.0078125 0 0 ) ( 0 0.0078125 0 ) ) base_wall/c_met5_1 0 0 0
( 64 64 32 ) ( 64 64 0 ) ( 64 -64 0 ) ( ( 0.0078125 0 0 ) ( 0 0.015625 0 ) ) base_wall/c_met5_1 134217728 0 0
( 64 -64 32 ) ( 64 -64 0 ) ( -64 -64 0 ) ( ( 0.0078125 0 0 ) ( 0 0.0078125 0 ) ) base_wall/c_met5_1 0 0 0
( -64 -64 32 ) ( -64 -64 0 ) ( -64 64 0 ) ( ( 0.0078125 0 0 ) ( 0 0.0078125 0 ) ) {grate 0 0 0
( 64 -64 0 ) ( 64 64 0 ) ( -64 64 0 ) ( ( 0.0078125 0 0 ) ( 0 0.0078125 0 ) ) common/caulk 0 0 0
}
"""


def test_brushdef_uses_three_point_planes() -> None:
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF, "brushDef")
    assert brush.raw_kind == "brushDef"
    assert brush.faces[2].tex.contents == 134217728
    assert brush.faces[4].tex.name == "{grate"
    rings = csg.brush_faces_from_planes([face.plane for face in brush.faces])
    corners = {vertex.as_tuple() for ring in rings for vertex in ring}
    assert corners == {(x, y, z) for x in (-64, 64) for y in (-64, 64) for z in (0, 32)}


def test_brushdef_round_trip_keeps_its_own_syntax() -> None:
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF, "brushDef")
    keyword, block = brushdef3.serialize_primitive_brush(brush).split("\n", 1)
    assert keyword == "brushDef"
    assert brushdef3.parse_primitive_block(block, "brushDef").faces == brush.faces


def test_each_kind_rejects_the_other_plane_syntax() -> None:
    with pytest.raises(ValueError, match="malformed brushDef3 face"):
        brushdef3.parse_primitive_block(CUBE_BRUSHDEF, "brushDef3")
    with pytest.raises(ValueError, match="malformed brushDef face"):
        brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef")


def test_quoted_names_and_editor_pairs() -> None:
    payload = """
    "editor_note" "not a face"
    ( 0 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) "textures/hell/cbrick1b" 0 0 0
    """
    brush = brushdef3.parse_primitive_block(payload, "brushDef3")
    assert [face.tex.name for face in brush.faces] == ["textures/hell/cbrick1b"]
    assert '"textures/hell/cbrick1b"' in brushdef3.serialize_primitive_brush(brush)


@pytest.mark.parametrize("normal,tex_x,tex_y", [
    # Values of q3map2's ComputeAxisBase for the six axial directions.
    ((1, 0, 0), (0, 1, 0), (0, 0, -1)),
    ((-1, 0, 0), (0, -1, 0), (0, 0, -1)),
    ((0, 1, 0), (-1, 0, 0), (0, 0, -1)),
    ((0, -1, 0), (1, 0, 0), (0, 0, -1)),
    ((0, 0, 1), (0, 1, 0), (1, 0, 0)),
    ((0, 0, -1), (0, 1, 0), (-1, 0, 0)),
])
def test_primitive_axes_match_the_compiler(normal, tex_x, tex_y) -> None:
    actual = brushdef3.primitive_axes(Vec3(*normal))
    for axis, expected in zip(actual, (tex_x, tex_y)):
        assert axis.as_tuple() == pytest.approx(expected, abs=1e-9)


def test_primitive_uv_is_normalised() -> None:
    top = brushdef3.parse_primitive_block(CUBE_BRUSHDEF, "brushDef").faces[0]
    # On a floor s follows +Y and t follows +X; 1/128 repeats every 128 units.
    assert brushdef3.primitive_uv(top.tex, Vec3(0, 0, 32), top.plane.normal) == (0.25, 0.5)
    assert brushdef3.primitive_uv(top.tex, Vec3(64, 128, 32), top.plane.normal) == (1.25, 1.0)


def _standard_uv(face, point, size):
    tex = face.tex
    s_axis, t_axis = brushdef3.base_axes_for_normal(face.plane.normal)
    s, t = point.dot(s_axis), point.dot(t_axis)
    cos, sin = math.cos(math.radians(tex.rotation)), math.sin(math.radians(tex.rotation))
    return (((s * cos - t * sin) / tex.xscale + tex.xoffset) / size[0],
            ((s * sin + t * cos) / tex.yscale + tex.yoffset) / size[1])


@pytest.mark.parametrize("matrix", [
    ((0.0078125, 0.0, 0.25), (0.0, 0.015625, 0.5)),
    ((-0.0078125, 0.0, 0.0), (0.0, 0.0078125, 0.0)),          # mirrored
    ((0.005, 0.008, 0.1), (-0.004, 0.0025, -0.3)),             # rotated, 128x256
])
def test_standard_conversion_matches_primitive_uvs(matrix) -> None:
    size = (128, 256)
    faces = brushdef3.parse_primitive_block(CUBE_BRUSHDEF, "brushDef").faces
    sloped = map_q1.MapFace(Vec3(0, 0, 0), Vec3(0, 64, 0), Vec3(64, 0, 32), faces[0].tex)
    if not matrix[0][1]:  # A rotated mapping looks sheared on a slope.
        faces.append(sloped)
    for face in faces:
        face = replace(face, tex=replace(face.tex, tex_matrix=matrix))
        converted = brushdef3.to_standard_face(face, size)
        assert converted.tex.tex_matrix is None
        assert converted.tex.contents == face.tex.contents
        for point in (face.p1, face.p2, face.p3):
            assert _standard_uv(converted, point, size) == pytest.approx(
                brushdef3.primitive_uv(face.tex, point, face.plane.normal), abs=1e-6)


def test_three_points_round_trip_plane() -> None:
    """Synthesised three points reconstruct the original plane."""
    brush = brushdef3.parse_primitive_block(CUBE_BRUSHDEF3, "brushDef3")
    for face in brush.faces:
        recovered = Plane.from_points(face.p1, face.p2, face.p3)
        assert math.isclose(recovered.normal.dot(face.plane.normal), 1.0,
                            abs_tol=1e-4)
        assert math.isclose(recovered.dist, face.plane.dist, abs_tol=1e-4)


def test_parse_brushdef3_empty_input() -> None:
    brush = brushdef3.parse_primitive_block("", "brushDef3")
    assert brush.raw_kind == "brushDef3"
    assert brush.faces == []


def test_parse_brushdef3_truncated_face_raises() -> None:
    payload = "( 0 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125"
    with pytest.raises(ValueError):
        brushdef3.parse_primitive_block(payload, "brushDef3")


def test_parse_brushdef3_invalid_plane_float_raises() -> None:
    payload = """
    ( nope 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
    """
    with pytest.raises(ValueError):
        brushdef3.parse_primitive_block(payload, "brushDef3")


def test_parse_brushdef3_missing_parenthesis_raises() -> None:
    payload = """
    ( 0 0 1 0 ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
    """
    with pytest.raises(ValueError):
        brushdef3.parse_primitive_block(payload, "brushDef3")


def test_parse_brushdef3_ignores_trailing_tokens() -> None:
    payload = (
        "( 0 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0 "
        "trailing junk tokens"
    )
    brush = brushdef3.parse_primitive_block(payload, "brushDef3")
    assert len(brush.faces) == 1
    assert brush.faces[0].tex.name == "common/caulk"
