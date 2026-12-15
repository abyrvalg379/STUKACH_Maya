# -*- coding: utf-8 -*-
"""Headless mayapy regression: Debug Info masks scene names.

Run with Maya's standalone interpreter (Maya GUI may be open or closed):
    mayapy tests/test_debug_info_maya.py

Prints "DEBUG_INFO_MAYA_RESULT: PASS" and exits 0 on success.
"""
import os
import sys

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from MAYA_STUKACH import manager  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


cmds.file(new=True, force=True)
cube = cmds.polyCube(name="probe_geo")[0]
shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
mats = cmds.ls(materials=True, long=True) or []
mat = mats[0] if mats else "no_material_probe"

manager._LOG.clear()
manager._LOG.append("12:00:00 probe obj=%s shape=%s mat=%s" % (cube, shape, mat))
diag = manager.MayaCheck.get_debug_info()

check("<object>" in diag, "object tag appears in Debug Info")
check("<mesh>" in diag, "mesh tag appears in Debug Info")
check("<material>" in diag, "material tag appears in Debug Info")
check("probe_geo" not in diag, "object name is masked")
check(shape.split("|")[-1] not in diag, "shape name is masked")
if mats:
    check(mat.split("|")[-1] not in diag, "material name is masked")
check("<scene>" in diag, "scene name/path is replaced")
check("%TEMP%" in diag and "mkova" not in diag, "log path does not leak user name")
check("Disabled checks" in diag, "disabled checks list is present")

print("=" * 50)
if FAILURES:
    print("DEBUG_INFO_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("DEBUG_INFO_MAYA_RESULT: PASS")
sys.exit(0)
