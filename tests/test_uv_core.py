# -*- coding: utf-8 -*-
"""Pure-Python checks for the vendored UV rules used by Maya snapshot checks.

Run: py tests/test_uv_core.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stukach_core.model import MeshSnapshot  # noqa: E402
from stukach_core.checks import uv as core_uv  # noqa: E402
from stukach_core.registry import run_scene_checks  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def quad(uv=(0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0), offset=0.0,
         face_mat=(0,), uv_set_count=1, node="quad"):
    pts = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)]
    pts = [(x + offset, y, z) for x, y, z in pts]
    return MeshSnapshot(
        node=node, shape=node + "Shape", short_name=node,
        points=pts, face_verts=[(0, 1, 2, 3)],
        face_uvs=[tuple(uv)],
        edges=[(0, 1), (1, 2), (2, 3), (3, 0)],
        edge_smooth=[False] * 4, edge_conn=[1] * 4,
        face_mat=list(face_mat),
        uv_set_count=uv_set_count,
        world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
    )


print("[uv_single_set]")
s = quad(uv_set_count=1)
check(core_uv.check_uv_single_set(s) is None, "one UV set is clean")
s.uv_set_count = 2
f = core_uv.check_uv_single_set(s)
check(f is not None and f.count == 1, "two UV sets are flagged")

print("[uv_udim_bounds]")
s = quad(uv=(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8))
check(core_uv.check_uv_udim_bounds(s) is None, "inside one tile is clean")
s = quad(uv=(0.9, 0.2, 1.1, 0.2, 1.1, 0.8, 0.9, 0.8))
f = core_uv.check_uv_udim_bounds(s)
check(f is not None and f.count == 1 and f.elements == [("face", 0)],
      "island crossing tile boundary is flagged")

print("[uv_overlap]")
s = quad(uv=(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8))
check(core_uv.check_uv_overlap(s) is None, "single island is clean")
s = MeshSnapshot(
    node="two", shape="twoShape",
    points=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
            (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)],
    face_verts=[(0, 1, 2, 3), (4, 5, 6, 7)],
    face_uvs=[(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8),
              (0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8)],
    edges=[(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4)],
    edge_smooth=[False] * 8, edge_conn=[1] * 8,
    uv_set_count=1,
    world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
)
f = core_uv.check_uv_overlap(s)
check(f is not None and f.count == 2, "two overlapping islands flag both faces")

print("[uv_stretch]")
s = quad(uv=(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8))
check(core_uv.check_uv_stretch(s) is None, "uniform square is clean")
s = quad(uv=(0.0, 0.0, 0.8, 0.0, 0.8, 0.1, 0.2, 0.05))
f = core_uv.check_uv_stretch(s)
check(f is not None and f.elements == [("face", 0)], "distorted UV corner is flagged")

print("[uv_texel_density]")
s = quad(uv=(0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0))
f = core_uv.check_uv_texel_density(s, tex_size=2048)
check(f is not None and f.count == 0 and f.metric.startswith("TD: 20.48"),
      "TD metric is 20.48 px/cm: %r" % (f.metric if f else None))
s._uv_islands = None
f = core_uv.check_uv_texel_density(s, tex_size=2048, target_td=100.0, tolerance=0.2)
check(f is not None and f.count == 1, "TD target deviation flags the face")
s.world_matrix = (2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 1)
f = core_uv.check_uv_texel_density(s, tex_size=2048)
check(f is not None and f.metric.startswith("TD: 10.24"),
      "2x world scale halves TD: %r" % (f.metric if f else None))

print("[uv_material_udim]")
two = MeshSnapshot(
    node="mat", shape="matShape",
    points=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
            (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)],
    face_verts=[(0, 1, 2, 3), (4, 5, 6, 7)],
    face_uvs=[(0.1, 0.1, 0.4, 0.1, 0.4, 0.4, 0.1, 0.4),
              (0.4, 0.4, 0.9, 0.4, 0.9, 0.9, 0.4, 0.9)],
    edges=[(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4)],
    edge_smooth=[False] * 8, edge_conn=[1] * 8,
    face_mat=[0, 0], uv_set_count=1,
    world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
)
check(core_uv.check_uv_material_udim(two) is None, "same material on one tile is clean")
two.face_mat = [0, 1]
f = core_uv.check_uv_material_udim(two)
check(f is not None and f.count == 1, "two materials on one tile are flagged")

print("[uv_micro_shell]")
s = quad(uv=(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8))
check(core_uv.check_uv_micro_shell(s) is None, "normal island is clean")
s = quad(uv=(0.2, 0.2, 0.2005, 0.2, 0.2005, 0.2005, 0.2, 0.2005))
f = core_uv.check_uv_micro_shell(s)
check(f is not None and f.count == 1 and f.elements == [("face", 0)],
      "tiny island is flagged")

print("[uv_padding]")
s = quad(uv=(0.2, 0.2, 0.8, 0.2, 0.8, 0.8, 0.2, 0.8))
findings, stats = core_uv.check_uv_padding_scene({"quad": s})
f = findings.get("quad")
check(f is not None and f.count == 0, "island far from tile border is clean")
s = quad(uv=(0.0005, 0.5, 0.2, 0.5, 0.2, 0.8, 0.0005, 0.8))
findings, stats = core_uv.check_uv_padding_scene({"quad": s})
f = findings.get("quad")
check(f is not None and f.count > 0, "island near tile border is flagged")
res = run_scene_checks({"quad": s}, enabled=["uv_padding"])
check(len(res) == 1 and res[0].rule == "uv_padding" and res[0].count > 0,
      "scene-rule registry returns the uv_padding finding")

print("=" * 50)
if FAILURES:
    print("UV_CORE_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("UV_CORE_RESULT: PASS")
sys.exit(0)
