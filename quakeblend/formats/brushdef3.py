"""Brush-primitive parser and serializer (``brushDef`` and ``brushDef3``).

Both block kinds pair a plane with a 2×3 texture matrix. They differ in how the
plane is written:

* ``brushDef`` (Quake 3) uses three points, like every other Quake face::

      ( p1 ) ( p2 ) ( p3 ) ( ( a b c ) ( d e f ) ) TEXNAME contents flags value

* ``brushDef3`` (Doom 3, Quake 4) uses the plane equation
  ``normal · p + d = 0``::

      ( nx ny nz d ) ( ( a b c ) ( d e f ) ) "TEXNAME" contents flags value

The matrix maps a point, projected onto the two axes from
:func:`primitive_axes`, straight to normalised texture coordinates::

    x, y = p · tex_x, p · tex_y
    s = a * x + b * y + c
    t = d * x + e * y + f

The matrix is kept on :class:`~quakeblend.formats.map_q1.TexInfo.tex_matrix`, so
mesh import can apply it exactly. Conversion to a Standard face for Q1/Q2 export
is lossy; see :func:`to_standard_face`.
"""

from __future__ import annotations

import math
from typing import List

from .common import Plane, Vec3, parse_finite_float, tokenize_block, unquote
from .map_q1 import MapBrush, MapFace, TexInfo


PRIMITIVE_KINDS = ("brushDef", "brushDef3")


# ----------------------------------------------------------- base axes table


# Mirror of the idTech ``baseaxis`` lookup behind Standard texture projection.
# Each row is ``(reference_normal, s_axis, t_axis)``; the row whose reference
# normal has the largest positive dot with the face normal wins.
_BASE_AXES: tuple[tuple[Vec3, Vec3, Vec3], ...] = (
    (Vec3(0, 0, 1),  Vec3(1, 0, 0),  Vec3(0, -1, 0)),   # floor
    (Vec3(0, 0, -1), Vec3(1, 0, 0),  Vec3(0, -1, 0)),   # ceiling
    (Vec3(1, 0, 0),  Vec3(0, 1, 0),  Vec3(0, 0, -1)),   # west wall
    (Vec3(-1, 0, 0), Vec3(0, 1, 0),  Vec3(0, 0, -1)),   # east wall
    (Vec3(0, 1, 0),  Vec3(1, 0, 0),  Vec3(0, 0, -1)),   # south wall
    (Vec3(0, -1, 0), Vec3(1, 0, 0),  Vec3(0, 0, -1)),   # north wall
)


def base_axes_for_normal(normal: Vec3) -> tuple[Vec3, Vec3]:
    """Return the ``(s_axis, t_axis)`` pair selected by Quake's ``baseaxis``."""
    best_dot = -1.0
    best_s = _BASE_AXES[0][1]
    best_t = _BASE_AXES[0][2]
    for ref, s, t in _BASE_AXES:
        d = normal.dot(ref)
        if d > best_dot:
            best_dot = d
            best_s = s
            best_t = t
    return best_s, best_t


def base_axis_components(normal: Vec3, axis: Vec3) -> tuple[float, float, float]:
    """Decompose ``axis`` into the Standard S/T axes plus the face normal."""
    s_base, t_base = base_axes_for_normal(normal)
    determinant = s_base.dot(t_base.cross(normal))
    if abs(determinant) <= 1e-9:
        raise ValueError("face basis is degenerate")
    return (
        axis.dot(t_base.cross(normal)) / determinant,
        axis.dot(normal.cross(s_base)) / determinant,
        axis.dot(s_base.cross(t_base)) / determinant,
    )


def primitive_axes(normal: Vec3) -> tuple[Vec3, Vec3]:
    """Return the ``(tex_x, tex_y)`` axes brush primitives are projected on.

    Same construction as ``ComputeAxisBase`` in q3map2 and Doom 3: rotate X onto
    the face normal and carry Y and -Z along. These lie in the face plane, unlike
    the Standard axes from :func:`base_axes_for_normal`.
    """
    x, y, z = (0.0 if abs(value) < 1e-6 else value for value in normal)
    pitch = -math.atan2(z, math.hypot(x, y))
    yaw = math.atan2(y, x)
    return (
        Vec3(-math.sin(yaw), math.cos(yaw), 0.0),
        Vec3(-math.sin(pitch) * math.cos(yaw),
             -math.sin(pitch) * math.sin(yaw),
             -math.cos(pitch)),
    )


def primitive_uv(tex: TexInfo, point: Vec3, normal: Vec3) -> tuple[float, float]:
    """Return the normalised ``(s, t)`` of ``point`` on a brush-primitive face."""
    assert tex.tex_matrix is not None
    tex_x, tex_y = primitive_axes(normal)
    x, y = point.dot(tex_x), point.dot(tex_y)
    (a, b, c), (d, e, f) = tex.tex_matrix
    return a * x + b * y + c, d * x + e * y + f


# -------------------------------------------------- plane → three points


def _three_points_from_plane(plane: Plane) -> tuple[Vec3, Vec3, Vec3]:
    """Synthesize three plane points usable for :class:`MapFace`.

    The points are picked so :meth:`Plane.from_points` round-trips back to
    the same normal (within float tolerance).
    """
    n = plane.normal
    # Pick a stable up vector that is not parallel to the normal.
    if abs(n.x) < 0.5 and abs(n.y) < 0.5:
        up = Vec3(1, 0, 0)
    else:
        up = Vec3(0, 0, 1)
    s_axis = up.cross(n).normalized()
    t_axis = n.cross(s_axis).normalized()
    origin = n * plane.dist
    # Scale by 64 so the points land on the typical Quake grid; magnitude
    # does not matter for plane reconstruction but helps editors.
    a = origin
    b = origin + s_axis * 64.0
    c = origin + t_axis * 64.0
    # Quake winding: ``Plane.from_points`` uses ``(c - a) x (b - a)``.
    # Order the three points so the resulting normal matches ``plane.normal``.
    # Try (a, b, c); if the normal flips, swap b and c.
    test = Plane.from_points(a, b, c)
    if test.normal.dot(plane.normal) < 0.0:
        b, c = c, b
    return a, b, c


# ----------------------------------------------------------------- parsing


def parse_primitive_block(payload: str, kind: str) -> MapBrush:
    """Parse the inner body of a ``brushDef`` or ``brushDef3`` block."""
    if kind not in PRIMITIVE_KINDS:
        raise ValueError(f"unknown brush primitive {kind!r}")
    tokens = tokenize_block(payload)
    faces: List[MapFace] = []
    i = 0
    n = len(tokens)

    def expect(want: str) -> None:
        nonlocal i
        got = tokens[i] if i < n else "<eof>"
        if got != want:
            raise ValueError(f"expected {want!r}, got {got!r}")
        i += 1

    def numbers(count: int, what: str) -> tuple[float, ...]:
        nonlocal i
        expect("(")
        values = tuple(
            parse_finite_float(tokens[i + offset], context=f"{kind} {what}")
            for offset in range(count)
        )
        i += count
        expect(")")
        return values

    # Editors may store quoted key/value pairs ahead of the first face.
    while i < n and tokens[i].startswith('"'):
        i += 2

    while i < n:
        if faces and tokens[i] != "(":
            break
        try:
            if kind == "brushDef3":
                nx, ny, nz, d = numbers(4, "plane")
                p1, p2, p3 = _three_points_from_plane(Plane(Vec3(nx, ny, nz), -d))
            else:
                p1, p2, p3 = (Vec3(*numbers(3, "plane point")) for _ in range(3))
            expect("(")
            tex_matrix = (numbers(3, "matrix"), numbers(3, "matrix"))
            expect(")")
            # Texture name + optional ``contents flags value``.
            name = unquote(tokens[i])
            i += 1
            trailing: List[int] = []
            while i < n and len(trailing) < 3 and tokens[i] != "(":
                tok = tokens[i]
                try:
                    trailing.append(
                        int(tok) if "." not in tok and "e" not in tok and "E" not in tok
                        else int(float(tok))
                    )
                except ValueError:
                    break
                i += 1
            contents, surface_flags, value = (*trailing, 0, 0, 0)[:3]
            tex = TexInfo(
                name=name,
                tex_matrix=tex_matrix,
                contents=contents, surface_flags=surface_flags, value=value,
                has_q2_trailing_fields=bool(trailing),
            )
            faces.append(MapFace(p1=p1, p2=p2, p3=p3, tex=tex))
        except (IndexError, ValueError) as exc:
            raise ValueError(
                f"malformed {kind} face near token {i}: {exc}"
            ) from exc

    return MapBrush(faces=faces, raw_kind=kind, raw_payload=payload)


def parse_primitive_brush(brush: MapBrush) -> MapBrush:
    """Return ``brush`` with its faces parsed, reading ``raw_payload`` if needed."""
    if brush.faces and all(face.tex.is_brush_primitive for face in brush.faces):
        return brush
    return parse_primitive_block(brush.raw_payload, brush.raw_kind)


# --------------------------------------------------------------- serialize


def _fmt_num(x: float) -> str:
    """Format a float compactly (no trailing zeros, no scientific notation)."""
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return f"{x:.10f}".rstrip("0").rstrip(".")


def _fmt_group(values) -> str:
    return "( " + " ".join(_fmt_num(value) for value in values) + " )"


def _identity_matrix(scale: float = 1.0 / 64.0
                     ) -> tuple[tuple[float, float, float],
                                tuple[float, float, float]]:
    return ((scale, 0.0, 0.0), (0.0, scale, 0.0))


def serialize_primitive_face(face: MapFace, kind: str) -> str:
    if kind == "brushDef3":
        plane = face.plane
        planes = [_fmt_group((*plane.normal, -plane.dist))]
        name = f'"{face.tex.name}"'
    else:
        planes = [_fmt_group(point) for point in (face.p1, face.p2, face.p3)]
        name = face.tex.name
    row_s, row_t = face.tex.tex_matrix or _identity_matrix()
    return " ".join([
        *planes,
        f"( {_fmt_group(row_s)} {_fmt_group(row_t)} )",
        name,
        str(int(face.tex.contents)),
        str(int(face.tex.surface_flags)),
        str(int(face.tex.value)),
    ])


def serialize_primitive_brush(brush: MapBrush, *, indent: str = "  ") -> str:
    """Emit a ``brushDef``/``brushDef3`` block (without the outer brush braces)."""
    lines = [brush.raw_kind, "{"]
    for face in brush.faces:
        lines.append(indent + serialize_primitive_face(face, brush.raw_kind))
    lines.append("}")
    return "\n".join(lines)


# ------------------------------------- brush primitive → Standard face helper


DEFAULT_TEXTURE_SIZE = (64, 64)


def to_standard_face(face: MapFace,
                     texture_size: tuple[int, int] = DEFAULT_TEXTURE_SIZE) -> MapFace:
    """Best-effort conversion of a brush-primitive face to a Standard face.

    The matrix yields normalised coordinates while Standard projection counts
    texels, so the result depends on ``texture_size``. It is exact when the
    mapping, seen along the Standard projection axis, is a rotation plus
    independent S/T scales; anything sheared is approximated.
    """
    if face.tex.tex_matrix is None:
        return face
    plane = face.plane
    tex_x, tex_y = primitive_axes(plane.normal)

    # Texels per unit along the Standard S/T axes. The part along the normal is
    # the same for every point on the plane, so it belongs in the offset.
    rows = []
    for (x, y, offset), size in zip(face.tex.tex_matrix, texture_size):
        s, t, along_normal = base_axis_components(plane.normal, tex_x * x + tex_y * y)
        rows.append((s * size, t * size, (offset + along_normal * plane.dist) * size))
    (ss, st, xoffset), (ts, tt, yoffset) = rows

    # Standard rows are (cos, -sin) / xscale and (sin, cos) / yscale.
    s_length = math.hypot(ss, st)
    angle = math.atan2(-st, ss) if s_length > 1e-9 else math.atan2(ts, tt)
    t_length = math.copysign(math.hypot(ts, tt), ts * math.sin(angle) + tt * math.cos(angle))
    tex = TexInfo(
        name=face.tex.name,
        xoffset=xoffset, yoffset=yoffset,
        rotation=math.degrees(angle),
        xscale=1.0 / s_length if s_length > 1e-9 else 1.0,
        yscale=1.0 / t_length if abs(t_length) > 1e-9 else 1.0,
        contents=face.tex.contents,
        surface_flags=face.tex.surface_flags,
        value=face.tex.value,
        has_q2_trailing_fields=face.tex.has_q2_trailing_fields,
    )
    return MapFace(p1=face.p1, p2=face.p2, p3=face.p3, tex=tex)
