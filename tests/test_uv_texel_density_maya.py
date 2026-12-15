# -*- coding: utf-8 -*-
"""Headless mayapy regression: texel density units match Blender px/cm.

Run: mayapy tests/test_uv_texel_density_maya.py
A 1 m x 1 m quad mapped to 0..1 UV at tex_size=4096 must report 40.96 px/cm
in both meter and centimeter scene linear units (Maya internal points are cm).
"""
import os
import sys

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import stukach_core as _sck  # noqa: E402
from MAYA_STUKACH import core as _core  # noqa: E402
from MAYA_STUKACH import snapshot as _snapshot  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def td_metric_for_1m_quad(unit, width):
    cmds.file(new=True, force=True)
    cmds.currentUnit(linear=unit)
    plane = cmds.polyPlane(name="td_probe", width=width, height=width,
                           subdivisionsX=1, subdivisionsY=1)[0]
    dp = _core._get_dag_path(plane)
    snap = _snapshot.build_snapshot(dp, plane, want_uvs=True)
    f = _sck.checks.uv.check_uv_texel_density(
        snap, tex_size=4096, unit_scale=_core._maya_linear_scale())
    return f.metric if f else None, snap, len(snap.face_uvs)


print("[meter scene, 1 m quad]")
metric, snap, n_uv = td_metric_for_1m_quad("meter", 1.0)
check(n_uv == 1 and snap.face_uvs[0] is not None, "quad has UVs")
check(max(abs(p[0]) for p in snap.points) <= 0.5001,
      "snapshot points are in scene units (meters), not internal cm")
check(metric == "TD: 40.96 px/cm", "1 m quad at 4096 -> 40.96 px/cm (got %r)" % metric)

print("[centimeter scene, 100 cm quad]")
metric, snap, n_uv = td_metric_for_1m_quad("centimeter", 100.0)
check(max(abs(p[0]) for p in snap.points) <= 50.001,
      "snapshot points are in scene units (centimeters)")
check(metric == "TD: 40.96 px/cm", "100 cm quad at 4096 -> 40.96 px/cm (got %r)" % metric)

print("[millimeter scene, 1000 mm quad]")
metric, snap, n_uv = td_metric_for_1m_quad("millimeter", 1000.0)
check(max(abs(p[0]) for p in snap.points) <= 500.001,
      "snapshot points are in scene units (millimeters)")
check(metric == "TD: 40.96 px/cm", "1000 mm quad at 4096 -> 40.96 px/cm (got %r)" % metric)

print("=" * 50)
if FAILURES:
    print("UV_TEXEL_DENSITY_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("UV_TEXEL_DENSITY_MAYA_RESULT: PASS")
sys.exit(0)
