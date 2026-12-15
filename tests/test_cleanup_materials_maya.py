# -*- coding: utf-8 -*-
"""Maya integration checks: Cleanup Freeze/Delete History + Materials cache.

Run: mayapy tests/test_cleanup_materials_maya.py
"""
import os
import sys
import tempfile

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from MAYA_STUKACH import core  # noqa: E402
from MAYA_STUKACH import manager  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def fresh_scene():
    cmds.file(new=True, force=True)
    core.clear_scene_caches()


def run_check(cls, obj):
    chk = cls()
    chk.run(core._get_dag_path(obj))
    return chk


def assign_material(obj, mat, sg):
    cmds.sets(obj, e=True, forceElement=sg)


print("[cleanup registration]")
check("freeze_transform" in core.CHECK_TYPES, "freeze_transform registered")
check("delete_history" in core.CHECK_TYPES, "delete_history registered")
check(set(core.CHECK_CATEGORIES["CLEANUP"]) >= {"freeze_transform", "delete_history", "unused_data"},
      "Cleanup category contains Freeze Transform, Delete History and Unused Data")

print("[freeze transform]")
fresh_scene()
cube = cmds.polyCube(name="cleanup_geo", ch=True)[0]
cmds.setAttr(cube + ".translateX", 2.0)
cmds.setAttr(cube + ".rotateY", 30.0)
cmds.setAttr(cube + ".scaleX", 2.0)
chk = run_check(core.FreezeTransform, cube)
check(chk.count == 1 and "not frozen" in chk.metric_text,
      "unfrozen transform is flagged: %r" % chk.metric_text)
hist = run_check(core.DeleteHistory, cube)
check(hist.count == 1, "construction history is flagged by DeleteHistory")
fixed = manager.MayaCheck.fix_issues("delete_history", cube)
check(fixed == 1, "DeleteHistory fix reported fixed=1")
check(run_check(core.DeleteHistory, cube).count == 0, "history is gone after fix")
fixed = manager.MayaCheck.fix_issues("freeze_transform", cube)
check(fixed == 1, "FreezeTransform fix reported fixed=1")
check(run_check(core.FreezeTransform, cube).count == 0, "transform is frozen after fix")

print("[materials: assignment/suffix/numbering]")
fresh_scene()
cube = cmds.polyCube(name="mat_geo", ch=False)[0]
assigned = run_check(core.MatAssignment, cube)
check(assigned.count > 0, "default initialShadingGroup is flagged as unassigned")
mat = cmds.shadingNode("lambert", asShader=True, name="badmat")
sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="badSG")
cmds.connectAttr(mat + ".outColor", sg + ".surfaceShader", force=True)
assign_material(cube, mat, sg)
core.clear_scene_caches()
suffix = run_check(core.MatSuffix, cube)
check(suffix.count == 1 and "badmat" in suffix.metric_text,
      "material without _mat suffix flagged: %r" % suffix.metric_text)
check(run_check(core.MatAssignment, cube).count == 0,
      "explicit material clears default-material finding")
fixed = manager.MayaCheck.fix_issues("mat_suffix", cube)
check(fixed == 1 and cmds.objExists("badmat_mat"),
      "mat_suffix fix renames badmat -> badmat_mat")
core.clear_scene_caches()
check(run_check(core.MatSuffix, cube).count == 0,
      "MatSuffix is clean after rename (scene cache refreshed)")

fresh_scene()
cube = cmds.polyCube(name="matnum_geo", ch=False)[0]
mat = cmds.shadingNode("lambert", asShader=True, name="wood_001")
sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="woodSG")
cmds.connectAttr(mat + ".outColor", sg + ".surfaceShader", force=True)
assign_material(cube, mat, sg)
core.clear_scene_caches()
num = run_check(core.MatNumbering, cube)
check(num.count == 1 and "wood_001" in num.metric_text,
      "auto-numbered material is flagged: %r" % num.metric_text)

print("[materials: missing textures + UDIM pattern]")
fresh_scene()
cube = cmds.polyCube(name="tex_geo", ch=False)[0]
fn = cmds.shadingNode("file", asTexture=True, name="missingFile")
cmds.setAttr(fn + ".fileTextureName", "C:/no/such/missing_tex.png", type="string")
mat = cmds.shadingNode("lambert", asShader=True, name="texmat")
cmds.connectAttr(fn + ".outColor", mat + ".color", force=True)
sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="texSG")
cmds.connectAttr(mat + ".outColor", sg + ".surfaceShader", force=True)
assign_material(cube, mat, sg)
core.clear_scene_caches()
miss = run_check(core.MissingTextures, cube)
check(miss.count == 1 and "missing_tex.png" in miss.metric_text,
      "missing texture is flagged: %r" % miss.metric_text)

tmpdir = tempfile.mkdtemp(prefix="stukach_udim_")
open(os.path.join(tmpdir, "tex.1001.png"), "wb").close()
udim_path = os.path.join(tmpdir, "tex.<UDIM>.png").replace("\\", "/")
cmds.setAttr(fn + ".fileTextureName", udim_path, type="string")
core.clear_scene_caches()
miss2 = run_check(core.MissingTextures, cube)
check(miss2.count == 0, "existing <UDIM> pattern is not flagged missing")
try:
    os.remove(os.path.join(tmpdir, "tex.1001.png"))
    os.rmdir(tmpdir)
except Exception:
    pass

print("=" * 50)
if FAILURES:
    print("CLEANUP_MATERIALS_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for f in FAILURES:
        print("  - " + f)
    sys.exit(1)
print("CLEANUP_MATERIALS_MAYA_RESULT: PASS")
sys.exit(0)
