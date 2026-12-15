# -*- coding: utf-8 -*-
"""Pure-Python tests for MAYA_STUKACH.z_fighting_scene (no Maya needed).

Run: py tests/test_z_fighting_scene_maya.py
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stukach_core.model import MeshSnapshot  # noqa: E402

PATH = os.path.join(ROOT, "MAYA_STUKACH", "z_fighting_scene.py")
spec = importlib.util.spec_from_file_location("stukach_z_fighting_scene", PATH)
zf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zf)

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


def quad_with_offset(ox=0.0, oy=0.0, oz=0.0, flip=False):
    pts = [(0.0 + ox, 0.0 + oy, 0.0 + oz),
           (1.0 + ox, 0.0 + oy, 0.0 + oz),
           (1.0 + ox, 1.0 + oy, 0.0 + oz),
           (0.0 + ox, 1.0 + oy, 0.0 + oz)]
    verts = (0, 1, 2, 3) if not flip else (3, 2, 1, 0)
    return pts, verts


def snap_from_faces(faces, node="zf_probe"):
    """faces: list of (points_list, face_verts_tuple) — offsets applied."""
    points = []
    face_verts = []
    for pts, verts in faces:
        base = len(points)
        points.extend(pts)
        face_verts.append(tuple(base + v for v in verts))
    return MeshSnapshot(
        node=node, shape=node + "Shape", short_name=node,
        points=points, face_verts=face_verts,
        edges=[], edge_smooth=[], edge_conn=[],
        world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
    )


print("[threshold conversion]")
check(abs(zf.threshold_in_scene_units(1.0) - 0.0001) < 1e-12,
      "1 m scene unit -> 0.0001 units = 0.1 mm")
check(abs(zf.threshold_in_scene_units(0.01) - 0.01) < 1e-12,
      "1 cm scene unit -> 0.01 units = 0.1 mm")
check(abs(zf.threshold_in_scene_units(0.001) - 0.1) < 1e-12,
      "1 mm scene unit -> 0.1 units = 0.1 mm")
check(zf.threshold_in_scene_units(0.0) == zf.Z_FIGHT_CENTROID_DIST_M,
      "invalid scale falls back safely")

print("[intra-object]")
thr = 0.0001
p0, v0 = quad_with_offset(0.0, 0.0, 0.0)
p1, v1 = quad_with_offset(0.0, 0.0, 0.0)
s = snap_from_faces([(p0, v0), (p1, v1)])
check(zf.find_intra_bad_faces(s, thr) == [0, 1],
      "coincident same-winding faces are flagged")
check(zf.find_intra_bad_faces(s, zf.threshold_in_scene_units(0.01)) == [0, 1],
      "threshold in cm scene units still catches exact copies")

p2, v2 = quad_with_offset(0.0, 0.0, 0.0, flip=True)
s = snap_from_faces([(p0, v0), (p2, v2)])
check(zf.find_intra_bad_faces(s, thr) == [],
      "opposite winding is not z-fighting")

p3, _ = quad_with_offset(0.5, 0.0, 0.0)
s = snap_from_faces([(p0, v0), (p3, v3 := (0, 1, 2, 3))])
check(zf.find_intra_bad_faces(s, thr) == [], "far faces are clean")

# adjacent faces sharing a vertex must be skipped even if coplanar/close
pts = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0),
       (0.5, 0.5, 0.0)]
s = MeshSnapshot(
    node="adj", shape="adjShape", short_name="adj",
    points=pts, face_verts=[(0, 1, 2, 3), (0, 4, 2, 3)],
    edges=[], edge_smooth=[], edge_conn=[],
    world_matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1),
)
check(zf.find_intra_bad_faces(s, 1.0) == [],
      "faces sharing a vertex are skipped")

# tiny offset just inside / outside the 0.1 mm gate
p_in = [(x + 0.00005, y, z) for x, y, z in p0]
s = snap_from_faces([(p0, v0), (p_in, v0)])
check(zf.find_intra_bad_faces(s, thr) == [0, 1],
      "0.05 mm shift is inside the centroid gate")
p_out = [(x + 0.0002, y, z) for x, y, z in p0]
s = snap_from_faces([(p0, v0), (p_out, v0)])
check(zf.find_intra_bad_faces(s, thr) == [],
      "0.2 mm shift is outside the centroid gate")

print("[scene inter-object]")
a = snap_from_faces([(p0, v0)], node="objA")
b = snap_from_faces([(p1, v1)], node="objB")
findings, pairs = zf.run_scene_z_fighting({"objA": a, "objB": b}, thr)
check(set(findings) == {"objA", "objB"}, "both owners get a finding")
check(("objA", "objB") in pairs and ("objB", "objA") in pairs,
      "pairs are mirrored per owner")
check(findings["objA"].count == 1, "owner A has one face flagged")

far = snap_from_faces([(p3, v3)], node="objC")
findings2, pairs2 = zf.run_scene_z_fighting({"objA": a, "objC": far}, thr)
check(findings2 == {} and pairs2 == {}, "far object does not fight")


class StubChecker:
    def __init__(self):
        self.inter = set()
        self.names = set()
        self.cleared = 0

    def clear_inter_results(self):
        self.cleared += 1
        self.inter = set()
        self.names = set()

    def add_inter_results(self, faces, other):
        self.inter.update(faces)
        self.names.add(other)


targets = [("objA", StubChecker()), ("objB", StubChecker())]
n = zf.apply_inter_pairs(targets, pairs)
check(n == 2, "two owner entries injected")
check(targets[0][1].inter == {0} and targets[0][1].names == {"objB"},
      "objA got its face and other object name")
check(targets[0][1].cleared == 1, "stale inter results cleared once")

print("=" * 50)
if FAILURES:
    print("Z_FIGHTING_SCENE_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("Z_FIGHTING_SCENE_MAYA_RESULT: PASS")
sys.exit(0)
