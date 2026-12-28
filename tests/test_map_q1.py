"""Tests for the Quake .map text parser."""

from __future__ import annotations

import pytest

from quakeblend.formats import map_q1


CUBE_MAP = """
{
"classname" "worldspawn"
{
( -64 -64 -16 ) ( -64 -63 -16 ) ( -64 -64 -15 ) BRICK1 0 0 0 1 1
( -64 -64 -16 ) ( -64 -64 -15 ) ( -63 -64 -16 ) BRICK1 0 0 0 1 1
( -64 -64 -16 ) ( -63 -64 -16 ) ( -64 -63 -16 ) BRICK1 0 0 0 1 1
( 64 64 16 )    ( 64 64 17 )    ( 64 65 16 )    BRICK1 0 0 0 1 1
( 64 64 16 )    ( 65 64 16 )    ( 64 64 17 )    BRICK1 0 0 0 1 1
( 64 64 16 )    ( 64 65 16 )    ( 65 64 16 )    BRICK1 0 0 0 1 1
}
}
{
"classname" "info_player_start"
"origin" "0 0 24"
}
"""


def test_parse_basic_map() -> None:
    mf = map_q1.parse(CUBE_MAP)
    assert map_q1.detect_game(mf) == "q1"
    assert len(mf.entities) == 2
    ws = mf.entities[0]
    assert ws.properties["classname"] == "worldspawn"
    assert len(ws.brushes) == 1
    brush = ws.brushes[0]
    assert brush.raw_kind == "standard"
    assert len(brush.faces) == 6
    for face in brush.faces:
        assert face.tex.name == "BRICK1"
        assert not face.tex.is_valve220

    pls = mf.entities[1]
    assert pls.properties["classname"] == "info_player_start"
    assert pls.properties["origin"] == "0 0 24"


VALVE_FACE = """
{
"classname" "worldspawn"
{
( 0 0 0 ) ( 0 1 0 ) ( 1 0 0 ) BASE1 [ 1 0 0 0 ] [ 0 -1 0 0 ] 0 1 1
( 0 0 0 ) ( 1 0 0 ) ( 0 0 1 ) BASE1 [ 1 0 0 0 ] [ 0 0 -1 0 ] 0 1 1
( 0 0 0 ) ( 0 0 1 ) ( 0 1 0 ) BASE1 [ 0 1 0 0 ] [ 0 0 -1 0 ] 0 1 1
( 1 1 1 ) ( 1 2 1 ) ( 2 1 1 ) BASE1 [ 1 0 0 0 ] [ 0 -1 0 0 ] 0 1 1
}
}
"""


def test_valve220_detection() -> None:
    mf = map_q1.parse(VALVE_FACE)
    brush = mf.entities[0].brushes[0]
    assert all(f.tex.is_valve220 for f in brush.faces)
    assert brush.faces[0].tex.s_axis is not None


def test_detect_game_reports_q3_for_path_like_texture_names() -> None:
    # A legacy-brush Q3 map: no brushDef3, no patches, no Q2 trailing fields --
    # only the shader path in the texture name distinguishes it from Q1.
    mf = map_q1.parse(CUBE_MAP.replace("BRICK1", "textures/base_wall/concrete"))
    assert map_q1.detect_game(mf) == "q3"


Q3_PATCH_MAP = """
{
"classname" "worldspawn"
{
patchDef2
{
common/clip
( 3 3 0 0 0 )
(
( ( 0 0 0 0 0 ) ( 1 0 0 0.5 0 ) ( 2 0 0 1 0 ) )
( ( 0 1 0 0 0.5 ) ( 1 1 1 0.5 0.5 ) ( 2 1 0 1 0.5 ) )
( ( 0 2 0 0 1 ) ( 1 2 0 0.5 1 ) ( 2 2 0 1 1 ) )
)
}
}
}
"""


def test_q3_patch_captured_verbatim() -> None:
    mf = map_q1.parse(Q3_PATCH_MAP)
    brush = mf.entities[0].brushes[0]
    assert brush.raw_kind == "patchDef2"
    assert "common/clip" in brush.raw_payload


def test_unterminated_quoted_string_raises() -> None:
    bad_map = '{\n"classname" "worldspawn\n}\n'
    with pytest.raises(ValueError, match="unterminated quoted string"):
        map_q1.parse(bad_map)


def test_q3_raw_block_ignores_braces_inside_comments() -> None:
    source = """
    {
    "classname" "worldspawn"
    {
    brushDef3
    {
    // A stray } in a comment must not terminate the raw block.
    ( 0 0 1 0 ) ( ( 0.03125 0 0 ) ( 0 0.03125 0 ) ) common/caulk 0 0 0
    }
    }
    }
    """
    mf = map_q1.parse(source)
    brush = mf.entities[0].brushes[0]
    assert brush.raw_kind == "brushDef3"
    assert "common/caulk" in brush.raw_payload


def test_q3_unterminated_raw_block_raises() -> None:
    source = '{\n"classname" "worldspawn"\n{\npatchDef2\n{\ncommon/clip\n'
    with pytest.raises(ValueError, match="unterminated patchDef2 block"):
        map_q1.parse(source)


def test_parse_rejects_excessive_brush_face_count(monkeypatch) -> None:
    monkeypatch.setattr(map_q1, "MAX_BRUSH_FACES", 2)
    face = "( 0 0 0 ) ( 1 0 0 ) ( 0 1 0 ) stone 0 0 0 1 1"
    source = '{\n"classname" "worldspawn"\n{\n' + "\n".join([face] * 3) + "\n}\n}"

    with pytest.raises(ValueError, match="maximum face count 2"):
        map_q1.parse(source)


@pytest.mark.parametrize("token,name", [
    ("{fence01", "{fence01"), ("+0b{x}", "+0b{x}"), ("sky(1)", "sky(1)"),
    ('"dir name/wall"', "dir name/wall"),
])
def test_only_whitespace_ends_a_texture_name(token: str, name: str) -> None:
    """Masked textures start with ``{``; id's tools split names on whitespace."""
    standard = map_q1.parse(CUBE_MAP.replace("BRICK1", token))
    assert {face.tex.name for face in standard.entities[0].brushes[0].faces} == {name}
    assert len(standard.entities) == 2
    valve = map_q1.parse(VALVE_FACE.replace("BASE1", token))
    assert {face.tex.name for face in valve.entities[0].brushes[0].faces} == {name}
    assert all(face.tex.is_valve220 for face in valve.entities[0].brushes[0].faces)


def test_missing_texture_name_raises() -> None:
    with pytest.raises(ValueError):
        map_q1.parse(CUBE_MAP[:CUBE_MAP.index("BRICK1")])


@pytest.mark.parametrize("opening", ["patchDef2\n{\n", "patchDef2 {"])
def test_masked_name_does_not_open_a_block(opening: str) -> None:
    source = ('{\n"classname" "worldspawn"\n{\n' + opening
              + '{fence\n( 3 3 0 0 0 )\n(\n)\n}\n}\n}\n{\n"classname" "light"\n}\n')
    if opening.endswith(" {"):
        source = source.replace("{{fence", "{ {fence")
    mf = map_q1.parse(source)
    assert [entity.properties["classname"] for entity in mf.entities] == ["worldspawn", "light"]
    assert mf.entities[0].brushes[0].raw_payload.count("{fence") == 1
