# -*- coding: utf-8 -*-
"""Maya UV checker smoke on a controlled polyCube + snapshot integration.

Run: mayapy tests/test_uv_maya_checkers.py
"""
import os
import sys

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from MAYA_STUKACH import core  # noqa: E402
from MAYA_STUKACH import snapshot as _snapshot  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def fresh_scene():
    cmds.file(new=True, force=True)
    cmds.currentUnit(linear="meter")
    core.clear_scene_caches()


def build(obj):
    dp = core._get_dag_path(obj)
    return _snapshot.build_snapshot(dp, obj)


def run_snap(cls, snap):
    chk = cls()
    chk.run_snapshot(snap)
    return chk


print("[UV snapshot / clean cube]")
fresh_scene()
cube = cmds.polyCube(name="uv_geo", ch=False)[0]
snap = build(cube)
check(len(snap.face_uvs) == 6 and all(uv for uv in snap.face_uvs),
      "cube snapshot carries UVs for all faces")
check(snap.uv_set_count == 1, "cube has one UV set")
clean = {
    "UVSingleSet": 0, "UVUDIMReady": 0, "UVUDIMBounds": 0,
    "UVMaterialUDIM": 0, "UVOverlap": 0, "UVStretch": 0,
    "UVMicroShell": 0, "MissingUVs": 0,
}
for name, want in clean.items():
    chk = run_snap(getattr(core, name), snap)
    check(chk.count == want, "%s clean cube -> count %d (got %d)" % (name, want, chk.count))
td = run_snap(core.UVTexelDensity, snap)
check("TD:" in td.metric_text, "UVTexelDensity reports metric: %r" % td.metric_text)

print("[UV single set violation]")
cmds.polyUVSet(cube, create=True, uvSet="uvSet2")
cmds.polyUVSet(cube, currentUVSet=True, uvSet="uvSet2")
core.clear_scene_caches()
snap = build(cube)
chk = run_snap(core.UVSingleSet, snap)
check(chk.count == 1, "second UV set is flagged (got %d)" % chk.count)
cmds.polyUVSet(cube, delete=True, uvSet="uvSet2")
cmds.polyUVSet(cube, currentUVSet=True, uvSet="map1")

print("[UV padding scene integration]")
fresh_scene()
a = cmds.polyPlane(name="uvA_geo", ch=False, sx=1, sy=1, w=1, h=1)[0]
b = cmds.polyPlane(name="uvB_geo", ch=False, sx=1, sy=1, w=1, h=1)[0]
cmds.move(0, 0, 0, a)
cmds.move(3, 0, 0, b)
snaps = {"a": build(a), "b": build(b)}
from MAYA_STUKACH import uv_padding_scene as _pad  # noqa: E402
findings, stats = _pad.run_scene_padding(snaps, tex_size=4096, shell_px=16, tile_px=8)
check(isinstance(findings, dict) and "a" in findings and "b" in findings,
      "uv_padding scene pass returns per-object findings")
check(isinstance(stats, dict), "uv_padding scene pass returns tile stats")

print("=" * 50)
if FAILURES:
    print("UV_MAYA_CHECKERS_RESULT: FAIL (%d)" % len(FAILURES))
    for f in FAILURES:
        print("  - " + f)
    sys.exit(1)
print("UV_MAYA_CHECKERS_RESULT: PASS")
sys.exit(0)
