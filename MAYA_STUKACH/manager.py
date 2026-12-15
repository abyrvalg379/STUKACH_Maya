# -*- coding: utf-8 -*-
"""
STUKACH for Maya — scene manager.

MayaCheck:
  - tracks mesh transforms in the scene (SCENE scope) or just selected ones
    (SELECTED scope) — mirrors Blender's scope modes
  - runs checkers on demand or on scene change (scriptJob)
  - stores per-object results
  - drives a display-layer overlay (red BLOCKERS / yellow WARNINGS) so problems
    are visible in the viewport without a C++ draw plugin
"""
from __future__ import annotations

import getpass
import os
import time
from collections import deque
from typing import Dict, List, Optional

import maya.cmds as cmds
import maya.api.OpenMaya as om

from . import __version__ as _VERSION
from . import core as _core
from . import overlay as _overlay
from . import sanitizer as _sanitizer
from . import uv_padding_scene as _padding_scene
from . import z_fighting_scene as _zfight_scene
from .snapshot import build_snapshot, build_scene_ctx

# Single source of truth for the panel header, reports and debug info
# (MAYA_STUKACH.__version__, defined before ui imports this module).


# ── session log (Blender parity: alog + ring buffer + %TEMP% file) ───────────
# ASCII-only messages — Maya print() dies on emoji (UnicodeEncodeError).

_LOG: deque = deque(maxlen=40)
_LOG_PATH = os.path.join(
    os.environ.get("TEMP", os.environ.get("TMP", "/tmp")), "stukach_maya.log")


def alog(msg: str) -> None:
    """Print + remember the last 40 messages + append to %TEMP%/stukach_maya.log."""
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    print("[STUKACH] " + msg)
    _LOG.append(line)
    try:
        if os.path.exists(_LOG_PATH) and os.path.getsize(_LOG_PATH) > 262144:
            old = _LOG_PATH + ".old"
            if os.path.exists(old):
                os.remove(old)
            os.replace(_LOG_PATH, old)
        with open(_LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ponytail: _DEFAULT_ENABLED removed — RUN only validates what user explicitly enabled.
# Use batch buttons (All/None/Blk/Wrn) to quickly set check state.

# Scope modes — same idea as Blender STUKACH
_SCOPE_SCENE = "SCENE"        # validate every mesh transform in the scene
_SCOPE_SELECTED = "SELECTED"  # validate only currently selected mesh transforms
_SCOPE_COLLECTION = "COLLECTION"  # meshes sharing the selected object's layer/namespace


# Checks that depend on mesh topology (vertices, edges, faces)
_TOPOLOGY_CHECKS = frozenset({
    "triangles", "ngons", "non_manifold", "zero_area", "poles",
    "isolated_verts", "boundary_edges", "duplicate_verts", "face_aspect_ratio",
    "flipped_normals", "invalid_normals", "z_fighting",
    "uv_single_set", "uv_udim_ready", "uv_udim_bounds", "uv_material_udim",
    "uv_overlap", "uv_stretch", "uv_texel_density", "uv_micro_shell", "uv_padding",
})

# Checks that depend on transform (world position, rotation, scale)
_TRANSFORM_CHECKS = frozenset({
    "non_applied_transform", "scale", "freeze_transform", "origin_at_zero",
    "symmetry_x", "symmetry_y", "symmetry_z",
})


class MayaCheckObject:
    """Holds checker instances + cached results for one transform node.

    Supports dirty detection: only re-runs checkers whose data dependency
    (topology vs transform) has actually changed since the last run.
    """

    def __init__(self, transform: str):
        self.transform: str = transform
        self.dag_path: om.MDagPath = _core._get_dag_path(transform)
        self.checkers: Dict[str, _core.BaseCheck] = {
            key: cls() for key, cls in _core.CHECK_TYPES.items()
        }
        self.enabled: Dict[str, bool] = {key: False for key in _core.CHECK_TYPES}
        self._valid: bool = True
        self._topo_key: tuple = None      # (n_verts, n_edges, n_faces)
        self._transform_key: tuple = None  # world matrix hash
        self.snapshot = None              # lazily built MeshSnapshot
        self._snapshot_failed = False     # latch: don't retry until topo changes

    def _is_topo_dirty(self) -> bool:
        """Check if mesh topology has changed since last run."""
        shape = _core._get_shape(self.transform)
        if not shape:
            return False
        try:
            mesh = _core._get_mesh_fn(self.dag_path)
            key = (mesh.numVertices, mesh.numEdges, mesh.numPolygons)
        except Exception:
            return True
        if key != self._topo_key:
            self._topo_key = key
            self.snapshot = None       # stale — rebuild on next snapshot check
            self._snapshot_failed = False
            return True
        return False

    def _is_transform_dirty(self) -> bool:
        """Check if world transform has changed since last run."""
        try:
            mat = cmds.xform(self.transform, q=True, matrix=True, ws=True)
            key = tuple(round(x, 6) for x in mat)
        except Exception:
            return True
        if key != self._transform_key:
            self._transform_key = key
            return True
        return False

    def run_enabled(self, force: bool = False) -> None:
        """Run enabled checkers. Skip unchanged data with dirty detection.

        Args:
            force: If True, skip dirty detection and run everything.
        """
        if not self._is_alive():
            self._valid = False
            return
        try:
            self.dag_path = _core._get_dag_path(self.transform)
        except Exception:
            self._valid = False
            return

        shape = _core._get_shape(self.transform)
        if not shape:
            return

        # Sync enabled state from class-level source of truth before running
        for key in self.enabled:
            self.enabled[key] = MayaCheck._enabled_checks.get(key, False)

        topo_dirty = force or self._is_topo_dirty()
        xform_dirty = force or self._is_transform_dirty()

        for key, checker in self.checkers.items():
            if not self.enabled.get(key, False):
                checker.reset()
                continue
            # Skip checkers whose data dependency hasn't changed
            # BUT always re-run if checker hasn't been run yet (just re-enabled)
            if not force and checker._ran:
                if key == "z_fighting":
                    if not topo_dirty and not xform_dirty:
                        continue
                elif key in _TOPOLOGY_CHECKS and not topo_dirty:
                    continue
                elif key in _TRANSFORM_CHECKS and not xform_dirty:
                    continue
            try:
                if isinstance(checker, _core.SnapshotCheck):
                    if self.snapshot is None and not self._snapshot_failed:
                        try:
                            self.snapshot = build_snapshot(
                                self.dag_path, self.transform,
                                **MayaCheck._wanted_flags)
                        except Exception:
                            self._snapshot_failed = True   # latch until topo change
                            import traceback
                            alog("snapshot build FAILED on %s:" % self.transform)
                            for ln in traceback.format_exc().splitlines()[-3:]:
                                alog("  " + ln)
                    if self.snapshot is not None:
                        checker.run(self.dag_path, ctx=self._check_ctx())
                    else:
                        checker.reset()
                else:
                    checker.run(self.dag_path)
                checker._ran = True
                checker.clamp_bad_components()
            except Exception as e:
                checker.reset()
                alog("Error in %s on %s: %s" % (key, self.transform, e))

    def _check_ctx(self) -> dict:
        ctx = {"snapshot": self.snapshot}
        if MayaCheck._scene_ctx is not None:
            ctx["snapshot"].scene = MayaCheck._scene_ctx
        return ctx

    def _is_alive(self) -> bool:
        try:
            return cmds.objExists(self.transform)
        except Exception:
            return False

    @property
    def total_blockers(self) -> int:
        ignored = get_ignore_list(self.transform)
        return sum(
            c.count for key, c in self.checkers.items()
            if key not in ignored
            and self.enabled.get(key)
            and _core.CHECK_SEVERITIES.get(key) == "BLOCKER"
        )

    @property
    def total_warnings(self) -> int:
        ignored = get_ignore_list(self.transform)
        return sum(
            c.count for key, c in self.checkers.items()
            if key not in ignored
            and self.enabled.get(key)
            and _core.CHECK_SEVERITIES.get(key) == "WARNING"
        )


# ── Per-object ignore list (Blender parity) ──────────────────────────────────
# Ignored checks stay visible in the object details (greyed out) but are
# excluded from totals, object status, asset status and the score block.

_IGNORE_ATTR = "stukachIgnored"


def get_ignore_list(transform: str) -> set:
    """Set of check keys ignored on this transform."""
    try:
        if not cmds.objExists(transform + "." + _IGNORE_ATTR):
            return set()
        val = cmds.getAttr(transform + "." + _IGNORE_ATTR) or ""
        return {k for k in val.split(",") if k}
    except Exception:
        return set()


def set_ignore_list(transform: str, keys) -> None:
    try:
        if not cmds.objExists(transform + "." + _IGNORE_ATTR):
            cmds.addAttr(transform, longName=_IGNORE_ATTR, dataType="string")
        cmds.setAttr(transform + "." + _IGNORE_ATTR,
                     ",".join(sorted(keys)), type="string")
    except Exception as e:
        alog(f"set_ignore_list failed on {transform}: {e}")


def _shape_visible(transform: str) -> bool:
    """Viewport visibility: transform/shape + parent chain + display layers."""
    try:
        node = transform
        while node:
            try:
                if not cmds.getAttr(node + ".visibility"):
                    return False
            except Exception:
                pass
            parents = cmds.listRelatives(node, parent=True, fullPath=True) or []
            node = parents[0] if parents else None
        for shp in (cmds.listRelatives(transform, shapes=True, type="mesh",
                                       fullPath=True) or []):
            try:
                if not cmds.getAttr(shp + ".visibility"):
                    return False
            except Exception:
                pass
            for lay in (cmds.listConnections(shp, type="displayLayer") or []):
                if lay != "defaultLayer":
                    try:
                        if not cmds.getAttr(lay + ".visibility"):
                            return False
                    except Exception:
                        pass
        for lay in (cmds.listConnections(transform, type="displayLayer") or []):
            if lay != "defaultLayer":
                try:
                    if not cmds.getAttr(lay + ".visibility"):
                        return False
                except Exception:
                    pass
        return True
    except Exception:
        return True


def _all_mesh_transforms(skip_hidden: bool = False) -> List[str]:
    """Return full-path transforms that own a mesh shape, anywhere in the scene."""
    transforms: List[str] = []
    for mesh in cmds.ls(type='mesh', long=True) or []:
        parents = cmds.listRelatives(mesh, parent=True, fullPath=True) or []
        if parents:
            t = parents[0]
            if skip_hidden and not _shape_visible(t):
                continue
            transforms.append(t)
    return transforms


def _collection_mesh_transforms(skip_hidden: bool = False) -> List[str]:
    """Collection scope: meshes sharing the selected object's display layer
    (or namespace when the object is not in a custom layer)."""
    sel = cmds.ls(selection=True, long=True, type="transform") or []
    layers = set()
    namespaces = set()
    for t in sel:
        for lay in (cmds.listConnections(t, type="displayLayer") or []):
            if lay != "defaultLayer":
                layers.add(lay)
        short = t.split("|")[-1]
        if ":" in short:
            namespaces.add(short.rsplit(":", 1)[0])
    targets = []
    for t in _all_mesh_transforms(skip_hidden=skip_hidden):
        if layers:
            lays = set(cmds.listConnections(t, type="displayLayer") or [])
            if lays & layers:
                targets.append(t)
        elif namespaces:
            short = t.split("|")[-1]
            if ":" in short and short.rsplit(":", 1)[0] in namespaces:
                targets.append(t)
    return targets


class MayaCheck:
    """Singleton-style manager — one instance per session."""

    objects: Dict[str, MayaCheckObject] = {}   # transform name -> MayaCheckObject
    _enabled_checks: Dict[str, bool] = {key: False for key in _core.CHECK_TYPES}
    scope: str = _SCOPE_SCENE                   # SCENE | SELECTED
    active_check: Optional[str] = None          # key of check in overlay focus, or None
    coordinator_mode: bool = False              # True = hide INFO checks, show asset status badge
    live: bool = False                          # live mode: panel timer calls live_tick()
    _scene_ctx: dict = None                     # shared scene context for snapshot checks
    _val_queue: List[str] = []                  # progressive validation queue
    _wanted_flags: dict = {}                    # snapshot expensive-flag switches
    _next_issue_ptr: int = 0                    # cycling index for next_issue()
    _stukach_selection: set = set()             # components selected via Sel buttons
    _job_ids: List[int] = []
    _running: bool = False
    _ui_callback = None   # callable() -> triggers UI refresh
    _uv_padding_tile_stats: dict = {}   # last cross-object padding tile stats
    skip_hidden: bool = False
    # UV quick settings (mirror Blender preferences defaults)
    uv_tex_size: int = 4096
    uv_td_target: float = 0.0
    uv_td_tolerance: float = 0.20
    uv_padding_shell_px: int = 16
    uv_padding_tile_px: int = 8

    # ── public API ────────────────────────────────────────────────────────────

    @classmethod
    def start(cls, ui_callback=None) -> None:
        """Begin monitoring. Call after user clicks RUN STUKACH.

        Preserves current enabled_checks — no auto-enable. Use batch buttons
        (All/None/Blk/Wrn) to set check state.
        """
        cls._ui_callback = ui_callback
        cls._running = True
        cls.active_check = None
        cls._saved_check_state = None
        _overlay.create()
        cls._register_jobs()
        cls.refresh_objects()
        cls.run_all()

    # Last overlay state, captured at stop() and restored at panel launch —
    # closing the tool removes the viewport tint, reopening brings it back
    _overlay_snapshot = []

    @classmethod
    def stop(cls) -> None:
        cls._running = False
        cls._val_queue = []
        cls._clear_stukach_selection()
        cls._remove_jobs()
        # remember the overlay so the next launch can restore it (live
        # 2026-10-04: closing the panel must REMOVE the tint, reopening
        # must bring it back)
        cls._overlay_snapshot = _overlay.capture()
        cls.objects.clear()
        _overlay.clear()

    @classmethod
    def set_check_enabled(cls, key: str, enabled: bool) -> None:
        if cls._enabled_checks.get(key) != enabled:
            cls._enabled_checks[key] = enabled
            for mco in cls.objects.values():
                mco.enabled[key] = enabled
                mco.snapshot = None   # snapshot contents depend on enabled set
            if not enabled:
                cls._deselect_check(key)
        else:
            cls._enabled_checks[key] = enabled
            for mco in cls.objects.values():
                mco.enabled[key] = enabled

    # ── viewport selection made by STUKACH (Sel buttons / next issue) ────────

    @staticmethod
    def _comp_key(comp: str):
        """Canonical component key: (node short name, kind, index).
        Selection queries return transform-based paths while checkers store
        shape-based ones — string comparison between them never matches."""
        import re
        m = re.search(r"\.(f|e|vtx)\[(\d+)\]$", comp)
        if not m:
            return comp
        node = comp[:m.start()].split("|")[-1].split(".")[0]
        node = re.sub(r"Shape$", "", node)   # transform path vs shape path
        return (node, m.group(1), int(m.group(2)))

    @classmethod
    def note_stukach_selection(cls, components) -> None:
        cls._stukach_selection = {cls._comp_key(c) for c in (components or [])}

    @classmethod
    def _deselect_check(cls, key: str) -> None:
        """Deselect viewport components belonging to a now-disabled check.
        Only touches the selection if it is (a subset of) ours."""
        try:
            sel = cmds.ls(selection=True, long=True, flatten=True) or []
        except Exception:
            return
        bad = set()
        for mco in cls.objects.values():
            checker = mco.checkers.get(key)
            if checker:
                bad |= {cls._comp_key(c)
                        for c in (getattr(checker, "bad_components", []) or [])}
        sel_keys = {cls._comp_key(c) for c in sel}
        if sel_keys and bad and sel_keys <= (cls._stukach_selection | bad):
            cmds.select(clear=True)
        cls._stukach_selection -= bad

    @classmethod
    def _clear_stukach_selection(cls) -> None:
        """On stop: clear the viewport selection if STUKACH made it."""
        try:
            sel = cmds.ls(selection=True, long=True, flatten=True) or []
            sel_keys = {cls._comp_key(c) for c in sel}
            if sel and cls._stukach_selection and sel_keys <= cls._stukach_selection:
                cmds.select(clear=True)
        except Exception:
            pass
        cls._stukach_selection = set()

    # ── batch operations (single run_all for the whole set) ───────────────────

    @classmethod
    def set_checks(cls, key_to_enabled: Dict[str, bool], run: bool = True) -> None:
        """Apply a whole enable-set at once, then optionally revalidate once.

        Batch buttons (All/None/severity/category) use this so the panel does
        one validation pass instead of N (one per toggled checkbox).
        """
        changed = False
        for key, en in key_to_enabled.items():
            if cls._enabled_checks.get(key) != en:
                changed = True
            cls._enabled_checks[key] = en
            for mco in cls.objects.values():
                mco.enabled[key] = en
        if changed:
            # snapshot contents depend on the enabled set (want_* flags)
            for mco in cls.objects.values():
                mco.snapshot = None
            if cls._running and not any(
                    cls._enabled_checks.values()):
                alog("set_checks: no checks left enabled -> clearing STUKACH selection")
                cls._clear_stukach_selection()
        if run and cls._running:
            cls.run_all()
        cls._notify_ui()

    @classmethod
    def enable_all(cls, enabled: bool) -> None:
        """Toggle every check on/off."""
        cls.set_checks({k: enabled for k in _core.CHECK_TYPES})

    @classmethod
    def enable_by_severity(cls, severities: set) -> None:
        """Enable exactly the checks whose severity is in `severities`."""
        cls.set_checks({
            k: (_core.CHECK_SEVERITIES.get(k) in severities)
            for k in _core.CHECK_TYPES
        })

    @classmethod
    def enable_by_category(cls, category: str, enabled: bool) -> None:
        """Enable or disable every check in one category."""
        keys = _core.CHECK_CATEGORIES.get(category, ())
        cls.set_checks({k: enabled for k in keys})

    @classmethod
    def toggle_category(cls, category: str) -> None:
        """If any check in the category is on -> turn all off; else turn all on.

        Same semantics as Blender's mesh_check.toggle_category operator.
        """
        keys = _core.CHECK_CATEGORIES.get(category, ())
        any_on = any(cls._enabled_checks.get(k, False) for k in keys)
        cls.enable_by_category(category, not any_on)

    # ── isolate (temporarily validate a single check, non-destructive) ────────

    _saved_check_state: Optional[Dict[str, bool]] = None  # None = not isolating

    @classmethod
    def isolate_check(cls, check_key: str) -> None:
        """Validate ONLY check_key, remembering the previous enable-set.

        Calling again (any key) restores the saved set. Active overlay focus is
        left untouched so Show still works for the isolated check.
        """
        if cls._saved_check_state is not None:
            # Already isolating -> restore previous state
            cls.set_checks(cls._saved_check_state)
            cls._saved_check_state = None
        else:
            cls._saved_check_state = dict(cls._enabled_checks)
            cls.set_checks({k: (k == check_key) for k in _core.CHECK_TYPES})

    @classmethod
    def is_isolating(cls) -> bool:
        return cls._saved_check_state is not None

    # ── presets (persist in scene via cmds.fileInfo) ──────────────────────────

    _PRESET_PREFIX = "stukach_preset_"
    _PRESET_ACTIVE_OV = "stukachPresetActive"
    _DEFAULT_PRESET_OV = "stukachDefaultPreset"
    _default_preset_asked: set = set()

    @classmethod
    def list_presets(cls) -> List[str]:
        """Return preset names stored in the current scene's fileInfo."""
        info = cmds.fileInfo(query=True) or []
        names = []
        for i in range(0, len(info) - 1, 2):
            key, _val = info[i], info[i + 1]
            if key.startswith(cls._PRESET_PREFIX):
                names.append(key[len(cls._PRESET_PREFIX):])
        return sorted(names)

    @classmethod
    def _preset_payload(cls, name: str):
        import json
        info = cmds.fileInfo(cls._PRESET_PREFIX + name, query=True)
        if not info:
            return None
        raw = info[0].replace('\\"', '"')
        try:
            return json.loads(raw)
        except Exception:
            return None

    @classmethod
    def save_preset(cls, name: str) -> None:
        """Save the current enabled-check set + naming policy under `name`."""
        import json
        naming = {}
        try:
            policy = _core.NamingPolicy
            naming = {
                "prefix": policy.get_prefix(),
                "suffix": policy.get_suffix(),
                "col_prefix": policy.get_col_prefix(),
                "col_suffix": policy.get_col_suffix(),
            }
        except Exception:
            pass
        payload = json.dumps({
            "checks": {k: bool(v) for k, v in cls._enabled_checks.items()},
            "naming": naming,
        })
        cmds.fileInfo(cls._PRESET_PREFIX + name, payload)
        cls.set_active_preset(name)

    @classmethod
    def load_preset(cls, name: str) -> bool:
        """Load a preset by name. Returns False if not found."""
        import json
        state = cls._preset_payload(name)
        if state is None:
            # tolerate non-JSON fileInfo payloads left by older builds
            info = cmds.fileInfo(cls._PRESET_PREFIX + name, query=True)
            if not info:
                return False
            raw = info[0].replace('\\"', '"')
            try:
                state = json.loads(raw)
            except Exception:
                return False
        if not isinstance(state, dict):
            return False
        checks = state.get("checks", state)
        if not isinstance(checks, dict):
            return False
        cls.set_checks({k: bool(checks.get(k, False)) for k in _core.CHECK_TYPES})
        naming = state.get("naming")
        if isinstance(naming, dict):
            try:
                policy = _core.NamingPolicy
                if "prefix" in naming:
                    policy.set_prefix(str(naming.get("prefix", "")))
                if "suffix" in naming:
                    policy.set_suffix(str(naming.get("suffix", "")))
                if "col_prefix" in naming:
                    policy.set_col_prefix(str(naming.get("col_prefix", "")))
                if "col_suffix" in naming:
                    policy.set_col_suffix(str(naming.get("col_suffix", "")))
            except Exception:
                pass
        cls.set_active_preset(name)
        return True

    @classmethod
    def delete_preset(cls, name: str) -> None:
        # cmds.fileInfo has no remove flag вЂ” use MEL which supports -remove
        import maya.mel as mel
        mel.eval(f'fileInfo -remove "{cls._PRESET_PREFIX}{name}"')
        if cls.active_preset() == name:
            cls.set_active_preset("")
        if cls.default_preset() == name:
            cls.set_default_preset("")

    @classmethod
    def active_preset(cls) -> str:
        try:
            return str(cmds.optionVar(query=cls._PRESET_ACTIVE_OV) or "")
        except Exception:
            return ""

    @classmethod
    def set_active_preset(cls, name: str) -> None:
        name = (name or "").strip()
        try:
            if name:
                cmds.optionVar(sv=(cls._PRESET_ACTIVE_OV, name))
            elif cmds.optionVar(exists=cls._PRESET_ACTIVE_OV):
                cmds.optionVar(remove=cls._PRESET_ACTIVE_OV)
        except Exception:
            pass

    @classmethod
    def default_preset(cls) -> str:
        try:
            return str(cmds.optionVar(query=cls._DEFAULT_PRESET_OV) or "")
        except Exception:
            return ""

    @classmethod
    def set_default_preset(cls, name: str) -> None:
        name = (name or "").strip()
        try:
            if name:
                cmds.optionVar(sv=(cls._DEFAULT_PRESET_OV, name))
                if name not in cls.list_presets():
                    # default may be defined by another scene/import; keep name
                    pass
            elif cmds.optionVar(exists=cls._DEFAULT_PRESET_OV):
                cmds.optionVar(remove=cls._DEFAULT_PRESET_OV)
        except Exception:
            pass

    @classmethod
    def toggle_default_preset(cls) -> bool:
        name = cls.active_preset()
        if not name:
            return False
        if cls.default_preset() == name:
            cls.set_default_preset("")
            return False
        cls.set_default_preset(name)
        return True

    @classmethod
    def take_default_preset_prompt(cls) -> str:
        """One-time prompt name for the current scene ('' = no prompt)."""
        name = cls.default_preset()
        if not name or name not in cls.list_presets():
            return ""
        try:
            key = cmds.file(query=True, sceneName=True) or "untitled"
        except Exception:
            key = "untitled"
        if key in cls._default_preset_asked:
            return ""
        cls._default_preset_asked.add(key)
        return name

    @classmethod
    def export_preset(cls, name: str, path: str) -> bool:
        import json, os
        state = cls._preset_payload(name)
        if state is None:
            return False
        if not isinstance(state, dict):
            return False
        data = dict(state)
        data["name"] = name
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False

    @classmethod
    def import_preset(cls, path: str) -> str:
        import json, os
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        checks = data.get("checks", data)
        if not isinstance(checks, dict):
            return ""
        name = str(data.get("name") or os.path.splitext(os.path.basename(path))[0]).strip()
        if not name:
            return ""
        store = {
            "checks": {k: bool(checks.get(k, False)) for k in _core.CHECK_TYPES},
            "naming": data.get("naming", {}) if isinstance(data.get("naming"), dict) else {},
        }
        try:
            cmds.fileInfo(cls._PRESET_PREFIX + name,
                          json.dumps(store, ensure_ascii=False))
        except Exception:
            return ""
        cls.set_active_preset(name)
        return name

    @classmethod
    def set_active_check(cls, check_key: Optional[str]) -> None:
        """Focus the viewport overlay on a single check (None = overview mode)."""
        cls.active_check = check_key
        _overlay.set_active_check(check_key)
        if cls._running:
            _overlay.update(cls.objects)
            cls._notify_ui()   # so the Show buttons + row highlight update

    @classmethod
    def toggle_active_check(cls, check_key: str) -> None:
        """Click the same check again to leave focus and return to overview."""
        if cls.active_check == check_key:
            cls.set_active_check(None)
        else:
            cls.set_active_check(check_key)

    @classmethod
    def set_scope(cls, scope: str) -> None:
        """Switch between SCENE / COLLECTION / SELECTED scope, then re-validate."""
        if scope not in (_SCOPE_SCENE, _SCOPE_COLLECTION, _SCOPE_SELECTED):
            return
        cls.scope = scope
        if cls._running:
            # Drop manual-only objects so refresh_objects() repopulates cleanly
            cls.objects.clear()
            cls.refresh_objects()
            cls.run_all()

    @classmethod
    def set_skip_hidden(cls, enabled: bool) -> None:
        enabled = bool(enabled)
        try:
            cmds.optionVar(iv=("stukachSkipHidden", 1 if enabled else 0))
        except Exception:
            pass
        if cls.skip_hidden == enabled:
            return
        cls.skip_hidden = enabled
        if cls._running:
            old = set(cls.objects.keys())
            cls.refresh_objects()
            # objects that became hidden must leave the tracked set
            for t in list(cls.objects.keys()):
                if cls.skip_hidden and t in old and not _shape_visible(t):
                    del cls.objects[t]
            cls.run_all()

    @classmethod
    def load_prefs(cls) -> None:
        """Load Maya-side preference mirrors (skip hidden + UV quick settings)."""
        def _iv(name, default):
            try:
                if cmds.optionVar(exists=name):
                    return int(cmds.optionVar(query=name))
            except Exception:
                pass
            return default
        def _fv(name, default):
            try:
                if cmds.optionVar(exists=name):
                    return float(cmds.optionVar(query=name))
            except Exception:
                pass
            return default
        cls.skip_hidden = bool(_iv("stukachSkipHidden", 0))
        cls.uv_tex_size = max(64, _iv("stukachUvTexSize", 4096))
        cls.uv_td_target = _fv("stukachUvTdTarget", 0.0)
        cls.uv_td_tolerance = max(0.0, _fv("stukachUvTdTolerance", 0.20))
        cls.uv_padding_shell_px = max(0, _iv("stukachUvPaddingShell", 16))
        cls.uv_padding_tile_px = max(0, _iv("stukachUvPaddingTile", 8))
        cls._apply_uv_settings()

    @classmethod
    def _apply_uv_settings(cls) -> None:
        try:
            _core.UVTexelDensity._TD_TEX_SIZE = int(cls.uv_tex_size)
            _core.UVTexelDensity._TD_TARGET = float(cls.uv_td_target)
            _core.UVTexelDensity._TD_TOLERANCE = float(cls.uv_td_tolerance)
            _core._UV_PADDING_TEX_SIZE = int(cls.uv_tex_size)
            _core._UV_PADDING_SHELL_PX = int(cls.uv_padding_shell_px)
            _core._UV_PADDING_TILE_PX = int(cls.uv_padding_tile_px)
        except Exception:
            pass

    @classmethod
    def set_uv_settings(cls, tex_size=None, td_target=None, td_tolerance=None,
                        padding_shell_px=None, padding_tile_px=None,
                        run: bool = True) -> None:
        if tex_size is not None:
            cls.uv_tex_size = max(64, int(tex_size))
        if td_target is not None:
            cls.uv_td_target = max(0.0, float(td_target))
        if td_tolerance is not None:
            cls.uv_td_tolerance = max(0.0, float(td_tolerance))
        if padding_shell_px is not None:
            cls.uv_padding_shell_px = max(0, int(padding_shell_px))
        if padding_tile_px is not None:
            cls.uv_padding_tile_px = max(0, int(padding_tile_px))
        for name, val in (
                ("stukachUvTexSize", int(cls.uv_tex_size)),
                ("stukachUvTdTarget", float(cls.uv_td_target)),
                ("stukachUvTdTolerance", float(cls.uv_td_tolerance)),
                ("stukachUvPaddingShell", int(cls.uv_padding_shell_px)),
                ("stukachUvPaddingTile", int(cls.uv_padding_tile_px))):
            try:
                cmds.optionVar(fv=(name, val))
            except Exception:
                pass
        cls._apply_uv_settings()
        if cls._running and run:
            for mco in cls.objects.values():
                for key in ("uv_texel_density", "uv_padding"):
                    chk = mco.checkers.get(key)
                    if chk is not None:
                        chk._ran = False
                mco.snapshot = None
            cls.run_all()

    @classmethod
    def set_overlay_enabled(cls, enabled: bool) -> None:
        _overlay.set_enabled(enabled)

    @classmethod
    def add_object(cls, transform: str) -> None:
        if not cmds.objExists(transform):
            return
        if not _core._get_shape(transform):
            return
        if transform not in cls.objects:
            mco = MayaCheckObject(transform)
            for key, en in cls._enabled_checks.items():
                mco.enabled[key] = en
            cls.objects[transform] = mco

    @classmethod
    def remove_object(cls, transform: str) -> None:
        cls.objects.pop(transform, None)

    @classmethod
    def refresh_objects(cls) -> None:
        """Populate tracked objects based on the current scope."""
        if cls.scope == _SCOPE_SCENE:
            targets = _all_mesh_transforms(skip_hidden=cls.skip_hidden)
        elif cls.scope == _SCOPE_COLLECTION:
            targets = _collection_mesh_transforms(skip_hidden=cls.skip_hidden)
            target_set = set(targets)
            for t in list(cls.objects.keys()):
                if t not in target_set:
                    del cls.objects[t]
        else:  # SELECTED
            targets = cmds.ls(selection=True, long=True, type='transform') or []
            # SELECTED mirrors the current selection EXACTLY: objects that
            # left the selection leave the validation (previously they
            # accumulated, which defeated the scope's purpose)
            target_set = set(targets)
            for t in list(cls.objects.keys()):
                if t not in target_set:
                    del cls.objects[t]
        for t in targets:
            cls.add_object(t)
        # Drop deleted / no-longer-existing objects
        dead = [k for k, v in cls.objects.items() if not v._is_alive()]
        for k in dead:
            del cls.objects[k]

    @classmethod
    def run_all(cls) -> None:
        """Re-run all enabled checkers on all tracked objects."""
        cls._checkpoint_restored = False
        if not cls._running:
            cls._notify_ui()   # still sync category headers etc.
            return
        if not any(cls._enabled_checks.values()):
            cls._val_queue = []
            _overlay.clear()
            cls._notify_ui()
            return
        _core.clear_scene_caches()
        cls._scene_ctx = build_scene_ctx(cls.objects)
        wanted = {k for k, en in cls._enabled_checks.items() if en}
        cls._wanted_flags = {
            "want_area": "face_aspect_ratio" in wanted or "zero_area" in wanted,
            "want_lamina": "lamina" in wanted or "non_manifold" in wanted,
            "want_starlike": "starlike" in wanted,
            "want_uvs": bool(wanted & {
                "missing_uvs", "uv_udim_ready", "uv_udim_bounds",
                "uv_material_udim", "uv_overlap", "uv_stretch",
                "uv_texel_density", "uv_micro_shell", "uv_padding",
            }),
        }
        cls._val_queue = list(cls.objects.keys())
        if cls._val_queue:
            cls._notify_ui()
        # Refresh viewport tinting from the fresh results
        _overlay.update(cls.objects)
        cls._notify_ui()

    @classmethod
    def _run_global_uv_padding(cls) -> None:
        """Cross-object uv_padding after the per-object pass.

        Collects snapshots of every tracked object with uv_padding enabled,
        runs the core scene rule once, and writes each object's finding back
        into its UVPadding checker (UI/overlay contract unchanged)."""
        if not cls._running or not cls._enabled_checks.get("uv_padding"):
            cls._uv_padding_tile_stats = {}
            return
        targets = []
        snaps = {}
        for transform, mco in cls.objects.items():
            if not mco.enabled.get("uv_padding", False):
                continue
            checker = mco.checkers.get("uv_padding")
            if checker is None:
                continue
            snap = mco.snapshot
            if snap is None:
                checker.reset()
                continue
            targets.append((transform, checker))
            snaps[transform] = snap
        if not targets:
            cls._uv_padding_tile_stats = {}
            return
        try:
            findings, stats = _padding_scene.run_scene_padding(
                snaps, tex_size=cls.uv_tex_size,
                shell_px=cls.uv_padding_shell_px,
                tile_px=cls.uv_padding_tile_px)
        except Exception as e:
            alog("Global UV padding error: %s" % e)
            cls._uv_padding_tile_stats = {}
            for _t, checker in targets:
                checker.reset()
            return
        cls._uv_padding_tile_stats = dict(stats or {})
        _padding_scene.apply_padding_findings(
            targets, snaps, findings,
            lambda checker, snap, finding: checker.write_finding(snap, finding),
        )

    @classmethod
    def _run_global_z_fighting(cls) -> None:
        """Cross-object Z-fighting after the per-object pass (Blender parity).

        Collects snapshots of tracked objects with z_fighting enabled, runs
        the vendored core scene rule once and injects per-pair faces back into
        each ZFighting checker. Stale inter results are cleared on every
        tracked checker first, so disabled/skipped objects do not keep old
        cross-object findings."""
        tracked = []
        for transform, mco in cls.objects.items():
            checker = mco.checkers.get("z_fighting")
            if checker is not None:
                tracked.append((transform, mco, checker))
        if not tracked:
            return
        if not cls._running or not cls._enabled_checks.get("z_fighting"):
            for _t, _m, checker in tracked:
                clear = getattr(checker, "clear_inter_results", None)
                if clear is not None:
                    clear()
            return
        targets = []
        snaps = {}
        for transform, mco, checker in tracked:
            clear = getattr(checker, "clear_inter_results", None)
            if clear is not None:
                clear()
            if not mco.enabled.get("z_fighting", False):
                continue
            snap = mco.snapshot
            if snap is None:
                continue
            targets.append((transform, checker))
            snaps[transform] = snap
        if len(targets) < 2:
            return
        try:
            thr = _zfight_scene.threshold_in_scene_units(_core._maya_linear_scale())
            _findings, pairs = _zfight_scene.run_scene_z_fighting(snaps, thr)
            _zfight_scene.apply_inter_pairs(targets, pairs)
        except Exception as e:
            alog("Global Z-fighting error: %s" % e)

    @classmethod
    def run_object(cls, transform: str) -> None:
        mco = cls.objects.get(transform)
        if mco:
            _core.clear_scene_caches()
            mco.run_enabled()
            cls._run_global_uv_padding()
            cls._run_global_z_fighting()
            _overlay.update(cls.objects)
            cls._notify_ui()

    # ── progressive validation (UI timer drains the queue; Maya UI stays alive)

    @classmethod
    def validation_step(cls, budget_s: float = 0.4) -> bool:
        """Validate queued objects until the time budget is spent.
        Returns True when the queue is drained. Never blocks long."""
        import time
        if not cls._val_queue:
            return True
        if cls._scene_ctx is None:
            cls._scene_ctx = build_scene_ctx(cls.objects)
        t0 = time.time()
        while cls._val_queue and time.time() - t0 < budget_s:
            t = cls._val_queue.pop(0)
            mco = cls.objects.get(t)
            if not mco:
                continue
            t1 = time.time()
            mco.run_enabled()
            dt = time.time() - t1
            if dt > 1.0:
                alog("slow object %.1fs: %s" % (dt, t))
        if not cls._val_queue:
            cls._run_global_uv_padding()
            cls._run_global_z_fighting()
        _overlay.update(cls.objects)
        cls._notify_ui()
        return not cls._val_queue

    @classmethod
    def validation_pending(cls) -> bool:
        return bool(cls._val_queue)

    @classmethod
    def finish_validation(cls) -> None:
        """Synchronous drain (export/publish paths). Blocking by definition."""
        while not cls.validation_step(budget_s=5.0):
            pass

    # ── stats ─────────────────────────────────────────────────────────────────

    @classmethod
    def total_blockers(cls) -> int:
        return sum(mco.total_blockers for mco in cls.objects.values())

    @classmethod
    def total_warnings(cls) -> int:
        return sum(mco.total_warnings for mco in cls.objects.values())

    @classmethod
    def asset_status(cls) -> str:
        """Return asset status: 'CRITICAL' | 'WARNING' | 'READY' | 'NONE'.

        Mirrors Blender's _get_asset_status: CRITICAL requires at least one
        BLOCKER with count > 0 across all objects. WARNING requires at least
        one WARNING with count > 0. READY means all enabled checks are clean.
        NONE means nothing has been validated yet.
        """
        if not cls.objects:
            return "NONE"
        b = cls.total_blockers()
        w = cls.total_warnings()
        if b > 0:
            return "CRITICAL"
        if w > 0:
            return "WARNING"
        return "READY"

    @classmethod
    def set_coordinator_mode(cls, enabled: bool) -> None:
        cls.coordinator_mode = enabled
        cls._notify_ui()

    @classmethod
    def apply_startup_options(cls) -> None:
        """Workstation flags from optionVars: a curator machine opens the
        panel in Coordinator Mode. Called from ui.launch()."""
        try:
            if int(cmds.optionVar(query="stukachStartCoordinator") or 0):
                cls.set_coordinator_mode(True)
        except Exception:
            pass
        try:
            cls.load_prefs()
        except Exception:
            pass

    # ── ignore list (Blender parity) ──────────────────────────────────────────

    @classmethod
    def toggle_ignore(cls, transform: str, check_key: str) -> None:
        ignored = get_ignore_list(transform)
        if check_key in ignored:
            ignored.discard(check_key)
        else:
            ignored.add(check_key)
        set_ignore_list(transform, ignored)
        cls.run_all()

    @classmethod
    def clear_ignore_object(cls, transform: str) -> None:
        set_ignore_list(transform, set())
        cls.run_all()

    @classmethod
    def clear_all_ignores(cls) -> None:
        for transform in list(cls.objects.keys()):
            if get_ignore_list(transform):
                set_ignore_list(transform, set())
        cls.run_all()

    @classmethod
    def has_any_ignores(cls) -> bool:
        return any(get_ignore_list(t) for t in cls.objects.keys())

    # ── report export (JSON / CSV / HTML) ─────────────────────────────────────

    @classmethod
    def build_report(cls) -> dict:
        """Build a serializable report dict of current validation results."""
        from datetime import datetime
        scene_name = cmds.file(query=True, sceneName=True) or "untitled"
        report = {
            "tool": "STUKACH Maya",
            "version": _VERSION,
            "scene": scene_name,
            "date": datetime.now().isoformat(timespec="seconds"),
            "scope": cls.scope,
            "summary": {
                "status": cls.asset_status(),
                "objects": len(cls.objects),
                "blockers": cls.total_blockers(),
                "warnings": cls.total_warnings(),
            },
            "objects": [],
        }
        for transform, mco in cls.objects.items():
            short = transform.split("|")[-1]
            obj_entry = {"name": short, "checks": []}
            for key, checker in mco.checkers.items():
                if not mco.enabled.get(key, False):
                    continue
                sev = _core.CHECK_SEVERITIES.get(key, "WARNING")
                if checker.count > 0:
                    obj_entry["checks"].append({
                        "check": key,
                        "severity": sev,
                        "count": checker.count,
                        "detail": checker.metric_text or "",
                    })
            report["objects"].append(obj_entry)
        return report

    @classmethod
    def export_report(cls, path: str, fmt: str = "json") -> bool:
        """Export report to file. fmt: 'json' | 'csv' | 'html'. Returns True on success."""
        import json, csv, os
        report = cls.build_report()
        try:
            if fmt == "json":
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(report, f, indent=2, ensure_ascii=False)
            elif fmt == "csv":
                with open(path, "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(["object", "check", "severity", "count", "detail"])
                    for obj in report["objects"]:
                        for c in obj["checks"]:
                            w.writerow([obj["name"], c["check"], c["severity"], c["count"], c["detail"]])
            elif fmt == "html":
                cls._write_html_report(path, report)
            else:
                return False
            return True
        except Exception as e:
            alog(f"export error: {e}")
            return False

    @staticmethod
    def _write_html_report(path: str, report: dict) -> None:
        import html as _html
        s = report["summary"]
        status_color = {"CRITICAL": "#e84040", "WARNING": "#e8a040", "READY": "#40c070"}.get(s["status"], "#888")
        rows = ""
        for obj in report["objects"]:
            for c in obj["checks"]:
                sev_color = {"BLOCKER": "#e84040", "WARNING": "#e8a040", "INFO": "#4488cc"}.get(c["severity"], "#888")
                rows += f"<tr><td>{_html.escape(obj['name'])}</td><td>{_html.escape(c['check'])}</td><td style='color:{sev_color}'>{c['severity']}</td><td>{c['count']}</td><td>{_html.escape(c['detail'])}</td></tr>\n"
        html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>STUKACH Report</title>
<style>body{{font-family:system-ui;background:#1a1a1a;color:#ddd;padding:20px}}
table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #444;padding:6px 10px;text-align:left}}
th{{background:#2a2a2a}}.meta{{margin-bottom:20px}}.status{{font-weight:bold;font-size:18px;color:{status_color}}}
</style></head><body>
<h1>STUKACH Report</h1>
<div class="meta">
<p>Scene: <b>{_html.escape(report['scene'])}</b></p>
<p>Date: {report['date']}</p>
<p>Scope: {report['scope']}</p>
<p>Status: <span class="status">{s['status']}</span> · {s['objects']} obj · {s['blockers']} blockers · {s['warnings']} warnings</p>
</div>
<table><tr><th>Object</th><th>Check</th><th>Severity</th><th>Count</th><th>Detail</th></tr>
{rows}</table></body></html>"""
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)

    # ── publish blocking ─────────────────────────────────────────────────────

    @classmethod
    def preflight_export(cls) -> str:
        """Check asset status before FBX export. Returns 'ok' | 'warning' | 'blocked'.

        Mirrors Blender's preflight_export operator:
          CRITICAL (any BLOCKER > 0) -> 'blocked'  (export must not proceed)
          WARNING  (any WARNING > 0) -> 'warning'  (user decides)
          READY    (all clean)        -> 'ok'       (export freely)
        """
        if not cls.objects or not cls._running:
            return "ok"   # nothing validated — allow export
        if cls._val_queue:
            cls.finish_validation()   # gate on complete data
        status = cls.asset_status()
        if status == "CRITICAL":
            return "blocked"
        if status == "WARNING":
            return "warning"
        return "ok"

    @classmethod
    def publish(cls, path: str, fmt: str = "fbx", selection_only: bool = False) -> bool:
        """Run preflight, then export FBX or USD. Returns True if exported."""
        check = cls.preflight_export()
        if check == "blocked":
            alog("%s export BLOCKED - %d blockers found. Fix issues first."
                 % (fmt.upper(), cls.total_blockers()))
            return False
        if check == "warning":
            alog("%s export WARNING - %d warnings. Proceeding anyway."
                 % (fmt.upper(), cls.total_warnings()))
        try:
            ftype = "USD Export" if fmt == "usd" else "FBX export"
            export_kw = {"es": True} if selection_only else {"ea": True}
            cmds.file(path, force=True, type=ftype, pr=True, **export_kw)
            alog("%s exported: %s" % (fmt.upper(), path))
            return True
        except Exception as e:
            alog("%s export error: %s" % (fmt.upper(), e))
            return False

    @classmethod
    def publish_fbx(cls, path: str, selection_only: bool = False) -> bool:
        """Backward-compatible wrapper around publish(path, 'fbx')."""
        return cls.publish(path, "fbx", selection_only)

    # -- checkpoint (validation snapshot in scene fileInfo) -------------------

    _CHECKPOINT_KEY = "stukach_checkpoint"
    _checkpoint_restored: bool = False

    @classmethod
    def save_checkpoint(cls) -> bool:
        """Save the validation snapshot (enabled checks + per-object results)
        into the scene's fileInfo so it can be restored after reopening."""
        import json
        from datetime import datetime
        objects = {}
        for t, mco in cls.objects.items():
            checks = {}
            for key, checker in mco.checkers.items():
                if mco.enabled.get(key) and checker and checker._ran:
                    checks[key] = [checker.count, checker.metric_text or ""]
            objects[t.split("|")[-1]] = checks
        data = {
            "version": _VERSION,
            "date": datetime.now().isoformat(timespec="seconds"),
            "scope": cls.scope,
            "enabled": {k: bool(v) for k, v in cls._enabled_checks.items()},
            "objects": objects,
        }
        try:
            payload = json.dumps(data)
            # fileInfo -remove first: overwriting with a shorter value fails
            import maya.mel as mel
            mel.eval('fileInfo -remove "%s"' % cls._CHECKPOINT_KEY)
            cmds.fileInfo(cls._CHECKPOINT_KEY, payload)
            alog("checkpoint saved (%d objects)" % len(objects))
            return True
        except Exception as e:
            alog("save_checkpoint: %s" % e)
            return False

    @classmethod
    def has_checkpoint(cls) -> bool:
        try:
            return bool(cmds.fileInfo(cls._CHECKPOINT_KEY, query=True))
        except Exception:
            return False

    @classmethod
    def load_checkpoint(cls) -> bool:
        """Restore the snapshot: enabled checks + stale per-object results.
        Results show as-is until the next RUN revalidates them."""
        import json
        info = cmds.fileInfo(cls._CHECKPOINT_KEY, query=True)
        if not info:
            return False
        try:
            data = json.loads(info[0].replace('\\"', '"'))
        except Exception as e:
            alog("load_checkpoint parse: %s" % e)
            return False
        cls.set_checks({k: bool(v) for k, v in data.get("enabled", {}).items()},
                       run=False)
        cls.objects.clear()
        cls.refresh_objects()
        restored = data.get("objects", {})
        for t, mco in cls.objects.items():
            short = t.split("|")[-1]
            checks = restored.get(short)
            if not checks:
                continue
            for key, (cnt, metric) in checks.items():
                checker = mco.checkers.get(key)
                if checker is None:
                    continue
                checker._count = int(cnt)
                checker.metric_text = metric
                checker._ran = True   # stale display; Run re-runs (topo dirty)
        cls._checkpoint_restored = True
        alog("checkpoint restored (%d/%d objects matched)"
             % (sum(1 for t in cls.objects if t.split("|")[-1] in restored),
                len(restored)))
        cls._notify_ui()
        return True

    @classmethod
    def clear_checkpoint(cls) -> None:
        import maya.mel as mel
        try:
            mel.eval('fileInfo -remove "%s"' % cls._CHECKPOINT_KEY)
        except Exception:
            pass
        cls._checkpoint_restored = False
        cls._notify_ui()

    # ── fix operators ────────────────────────────────────────────────────────

    @classmethod
    def fix_issues(cls, check_key: str, transform: str = None) -> int:
        """Run the appropriate fix for a check on the active (or given) object.

        Returns the number of objects fixed. Supported checks:
          non_applied_transform -> freeze transforms (rotate)
          scale                 -> freeze transforms (scale)
          freeze_transform      -> freeze all object transforms (T/R/S)
          construction_history  -> delete construction history
          delete_history        -> delete construction history (Cleanup)
          non_manifold          -> polyCleanupArgList (non-manifold)
          mat_suffix            -> rename material to end with _mat
          unused_data           -> remove empty influences / custom attributes
        """
        targets = [transform] if transform else list(cls.objects.keys())
        fixed = 0
        for t in targets:
            if not cmds.objExists(t):
                continue
            try:
                did_fix = True
                if check_key == "non_applied_transform":
                    cmds.makeIdentity(t, apply=True, rotate=True, translate=False, scale=False, normal=False)
                elif check_key == "scale":
                    cmds.makeIdentity(t, apply=True, rotate=False, translate=False, scale=True, normal=False)
                elif check_key == "freeze_transform":
                    cmds.makeIdentity(t, apply=True, translate=True, rotate=True,
                                      scale=True, normal=False)
                elif check_key in ("construction_history", "delete_history"):
                    cmds.delete(t, constructionHistory=True)
                elif check_key == "non_manifold":
                    shapes = cmds.listRelatives(t, shapes=True, type='mesh', fullPath=True) or []
                    for s in shapes:
                        cmds.polyCleanupArgList(s, 4, ["0", "0.0001", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0.0001", "0", "0", "0", "0", "0"])
                elif check_key == "unused_data":
                    mco = cls.objects.get(t)
                    checker = mco.checkers.get("unused_data") if mco else None
                    for item in list(getattr(checker, "bad_components", []) or []):
                        try:
                            if item.startswith("attr:"):
                                cmds.deleteAttr(item[5:])
                            elif item.startswith("vgroup:"):
                                skin, inf = item[7:].split("|", 1)
                                cmds.skinCluster(skin, edit=True,
                                                 removeInfluence=inf)
                        except Exception as e:
                            alog("fix unused_data item %s: %s" % (item, e))
                elif check_key == "mat_suffix":
                    did_fix = False
                    info = _core._mesh_material_info(_core._get_dag_path(t))
                    for mat in info["materials"]:
                        if mat.endswith("_mat"):
                            continue
                        target = mat + "_mat"
                        if cmds.objExists(target):
                            alog("fix mat_suffix: target exists: %s" % target)
                            continue
                        cmds.rename(mat, target)
                        did_fix = True
                else:
                    continue
                if did_fix:
                    fixed += 1
            except Exception as e:
                alog(f"fix {check_key} on {t}: {e}")
        if fixed:
            _core.clear_scene_caches()
        return fixed

    @classmethod
    def fix_all_enabled(cls) -> int:
        """Run fix for every enabled check that has a fix, on all tracked objects."""
        fixable = {"non_applied_transform", "scale",
                   "freeze_transform", "construction_history", "delete_history",
                   "non_manifold", "mat_suffix", "unused_data"}
        total = 0
        for key in fixable:
            if cls._enabled_checks.get(key, False):
                total += cls.fix_issues(key)
        return total

    # ── score data / navigation / clipboard (Blender parity) ──────────────────

    @staticmethod
    def object_issue_counts(mco: MayaCheckObject) -> "tuple[int, int]":
        """(blockers, warnings) for one object, ignored checks excluded."""
        ignored = get_ignore_list(mco.transform)
        b = w = 0
        for key, checker in mco.checkers.items():
            if not mco.enabled.get(key) or key in ignored:
                continue
            if not checker or checker.count == 0:
                continue
            sev = _core.CHECK_SEVERITIES.get(key)
            if sev == "BLOCKER":
                b += checker.count
            elif sev == "WARNING":
                w += checker.count
        return (b, w)

    @classmethod
    def category_summary(cls) -> Dict[str, "tuple[int, int]"]:
        """Per-category (blockers, warnings) across all tracked objects."""
        out = {}
        for cat, keys in _core.CHECK_CATEGORIES.items():
            b = w = 0
            for mco in cls.objects.values():
                ignored = get_ignore_list(mco.transform)
                for k in keys:
                    if not mco.enabled.get(k) or k in ignored:
                        continue
                    checker = mco.checkers.get(k)
                    if not checker or checker.count == 0:
                        continue
                    sev = _core.CHECK_SEVERITIES.get(k)
                    if sev == "BLOCKER":
                        b += checker.count
                    elif sev == "WARNING":
                        w += checker.count
            out[cat] = (b, w)
        return out

    @classmethod
    def problem_objects(cls) -> List[str]:
        """Tracked transforms with issues, worst-first (blockers, warnings)."""
        scored = []
        for t, mco in cls.objects.items():
            b, w = cls.object_issue_counts(mco)
            if b or w:
                scored.append((t, b, w))
        scored.sort(key=lambda item: (-item[1], -item[2], item[0]))
        return [t for t, _b, _w in scored]

    @classmethod
    def next_issue(cls) -> Optional[str]:
        """Cycle to the next problem object: select + frame it. Returns name."""
        probs = cls.problem_objects()
        if not probs:
            return None
        cls._next_issue_ptr = (cls._next_issue_ptr + 1) % len(probs)
        target = probs[cls._next_issue_ptr]
        try:
            cmds.select(target, replace=True)
            cmds.viewFit(target)
        except Exception as e:
            alog("next_issue: %s" % e)
        return target

    # ── validator name (optionVars; empty -> OS login) ───────────────────────

    @classmethod
    def get_validator_name(cls) -> str:
        try:
            name = cmds.optionVar(query="stukachValidatorName") or ""
        except Exception:
            name = ""
        return name or getpass.getuser()

    @classmethod
    def set_validator_name(cls, name: str) -> None:
        try:
            if name:
                cmds.optionVar(sv=("stukachValidatorName", name))
            elif cmds.optionVar(exists="stukachValidatorName"):
                cmds.optionVar(remove="stukachValidatorName")
        except Exception as e:
            alog("set_validator_name: %s" % e)

    # ── clipboard report text (mode-aware, Blender parity) ───────────────────

    @classmethod
    def build_summary_text(cls) -> str:
        from datetime import datetime
        maya_ver = cmds.about(query=True, version=True) or "?"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        sig = ("Validated by: %s | %s | Maya %s | STUKACH Maya v%s"
               % (cls.get_validator_name(), stamp, maya_ver, _VERSION))
        if not cls.objects or not cls._running:
            return "STUKACH Maya v%s — nothing validated yet.\n%s" % (_VERSION, sig)

        b_total, w_total = cls.total_blockers(), cls.total_warnings()
        lines = []
        if cls.coordinator_mode:
            if b_total:
                verdict = "BLOCKED (%d blockers, %d warnings)" % (b_total, w_total)
            elif w_total:
                verdict = "REVIEW (%d warnings)" % w_total
            else:
                verdict = "READY (0 blockers, 0 warnings)"
            lines.append("VALIDATION: %s" % verdict)
            lines.append("Scene: %s | scope: %s | %d objects"
                         % (cmds.file(query=True, sceneName=True) or "untitled",
                            cls.scope, len(cls.objects)))
            if b_total:
                lines.append("")
                lines.append("BLOCKERS (fix first):")
                lines += cls._summary_check_lines("BLOCKER")
            if w_total:
                lines.append("")
                lines.append("WARNINGS:")
                lines += cls._summary_check_lines("WARNING")
        else:
            lines.append("STUKACH Maya v%s — validation summary" % _VERSION)
            lines.append("Scene: %s | scope: %s"
                         % (cmds.file(query=True, sceneName=True) or "untitled",
                            cls.scope))
            lines.append("%d objects | %d blockers | %d warnings"
                         % (len(cls.objects), b_total, w_total))
            if b_total or w_total:
                lines.append("")
                for t in cls.problem_objects()[:10]:
                    mco = cls.objects[t]
                    b, w = cls.object_issue_counts(mco)
                    top = cls._top_check_label(mco)
                    short = t.split("|")[-1]
                    lines.append("%s: %dB/%dW (top: %s)" % (short, b, w, top))
        lines.append("")
        lines.append(sig)
        return "\n".join(lines)

    @classmethod
    def _summary_check_lines(cls, severity: str) -> List[str]:
        """Aggregated 'check: count' lines for one severity, worst-first."""
        agg: Dict[str, int] = {}
        for mco in cls.objects.values():
            ignored = get_ignore_list(mco.transform)
            for key, checker in mco.checkers.items():
                if (not mco.enabled.get(key) or key in ignored
                        or not checker or checker.count == 0):
                    continue
                if _core.CHECK_SEVERITIES.get(key) == severity:
                    agg[key] = agg.get(key, 0) + checker.count
        ordered = sorted(agg.items(), key=lambda kv: -kv[1])
        return ["  %s: %d" % (k, n) for k, n in ordered[:8]]

    @staticmethod
    def _top_check_label(mco: MayaCheckObject) -> str:
        """Name of the worst active check on the object (for the compact list)."""
        best, best_sev = "-", ""
        for key, checker in mco.checkers.items():
            if not mco.enabled.get(key) or not checker or checker.count == 0:
                continue
            sev = _core.CHECK_SEVERITIES.get(key)
            if sev == "BLOCKER":
                best, best_sev = key, "BLOCKER"
                break
            if sev == "WARNING" and best_sev != "BLOCKER":
                best, best_sev = key, sev
        return best

    # ── debug info (bug reports without crash logs) ──────────────────────────

    @classmethod
    def _debug_name_masks(cls):
        """Scene object / shape / material names to mask in Debug Info."""
        pairs = []
        for node_type, tag in (("transform", "<object>"),
                               ("mesh", "<mesh>")):
            try:
                for name in (cmds.ls(type=node_type, long=True) or []):
                    pairs.append((name, tag))
            except Exception:
                pass
        try:
            for name in (cmds.ls(materials=True, long=True) or []):
                pairs.append((name, "<material>"))
        except Exception:
            pass
        for transform in cls.objects:
            pairs.append((transform, "<object>"))
        return _sanitizer.name_masks(pairs)

    @classmethod
    def get_debug_info(cls) -> str:
        import platform
        import sys
        active = [k for k, en in cls._enabled_checks.items() if en]
        disabled = [k for k, en in cls._enabled_checks.items() if not en]
        masks = cls._debug_name_masks()
        lines = [
            "STUKACH Maya debug info",
            "  STUKACH: %s" % _VERSION,
            "  Maya: %s" % (cmds.about(query=True, version=True) or "?"),
            "  OS: %s %s" % (platform.system(), platform.release()),
            "  Python: %s" % sys.version.split()[0],
            "  Running: %s | Live: %s | Coordinator: %s"
            % (cls._running, cls.live, cls.coordinator_mode),
            "  Scope: %s | Objects: %d | Blockers: %d | Warnings: %d"
            % (cls.scope, len(cls.objects), cls.total_blockers(),
               cls.total_warnings()),
            "  Isolating: %s" % cls.is_isolating(),
            "  Active checks (%d): %s" % (len(active), ", ".join(active)),
            "  Disabled checks (%d): %s" % (len(disabled), ", ".join(disabled)),
            "  Scene: <scene>",
            "  Log: %s" % os.path.join("%TEMP%", os.path.basename(_LOG_PATH)),
            "  Recent log (scene names masked):",
        ]
        lines += ["    " + _sanitizer.sanitize_log_line(l, masks)
                  for l in list(_LOG)[-40:]]
        return "\n".join(lines)

    # ── live mode (panel QTimer drives live_tick) ─────────────────────────────

    @classmethod
    def set_live(cls, enabled: bool) -> None:
        cls.live = bool(enabled)
        alog("live mode %s" % ("ON" if cls.live else "OFF"))

    @classmethod
    def live_tick(cls) -> None:
        """One live pass: pick up new/removed objects, revalidate dirty ones.
        Cheap — run_enabled() skips checkers whose data hasn't changed.
        Does NOT flood the validation queue: skipped while one is draining."""
        if not cls._running or not cls.live:
            return
        if cls._val_queue:
            return   # previous pass still draining — dirty detection will skip
        if not any(cls._enabled_checks.values()):
            return   # nothing enabled — do not churn the viewport
        cls.refresh_objects()
        cls.run_all()

    # ── scriptJob callbacks ───────────────────────────────────────────────────

    _gen_token: str = ""   # unique per module load — stale callbacks self-destruct

    @classmethod
    def _sweep_foreign_jobs(cls) -> None:
        """Kill EVERY scriptJob belonging to any MayaCheck generation.

        Hot-reload purges the module but leaves its scriptJobs alive; old
        generations (pre-guard code) cannot self-destruct and keep firing
        against stale state — several managers fighting over the same
        viewport reads as flicker. Descriptions are unique to us."""
        for desc in (cmds.scriptJob(listJobs=True) or []):
            if "MayaCheck" in desc:
                try:
                    jid = int(desc.split(":", 1)[0])
                    cmds.scriptJob(kill=jid, force=True)
                except Exception:
                    pass

    @classmethod
    def _register_jobs(cls) -> None:
        """Register scriptJobs. Every callback carries the manager generation
        token: after a hot-reload (module purge) the OLD module's jobs keep
        firing against stale state and fight the new manager (viewport
        flicker, locator create/delete wars) — so a stale callback kills its
        own job the first time it fires. Older generations without the guard
        are swept by description."""
        cls._sweep_foreign_jobs()
        cls._remove_jobs()
        import uuid
        cls._gen_token = uuid.uuid4().hex
        gen = cls._gen_token

        def _stale_guard(cell):
            import sys
            mod = sys.modules.get(__name__)
            current = getattr(getattr(mod, "MayaCheck", None), "_gen_token", None)
            if current != gen:
                try:
                    cmds.scriptJob(kill=cell[0], force=True)
                except Exception:
                    pass
                return True
            return False

        def _sel_cb(cell=[0]):
            if _stale_guard(cell):
                return
            cls._on_selection_changed()

        def _scene_cb(cell=[0]):
            if _stale_guard(cell):
                return
            cls._on_scene_changed()

        cell_sel, cell_open, cell_new = [0], [0], [0]
        j1 = cmds.scriptJob(event=["SelectionChanged", _sel_cb])
        cell_sel[0] = j1
        j2 = cmds.scriptJob(event=["SceneOpened", _scene_cb])
        cell_open[0] = j2
        j3 = cmds.scriptJob(event=["NewSceneOpened", _scene_cb])
        cell_new[0] = j3
        cls._job_ids = [j1, j2, j3]

    @classmethod
    def _remove_jobs(cls) -> None:
        for jid in cls._job_ids:
            try:
                if cmds.scriptJob(exists=jid):
                    cmds.scriptJob(kill=jid, force=True)
            except Exception:
                pass
        cls._job_ids = []

    _in_selection_callback: bool = False

    @classmethod
    def _on_selection_changed(cls) -> None:
        if not cls._running or cls._in_selection_callback:
            return   # guard: re-entrant SelectionChanged (select inside run) = freeze
        # Only SELECTED scope reacts to the active selection changing — SCENE
        # scope already covers everything and would just churn on every pick.
        if cls.scope in (_SCOPE_SELECTED, _SCOPE_COLLECTION):
            cls._in_selection_callback = True
            try:
                cls.refresh_objects()
                cls.run_all()
            finally:
                cls._in_selection_callback = False

    @classmethod
    def _on_scene_changed(cls) -> None:
        cls.objects.clear()
        cls._notify_ui()

    @classmethod
    def _notify_ui(cls) -> None:
        if cls._ui_callback:
            try:
                cls._ui_callback()
            except Exception as e:
                alog(f"UI callback error: {e}")
