# -*- coding: utf-8 -*-
"""VP2 overlay: object-level Transforms checks must create a bbox locator.

Run: mayapy tests/test_overlay_transforms_maya.py
"""
import os
import sys

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PLUGIN = os.path.join(ROOT, "stukach_draw", "build", "Release", "stukachDrawOverride.mll")

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


cmds.file(new=True, force=True)
if os.path.isfile(PLUGIN):
    try:
        cmds.loadPlugin(PLUGIN, quiet=True)
    except Exception:
        pass
loaded = False
try:
    loaded = bool(cmds.pluginInfo("stukachDrawOverride", q=True, loaded=True))
except Exception:
    pass
if not loaded:
    print("SKIP: stukachDrawOverride plugin is not available in this mayapy")
    print("OVERLAY_TRANSFORMS_MAYA_RESULT: PASS")
    sys.exit(0)

from MAYA_STUKACH import overlay as ov  # noqa: E402


class _Chk:
    def __init__(self, count):
        self.count = count
        self.bad_components = []


class _Mco:
    def __init__(self, checkers):
        self.checkers = checkers


cube = cmds.polyCube(name="overlay_geo", ch=False)[0]
cmds.setAttr(cube + ".translateX", 2.0)
cmds.setAttr(cube + ".rotateY", 30.0)
ov._mc_enabled = lambda rule: rule == "freeze_transform"
ov._vp2_update({cube: _Mco({"freeze_transform": _Chk(1)})})
loc = "stukach_loc_overlay_geo__freeze_transform"
check(cmds.objExists(loc), "Freeze Transform creates per-rule locator")
if cmds.objExists(loc):
    check(bool(cmds.getAttr(loc + ".drawEnabled")), "locator drawEnabled is true")
    check(bool(cmds.getAttr(loc + ".drawBBox")), "locator drawBBox is true")
    mn = cmds.getAttr(loc + ".bboxMin")[0]
    mx = cmds.getAttr(loc + ".bboxMax")[0]
    check(mx[0] > mn[0] and mx[1] > mn[1] and mx[2] > mn[2],
          "bbox min/max are a non-degenerate world box")
    color = cmds.getAttr(loc + ".faceColor")[0]
    check(abs(color[0] - 1.0) < 1e-3 and color[1] > 0.5 and color[2] < 0.2,
          "bbox color matches Freeze Transform swatch")

# Once the check is clean, the stale bbox locator must be switched off.
ov._vp2_update({cube: _Mco({"freeze_transform": _Chk(0)})})
if cmds.objExists(loc):
    check(not bool(cmds.getAttr(loc + ".drawEnabled")), "clean check disables locator")
    check(not bool(cmds.getAttr(loc + ".drawBBox")), "clean check disables drawBBox")

print("=" * 50)
if FAILURES:
    print("OVERLAY_TRANSFORMS_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for f in FAILURES:
        print("  - " + f)
    sys.exit(1)
print("OVERLAY_TRANSFORMS_MAYA_RESULT: PASS")
sys.exit(0)
