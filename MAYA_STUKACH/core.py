# -*- coding: utf-8 -*-
"""
STUKACH for Maya — checker classes.

All checkers follow the same interface:
    checker.run(dag_path)   -> populates _count and _bad_components
    checker.count           -> int
    checker.bad_components  -> list of component strings ("mesh.f[0]", etc.)
    checker.select()        -> selects bad components in viewport
    checker.metric_text     -> optional extra info string
"""
from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from typing import List, Optional

import maya.cmds as cmds

import stukach_core as _core   # vendored DCC-free core
import maya.api.OpenMaya as om

from . import uv_padding_scene as _padding_scene


# ─── helpers ──────────────────────────────────────────────────────────────────

def _get_dag_path(node: str) -> om.MDagPath:
    sel = om.MSelectionList()
    sel.add(node)
    return sel.getDagPath(0)


def _get_shape(transform: str) -> Optional[str]:
    shapes = cmds.listRelatives(transform, shapes=True, type='mesh', fullPath=True) or []
    return shapes[0] if shapes else None


# ─── base ─────────────────────────────────────────────────────────────────────

# Per-check cap on stored component strings. One hardsurf mesh can flag 300k+
# edges (hard_edges on all-soft meshes) — the full list is memory plus freezes
# in overlay serialization and selection math. Findings over the cap keep an
# honest count and a sampled list for the overlay; Sel is off.
BAD_COMPONENTS_CAP = 5000


class BaseCheck(ABC):
    severity: str = "WARNING"   # "BLOCKER" | "WARNING" | "INFO"

    def __init__(self):
        self._count: int = 0
        self._bad_components: List[str] = []
        self.metric_text: str = ""
        self.note_text: str = ""   # extra row hint (e.g. custom normals) — count stays visible
        self._ran: bool = False   # True after first successful run()
        self._oversize: bool = False

    @property
    def count(self) -> int:
        return self._count

    @property
    def bad_components(self) -> List[str]:
        return self._bad_components

    @property
    def oversize(self) -> bool:
        return self._oversize

    @abstractmethod
    def run(self, dag_path: om.MDagPath) -> None:
        pass

    def clamp_bad_components(self) -> None:
        """Cap stored component strings on oversize findings.

        _count stays honest; _bad_components keeps an evenly spread sample of
        at most BAD_COMPONENTS_CAP strings so the overlay stays representat-
        ive. Sel is off (ui hides the button, select() no-ops). Structured
        fix targets ("attr:", "vgroup:") are never clamped — fixes iterate
        them item by item."""
        bad = self._bad_components
        if len(bad) <= BAD_COMPONENTS_CAP:
            return
        if bad and bad[0].startswith(("attr:", "vgroup:")):
            return
        step = max(1, len(bad) // BAD_COMPONENTS_CAP)
        self._bad_components = bad[::step][:BAD_COMPONENTS_CAP]
        self._oversize = True

    def select(self) -> None:
        if self._oversize:
            return   # oversize: even the sample is too heavy to select
        if self._bad_components:
            cmds.select(self._bad_components, replace=True)
        else:
            cmds.select(clear=True)

    def reset(self) -> None:
        self._count = 0
        self._bad_components = []
        self.metric_text = ""
        self.note_text = ""
        self._ran = False
        self._oversize = False


# ─── TOPOLOGY ─────────────────────────────────────────────────────────────────

def _shape_dag(dag_path: om.MDagPath) -> om.MDagPath:
    """Return a copy of dag_path extended to the mesh shape node."""
    dag = om.MDagPath(dag_path)
    dag.extendToShape()
    return dag


def _get_mesh_fn(dag_path: om.MDagPath) -> om.MFnMesh:
    """Return MFnMesh for dag_path (works with transform or shape)."""
    return om.MFnMesh(_shape_dag(dag_path))


# ── snapshot engine base + shared helpers ────────────────────────────────────
# (moved above the migrated checks: they are SnapshotCheck subclasses)

class SnapshotCheck(BaseCheck):
    """Base for checks that run against a MeshSnapshot (one mesh traversal
    feeds every enabled check — see snapshot.build_snapshot)."""

    def __init__(self):
        super().__init__()
        self._last_dag_path = None

    def run(self, dag_path, ctx=None):
        snap = ctx.get("snapshot") if ctx else None
        if snap is None:
            return
        self.reset()
        self._last_dag_path = dag_path
        self.run_snapshot(snap)

    def run_snapshot(self, snap):
        raise NotImplementedError


_ELEM_FMT = {"face": ".f[%d]", "edge": ".e[%d]", "vert": ".vtx[%d]",
             "minority": ".f[%d]"}


def _absorb(check, snap, finding):
    """Map a core Finding onto Maya check fields (native component strings)."""
    if finding is None:
        return
    check._count = finding.count
    comps = [snap.shape + _ELEM_FMT.get(t, ".f[%d]") % i
             for (t, i) in finding.elements]
    check._bad_components = list(dict.fromkeys(comps))
    if finding.metric:
        check.metric_text = finding.metric


def _newell_normal(points, verts):
    """Newell's method face normal — robust for concave/n-gon faces."""
    nx = ny = nz = 0.0
    n = len(verts)
    for i in range(n):
        a = points[verts[i]]
        b = points[verts[(i + 1) % n]]
        nx += (a[1] - b[1]) * (a[2] + b[2])
        ny += (a[2] - b[2]) * (a[0] + b[0])
        nz += (a[0] - b[0]) * (a[1] + b[1])
    return (nx, ny, nz)


class Triangles(SnapshotCheck):
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_triangles(snap))


class Ngons(SnapshotCheck):
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_ngons(snap))


class NonManifold(SnapshotCheck):
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        ve = snap.vert_edges()
        vf = snap.vert_faces()
        ef = snap.edge_faces()

        # 1) Non-manifold edges: shared by more than 2 faces
        bad_edges = []
        for eid, conn in enumerate(snap.edge_conn):
            if conn > 2:
                bad_edges.append(snap.shape + ".e[%d]" % eid)

        # 2) Non-contiguous vertex fans: faces around a vertex must form one
        #    continuous fan — walk it via shared edges. A split fan catches
        #    "two mesh islands sharing one vertex" (Blender's Select
        #    Non-Manifold parity).
        bad_verts = []
        for v, f_ids in vf.items():
            e_ids = ve.get(v, ())
            if len(f_ids) > 1 and len(e_ids) > 1:
                fset = set(f_ids)
                adj = {}
                for f in f_ids:
                    adj[f] = set()
                for e in e_ids:
                    shared = [f for f in ef.get(e, ()) if f in fset]
                    for i in range(len(shared)):
                        for j in range(i + 1, len(shared)):
                            adj[shared[i]].add(shared[j])
                            adj[shared[j]].add(shared[i])
                visited = {f_ids[0]}
                queue = [f_ids[0]]
                while queue:
                    cur = queue.pop()
                    for nb in adj[cur]:
                        if nb not in visited:
                            visited.add(nb)
                            queue.append(nb)
                if len(visited) < len(f_ids):
                    bad_verts.append(v)

        # 3) Lamina faces (duplicate/overlapping) — same data the Lamina
        #    check uses; want_lamina covers non_manifold too (see manager).
        bad_faces = [snap.shape + ".f[%d]" % fi
                     for fi, is_lam in enumerate(snap.face_lamina) if is_lam]

        # 4) Isolated vertices (0 connected edges): verts referenced by
        #    nothing (not in any face, not in any edge)
        referenced = set(ve.keys()) | set(vf.keys())
        iso = [v for v in range(len(snap.points)) if v not in referenced]

        _absorb(self, snap, _core.topology.check_non_manifold(snap))


class ZeroArea(SnapshotCheck):
    severity = "BLOCKER"
    _THRESHOLD = 1e-10

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_zero_area(snap, self._THRESHOLD))


class Poles(SnapshotCheck):
    """N-poles (3 edges) and E-poles (5+ edges)."""
    severity = "INFO"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_poles(snap))


class IsolatedVerts(SnapshotCheck):
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_isolated_verts(snap))


class BoundaryEdges(SnapshotCheck):
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_boundary_edges(snap))


# ─── TRANSFORMS ───────────────────────────────────────────────────────────────
# Transform-level checks report object-level issues (count > 0 with empty
# bad_components). The VP2 overlay draws a bounding-box wireframe for such
# objects — see overlay._vp2_update().

class NonAppliedTransform(BaseCheck):
    """Rotation not zeroed (Maya equivalent: freeze transforms)."""
    severity = "BLOCKER"
    _THRESHOLD = 1e-4

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        rx = cmds.getAttr(f"{node}.rotateX")
        ry = cmds.getAttr(f"{node}.rotateY")
        rz = cmds.getAttr(f"{node}.rotateZ")
        if abs(rx) > self._THRESHOLD or abs(ry) > self._THRESHOLD or abs(rz) > self._THRESHOLD:
            self._count = 1
            self.metric_text = f"R({rx:.2f}, {ry:.2f}, {rz:.2f})"


class NonAppliedScale(BaseCheck):
    """Scale not (1,1,1)."""
    severity = "BLOCKER"
    _THRESHOLD = 0.001

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        sx = cmds.getAttr(f"{node}.scaleX")
        sy = cmds.getAttr(f"{node}.scaleY")
        sz = cmds.getAttr(f"{node}.scaleZ")
        if (abs(sx - 1.0) > self._THRESHOLD or
                abs(sy - 1.0) > self._THRESHOLD or
                abs(sz - 1.0) > self._THRESHOLD):
            self._count = 1
            self.metric_text = f"S({sx:.3f}, {sy:.3f}, {sz:.3f})"


class ConstructionHistory(BaseCheck):
    """Object still carries construction history (must be deleted for publish).

    Binary: 0 = clean, 1 = history present. The metric lists the offending
    node types so the artist sees WHAT to delete without opening the stack."""
    severity = "WARNING"

    _IGNORED = {"groupId", "tweak", "groupParts", "shadingEngine", "mesh",
                "transform", "shadingEngine", "objectSet", "dagNode",
                "dependNode", "shape"}

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        history = cmds.listHistory(node, pruneDagObjects=True) or []
        from collections import Counter
        types = Counter()
        for h in history:
            try:
                nt = cmds.nodeType(h)
            except Exception:
                continue
            if nt not in self._IGNORED:
                types[nt] += 1
        if types:
            self._count = 1
            top = ", ".join("%s x%d" % (t, c)
                            for t, c in types.most_common(5))
            self.metric_text = "history: " + top


class OriginAtZero(BaseCheck):
    """Object pivot is not at world origin."""
    severity = "INFO"
    _THRESHOLD = 0.001

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        tx = cmds.getAttr(f"{node}.translateX")
        ty = cmds.getAttr(f"{node}.translateY")
        tz = cmds.getAttr(f"{node}.translateZ")
        if abs(tx) > self._THRESHOLD or abs(ty) > self._THRESHOLD or abs(tz) > self._THRESHOLD:
            self._count = 1
            self.metric_text = f"T({tx:.3f}, {ty:.3f}, {tz:.3f})"


# ─── UV ───────────────────────────────────────────────────────────────────────

class UVSingleSet(SnapshotCheck):
    """Mesh must have exactly one UV set."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.uv.check_uv_single_set(snap, expected=1))


class UVUDIMReady(SnapshotCheck):
    """All UV coordinates must be in [0..10] x [0..10] UDIM range."""
    severity = "INFO"

    def run_snapshot(self, snap):
        coords = set()
        for uvs in snap.face_uvs:
            if uvs is None:
                continue
            for i in range(0, len(uvs) - 1, 2):
                coords.add((round(uvs[i], 9), round(uvs[i + 1], 9)))
        bad_count = sum(
            1 for u, v in coords
            if not (0.0 <= u <= 10.0 and 0.0 <= v <= 10.0)
        )
        if bad_count:
            self._count = bad_count
            self.metric_text = f"{bad_count} UV coords outside UDIM range"


class UVUDIMBounds(SnapshotCheck):
    """UV islands must not cross UDIM tile boundaries."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.uv.check_uv_udim_bounds(snap))


class UVMaterialUDIM(SnapshotCheck):
    """Each UDIM tile must not contain UV shells from different materials."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.uv.check_uv_material_udim(snap))


# ─── NAMING ───────────────────────────────────────────────────────────────────

_DEFAULT_MAT_SUFFIX   = "_mat"


class NamingPolicy:
    """Configurable naming rules for objects.

    Rules (all optional, checked in order):
      1. Must match basic pattern (lowercase, underscores, no spaces/special chars)
      2. Must not be a forbidden DCC default name (pCube, polySurface, group, ...)
      3. If required_prefix set: name must start with it (e.g. "hero_", "bg_")
      4. If required_suffix set: name must end with it (e.g. "_geo", "_grp")
    """
    _PREFIX_KEY = "stukach_naming_prefix"
    _SUFFIX_KEY = "stukach_naming_suffix"
    # groups = namespaces / display layers (Maya equivalent of Blender collections)
    _COL_PREFIX_KEY = "stukach_col_prefix"
    _COL_SUFFIX_KEY = "stukach_col_suffix"

    @classmethod
    def get_prefix(cls) -> str:
        import maya.cmds as cmds
        try:
            val = cmds.fileInfo(cls._PREFIX_KEY, query=True)
            return val[0] if val else ""
        except Exception:
            return ""

    @classmethod
    def get_suffix(cls) -> str:
        import maya.cmds as cmds
        try:
            val = cmds.fileInfo(cls._SUFFIX_KEY, query=True)
            return val[0] if val else ""
        except Exception:
            return ""

    @classmethod
    def set_prefix(cls, prefix: str) -> None:
        import maya.cmds as cmds
        if prefix:
            cmds.fileInfo(cls._PREFIX_KEY, prefix)
        else:
            try:
                import maya.mel as mel
                mel.eval(f'fileInfo -remove "{cls._PREFIX_KEY}"')
            except Exception:
                pass

    @classmethod
    def set_suffix(cls, suffix: str) -> None:
        import maya.cmds as cmds
        if suffix:
            cmds.fileInfo(cls._SUFFIX_KEY, suffix)
        else:
            try:
                import maya.mel as mel
                mel.eval(f'fileInfo -remove "{cls._SUFFIX_KEY}"')
            except Exception:
                pass

    @classmethod
    def get_col_prefix(cls) -> str:
        import maya.cmds as cmds
        try:
            val = cmds.fileInfo(cls._COL_PREFIX_KEY, query=True)
            return val[0] if val else ""
        except Exception:
            return ""

    @classmethod
    def get_col_suffix(cls) -> str:
        import maya.cmds as cmds
        try:
            val = cmds.fileInfo(cls._COL_SUFFIX_KEY, query=True)
            return val[0] if val else ""
        except Exception:
            return ""

    @classmethod
    def set_col_prefix(cls, prefix: str) -> None:
        import maya.cmds as cmds
        if prefix:
            cmds.fileInfo(cls._COL_PREFIX_KEY, prefix)
        else:
            try:
                import maya.mel as mel
                mel.eval(f'fileInfo -remove "{cls._COL_PREFIX_KEY}"')
            except Exception:
                pass

    @classmethod
    def set_col_suffix(cls, suffix: str) -> None:
        import maya.cmds as cmds
        if suffix:
            cmds.fileInfo(cls._COL_SUFFIX_KEY, suffix)
        else:
            try:
                import maya.mel as mel
                mel.eval(f'fileInfo -remove "{cls._COL_SUFFIX_KEY}"')
            except Exception:
                pass

    @classmethod
    def get_policy(cls) -> dict:
        """Scene naming prefs as a stukach_core.naming policy dict.

        The math lives in the vendored DCC-free core (validate_object_name /
        validate_collection_name); this only translates the single
        prefix/suffix fileInfo prefs into the core's list-shaped policy."""
        prefix = cls.get_prefix()
        suffix = cls.get_suffix()
        col_prefix = cls.get_col_prefix()
        col_suffix = cls.get_col_suffix()
        return {
            "object": {
                "required_prefixes": [prefix] if prefix else [],
                "required_suffixes": [suffix] if suffix else [],
                "positions": [],
            },
            "collection": {
                "required_prefixes": [col_prefix] if col_prefix else [],
                "required_suffixes": [col_suffix] if col_suffix else [],
            },
        }


class ObjNaming(BaseCheck):
    """Object name must match the naming contract (stukach_core.naming)."""
    severity = "WARNING"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        short = node.split("|")[-1].split(":")[-1]   # strip namespace/path
        findings = _core.naming.validate_object_name(
            short, "MESH", NamingPolicy.get_policy())
        if findings:
            self._count = len(findings)
            self.metric_text = "; ".join(f["message"] for f in findings)


class MatSuffix(BaseCheck):
    """All assigned materials must end with '_mat'."""
    severity = "WARNING"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        mesh = _get_mesh_fn(dag_path)
        shaders_arr, _ = mesh.getConnectedShaders(0)
        bad = []
        for sh_obj in shaders_arr:
            sg_name = om.MFnDependencyNode(sh_obj).name()
            # Get all materials connected to this shading group
            connected = cmds.listConnections(sg_name + ".surfaceShader") or []
            mats = cmds.ls(connected) or []
            for m in set(mats):
                if not m.endswith(_DEFAULT_MAT_SUFFIX):
                    bad.append(m)
        self._count = len(bad)
        if bad:
            self.metric_text = ", ".join(bad[:3])


class MatAssignment(BaseCheck):
    """No unassigned material slots (faces with default shader only)."""
    severity = "BLOCKER"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        mesh = _get_mesh_fn(dag_path)
        shaders_arr, face_shader_idx = mesh.getConnectedShaders(0)
        # -1 in face_shader_idx means no shader assigned
        unassigned = sum(1 for idx in face_shader_idx if idx < 0)
        # Default lambert1 / initialShadingGroup counts as unassigned
        default_faces = 0
        for i, sh_obj in enumerate(shaders_arr):
            sg_name = om.MFnDependencyNode(sh_obj).name().lower()
            if "initial" in sg_name or sg_name == "defaultshader":
                default_faces += sum(1 for idx in face_shader_idx if idx == i)
        total_bad = unassigned + default_faces
        self._count = total_bad
        if total_bad:
            self.metric_text = f"{total_bad} face(s) with default/no material"


# ─── NEW CHECKERS (Phase 2 port from Blender) ────────────────────────────────
#
# numpy + scipy are required for these checkers (symmetry,
# the UV checks, duplicate_verts). Install via:
#   mayapy -m pip install numpy scipy
# They were added in Phase 2 of the Blender→Maya port.

# ─── TOPOLOGY: duplicate_verts ───────────────────────────────────────────────

class DuplicateVerts(SnapshotCheck):
    """Overlapping vertices within 0.01 mm — would merge on Merge by Distance.

    scipy.spatial.cKDTree over the snapshot points (the Maya equivalent of
    bmesh.ops.find_doubles). A vertex is flagged when another vertex sits
    within _MERGE_DIST of it."""
    severity = "BLOCKER"
    _MERGE_DIST = 1e-5   # 0.01 mm — only truly coincident verts

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_duplicate_verts(snap, self._MERGE_DIST))


# ─── TOPOLOGY: face_aspect_ratio ─────────────────────────────────────────────

class FaceAspectRatio(SnapshotCheck):
    """Quad faces whose aspect ratio exceeds the threshold.

    Aspect ratio = max(avg_longer_pair, avg_shorter_pair) / min(...) for the
    two pairs of opposite edges in a quad.  Only quads are checked; tris/ngons
    skip."""
    severity = "INFO"
    _DEFAULT_THRESHOLD = 6.0

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.surface.check_face_aspect_ratio(
            snap, self._DEFAULT_THRESHOLD))



# (flipped_normals / invalid_normals removed — Blender dropped both as
# unreliable on interior geometry; see STUKACH history)

# ─── SYMMETRY ─────────────────────────────────────────────────────────────────

class SymmetryCheck(SnapshotCheck):
    """Mesh symmetry check along an axis.

    Mirrors the Blender numpy algorithm exactly: round coords to an int grid,
    pack (gx,gy,gz) into one int64, binary-search for each mirrored key in the
    sorted set. A vertex is asymmetric if its mirror key is absent.
    Threshold 0.001 (1 mm grid). Severity INFO."""
    severity = "INFO"
    _AXIS: int = 0
    _THRESHOLD: float = 0.001

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.symmetry.check_symmetry(
            snap, axis=self._AXIS, threshold=self._THRESHOLD))


class SymmetryX(SymmetryCheck):
    _AXIS = 0


class SymmetryY(SymmetryCheck):
    _AXIS = 1


class SymmetryZ(SymmetryCheck):
    _AXIS = 2


# ─── NAMING: mat_numbering ────────────────────────────────────────────────────

class MatNumbering(BaseCheck):
    """Material names must not contain auto-numbering (.001, .002 ...).

    Catches stale default material copies that were never renamed.
    """
    severity = "WARNING"
    # Maya replaces dots with underscores in node names, so match both .001 and _001
    _RE_NUMBERING = re.compile(r"[._]\d{3,}$")

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        sdp = _shape_dag(dag_path)
        shape = sdp.fullPathName()
        transform = dag_path.fullPathName()
        if cmds.nodeType(transform) == "mesh":
            parent = cmds.listRelatives(transform, parent=True, fullPath=True)
            transform = parent[0] if parent else transform
        # Find shading engines via the mesh shape (not the transform)
        shading_engines = cmds.listConnections(shape, type="shadingEngine") or []
        bad_names = []
        seen = set()
        for sg in shading_engines:
            mats = cmds.ls(cmds.listConnections(sg + ".surfaceShader") or []) or []
            for mat in mats:
                if mat in seen:
                    continue
                seen.add(mat)
                if self._RE_NUMBERING.search(mat):
                    bad_names.append(mat)
        self._count = len(bad_names)
        if bad_names:
            self._bad_components = [transform]
            self.metric_text = f"{', '.join(bad_names[:3])}" + (f" +{len(bad_names)-3}" if len(bad_names) > 3 else "")


# ─── MATERIALS: missing_textures ──────────────────────────────────────────────

class MissingTextures(BaseCheck):
    """Materials whose file-texture nodes point to non-existent files on disk."""
    severity = "BLOCKER"
    _RE_NUMBERED = re.compile(r"\.\d{3,}$")

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        import os
        sdp = _shape_dag(dag_path)
        shape = sdp.fullPathName()
        transform = dag_path.fullPathName()
        if cmds.nodeType(transform) == "mesh":
            parent = cmds.listRelatives(transform, parent=True, fullPath=True)
            transform = parent[0] if parent else transform

        shading_engines = cmds.listConnections(shape, type="shadingEngine") or []
        seen = set()
        missing = []
        for sg in shading_engines:
            file_nodes = cmds.listConnections(cmds.listConnections(sg, d=False, s=True) or [],
                                              type="file") or []
            for fn in file_nodes:
                try:
                    tex_path = cmds.getAttr(fn + ".fileTextureName")
                except Exception:
                    continue
                if not tex_path or tex_path in seen:
                    continue
                seen.add(tex_path)
                # Resolve relative to workspace + expand env vars
                resolved = os.path.expandvars(tex_path)
                if not os.path.isabs(resolved):
                    ws = cmds.workspace(q=True, rootDirectory=True)
                    resolved = os.path.join(ws, resolved)
                if not os.path.exists(resolved):
                    missing.append(os.path.basename(tex_path))
        self._count = len(missing)
        if missing:
            self._bad_components = [transform]
            self.metric_text = f"missing: {', '.join(missing[:3])}" + (f" +{len(missing)-3}" if len(missing) > 3 else "")


# ─── UV (snapshot-driven, core 0.13.8) ──────────────────────────────────────────

def _maya_linear_scale() -> float:
    """Maya scene linear unit -> meters (matches Blender scale_length)."""
    scale_map = {"m": 1.0, "meter": 1.0, "meters": 1.0,
                 "cm": 0.01, "centimeter": 0.01, "centimeters": 0.01,
                 "mm": 0.001, "millimeter": 0.001, "millimeters": 0.001,
                 "in": 0.0254, "inch": 0.0254, "inches": 0.0254,
                 "ft": 0.3048, "foot": 0.3048, "feet": 0.3048,
                 "yd": 0.9144, "yard": 0.9144, "yards": 0.9144}
    try:
        linear = cmds.currentUnit(query=True, linear=True, fullName=True)
        return scale_map.get(str(linear).lower(), 1.0)
    except Exception:
        return 1.0


class UVOverlap(SnapshotCheck):
    """Overlapping UV triangles from different islands (core uv_overlap)."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.uv.check_uv_overlap(snap))


_UV_STRETCH_DEFAULT_THRESHOLD = 0.5   # radians (~28 degrees)
_UV_STRETCH_MAX_POLYS = 100_000


class UVStretch(SnapshotCheck):
    """Faces whose UV corner angle differs from the mesh corner angle."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        if not snap.face_verts or len(snap.face_verts) > _UV_STRETCH_MAX_POLYS:
            return
        _absorb(self, snap, _core.checks.uv.check_uv_stretch(
            snap, threshold=_UV_STRETCH_DEFAULT_THRESHOLD))


class UVTexelDensity(SnapshotCheck):
    """Texel density (px/cm). INFO; count=1 if a target is set and out of tolerance."""
    severity = "INFO"
    _TD_TEX_SIZE = 4096   # matches Blender preference default (uv_td_texture_size='3')
    _TD_TARGET = 0.0
    _TD_TOLERANCE = 0.20

    def run_snapshot(self, snap):
        finding = _core.checks.uv.check_uv_texel_density(
            snap, tex_size=self._TD_TEX_SIZE, target_td=self._TD_TARGET,
            tolerance=self._TD_TOLERANCE, unit_scale=_maya_linear_scale())
        if finding is None:
            self.metric_text = "TD: N/A"
            return
        _absorb(self, snap, finding)


_MICRO_SHELL_ISLAND_AREA = 1e-5


class UVMicroShell(SnapshotCheck):
    """UV islands whose total area is below the micro-shell threshold."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.uv.check_uv_micro_shell(
            snap, island_area=_MICRO_SHELL_ISLAND_AREA))


_UV_PADDING_MAX_POLYS = _padding_scene.UV_PADDING_MAX_POLYS
_UV_PADDING_SHELL_PX = _padding_scene.UV_PADDING_SHELL_PX
_UV_PADDING_TILE_PX = _padding_scene.UV_PADDING_TILE_PX
_UV_PADDING_TEX_SIZE = _padding_scene.UV_PADDING_TEX_SIZE


class UVPadding(SnapshotCheck):
    """Cross-object UV padding, per UDIM tile (scene scope).

    Per-object pass only resets the container; MayaCheck runs the core
    scene-rule evaluator once over every tracked snapshot with uv_padding
    enabled and writes each object's finding back through write_finding().
    UI/overlay contract is unchanged (count, bad components, metric_text).
    Severity INFO.
    """
    severity = "INFO"

    def run_snapshot(self, snap):
        self.reset()

    def write_finding(self, snap, finding):
        if finding is None:
            self.reset()
            return
        _absorb(self, snap, finding)


# ─── Z-FIGHTING (ported from Blender) ────────────────────────────────────────

_Z_FIGHT_MAX_FACES_INTRA = 100_000
_Z_FIGHT_MAX_FACES_INTER = 300_000
_Z_FIGHT_NORMAL_DOT = 0.99     # coplanar threshold (signed dot product)
_Z_FIGHT_CENTROID_DIST = 0.001  # 1mm world-space centroid distance


class ZFighting(SnapshotCheck):
    """Detect coplanar overlapping faces — intra-object.

    Ported from Blender's ZFighting checker: spatial hash + normal +
    adjacency + centroid filters to eliminate false positives. Centroids are
    hashed in WORLD space (like the old iterator version, via the snapshot's
    world matrix); normals are Newell's from object-space snapshot points."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        n_faces = len(snap.face_verts)
        if n_faces < 2 or n_faces > _Z_FIGHT_MAX_FACES_INTRA:
            return
        m = snap.world_matrix

        def to_world(p):
            x, y, z = p
            return (m[0] * x + m[4] * y + m[8] * z + m[12],
                    m[1] * x + m[5] * y + m[9] * z + m[13],
                    m[2] * x + m[6] * y + m[10] * z + m[14])

        centroids = []
        normals = []
        for verts in snap.face_verts:
            cx = cy = cz = 0.0
            for v in verts:
                p = snap.points[v]
                cx += p[0]; cy += p[1]; cz += p[2]
            centroids.append(to_world((cx / len(verts), cy / len(verts),
                                       cz / len(verts))))
            normals.append(_newell_normal(snap.points, verts))

        face_vsets = [set(verts) for verts in snap.face_verts]

        from collections import defaultdict
        cell_size = 0.05  # 5cm grid
        grid = defaultdict(list)
        for fi, (cx, cy, cz) in enumerate(centroids):
            key = (int(cx / cell_size), int(cy / cell_size), int(cz / cell_size))
            grid[key].append(fi)

        thr_sq = _Z_FIGHT_CENTROID_DIST ** 2
        bad = set()
        checked = set()
        for (gx, gy, gz), faces_in_cell in grid.items():
            neighbors = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        neighbors.extend(grid.get((gx + dx, gy + dy, gz + dz), []))
            for i_idx in range(len(faces_in_cell)):
                fi = faces_in_cell[i_idx]
                for fj in neighbors:
                    if fj <= fi:
                        continue
                    pair = (fi, fj)
                    if pair in checked:
                        continue
                    checked.add(pair)

                    ni, nj = normals[fi], normals[fj]
                    dot = ni[0] * nj[0] + ni[1] * nj[1] + ni[2] * nj[2]
                    if dot < _Z_FIGHT_NORMAL_DOT:
                        continue

                    if face_vsets[fi] & face_vsets[fj]:
                        continue

                    ci, cj = centroids[fi], centroids[fj]
                    dx = ci[0] - cj[0]
                    dy = ci[1] - cj[1]
                    dz = ci[2] - cj[2]
                    if dx * dx + dy * dy + dz * dz > thr_sq:
                        continue

                    bad.add(fi)
                    bad.add(fj)

        self._bad_components = [snap.shape + ".f[%d]" % fi for fi in sorted(bad)]
        self._count = len(bad)


# ─── MODIFIER STACK (ported from Blender) ─────────────────────────────────────

_MODIFIER_NODE_TYPES = frozenset({
    "polySmoothFace", "polyRemesh", "polyReduce", "polySubdivideFace",
    "subdiv", "ffd", "blendShape", "skinCluster", "nonLinear",
    "lattice", "wrap", "deltaMush", "tension", "proximityWrap",
    "sculpt", "shrinkWrap", "meshSmooth", "polyExtrudeFace",
    "polyBevel", "polyChamfer", "polyBoolOp",
})
_MODIFIER_EXCLUDE = frozenset({
    "groupId", "tweak", "groupParts", "shadingEngine",
    "objectSet", "renderPartition", "materialInfo",
})


# (modifier_stack removed: in Maya the modifier stack IS the construction
# history — covered by the binary ConstructionHistory check)

# ─── COL/NAMESPACE NAMING (ported from Blender's ColNaming; on the core) ──────


class ColNaming(BaseCheck):
    """Validate namespace and display layer naming conventions.

    Ported from Blender's ColNaming checker. In Maya, collections map
    to namespaces and display layers. The verdicts come from the vendored
    stukach_core.naming contract — one finding per name (first rule wins).
    """
    severity = "WARNING"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        sdp = _shape_dag(dag_path)
        shape = om.MFnMesh(sdp).fullPathName()
        transform = cmds.listRelatives(shape, parent=True, fullPath=True) or [shape.split(".")[0]]
        transform = transform[0]

        policy = NamingPolicy.get_policy()
        issues = []

        # Check namespace against the collection naming contract
        short = transform.split("|")[-1]
        if ":" in short:
            ns = short.rsplit(":", 1)[0]
            finding = _core.naming.validate_collection_name(ns, policy)
            if finding:
                issues.append(f"namespace '{ns}' — {finding['message']}")

        # Check display layers the object belongs to
        layers = cmds.listConnections(transform, type="displayLayer") or []
        for layer in set(layers):
            if layer == "defaultLayer":
                continue
            finding = _core.naming.validate_collection_name(layer, policy)
            if finding:
                issues.append(f"layer '{layer}' — {finding['message']}")

        self._count = len(issues)
        self._bad_components = []
        if issues:
            self.metric_text = "; ".join(issues[:3])


# ─── UNUSED DATA (ported from Blender) ────────────────────────────────────────

class UnusedData(BaseCheck):
    """Detect empty vertex groups and unused custom attributes.

    Ported from Blender's UnusedData checker.
    """
    severity = "WARNING"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        sdp = _shape_dag(dag_path)
        shape = om.MFnMesh(sdp).fullPathName()
        transform = cmds.listRelatives(shape, parent=True, fullPath=True) or [shape.split(".")[0]]
        transform = transform[0]

        issues = []
        fix_targets = []

        # 1. Empty vertex groups (skinCluster joints with zero weight)
        skins = cmds.listConnections(shape, type="skinCluster") or []
        for skin in set(skins):
            influences = cmds.skinCluster(skin, query=True, influence=True) or []
            n_verts = cmds.polyEvaluate(shape, vertex=True)
            for inf in influences:
                try:
                    wts = cmds.skinPercent(skin, f"{shape}.vtx[0:{n_verts-1}]",
                                           transform=inf, query=True)
                    if all(w < 1e-6 for w in wts):
                        issues.append(f"empty vgroup: {inf}")
                        fix_targets.append("vgroup:%s|%s" % (skin, inf))
                except Exception:
                    pass

        # 2. Custom attributes on the transform
        custom_attrs = cmds.listAttr(transform, userDefined=True) or []
        _BUILTIN = frozenset({
            "stukach_naming_prefix", "stukach_naming_suffix",
            "offsetParentMatrix", "rotatePivot", "scalePivot",
            "rotateAxis", "inheritsTransform",
        })
        for attr in custom_attrs:
            if attr in _BUILTIN:
                continue
            if attr.startswith("stukach_"):
                continue
            issues.append(f"custom attr: {attr}")
            fix_targets.append("attr:%s.%s" % (transform, attr))

        self._count = len(issues)
        self._bad_components = fix_targets
        if issues:
            self.metric_text = "; ".join(issues[:5])
            if len(issues) > 5:
                self.metric_text += f" +{len(issues)-5}"


# ─── SNAPSHOT-DRIVEN CHECKS (reference: modelChecker, Weta) ───────────────────
#
# These consume a MeshSnapshot built ONCE per mesh (see snapshot.py) instead of
# re-iterating the mesh per check. bad_components use Maya component strings
# ("shape.f[3]", "shape.e[5]") so Sel + viewport overlay work as usual.


class HardEdges(SnapshotCheck):
    """Sharp edges (dihedral angle >= threshold) that are NOT marked hard.

    Smooth shading across a sharp corner produces shading artifacts — such
    edges must be hard (or handled by custom normals). Listing every hard
    edge is meaningless on hardsurf, so only the MISSED ones are flagged.
    """
    severity = "WARNING"
    ANGLE_THRESHOLD_DEG = 30.0

    def run_snapshot(self, snap):
        # Strangler 6b: detection in the vendored core.  bevel_ratio=0 keeps
        # the historical Maya behaviour (no bevel-aware skip here); the
        # custom-normal and flat-face skips are inert — the Maya adapter does
        # not report those flags, and locked-normal zones already read as
        # hard edges (empirical note 2026-09-23 stands).
        _absorb(self, snap, _core.checks.surface.check_sharp_edges(
            snap, threshold_deg=self.ANGLE_THRESHOLD_DEG, bevel_ratio=0.0))


class Lamina(SnapshotCheck):
    """Lamina faces — zero-thickness geometry folded onto itself."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_lamina(snap))


class ZeroLengthEdges(SnapshotCheck):
    """Edges of (near-)zero length — degenerate geometry."""
    severity = "BLOCKER"
    _TOL = 1e-8

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_zero_length_edges(snap, self._TOL))


class Starlike(SnapshotCheck):
    """Non-starlike faces — polygon outline self-intersects."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_starlike(snap))


class MissingUVs(SnapshotCheck):
    """Faces with no UV mapping at all."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.topology.check_missing_uvs(snap))


class DuplicatedNames(SnapshotCheck):
    """Short names used by more than one node in the scene (FBX/AYON killers)."""
    severity = "BLOCKER"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.scene.check_duplicated_names(snap))


class ShapeNames(SnapshotCheck):
    """Shape node must be named '<transform>Shape'."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.scene.check_shape_names(snap))


class TrailingNumbers(SnapshotCheck):
    """Transform name ends with digits (pCube1-style leftovers)."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.scene.check_trailing_numbers(snap))


class UncenteredPivots(SnapshotCheck):
    """Rotate pivot far from the bbox center (5% of the bbox diagonal).

    Convention check, INFO-level like OriginAtZero: bbox-center pivots are
    not a universal rule — e.g. buildings are often assembled with every
    pivot at the world origin."""
    severity = "INFO"

    _THRESHOLD = 0.05   # fraction of the bbox diagonal

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.scene.check_uncentered_pivots(snap, self._THRESHOLD))


class ParentGeometry(SnapshotCheck):
    """Mesh parented under another mesh — breaks export hierarchies."""
    severity = "WARNING"

    def run_snapshot(self, snap):
        _absorb(self, snap, _core.checks.scene.check_parent_geometry(snap))


# ─── CHECK_TYPES — maps key → class ──────────────────────────────────────────

CHECK_TYPES: dict = {
    # TOPOLOGY
    "triangles":            Triangles,
    "ngons":                Ngons,
    "non_manifold":         NonManifold,
    "zero_area":            ZeroArea,
    "poles":                Poles,
    "isolated_verts":       IsolatedVerts,
    "boundary_edges":       BoundaryEdges,
    "duplicate_verts":      DuplicateVerts,
    "face_aspect_ratio":    FaceAspectRatio,
    "z_fighting":           ZFighting,
    # TRANSFORMS
    "non_applied_transform": NonAppliedTransform,
    "scale":                NonAppliedScale,
    "construction_history": ConstructionHistory,
    "origin_at_zero":       OriginAtZero,
    # SYMMETRY
    "symmetry_x":           SymmetryX,
    "symmetry_y":           SymmetryY,
    "symmetry_z":           SymmetryZ,
    # UV
    "uv_single_set":        UVSingleSet,
    "uv_udim_ready":        UVUDIMReady,
    "uv_udim_bounds":       UVUDIMBounds,
    "uv_material_udim":     UVMaterialUDIM,
    "uv_overlap":           UVOverlap,
    "uv_stretch":           UVStretch,
    "uv_texel_density":     UVTexelDensity,
    "uv_micro_shell":       UVMicroShell,
    "uv_padding":           UVPadding,
    # NAMING
    "obj_naming":           ObjNaming,
    "col_naming":           ColNaming,
    "mat_numbering":        MatNumbering,
    # MATERIALS
    "mat_suffix":           MatSuffix,
    "mat_assignment":       MatAssignment,
    "missing_textures":     MissingTextures,
    # CLEANUP
    "missing_textures":     MissingTextures,
    "unused_data":          UnusedData,
    # SNAPSHOT-DRIVEN (modelChecker reference)
    "hard_edges":           HardEdges,
    "lamina":               Lamina,
    "zero_length_edges":    ZeroLengthEdges,
    "starlike":             Starlike,
    "missing_uvs":          MissingUVs,
    "duplicated_names":     DuplicatedNames,
    "shape_names":          ShapeNames,
    "trailing_numbers":     TrailingNumbers,
    "uncentered_pivots":    UncenteredPivots,
    "parent_geometry":      ParentGeometry,
}

CHECK_CATEGORIES: dict = {
    "TOPOLOGY":   ("non_manifold", "boundary_edges", "isolated_verts",
                   "duplicate_verts", "face_aspect_ratio",
                   "triangles", "ngons", "poles", "zero_area",
                   "z_fighting",
                   "hard_edges", "lamina", "zero_length_edges", "starlike"),
    "TRANSFORMS": ("non_applied_transform", "scale", "construction_history",
                   "origin_at_zero",
                   "uncentered_pivots", "parent_geometry"),
    "SYMMETRY":   ("symmetry_x", "symmetry_y", "symmetry_z"),
    "UV":         ("uv_single_set", "uv_udim_ready", "uv_udim_bounds", "uv_material_udim",
                   "uv_overlap", "uv_micro_shell", "uv_stretch", "uv_texel_density", "uv_padding",
                   "missing_uvs"),
    "NAMING":     ("obj_naming", "col_naming", "mat_numbering",
                   "duplicated_names", "shape_names", "trailing_numbers"),
    "MATERIALS":  ("mat_suffix", "mat_assignment", "missing_textures"),
    "CLEANUP":    ("unused_data",),
}

CHECK_SEVERITIES: dict = {
    key: cls.severity for key, cls in CHECK_TYPES.items()
}


# ─── scene-level check (not a BaseCheck — called directly from UI) ────────────

def check_empty_groups() -> dict:
    """Scene-level check: transforms with no children at all — the classic
    empty groups left behind after rebuilds/imports. A transform holding any
    shape (camera, locator, mesh) HAS children and is not flagged.

    Returns {'groups': [long paths]} — the UI lists/selects them; deletion
    stays manual (mass deletes are the user's call, never automatic).
    """
    groups = []
    for t in (cmds.ls(type="transform", long=True) or []):
        if not (cmds.listRelatives(t, children=True) or []):
            groups.append(t)
    return {"groups": groups}


def check_scene_units() -> dict:
    """Scene-level check: linear unit must be meters.

    Returns {'ok': bool, 'issues': list[str]}.
    """
    issues = []
    try:
        # fullName=True returns 'meter'/'centimeter' rather than the short 'm'/'cm'
        linear = cmds.currentUnit(query=True, linear=True, fullName=True)
        angular = cmds.currentUnit(query=True, angle=True)
        if linear != "meter":
            issues.append(f"Linear unit: {linear} (need 'meter')")
        if angular != "deg":
            issues.append(f"Angular unit: {angular} (need 'deg')")
    except Exception as e:
        issues.append(f"Cannot read scene units: {e}")
    return {"ok": len(issues) == 0, "issues": issues}
