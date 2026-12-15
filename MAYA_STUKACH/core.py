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
from . import z_fighting_scene as _zfight_scene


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


_SCENE_CACHE = {}


def clear_scene_caches() -> None:
    """Drop per-validation-cycle scene caches (call at RUN start / after fixes)."""
    _SCENE_CACHE.clear()


def _texture_path_exists(tex_path: str) -> bool:
    """Resolve a Maya texture path (workspace/env/UDIM pattern) and test it."""
    import glob
    import os
    raw = os.path.expandvars(tex_path)
    resolved = raw
    try:
        expanded = cmds.workspace(expandName=raw)
        if expanded:
            resolved = expanded
    except Exception:
        pass
    resolved = os.path.expandvars(resolved)
    if not os.path.isabs(resolved):
        try:
            ws = cmds.workspace(q=True, rootDirectory=True)
        except Exception:
            ws = ""
        if ws:
            resolved = os.path.join(ws, resolved)
    if "<UDIM>" in resolved or "<UVTILE>" in resolved:
        pattern = resolved.replace("<UDIM>", "*").replace("<UVTILE>", "*")
        return bool(glob.glob(pattern))
    return os.path.exists(resolved)


def _is_default_shading_group(sg_name: str) -> bool:
    base = sg_name.split(":")[-1].lower()
    return (base.startswith("initialshadinggroup")
            or base.startswith("defaultshadinggroup"))


def _mesh_material_info(dag_path: om.MDagPath) -> dict:
    """Shared per-shape material/shader/texture info for Material + Naming checks.

    Cached per validation cycle (cleared by clear_scene_caches()) so MatSuffix,
    MatAssignment, MatNumbering and MissingTextures do not each re-walk Maya's
    shading connections for the same mesh.
    """
    import os
    sdp = _shape_dag(dag_path)
    shape = sdp.fullPathName()
    key = ("mesh_materials", shape)
    info = _SCENE_CACHE.get(key)
    if info is not None:
        return info
    mesh = om.MFnMesh(sdp)
    shaders_arr, face_shader_idx = mesh.getConnectedShaders(0)
    sg_entries = []
    all_mats = []
    for sh_obj in shaders_arr:
        sg_name = om.MFnDependencyNode(sh_obj).name()
        surf = cmds.listConnections(sg_name + ".surfaceShader") or []
        mats = sorted(set(cmds.ls(surf) or []))
        sg_entries.append((sg_name, mats))
        all_mats.extend(mats)
    unassigned = sum(1 for idx in face_shader_idx if idx < 0)
    default_faces = 0
    for i, (sg_name, _mats) in enumerate(sg_entries):
        if _is_default_shading_group(sg_name):
            default_faces += sum(1 for idx in face_shader_idx if idx == i)
    missing = []
    seen = set()
    for sg_name, _mats in sg_entries:
        upstream = cmds.listConnections(sg_name, d=False, s=True) or []
        file_nodes = cmds.listConnections(upstream, type="file") or []
        for fn in file_nodes:
            try:
                tex_path = cmds.getAttr(fn + ".fileTextureName")
            except Exception:
                continue
            if not tex_path:
                continue
            norm = os.path.normpath(os.path.expandvars(tex_path))
            if norm in seen:
                continue
            seen.add(norm)
            if not _texture_path_exists(tex_path):
                missing.append(os.path.basename(tex_path))
    info = {
        "shape": shape,
        "sg_entries": sg_entries,
        "materials": sorted(set(all_mats)),
        "unassigned": unassigned,
        "default_faces": default_faces,
        "missing_textures": missing,
    }
    _SCENE_CACHE[key] = info
    return info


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
        # The core rule owns the verdict (edges shared by >2 faces + wire
        # metric); the old local fan/lamina/isolated walks were dead code and
        # dominated the per-object pass.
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


class FreezeTransform(BaseCheck):
    """Transform is not frozen: translate/rotate/scale are not identity."""
    severity = "WARNING"
    _T_THRESHOLD = 0.001
    _R_THRESHOLD = 1e-4
    _S_THRESHOLD = 0.001

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        node = dag_path.fullPathName()
        tx = cmds.getAttr(f"{node}.translateX")
        ty = cmds.getAttr(f"{node}.translateY")
        tz = cmds.getAttr(f"{node}.translateZ")
        rx = cmds.getAttr(f"{node}.rotateX")
        ry = cmds.getAttr(f"{node}.rotateY")
        rz = cmds.getAttr(f"{node}.rotateZ")
        sx = cmds.getAttr(f"{node}.scaleX")
        sy = cmds.getAttr(f"{node}.scaleY")
        sz = cmds.getAttr(f"{node}.scaleZ")
        # normalize full turns, e.g. 360° is a frozen rotation
        rx = ((rx + 180.0) % 360.0) - 180.0
        ry = ((ry + 180.0) % 360.0) - 180.0
        rz = ((rz + 180.0) % 360.0) - 180.0
        parts = []
        if (abs(tx) > self._T_THRESHOLD or abs(ty) > self._T_THRESHOLD
                or abs(tz) > self._T_THRESHOLD):
            parts.append(f"T({tx:.3f},{ty:.3f},{tz:.3f})")
        if (abs(rx) > self._R_THRESHOLD or abs(ry) > self._R_THRESHOLD
                or abs(rz) > self._R_THRESHOLD):
            parts.append(f"R({rx:.2f},{ry:.2f},{rz:.2f})")
        if (abs(sx - 1.0) > self._S_THRESHOLD
                or abs(sy - 1.0) > self._S_THRESHOLD
                or abs(sz - 1.0) > self._S_THRESHOLD):
            parts.append(f"S({sx:.3f},{sy:.3f},{sz:.3f})")
        if parts:
            self._count = 1
            self.metric_text = "not frozen: " + " ".join(parts)


class DeleteHistory(ConstructionHistory):
    """Cleanup alias: object still carries construction history."""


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
        import numpy as np
        try:
            groups = _core.checks.uv.uv_groups(snap)[2]
        except Exception:
            groups = []
        if groups:
            chunks = [uv.reshape(-1, 2) for _na, _ids, _idx, uv in groups
                      if uv.size]
        else:
            chunks = [np.asarray(uvs, dtype=np.float64).reshape(-1, 2)
                      for uvs in snap.face_uvs if uvs]
        if not chunks:
            return
        arr = np.concatenate(chunks, axis=0)
        if arr.size == 0:
            return
        r = np.round(arr, 9)
        r = np.where(r == 0.0, 0.0, r)
        bad_mask = ~((r[:, 0] >= 0.0) & (r[:, 0] <= 10.0)
                     & (r[:, 1] >= 0.0) & (r[:, 1] <= 10.0))
        if not bool(bad_mask.any()):
            return
        bad_count = int(np.unique(r[bad_mask], axis=0).shape[0])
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
        info = _mesh_material_info(dag_path)
        bad = [m for m in info["materials"]
               if not m.endswith(_DEFAULT_MAT_SUFFIX)]
        self._count = len(bad)
        if bad:
            self.metric_text = ", ".join(bad[:3])


class MatAssignment(BaseCheck):
    """No unassigned material slots (faces with default shader only)."""
    severity = "BLOCKER"

    def run(self, dag_path: om.MDagPath) -> None:
        self.reset()
        info = _mesh_material_info(dag_path)
        total_bad = info["unassigned"] + info["default_faces"]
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

    The core checks snapshot points, which are in object-local space (Maya's
    MFnMesh.getPoints(), converted from cm to scene units). Convert the
    world-space 0.01 mm gate into local units by the object's world scale:
    FBX-imported meshes often carry scale 100 (tiny local mm-like coords), so
    an unscaled local threshold flagged almost every vertex as a duplicate.
    """
    severity = "BLOCKER"
    _MERGE_DIST = 1e-5   # 0.01 mm in scene/world units

    def run_snapshot(self, snap):
        scale = 1.0
        try:
            m = snap.world_matrix
            if m and len(m) >= 16:
                sx = math.sqrt(m[0] * m[0] + m[4] * m[4] + m[8] * m[8])
                sy = math.sqrt(m[1] * m[1] + m[5] * m[5] + m[9] * m[9])
                sz = math.sqrt(m[2] * m[2] + m[6] * m[6] + m[10] * m[10])
                scale = max(sx, sy, sz)
        except Exception:
            scale = 1.0
        if not (scale > 1e-12) or not math.isfinite(scale):
            scale = 1.0
        _absorb(self, snap, _core.topology.check_duplicate_verts(
            snap, self._MERGE_DIST / scale))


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
        info = _mesh_material_info(dag_path)
        transform = dag_path.fullPathName()
        if cmds.nodeType(transform) == "mesh":
            parent = cmds.listRelatives(transform, parent=True, fullPath=True)
            transform = parent[0] if parent else transform
        bad_names = [m for m in info["materials"]
                     if self._RE_NUMBERING.search(m)]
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
        transform = dag_path.fullPathName()
        if cmds.nodeType(transform) == "mesh":
            parent = cmds.listRelatives(transform, parent=True, fullPath=True)
            transform = parent[0] if parent else transform
        missing = list(_mesh_material_info(dag_path)["missing_textures"])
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


# ─── Z-FIGHTING (Blender parity: intra + scene inter pass) ───────────────────

_Z_FIGHT_MAX_FACES_INTRA = _zfight_scene.Z_FIGHT_MAX_FACES_INTRA
_Z_FIGHT_MAX_FACES_INTER = _zfight_scene.Z_FIGHT_MAX_TOTAL_FACES_INTER
_Z_FIGHT_NORMAL_DOT = _zfight_scene.Z_FIGHT_NORMAL_DOT
_Z_FIGHT_CENTROID_DIST_M = _zfight_scene.Z_FIGHT_CENTROID_DIST_M


class ZFighting(SnapshotCheck):
    """Coplanar overlapping faces — intra-object + injected inter-object.

    Intra detection is the vectorised numpy spatial hash in
    z_fighting_scene.find_intra_bad_faces (same filters as Blender: same
    winding > 0.99, non-adjacent by vertex, centroid gate 0.1 mm physical).
    The manager's scene pass injects cross-object pairs via
    add_inter_results(); metric mirrors Blender: "Z-Fight: N self + M inter".
    """
    severity = "BLOCKER"

    def __init__(self):
        super().__init__()
        self._intra_faces = set()
        self._inter_faces = set()
        self._inter_names = set()
        self._zf_shape = ""

    def reset(self):
        super().reset()
        self._intra_faces = set()
        self._inter_faces = set()
        self._inter_names = set()

    def _rebuild(self):
        bad = sorted(self._intra_faces | self._inter_faces)
        self._bad_components = [self._zf_shape + ".f[%d]" % fi for fi in bad]
        self._count = len(bad)
        parts = []
        if self._intra_faces:
            parts.append("%d self" % len(self._intra_faces))
        if self._inter_faces:
            parts.append("%d inter (%s)" % (
                len(self._inter_faces), ", ".join(sorted(self._inter_names))))
        self.metric_text = ("Z-Fight: " + " + ".join(parts)) if parts else ""

    def run_snapshot(self, snap):
        self._zf_shape = snap.shape
        self._intra_faces = set()
        self._inter_faces = set()
        self._inter_names = set()
        try:
            scale = _maya_linear_scale()
        except Exception:
            scale = 1.0
        thr = _zfight_scene.threshold_in_scene_units(scale)
        bad = _zfight_scene.find_intra_bad_faces(
            snap, thr, normal_dot=_Z_FIGHT_NORMAL_DOT,
            max_faces=_Z_FIGHT_MAX_FACES_INTRA)
        self._intra_faces = set(bad)
        self._rebuild()

    def clear_inter_results(self):
        if not self._inter_faces and not self._inter_names:
            return
        self._inter_faces = set()
        self._inter_names = set()
        self._rebuild()

    def add_inter_results(self, face_indices, other_name):
        self._inter_faces.update(int(i) for i in face_indices)
        self._inter_names.add(str(other_name))
        self._rebuild()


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
    "freeze_transform":     FreezeTransform,
    "delete_history":       DeleteHistory,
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
    "CLEANUP":    ("freeze_transform", "delete_history", "unused_data"),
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
