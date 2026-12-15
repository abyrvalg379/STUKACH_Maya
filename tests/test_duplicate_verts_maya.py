# -*- coding: utf-8 -*-
"""Headless mayapy regression: duplicate_verts must use world-scale-aware threshold.

Run: mayapy tests/test_duplicate_verts_maya.py
A tiny local mesh with transform scale 100 (FBX-style) must not produce
false duplicate-vertex flags: local merge distance is 1e-5 / 100.
"""
import os
import sys

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from MAYA_STUKACH import core as _core  # noqa: E402
from MAYA_STUKACH import snapshot as _snapshot  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


cmds.file(new=True, force=True)
cmds.currentUnit(linear="meter")
plane = cmds.polyPlane(name="dup_scaled", width=3.0e-6, height=3.0e-6,
                       subdivisionsX=4, subdivisionsY=4)[0]
cmds.setAttr(plane + ".scaleX", 100.0)
cmds.setAttr(plane + ".scaleY", 100.0)
cmds.setAttr(plane + ".scaleZ", 100.0)
cmds.setAttr(plane + ".translateX", 0.1)
cmds.setAttr(plane + ".translateY", 0.2)
cmds.setAttr(plane + ".translateZ", 0.3)
dp = _core._get_dag_path(plane)
snap = _snapshot.build_snapshot(dp, plane, want_area=False, want_lamina=False,
                                want_starlike=False, want_uvs=False)
check(len(snap.points) > 0, "snapshot has points")
c = _core.DuplicateVerts()
c.run_snapshot(snap)
check(c.count == 0, "tiny local mesh at scale 100 has no false duplicate_verts (got %d)" % c.count)

print("=" * 50)
if FAILURES:
    print("DUPLICATE_VERTS_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("DUPLICATE_VERTS_MAYA_RESULT: PASS")
sys.exit(0)
