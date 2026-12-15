# -*- coding: utf-8 -*-
"""Pure-Python tests for MAYA_STUKACH.uv_padding_scene (no Maya needed).

Run: py tests/test_uv_padding_scene_maya.py
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stukach_core.model import MeshSnapshot  # noqa: E402

PATH = os.path.join(ROOT, "MAYA_STUKACH", "uv_padding_scene.py")
spec = importlib.util.spec_from_file_location("stukach_uv_padding_scene", PATH)
padding = importlib.util.module_from_spec(spec)
spec.loader.exec_module(padding)

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def quad(node, uv):
    pts = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)]
    return MeshSnapshot(
        node=node, shape=node + "Shape", short_name=node,
        points=pts, face_verts=[(0, 1, 2, 3)],
        face_uvs=[tuple(uv)],
        edges=[(0, 1), (1, 2), (2, 3), (3, 0)],
        edge_smooth=[False] * 4, edge_conn=[1] * 4,
        uv_set_count=1,
        world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
    )


class StubChecker:
    def __init__(self):
        self.writes = []
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.writes = []

    def write_finding(self, snap, finding):
        self.writes.append((snap.node, finding))


print("[defaults]")
check(padding.UV_PADDING_TEX_SIZE == 4096, "tex_size matches Blender prefs default 4096")
check(padding.UV_PADDING_SHELL_PX == 16, "shell_px matches Blender default 16")
check(padding.UV_PADDING_TILE_PX == 8, "tile_px matches Blender default 8")
check(padding.UV_PADDING_MAX_POLYS == 50_000, "max_polys guard matches core/Blender 50k")

# Each island is far from its UDIM tile border and clean on its own; the gap
# between the two islands is 0.002 UV = 8.192 px at 4096 — below shell_px=16.
a = quad("objA", (0.40, 0.40, 0.495, 0.40, 0.495, 0.60, 0.40, 0.60))
b = quad("objB", (0.497, 0.40, 0.60, 0.40, 0.60, 0.60, 0.497, 0.60))

print("[single-object baseline]")
f_a, _ = padding.run_scene_padding({"objA": a})
check(f_a["objA"].count == 0, "objA is clean when checked alone")
f_b, _ = padding.run_scene_padding({"objB": b})
check(f_b["objB"].count == 0, "objB is clean when checked alone")

print("[cross-object scene pass]")
findings, stats = padding.run_scene_padding({"objA": a, "objB": b})
check(findings["objA"].count == 1 and findings["objB"].count == 1,
      "both objects are flagged only in the shared scene pass")
check("close to shell" in findings["objA"].metric,
      "finding metric reports shell proximity: %r" % findings["objA"].metric)
check(stats and stats[(0, 0)]["n_objects"] == 2,
      "tile stats count both participating objects")

print("[write-back contract]")
targets = [("objA", StubChecker()), ("objB", StubChecker()), ("objC", StubChecker())]
# stale values must be cleared by reset before the finding is written
targets[0][1].writes = [("stale", None)]
written = padding.apply_padding_findings(
    targets, {"objA": a, "objB": b}, findings,
    lambda checker, snap, finding: checker.write_finding(snap, finding))
check(written == 2, "two owners received findings, missing owner counted zero")
check(targets[0][1].resets == 1 and len(targets[0][1].writes) == 1
      and targets[0][1].writes[0][1] is findings["objA"],
      "objA gets its own finding after reset (no stale data)")
check(targets[1][1].writes[0][1] is findings["objB"], "objB gets its own finding")
check(targets[2][1].resets == 1 and not targets[2][1].writes,
      "missing owner is reset and left clean")

print("[empty input]")
check(padding.run_scene_padding({}) == ({}, {}), "empty snapshot set is a no-op")

print("=" * 50)
if FAILURES:
    print("UV_PADDING_SCENE_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("UV_PADDING_SCENE_MAYA_RESULT: PASS")
sys.exit(0)
