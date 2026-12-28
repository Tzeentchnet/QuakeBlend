"""Runner for the BSP import operator (Q1 v29, Q2 IBSP38, Q3 IBSP46)."""

from __future__ import annotations

import struct
import hashlib
from pathlib import Path
from typing import Sequence

import bpy

from ..formats import bsp_q1, bsp_q2, bsp_q3, palette as palette_mod, patch as patch_mod, wal as wal_mod
from ..formats.common import Vec3
from ..formats.entities import parse_origin
from ..utils.constants import (
    BSP_VERSION_Q1, BSP_VERSION_Q2, BSP_VERSION_Q3, BSP_VERSION_GOLDSRC,
    CAMERA_ENTITY_CLASSNAMES, IBSP_MAGIC,
)
from ..utils import log as qb_log, paths as qb_paths
from . import builder_entities, builder_geometry, builder_materials, builder_q3_materials
from .prefs import get_prefs
from .import_options import ImportState
from .import_progress import ImportProgress
from ..utils.import_options import is_trigger


def _set_bsp_source_metadata(root: bpy.types.Collection, filepath: Path,
                             game: str) -> None:
    source_path = qb_paths.resolved_source_path(filepath)
    root["qb_source_bsp"] = str(source_path)
    root["qb_source_identity"] = qb_paths.canonical_source_identity(source_path)
    root["qb_source_game"] = game


def _resolve_texture_root(operator: bpy.types.Operator,
                          context: bpy.types.Context) -> Path | None:
    """Use the operator's texture_root if set, else the addon preference."""
    raw = (getattr(operator, "texture_root", "") or "").strip()
    if not raw:
        try:
            raw = (get_prefs(context).default_texture_root or "").strip()
        except (KeyError, AttributeError):
            raw = ""
    return Path(raw) if raw else None


def _entities_by_model(entities: list[dict[str, str]]) -> dict[int, dict[str, str]]:
    """Map submodel index to the brush entity owning it (``"model": "*3"``)."""
    out: dict[int, dict[str, str]] = {}
    for entity in entities:
        model = str(entity.get("model", ""))
        if not model.startswith("*"):
            continue
        try:
            index = int(model[1:])
        except ValueError:
            continue
        out.setdefault(index, entity)
    return out


def _flip_v(uv: tuple[float, float]) -> tuple[float, float]:
    """Convert a top-down texture UV to Blender's bottom-up convention."""
    return uv[0], 1.0 - uv[1]


def _compact_polygons(vertices: Sequence[Vec3],
                      polygons: Sequence[Sequence[int]],
                      ) -> tuple[list[Vec3], list[list[int]]]:
    """Drop vertices unused by *polygons* and remap the polygon indices.

    Submodels index into the shared BSP vertex buffer, so a per-model mesh
    would otherwise carry every vertex in the map as loose geometry.
    """
    remap: dict[int, int] = {}
    out_polys = [[remap.setdefault(i, len(remap)) for i in poly] for poly in polygons]
    out_verts: list[Vec3] = [Vec3(0.0, 0.0, 0.0)] * len(remap)
    for old, new in remap.items():
        out_verts[new] = vertices[old]
    return out_verts, out_polys


def _model_of_face(models: Sequence, face_count: int) -> list[int]:
    """Return a per-face lookup of the submodel that owns it."""
    out = [0] * face_count
    for model_index, model in enumerate(models):
        stop = min(model.first_face + model.face_count, face_count)
        for face_index in range(max(model.first_face, 0), stop):
            out[face_index] = model_index
    return out


def _submodel_location(owner: dict[str, str] | None, scale: float,
                       state) -> tuple[float, float, float]:
    """Return where the engine draws the submodel owned by ``owner``.

    Compilers store an entity's brushes relative to its ``origin``.
    """
    if not owner or not owner.get("origin"):
        return 0.0, 0.0, 0.0
    try:
        x, y, z = parse_origin(owner["origin"])
    except ValueError as exc:
        if state:
            state.warn(f"{owner.get('classname', 'entity')} {owner.get('model')}: {exc}; "
                       "leaving its brushes at the map origin")
        return 0.0, 0.0, 0.0
    return x * scale, y * scale, z * scale


def _build_submodel_objects(entities: list[dict[str, str]],
                            models: Sequence,
                            face_records: Sequence[tuple],
                            vertices: Sequence[Vec3],
                            material_list: Sequence[bpy.types.Material],
                            collection: bpy.types.Collection,
                            stem: str,
                            *, face_count: int, scale: float,
                            import_brush_entities: bool = True, q3_bsp=None,
                            q3_materials=None, state=None,
                            progress: ImportProgress | None = None,
                            progress_range: tuple[int, int] = (0, 0)) -> set[int]:
    """Build one mesh object per BSP submodel; model 0 is the world.

    ``face_records`` are ``(face_index, polygon, material_slot, uvs)`` tuples,
    with polygons in BSP order. Splitting on the models lump keeps brush
    entities (doors, platforms, triggers) selectable instead of welding them
    into the world mesh. Returns the indices of the models that were built or
    counted as skipped, whose entities need no object of their own.
    """
    owner_of_model = _entities_by_model(entities)
    model_of_face = _model_of_face(models, face_count)
    grouped: dict[int, list[tuple]] = {}
    skipped_models = set()
    for record in face_records:
        model_index = model_of_face[record[0]]
        if model_index != 0 and not import_brush_entities:
            continue
        if state and not state.options.model_allowed(model_index, owner_of_model.get(model_index, {})):
            if not state.options.worldspawn_only:
                skipped_models.add(model_index)
            continue
        # BSP faces run clockwise seen from the front; Blender expects the
        # opposite, or every surface faces away from the player.
        face_index, polygon, slot, uvs = record
        grouped.setdefault(model_index, []).append((face_index, polygon[::-1], slot, uvs[::-1]))

    if state:
        state.counts["skipped"] += len(skipped_models)
    model_indices = sorted(grouped)
    for progress_index, model_index in enumerate(model_indices, start=1):
        selected = grouped[model_index]
        model_verts, model_polys = _compact_polygons(
            vertices, [record[1] for record in selected]
        )
        owner = owner_of_model.get(model_index)
        if model_index == 0:
            name = stem
        elif owner is not None:
            name = f"{stem}_{owner.get('classname', 'model')}_{model_index}"
        else:
            name = f"{stem}_model_{model_index}"
        obj = builder_geometry.build_bsp_geometry(
            name=name,
            vertices=model_verts,
            face_polygons=model_polys,
            face_materials=[record[2] for record in selected],
            face_uvs=[record[3] for record in selected],
            collection=collection,
            material_list=material_list,
            scale=scale,
            corner_channels=[[
                (*_flip_v(q3_bsp.vertices[index].lm_uv),
                 *(value / 255 for value in q3_bsp.vertices[index].color),
                 *q3_bsp.vertices[index].normal)
                for index in record[1]] for record in selected] if q3_bsp else None,
            source_faces=[record[0] for record in selected] if q3_bsp else None,
            shader_indices=[q3_bsp.faces[record[0]].texture for record in selected] if q3_bsp else None,
        )
        obj["qb_bsp_model_index"] = model_index
        if model_index != 0:
            obj.location = _submodel_location(owner, scale, state)
        if owner is not None:
            builder_entities.tag_entity_properties(obj, owner)
        if state:
            state.mark(obj, {"trigger"} if is_trigger(owner or {}) else set())
        if q3_materials is not None:
            q3_materials.apply(obj)
        if progress is not None:
            progress.update(
                progress_index,
                len(model_indices),
                start=progress_range[0],
                end=progress_range[1],
            )
    return skipped_models | set(model_indices)


def _build_bsp_entities(operator: bpy.types.Operator,
                        entities: list[dict[str, str]],
                        root: bpy.types.Collection,
                        stem: str,
                        *, scale: float, game: str = "q1", state=None,
                        handled_models: set[int] = frozenset(),
                        progress: ImportProgress | None = None,
                        progress_range: tuple[int, int] = (0, 0)) -> None:
    if not getattr(operator, "import_entities", True) or (state and state.options.worldspawn_only):
        return
    light_multiplier = float(getattr(operator, "light_energy", 1.0))
    if state:
        ent_coll = state.collection(root, f"{stem}_Entities")
    else:
        ent_coll = bpy.data.collections.new(f"{stem}_Entities")
        root.children.link(ent_coll)
    # A submodel's mesh already stands for its entity and carries its properties.
    handled_owners = {id(owner) for index, owner in _entities_by_model(entities).items()
                    if index in handled_models}
    for progress_index, entity in enumerate(entities, start=1):
        if progress is not None:
            progress.update(
                progress_index,
                len(entities),
                start=progress_range[0],
                end=progress_range[1],
            )
        if id(entity) in handled_owners or (
                game == "goldsrc" and entity.get("model", "").startswith("*")):
            continue
        classname = entity.get("classname", "entity")
        categories = {"trigger"} if is_trigger(entity) else set()
        if state and state.options.disposition(categories) == "SKIP":
            if entity.get("origin"):
                try:
                    builder_entities.parse_origin(entity["origin"])
                except ValueError:
                    pass
                else:
                    state.counts["skipped"] += 1
            continue
        if not getattr(operator, "import_lights", True) and classname.startswith("light"):
            continue
        if not getattr(operator, "import_cameras", True) and classname in CAMERA_ENTITY_CLASSNAMES:
            continue
        obj = builder_entities.build_entity(
            entity,
            ent_coll,
            scale=scale,
            light_multiplier=light_multiplier,
            game=game,
            operator=operator,
        )
        if state:
            state.mark(obj, categories)


def _detect_version(filepath: Path) -> tuple[str, int]:
    with open(filepath, "rb") as fh:
        head = fh.read(8)
    if len(head) < 4:
        raise ValueError("file too short to contain a BSP header")
    if head[:4] == IBSP_MAGIC:
        if len(head) < 8:
            raise ValueError("file too short to contain an IBSP version")
        version = struct.unpack("<i", head[4:8])[0]
        if version == BSP_VERSION_Q2:
            return "q2", version
        if version == BSP_VERSION_Q3:
            return "q3", version
        raise ValueError(f"unsupported IBSP version {version}")
    version = struct.unpack("<i", head[:4])[0]
    if version == BSP_VERSION_Q1:
        return "q1", version
    if version == BSP_VERSION_GOLDSRC:
        return "goldsrc", version
    raise ValueError(f"unrecognised BSP signature (first int = {version})")


def _build_q1_materials(bsp: bsp_q1.Bsp,
                        source_path: Path, *,
                        progress: ImportProgress | None = None,
                        ) -> dict[int, bpy.types.Material]:
    pal = palette_mod.load_bundled("q1")
    out: dict[int, bpy.types.Material] = {}
    for idx, mt in enumerate(bsp.miptextures):
        if progress is not None:
            progress.update(idx + 1, len(bsp.miptextures), start=150, end=300)
        if mt is None:
            continue
        # Adapt to the wad miptex shape used by builder_materials.
        from ..formats.wad import MipTexture as WadMip
        mip = WadMip(name=mt.name, width=mt.width, height=mt.height,
                     pixels=mt.pixels, mip_pixels=(mt.pixels, b"", b"", b""),
                     palette=None)
        source_key = qb_paths.file_asset_key(
            source_path,
            namespace="q1-bsp",
            member=f"{idx}:{mt.name}",
        )
        out[idx] = builder_materials.material_from_miptex(
            mip,
            pal,
            source_key=source_key,
        )
    return out


def _project_face_uvs(bsp: bsp_q1.Bsp, face: bsp_q1.Face,
                      poly_indices: list[int]) -> list[tuple[float, float]]:
    if face.texinfo_id < 0 or face.texinfo_id >= len(bsp.texinfos):
        return [(0.0, 0.0)] * len(poly_indices)
    ti = bsp.texinfos[face.texinfo_id]
    mt = bsp.miptextures[ti.miptex_index] if 0 <= ti.miptex_index < len(bsp.miptextures) else None
    w = mt.width if mt is not None else 64
    h = mt.height if mt is not None else 64
    out: list[tuple[float, float]] = []
    for vi in poly_indices:
        v = bsp.vertices[vi]
        u = (v.dot(ti.s_axis) + ti.s_offset) / max(w, 1)
        t = (v.dot(ti.t_axis) + ti.t_offset) / max(h, 1)
        out.append((u, 1.0 - t))
    return out


def _import_q1(operator: bpy.types.Operator, context: bpy.types.Context,
               filepath: Path, *, progress: ImportProgress) -> None:
    state = ImportState(operator, context, bsp=True)
    scale = float(getattr(operator, "scale", 1.0 / 32.0))
    bsp = bsp_q1.read_path(filepath)
    bsp.validate()
    progress.phase(150)
    create_materials = bool(getattr(operator, "create_materials", True))
    materials_by_miptex = (
        _build_q1_materials(bsp, filepath, progress=progress)
        if create_materials else {}
    )
    progress.phase(300)

    # Build a flat material list + per-face material index.
    material_list: list[bpy.types.Material] = []
    miptex_to_slot: dict[int, int] = {}
    for idx, mat in materials_by_miptex.items():
        miptex_to_slot[idx] = len(material_list)
        material_list.append(mat)

    face_records: list[tuple] = []
    missing_texture_slot: int | None = None
    missing_texture_faces = 0
    for face_index, face in enumerate(bsp.faces):
        progress.update(face_index + 1, len(bsp.faces), start=300, end=600)
        poly = bsp.face_polygon(face)
        if len(poly) < 3:
            continue
        ti_idx = bsp.texinfos[face.texinfo_id].miptex_index if 0 <= face.texinfo_id < len(bsp.texinfos) else -1
        material_slot = miptex_to_slot.get(ti_idx) if create_materials else -1
        if material_slot is None:
            missing_texture_faces += 1
            if missing_texture_slot is None:
                missing_texture_slot = len(material_list)
                material_list.append(
                    builder_materials.get_or_create_placeholder_material(
                        "Missing BSP texture",
                        asset_key=(
                            qb_paths.file_asset_key(
                                filepath,
                                namespace="q1-bsp",
                                member="missing-miptex",
                            )
                            + "|placeholder"
                        ),
                    )
                )
            material_slot = missing_texture_slot
        face_records.append((
            face_index,
            poly,
            material_slot,
            _project_face_uvs(bsp, face, poly),
        ))

    if missing_texture_faces:
        qb_log.report(
            operator,
            {"WARNING"},
            f"Assigned a placeholder material to {missing_texture_faces} "
            "Q1 BSP face(s) with missing texture data",
        )

    scene = context.scene
    root = bpy.data.collections.new(filepath.stem)
    scene.collection.children.link(root)
    _set_bsp_source_metadata(root, filepath, "q1")
    geom_coll = state.collection(root, f"{filepath.stem}_Geometry")

    handled_models = _build_submodel_objects(
        bsp.entities,
        bsp.models,
        face_records,
        bsp.vertices,
        material_list,
        geom_coll,
        filepath.stem,
        face_count=len(bsp.faces),
        scale=scale,
        import_brush_entities=bool(getattr(operator, "import_brush_entities", True)),
        state=state,
        progress=progress,
        progress_range=(600, 800),
    )
    progress.phase(800)
    _build_bsp_entities(
        operator, bsp.entities, root, filepath.stem, scale=scale, state=state,
        handled_models=handled_models, progress=progress, progress_range=(800, 950),
    )
    progress.phase(950)
    state.finish(root)


def run(operator: bpy.types.Operator, context: bpy.types.Context, filepath: str) -> None:
    with ImportProgress(context.window_manager) as progress:
        _run(operator, context, filepath, progress=progress)


def _run(operator: bpy.types.Operator, context: bpy.types.Context, filepath: str,
         *, progress: ImportProgress) -> None:
    path = Path(filepath)
    flavour, version = _detect_version(path)
    progress.phase(50)
    if flavour == "goldsrc":
        from . import import_runner_goldsrc
        import_runner_goldsrc.run(operator, context, path, progress=progress)
        return
    if flavour == "q1":
        _import_q1(operator, context, path, progress=progress)
        return
    if flavour == "q2":
        _import_q2(operator, context, path, progress=progress)
        return
    if flavour == "q3":
        _import_q3(operator, context, path, progress=progress)
        return
    raise NotImplementedError(
        f"BSP version {version} ({flavour}) import is implemented in a later phase"
    )


# ============================================================ Quake 2 ======


def _build_q2_materials(operator: bpy.types.Operator,
                        bsp: bsp_q2.Bsp,
                        texture_index: qb_paths.TextureRootIndex | None,
                        *, progress: ImportProgress | None = None,
                        ) -> dict[str, bpy.types.Material]:
    pal = palette_mod.load_bundled("q2")
    out: dict[str, bpy.types.Material] = {}
    for index, ti in enumerate(bsp.texinfos):
        if progress is not None:
            progress.update(index + 1, len(bsp.texinfos), start=150, end=300)
        if ti.texture_name in out:
            continue
        info = (
            texture_index.resolve(ti.texture_name, kind="wal")
            if texture_index is not None
            else None
        )
        if info is None:
            # Fallback: blank 64×64 magenta material so the slot index stays valid.
            placeholder = builder_materials.get_or_create_placeholder_material(
                ti.texture_name,
                asset_key=f"placeholder|q2|{ti.texture_name.casefold()}",
            )
            out[ti.texture_name] = placeholder
            continue
        wal_path, _ = info
        try:
            wal = wal_mod.read_wal_path(wal_path)
            source_key = qb_paths.file_asset_key(
                wal_path,
                namespace="wal",
                member=ti.texture_name,
            )
            out[ti.texture_name] = builder_materials.material_from_wal(
                wal,
                pal,
                source_key=source_key,
            )
        except (OSError, ValueError) as exc:
            qb_log.report(
                operator,
                {"WARNING"},
                f"Failed to load WAL texture '{ti.texture_name}' from "
                f"'{wal_path}': {exc}",
            )
            out[ti.texture_name] = (
                builder_materials.get_or_create_placeholder_material(
                    ti.texture_name,
                    asset_key=(
                        "placeholder|q2-load-failed|"
                        f"{wal_path.as_posix().casefold()}|"
                        f"{ti.texture_name.casefold()}"
                    ),
                )
            )
    return out


def _project_q2_face_uvs(bsp: bsp_q2.Bsp, face: bsp_q2.Face,
                         poly_indices: list[int],
                         texture_sizes: dict[str, tuple[int, int]]) -> list[tuple[float, float]]:
    if face.texinfo_id < 0 or face.texinfo_id >= len(bsp.texinfos):
        return [(0.0, 0.0)] * len(poly_indices)
    ti = bsp.texinfos[face.texinfo_id]
    w, h = texture_sizes.get(ti.texture_name, (64, 64))
    out: list[tuple[float, float]] = []
    for vi in poly_indices:
        v = bsp.vertices[vi]
        u = (v.dot(ti.u_axis) + ti.u_offset) / max(w, 1)
        t = (v.dot(ti.v_axis) + ti.v_offset) / max(h, 1)
        out.append((u, 1.0 - t))
    return out


def _import_q2(operator: bpy.types.Operator, context: bpy.types.Context,
               filepath: Path, *, progress: ImportProgress) -> None:
    state = ImportState(operator, context, bsp=True)
    scale = float(getattr(operator, "scale", 1.0 / 32.0))
    texture_root = _resolve_texture_root(operator, context)

    bsp = bsp_q2.read_path(filepath)
    bsp.validate()
    progress.phase(150)
    texture_index = (
        qb_paths.TextureRootIndex(texture_root)
        if texture_root is not None
        else None
    )
    create_materials = bool(getattr(operator, "create_materials", True))
    materials_by_name = (
        _build_q2_materials(operator, bsp, texture_index, progress=progress)
        if create_materials else {}
    )

    material_list: list[bpy.types.Material] = []
    name_to_slot: dict[str, int] = {}
    texture_sizes: dict[str, tuple[int, int]] = {}
    for name, mat in materials_by_name.items():
        name_to_slot[name] = len(material_list)
        material_list.append(mat)
        # Pick up image size from the material's first image texture node.
        size = (64, 64)
        if mat.use_nodes and mat.node_tree is not None:
            for node in mat.node_tree.nodes:
                if node.type == "TEX_IMAGE" and node.image is not None:
                    size = (node.image.size[0], node.image.size[1])
                    break
        texture_sizes[name] = size

    if not create_materials and texture_index is not None:
        for name in dict.fromkeys(texinfo.texture_name for texinfo in bsp.texinfos):
            info = texture_index.resolve(name, kind="wal")
            if info is None:
                continue
            wal_path, _ = info
            try:
                texture = wal_mod.read_wal_path(wal_path)
                texture_sizes[name] = (texture.width, texture.height)
            except (OSError, ValueError) as exc:
                qb_log.report(operator, {"WARNING"},
                              f"Failed to read WAL dimensions for '{name}': {exc}")

    progress.phase(300)
    face_records: list[tuple] = []
    for face_index, face in enumerate(bsp.faces):
        progress.update(face_index + 1, len(bsp.faces), start=300, end=600)
        poly = bsp.face_polygon(face)
        if len(poly) < 3:
            continue
        if 0 <= face.texinfo_id < len(bsp.texinfos):
            slot = name_to_slot.get(bsp.texinfos[face.texinfo_id].texture_name, -1)
        else:
            slot = -1
        face_records.append((
            face_index,
            poly,
            slot,
            _project_q2_face_uvs(bsp, face, poly, texture_sizes),
        ))

    scene = context.scene
    root = bpy.data.collections.new(filepath.stem)
    scene.collection.children.link(root)
    _set_bsp_source_metadata(root, filepath, "q2")
    geom_coll = state.collection(root, f"{filepath.stem}_Geometry")

    handled_models = _build_submodel_objects(
        bsp.entities,
        bsp.models,
        face_records,
        bsp.vertices,
        material_list,
        geom_coll,
        filepath.stem,
        face_count=len(bsp.faces),
        scale=scale,
        import_brush_entities=bool(getattr(operator, "import_brush_entities", True)),
        state=state,
        progress=progress,
        progress_range=(600, 800),
    )
    progress.phase(800)
    _build_bsp_entities(
        operator, bsp.entities, root, filepath.stem, scale=scale, state=state,
        handled_models=handled_models, progress=progress, progress_range=(800, 950),
    )
    progress.phase(950)
    state.finish(root)


# ============================================================ Quake 3 ======


def _build_q3_materials(operator: bpy.types.Operator,
                        bsp: bsp_q3.Bsp,
                        texture_index: qb_paths.TextureRootIndex | None,
                        *, progress: ImportProgress | None = None,
                        ) -> list[bpy.types.Material]:
    out: list[bpy.types.Material] = []
    for index, tex in enumerate(bsp.textures):
        if progress is not None:
            progress.update(index + 1, len(bsp.textures), start=150, end=300)
        info = (
            texture_index.resolve(tex.name, kind="image")
            if texture_index is not None
            else None
        )
        if info is None:
            mat = builder_materials.get_or_create_placeholder_material(
                tex.name,
                asset_key=f"placeholder|q3|{tex.name.casefold()}",
            )
        else:
            path, _ = info
            try:
                source_key = qb_paths.file_asset_key(
                    path,
                    namespace="q3-image",
                    member=tex.name,
                )
                mat = builder_materials.material_from_external_image(
                    tex.name,
                    path,
                    source_key=source_key,
                )
            except (OSError, ValueError, RuntimeError) as exc:
                qb_log.report(
                    operator,
                    {"WARNING"},
                    f"Failed to load texture image '{tex.name}' from '{path}': {exc}",
                )
                mat = builder_materials.get_or_create_placeholder_material(
                    tex.name,
                    asset_key=(
                        f"placeholder|q3-load-failed|{path.as_posix().casefold()}|"
                        f"{tex.name.casefold()}"
                    ),
                )
        out.append(mat)
    return out


def _import_q3(operator: bpy.types.Operator, context: bpy.types.Context,
               filepath: Path, *, progress: ImportProgress) -> None:
    state = ImportState(operator, context, bsp=True)
    scale = float(getattr(operator, "scale", 1.0 / 32.0))
    patch_level = int(getattr(operator, "patch_level", 5))
    texture_root = _resolve_texture_root(operator, context)

    bsp = bsp_q3.read_path(filepath)
    bsp.validate()
    progress.phase(150)
    model_of_face = _model_of_face(bsp.models, len(bsp.faces))
    owners = _entities_by_model(bsp.entities)
    included = [state.options.model_allowed(index, owners.get(index, {})) for index in model_of_face]
    create_materials = bool(getattr(operator, "create_materials", True))
    texture_index = (
        qb_paths.TextureRootIndex(texture_root)
        if texture_root is not None and create_materials
        else None
    )
    q3_materials = None
    face_slots = [face.texture for face in bsp.faces]
    if create_materials and getattr(operator, "q3_material_mode", "SHADERS") == "SHADERS":
        q3_materials = builder_q3_materials.Q3Materials(texture_root, context.scene,
            lightmaps=bsp.lightmaps, source_key=hashlib.sha256(filepath.read_bytes()).hexdigest(),
            scale=scale, **state.options.shader_kwargs())
        if q3_materials.baked and not bsp.lightmaps and any(face.lm_index >= 0 for face in bsp.faces):
            state.warn("This BSP keeps its lightmaps in external images, which are not read; "
                       "Baked lighting uses vertex colors")
        material_list = []
        slots = {}
        for index, face in enumerate(bsp.faces):
            progress.update(index + 1, len(bsp.faces), start=150, end=300)
            if not included[index]:
                continue
            lightmap = face.lm_index if 0 <= face.lm_index < len(bsp.lightmaps) else -1
            identity = face.texture, lightmap
            if identity not in slots:
                slots[identity] = len(material_list)
                material_list.append(q3_materials.get(bsp.textures[face.texture].name, lightmap))
            face_slots[index] = slots[identity]
    else:
        material_list = (
            _build_q3_materials(operator, bsp, texture_index, progress=progress)
            if create_materials else []
        )
    progress.phase(300)

    scene = context.scene
    root = bpy.data.collections.new(filepath.stem)
    scene.collection.children.link(root)
    _set_bsp_source_metadata(root, filepath, "q3")
    geom_coll = state.collection(root, f"{filepath.stem}_Geometry")
    root["qb_q3_material_mode"] = "SHADERS" if q3_materials else "DIRECT"

    # Pass 1: polygon + mesh face types use shared vertex buffer.
    poly_records: list[tuple] = []
    skipped_models = set()
    for face_index, face in enumerate(bsp.faces):
        progress.update(face_index + 1, len(bsp.faces), start=300, end=550)
        if not included[face_index]:
            if (not state.options.worldspawn_only and state.options.import_brush_entities
                    and face.type in {bsp_q3.FACE_TYPE_POLY, bsp_q3.FACE_TYPE_MESH}):
                skipped_models.add(model_of_face[face_index])
            continue
        if face.type == bsp_q3.FACE_TYPE_POLY or face.type == bsp_q3.FACE_TYPE_MESH:
            base = face.vertex
            if face.n_meshverts > 0:
                # meshverts are triangle indices relative to face.vertex.
                tri_indices = bsp.meshverts[face.meshvert:face.meshvert + face.n_meshverts]
                # Group into triangles, emit each as a 3-vert poly.
                for k in range(0, len(tri_indices), 3):
                    tri = tri_indices[k:k + 3]
                    if len(tri) == 3:
                        poly_records.append((
                            face_index,
                            [base + tri[0], base + tri[1], base + tri[2]],
                            face_slots[face_index],
                            [_flip_v(bsp.vertices[base + i].tex_uv) for i in tri],
                        ))
                continue
            indices = list(range(base, base + face.n_vertexes))
            if len(indices) >= 3:
                poly_records.append((
                    face_index,
                    indices,
                    face_slots[face_index],
                    [_flip_v(bsp.vertices[i].tex_uv) for i in indices],
                ))

    progress.phase(550)
    state.counts["skipped"] += len(skipped_models)
    handled_models = skipped_models | _build_submodel_objects(
        bsp.entities,
        bsp.models,
        poly_records,
        [v.pos for v in bsp.vertices],
        material_list,
        geom_coll,
        filepath.stem,
        face_count=len(bsp.faces),
        scale=scale,
        import_brush_entities=bool(getattr(operator, "import_brush_entities", True)),
        q3_bsp=bsp if q3_materials else None,
        q3_materials=q3_materials,
        state=state,
        progress=progress,
        progress_range=(550, 700),
    )
    progress.phase(700)

    # Pass 2: patches → tessellated quads, one mesh per patch (preserves
    # the original control grid as a custom property for future round-trip).
    model_of_face = _model_of_face(bsp.models, len(bsp.faces))
    patches_coll: bpy.types.Collection | None = None
    for fi, face in enumerate(bsp.faces):
        progress.update(fi + 1, len(bsp.faces), start=700, end=850)
        if face.type != bsp_q3.FACE_TYPE_PATCH:
            continue
        if not included[fi]:
            if not state.options.worldspawn_only and state.options.import_brush_entities:
                state.counts["skipped"] += 1
            continue
        cw, ch = face.size
        if cw < 3 or ch < 3 or cw * ch != face.n_vertexes:
            continue
        controls: list[patch_mod.Control] = []
        for k in range(face.n_vertexes):
            v = bsp.vertices[face.vertex + k]
            controls.append(patch_mod.Control(pos=v.pos, uv=v.tex_uv,
                channels=(*v.lm_uv, *(value / 255 for value in v.color), *v.normal) if q3_materials else ()))
        patch = patch_mod.Patch(width=cw, height=ch, controls=controls)
        try:
            tess = patch_mod.tessellate(patch, level=patch_level)
        except ValueError as exc:
            qb_log.report(
                operator,
                {"WARNING"},
                f"Skipping patch {filepath.stem}_patch_{fi}: {exc}",
            )
            continue

        if patches_coll is None:
            patches_coll = state.collection(root, f"{filepath.stem}_Patches")
        flipped_quads = [[_flip_v(tess.uvs[i]) for i in q] for q in tess.quads]
        patch_obj = builder_geometry.build_bsp_geometry(
            name=f"{filepath.stem}_patch_{fi}",
            vertices=tess.vertices,
            face_polygons=[list(q) for q in tess.quads],
            face_materials=[face_slots[fi]] * len(tess.quads),
            face_uvs=flipped_quads,
            collection=patches_coll,
            material_list=material_list,
            scale=scale,
            corner_channels=[[
                (tess.channels[index][0], 1 - tess.channels[index][1], *tess.channels[index][2:])
                for index in quad] for quad in tess.quads] if q3_materials else None,
            source_faces=[fi] * len(tess.quads) if q3_materials else None,
            shader_indices=[face.texture] * len(tess.quads) if q3_materials else None,
        )
        # Stash the original control grid for future export.
        patch_obj["qb_patch_control_grid"] = [
            [c.pos.x, c.pos.y, c.pos.z, c.uv[0], c.uv[1]] for c in controls
        ]
        patch_obj["qb_patch_size"] = [cw, ch]
        patch_obj["qb_bsp_model_index"] = model_of_face[fi]
        if model_of_face[fi] != 0:
            patch_obj.location = _submodel_location(owners.get(model_of_face[fi]), scale, state)
        state.mark(patch_obj, {"trigger"} if is_trigger(owners.get(model_of_face[fi], {})) else set())
        if q3_materials:
            q3_materials.apply(patch_obj)

    progress.phase(850)
    if q3_materials:
        for name, diagnostic in q3_materials.diagnostics.items():
            qb_log.report(operator, {"WARNING"}, f"Q3 shader {name}: {diagnostic}")
    _build_bsp_entities(
        operator, bsp.entities, root, filepath.stem, scale=scale, state=state,
        handled_models=handled_models, progress=progress, progress_range=(850, 950),
    )
    progress.phase(950)
    state.finish(root)
