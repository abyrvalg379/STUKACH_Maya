# -*- coding: utf-8 -*-
"""Vendor smoke: the Maya-vendored stukach_core must match STUKACH_CORE 0.13.10.

Pure Python (no Maya) — run with any Maya-compatible interpreter:
    py tests/test_core_vendor.py

Prints "CORE_VENDOR_RESULT: PASS" and exits 0 on success.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import stukach_core  # noqa: E402
from stukach_core import incremental, store  # noqa: E402
from stukach_core.model import MeshSnapshot  # noqa: E402
from stukach_core.registry import RULES, SCENE_RULES, run_checks  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def make_cube():
    verts = [(x, y, z) for z in (-0.5, 0.5) for y in (-0.5, 0.5) for x in (-0.5, 0.5)]
    faces = [
        (0, 1, 3, 2),
        (4, 6, 7, 5),
        (0, 4, 5, 1),
        (2, 3, 7, 6),
        (0, 2, 6, 4),
        (1, 5, 7, 3),
    ]
    edges = set()
    for f in faces:
        n = len(f)
        for i in range(n):
            a, b = f[i], f[(i + 1) % n]
            edges.add((a, b) if a < b else (b, a))
    edges = sorted(edges)
    face_uvs = [(2.0 * fi, 0.0, 1.0 + 2.0 * fi, 0.0,
                 1.0 + 2.0 * fi, 1.0, 2.0 * fi, 1.0)
                for fi in range(len(faces))]
    return MeshSnapshot(
        node="cube", shape="cube", short_name="cube", shape_short="cubeShape",
        points=verts, face_verts=faces,
        face_area=[1.0] * len(faces),
        face_lamina=[False] * len(faces),
        face_starlike=[True] * len(faces),
        face_uvs=face_uvs,
        edges=edges, edge_smooth=[False] * len(edges),
        edge_conn=[2] * len(edges),
        world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
        rotate_pivot=(0.0, 0.0, 0.0),
    )


print("[vendor version]")
check(getattr(stukach_core, "__version__", "") == "0.13.10",
      "vendored core is 0.13.10 (got %r)" % getattr(stukach_core, "__version__", None))
check("stukach_core.incremental" in sys.modules and "stukach_core.store" in sys.modules,
      "incremental.py and store.py are importable")
check(len(RULES) >= 35, "object rule registry present (%d rules)" % len(RULES))
check({"uv_padding", "z_fighting_inter"} <= set(SCENE_RULES),
      "scene rule registry has uv_padding + z_fighting_inter")

print("[clean cube]")
snap = make_cube()
findings = run_checks(snap)
found = {f.rule for f in findings}
check(found <= {"poles"}, "clean cube has no unexpected findings: %s" % sorted(found))
poles = next((f for f in findings if f.rule == "poles"), None)
check(poles is not None and poles.count == 8, "cube corners are 8 poles")

print("[ngon finding]")
bad = make_cube()
bad.face_verts = bad.face_verts + [(0, 1, 2, 3, 4)]
bad.face_area += [1.0]
bad.face_lamina += [False]
bad.face_starlike += [True]
bad.face_uvs += [(8.0, 0.0, 9.0, 0.0, 9.0, 1.0, 8.0, 1.0, 8.5, 1.0)]
ngons = [f for f in run_checks(bad, enabled=["ngons"]) if f.rule == "ngons"]
check(len(ngons) == 1 and ngons[0].count == 1 and ngons[0].elements == [("face", 6)],
      "ngon is reported on face 6")

print("[incremental parity]")
mem = store.DictStore()
stats_first = {}
inc_first = incremental.run_checks_incremental(
    snap, enabled=["triangles", "ngons", "poles"], store=mem, stats=stats_first)
stats_second = {}
inc_second = incremental.run_checks_incremental(
    snap, enabled=["triangles", "ngons", "poles"], store=mem, stats=stats_second)
plain = run_checks(snap, enabled=["triangles", "ngons", "poles"])
check([(f.rule, f.severity, f.count, f.elements, f.metric) for f in inc_first]
      == [(f.rule, f.severity, f.count, f.elements, f.metric) for f in plain],
      "incremental first run equals plain run_checks")
check([(f.rule, f.severity, f.count, f.elements, f.metric) for f in inc_second]
      == [(f.rule, f.severity, f.count, f.elements, f.metric) for f in plain],
      "incremental cached run equals plain run_checks")
check(stats_second.get("hits", 0) == stats_second.get("rules", -1)
      and stats_second.get("misses", 0) == 0,
      "second incremental run is all cache hits")

print("=" * 50)
if FAILURES:
    print("CORE_VENDOR_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("CORE_VENDOR_RESULT: PASS")
sys.exit(0)
