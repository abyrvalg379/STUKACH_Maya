# -*- coding: utf-8 -*-
"""
STUKACH Maya — mesh snapshot builder.

Builds an immutable per-mesh snapshot in TWO iterator passes (faces, edges)
plus one points read. Snapshot-driven checks (see core.SnapshotCheck) consume
the snapshot instead of re-iterating the mesh themselves — N checks cost one
traversal, not N.

Pure data, no check logic. Component-id space matches Maya's:
face index = polygonId, edge index = edgeId, vertex index = vertId.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import maya.api.OpenMaya as om
import maya.cmds as cmds


from stukach_core.model import MeshSnapshot  # the DCC-free core model


# MFnMesh.getPoints() and the translation column of cmds.xform(matrix=True,
# ws=True) are in Maya's internal centimetres regardless of the scene linear
# unit. The core snapshot contract is in scene units (Blender world units), so
# divide by this factor before filling points/world_matrix.
_SCENE_UNIT_CM = {
    "m": 100.0, "meter": 100.0, "meters": 100.0,
    "cm": 1.0, "centimeter": 1.0, "centimeters": 1.0,
    "mm": 0.1, "millimeter": 0.1, "millimeters": 0.1,
    "in": 2.54, "inch": 2.54, "inches": 2.54,
    "ft": 30.48, "foot": 30.48, "feet": 30.48,
    "yd": 91.44, "yard": 91.44, "yards": 91.44,
}


def _internal_cm_per_scene_unit() -> float:
    """How many Maya internal centimetres make one scene linear unit."""
    try:
        linear = cmds.currentUnit(query=True, linear=True, fullName=True)
        return _SCENE_UNIT_CM.get(str(linear).lower(), 1.0)
    except Exception:
        return 1.0


def build_snapshot(dag_path: om.MDagPath, transform: str,
                   want_area: bool = True, want_lamina: bool = True,
                   want_starlike: bool = True, want_uvs: bool = True) -> MeshSnapshot:
    """One-traversal-per-mesh snapshot. Read-only, no cmds.* in hot loops.

    The per-face flags (area / lamina / starlike / uvs) are the EXPENSIVE part
    — request only what the currently enabled checks need. The dataclass lists
    stay complete (filled with safe defaults) so snapshot checks can always
    read them."""
    mesh = om.MFnMesh(dag_path)
    shape = mesh.fullPathName()
    short = transform.split("|")[-1]
    namespace = short.rsplit(":", 1)[0] if ":" in short else ""
    shape_short = shape.split("|")[-1]

    # ── pass 1: faces (verts, area, lamina, starlike, uvs) ────────────────────
    face_it = om.MItMeshPolygon(dag_path)
    face_verts: List[Tuple[int, ...]] = []
    face_area: List[float] = []
    face_lamina: List[bool] = []
    face_starlike: List[bool] = []
    face_uvs: List[Optional[Tuple[float, ...]]] = []
    while not face_it.isDone():
        face_verts.append(tuple(face_it.getVertices()))
        face_area.append(face_it.getArea() if want_area else 0.0)
        face_lamina.append(face_it.isLamina() if want_lamina else False)
        face_starlike.append(face_it.isStarlike() if want_starlike else False)
        if face_it.hasUVs():
            if want_uvs:
                # core contract: flat [u0, v0, u1, v1, ...] per face —
                # getUVs() returns (u, v, w) MFloatArrays, interleave them
                u_arr, v_arr = face_it.getUVs()[:2]
                face_uvs.append(tuple(c for pair in zip(u_arr, v_arr) for c in pair))
            else:
                face_uvs.append(())
        else:
            face_uvs.append(None)
        face_it.next()

    # ── points (for zero-length edges, world-space checks, texel density) ───────
    unit_cm = _internal_cm_per_scene_unit()
    pts = mesh.getPoints()
    points = [(p.x / unit_cm, p.y / unit_cm, p.z / unit_cm) for p in pts]

    # ── pass 2: edges (pairs, smooth, connected faces) ─────────────────────────
    edges: List[Tuple[int, int]] = []
    edge_smooth: List[bool] = []
    edge_conn: List[int] = []
    edge_it = om.MItMeshEdge(dag_path)
    while not edge_it.isDone():
        e = edge_it.index()   # int edgeId (currentItem() returns MObject)
        vs = mesh.getEdgeVertices(e)
        edges.append((vs[0], vs[1]))
        edge_smooth.append(edge_it.isSmooth)
        edge_conn.append(edge_it.numConnectedFaces())
        edge_it.next()

    # ── per-face material index (for uv_material_udim) ────────────────────────
    try:
        _shaders, face_mat = mesh.getConnectedShaders(0)
        face_mat = [int(i) for i in face_mat]
    except Exception:
        face_mat = []

    # ── scene surroundings (cheap cmds queries, once per object) ──────────────
    layers = [
        l for l in (cmds.listConnections(transform, type="displayLayer") or [])
        if l != "defaultLayer"
    ]
    parents = cmds.listRelatives(transform, parent=True, fullPath=True) or []
    parent_types = [cmds.nodeType(pt) for pt in parents]

    # cmds.xform packs its 4x4 as 3x3 rows + translation + 1 (translation in
    # elements 12..14); the core expects the Blender row-major layout with
    # translation in elements 3/7/11 — repack, otherwise every world-space
    # rule (origin_at_zero, uncentered_pivots, z_fighting_inter, texel
    # density) reads a zeroed translation and a transposed rotation
    m = cmds.xform(transform, q=True, matrix=True, ws=True)
    mat = (m[0], m[1], m[2], m[12] / unit_cm,
           m[4], m[5], m[6], m[13] / unit_cm,
           m[8], m[9], m[10], m[14] / unit_cm,
           0.0, 0.0, 0.0, 1.0)
    rp = cmds.xform(transform, q=True, rotatePivot=True, ws=True)

    return MeshSnapshot(
        node=transform,
        shape=shape,
        short_name=short,
        shape_short=shape_short,
        namespace=namespace,
        layers=layers,
        points=points,
        face_verts=face_verts,
        face_area=face_area,
        face_lamina=face_lamina,
        face_starlike=face_starlike,
        face_uvs=face_uvs,
        edges=edges,
        edge_smooth=edge_smooth,
        edge_conn=edge_conn,
        face_mat=face_mat,
        uv_set_count=mesh.numUVSets,
        world_matrix=tuple(mat),
        rotate_pivot=tuple(rp),
        parent_types=parent_types,
        scene={},
    )


def build_scene_ctx(objects: Dict[str, "object"]) -> Dict:
    """Scene-level context shared by snapshot checks (name maps etc.)."""
    names: Dict[str, int] = {}
    for t in objects:
        short = t.split("|")[-1]
        names[short] = names.get(short, 0) + 1
    return {"short_names": names}


def edge_length(points, edge: Tuple[int, int]) -> float:
    a, b = points[edge[0]], points[edge[1]]
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5
