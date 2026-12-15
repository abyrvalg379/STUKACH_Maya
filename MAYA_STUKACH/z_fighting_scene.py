# -*- coding: utf-8 -*-
"""Pure-Python Z-fighting helpers for Maya (intra-object + scene pass).

The Maya DCC layer only collects snapshots and writes findings back; this
module owns the vectorised intra-object detector and the cross-object core
call so both can be tested without Maya (run: py tests/test_z_fighting_scene_maya.py).

Blender parity:
  * centroid gate is 0.1 mm physical = 0.0001 m / scene-unit-in-meters;
  * same-winding only (normal dot > 0.99, no abs);
  * faces sharing a vertex are skipped;
  * intra faces cap 200k, inter total faces cap 500k.
"""
from __future__ import annotations

import numpy as np
from stukach_core.checks import zfight as _core_zf
from stukach_core.checks import uv as _core_uv

# Blender: ZFighting.set_datas -> threshold = 0.0001 / sl (sl = meters per
# Blender unit), eps_normal = 0.99, _MAX_FACES_INTRA = 200_000.
Z_FIGHT_CENTROID_DIST_M = 0.0001
Z_FIGHT_NORMAL_DOT = 0.99
Z_FIGHT_MAX_FACES_INTRA = 200_000
Z_FIGHT_MAX_TOTAL_FACES_INTER = 500_000

# Memory guard for the candidate stream: the grid is built at the centroid
# threshold cell size and candidates are tested in bounded chunks, so a dense
# cell can never allocate a k^2 Python set (the old 90 GB stall).
_CHUNK_PAIRS = 500_000
_MAX_PAIR_TESTS = 50_000_000


def threshold_in_scene_units(meters_per_scene_unit: float) -> float:
    """0.1 mm expressed in scene units (Blender: 0.0001 / scale_length)."""
    scale = float(meters_per_scene_unit)
    if not (scale > 0.0) or not np.isfinite(scale):
        scale = 1.0
    return Z_FIGHT_CENTROID_DIST_M / scale


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross3(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _dot3(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _poly_tris_3d(points, verts):
    pts = [points[v] for v in verts]
    pts = [(float(p[0]), float(p[1]), float(p[2])) for p in pts]
    return [(pts[0], pts[i], pts[i + 1]) for i in range(1, len(pts) - 1)]


def _planar_tris_overlap(t1, t2, n):
    nl = _dot3(n, n) ** 0.5
    if nl < 1e-15:
        return False
    n = (n[0] / nl, n[1] / nl, n[2] / nl)
    if abs(n[0]) <= abs(n[1]) and abs(n[0]) <= abs(n[2]):
        ax = (1.0, 0.0, 0.0)
    elif abs(n[1]) <= abs(n[2]):
        ax = (0.0, 1.0, 0.0)
    else:
        ax = (0.0, 0.0, 1.0)
    u = _cross3(n, ax)
    ul = _dot3(u, u) ** 0.5
    if ul < 1e-12:
        return False
    u = (u[0] / ul, u[1] / ul, u[2] / ul)
    v = _cross3(n, u)

    def flat(t):
        out = []
        for p in t:
            out.append((_dot3(p, u), _dot3(p, v)))
        return tuple(out)

    return _core_uv._uv_tris_truly_overlap(flat(t1), flat(t2))


def _seg_tri_hit(p0, p1, a, b, c, eps=1e-7):
    # Strict interior crossing only: faces touching along a shared geometric
    # edge/vertex with duplicate vertex indices must not count as z-fighting
    # (Blender BVHTree.overlap parity).
    d = _sub(p1, p0)
    e1 = _sub(b, a)
    e2 = _sub(c, a)
    h = _cross3(d, e2)
    det = _dot3(e1, h)
    if abs(det) < eps:
        return False
    f = _sub(p0, a)
    inv = 1.0 / det
    u = _dot3(f, h) * inv
    if u <= eps or u >= 1.0 - eps:
        return False
    q = _cross3(f, e1)
    v = _dot3(d, q) * inv
    if v <= eps or u + v >= 1.0 - eps:
        return False
    t = _dot3(e2, q) * inv
    return eps < t < 1.0 - eps


def _tri_tri_overlap_3d(t1, t2, eps=1e-9):
    """True if two 3D triangles intersect (Blender BVHTree.overlap parity)."""
    a, b, c = t1
    d, e, f = t2
    n1 = _cross3(_sub(b, a), _sub(c, a))
    n2 = _cross3(_sub(e, d), _sub(f, d))
    n1l = _dot3(n1, n1) ** 0.5
    n2l = _dot3(n2, n2) ** 0.5
    if n1l < 1e-15 or n2l < 1e-15:
        return False
    d0 = _dot3(_sub(d, a), n1)
    d1 = _dot3(_sub(e, a), n1)
    d2 = _dot3(_sub(f, a), n1)
    if (d0 > eps and d1 > eps and d2 > eps) or (
            d0 < -eps and d1 < -eps and d2 < -eps):
        return False
    e0 = _dot3(_sub(a, d), n2)
    e1 = _dot3(_sub(b, d), n2)
    e2 = _dot3(_sub(c, d), n2)
    if (e0 > eps and e1 > eps and e2 > eps) or (
            e0 < -eps and e1 < -eps and e2 < -eps):
        return False
    if abs(d0) <= eps and abs(d1) <= eps and abs(d2) <= eps:
        return _planar_tris_overlap(t1, t2, n1)
    for u, v in ((a, b), (b, c), (c, a)):
        if _seg_tri_hit(u, v, d, e, f, eps):
            return True
    for u, v in ((d, e), (e, f), (f, d)):
        if _seg_tri_hit(u, v, a, b, c, eps):
            return True
    return False


def faces_geometrically_overlap(points, verts_a, verts_b, normal=None):
    """Blender BVHTree.overlap parity: actual 3D triangle intersection.

    Coplanar duplicates use the strict 2D overlap test; non-coplanar faces
    use edge-vs-triangle crossing so parallel offset faces are NOT flagged.
    """
    tris_a = _poly_tris_3d(points, verts_a)
    tris_b = _poly_tris_3d(points, verts_b)
    if not tris_a or not tris_b:
        return False
    for ta in tris_a:
        for tb in tris_b:
            if _tri_tri_overlap_3d(ta, tb):
                return True
    return False


def find_intra_bad_faces(snap, threshold: float,
                         normal_dot: float = Z_FIGHT_NORMAL_DOT,
                         max_faces: int = Z_FIGHT_MAX_FACES_INTRA):
    """Raw face indices of same-winding coincident non-adjacent faces.

    Vectorised spatial hash: cell size equals the centroid threshold, only
    the 14 forward cell offsets are visited (each unordered cell pair once),
    and candidate pairs are streamed in chunks.  The returned list is sorted
    and unique; [] means clean or skipped by the face-count guard.
    """
    n_faces = len(snap.face_verts)
    if n_faces < 2 or n_faces > max_faces or not snap.points:
        return []
    thr = float(threshold)
    if not (thr > 0.0) or not np.isfinite(thr):
        return []

    fid, normals, cent = _core_zf._face_world_data(snap)
    if fid.size < 2:
        return []

    # Degenerate faces get a zero normal from the core helper and can never
    # pass the winding gate — drop them before any grid work.
    nlen = (normals * normals).sum(axis=1)
    usable = np.nonzero(nlen > 0.5)[0]
    if usable.size < 2:
        return []
    fid = fid[usable]
    normals = normals[usable]
    cent = cent[usable]
    m = int(fid.size)

    cell = thr
    keys = np.floor(cent / cell).astype(np.int64)
    order = np.lexsort((keys[:, 2], keys[:, 1], keys[:, 0]))
    ks = keys[order]
    new = np.empty(m, dtype=bool)
    new[0] = True
    if m > 1:
        new[1:] = np.any(ks[1:] != ks[:-1], axis=1)
    cells = ks[new]
    cid_sorted = np.cumsum(new) - 1
    n_cells = int(cells.shape[0])

    inv = np.empty(m, dtype=np.int64)
    inv[order] = cid_sorted
    counts = np.bincount(inv, minlength=n_cells)
    starts = np.zeros(n_cells, dtype=np.int64)
    if n_cells > 1:
        np.cumsum(counts[:-1], out=starts[1:])
    # face positions grouped by cell, matching starts/counts
    order_faces = np.argsort(inv, kind="stable")

    # Linear cell codes with a one-cell margin on each side so the +/-1
    # offsets never alias another axis.  Fall back to a tuple-key dict only
    # for astronomically large scenes where the product overflows int64.
    lo = cells.min(axis=0) - 1
    hi = cells.max(axis=0) + 2
    span = (hi - lo).astype(np.int64)
    cells_in_span = int(span[0]) * int(span[1]) * int(span[2])
    offsets = []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                if dx > 0 or (dx == 0 and dy > 0) or (
                        dx == 0 and dy == 0 and dz > 0):
                    offsets.append((dx, dy, dz))

    thr_sq = thr * thr
    bad = set()
    vsets = {}
    face_verts = snap.face_verts
    points = snap.points
    pair_tests = 0

    def face_pos_set(oi):
        # Maya meshes arrive from FBX with split vertices at seams, so
        # index-shared adjacency misses neighbouring faces that are welded in
        # Blender. Match Blender by treating equal vertex positions as shared.
        s = vsets.get(oi)
        if s is None:
            s = set()
            for vi in face_verts[oi]:
                p = points[vi]
                s.add((round(float(p[0]), 7), round(float(p[1]), 7),
                       round(float(p[2]), 7)))
            vsets[oi] = s
        return s

    if cells_in_span < (1 << 62):
        ec = (((cells[:, 0] - lo[0]) * span[1]
               + (cells[:, 1] - lo[1])) * span[2]
              + (cells[:, 2] - lo[2]))
        all_offsets = [(0, 0, 0)] + offsets
        search = np.searchsorted
        for dx, dy, dz in all_offsets:
            off_code = dx * int(span[1]) * int(span[2]) + dy * int(span[2]) + dz
            if off_code == 0:
                a_cells = np.arange(n_cells, dtype=np.int64)
                b_cells = a_cells
            else:
                ncode = ec + off_code
                pos = search(ec, ncode)
                valid = pos < n_cells
                ai = np.nonzero(valid)[0]
                if ai.size == 0:
                    continue
                bi = pos[ai]
                ok = ec[bi] == ncode[ai]
                a_cells = ai[ok]
                b_cells = bi[ok]
                if a_cells.size == 0:
                    continue

            prod = counts[a_cells] * counts[b_cells]
            total = int(prod.sum())
            if total == 0:
                continue
            pair_tests += total
            if pair_tests > _MAX_PAIR_TESTS:
                return []
            cum = np.cumsum(prod)
            offset0 = 0
            while offset0 < total:
                offset1 = min(total, offset0 + _CHUNK_PAIRS)
                c0 = int(search(cum, offset0, side="right"))
                c1 = int(search(cum, offset1 - 1, side="right"))
                cells_range = np.arange(c0, c1 + 1, dtype=np.int64)
                base = np.zeros(cells_range.shape[0], dtype=np.int64)
                if c0 > 0:
                    base[:] = cum[c0 - 1]
                base[1:] = cum[cells_range[1:] - 1]
                lo_local = np.maximum(0, offset0 - base)
                hi_local = np.minimum(prod[cells_range], offset1 - base)
                cnt = hi_local - lo_local
                n_chunk = int(cnt.sum())
                if n_chunk <= 0:
                    offset0 = offset1
                    continue
                csum = np.cumsum(cnt) - cnt
                k = (np.arange(n_chunk, dtype=np.int64)
                     - np.repeat(csum, cnt))
                local = np.repeat(lo_local, cnt) + k
                nb = np.repeat(counts[b_cells[cells_range]], cnt)
                ac = np.repeat(a_cells[cells_range], cnt)
                bc = np.repeat(b_cells[cells_range], cnt)
                off_a = local // nb
                off_b = local - off_a * nb
                pa = order_faces[starts[ac] + off_a]
                pb = order_faces[starts[bc] + off_b]
                keep = pa != pb
                if not bool(keep.any()):
                    offset0 = offset1
                    continue
                pa = pa[keep]
                pb = pb[keep]
                diff = cent[pa] - cent[pb]
                close = (diff * diff).sum(axis=1) <= thr_sq
                if bool(close.any()):
                    pa = pa[close]
                    pb = pb[close]
                    dots = (normals[pa] * normals[pb]).sum(axis=1)
                    wind = dots > float(normal_dot)
                    if bool(wind.any()):
                        pa = pa[wind]
                        pb = pb[wind]
                        for pi, pj in zip(pa.tolist(), pb.tolist()):
                            oi = int(fid[pi])
                            oj = int(fid[pj])
                            if oi == oj:
                                continue
                            si = face_pos_set(oi)
                            sj = face_pos_set(oj)
                            if si != sj and not si.isdisjoint(sj):
                                continue
                            # BVHTree.overlap in Blender only reports faces
                            # whose geometry actually intersects: parallel
                            # near-coplanar faces within 0.1 mm but not
                            # touching are not z-fighting.
                            if faces_geometrically_overlap(
                                    points, face_verts[oi],
                                    face_verts[oj], normals[pi]):
                                bad.add(oi)
                                bad.add(oj)
                offset0 = offset1
    else:
        # Overflow-safe fallback for extreme coordinate ranges.
        grid = {}
        for ci in range(n_cells):
            grid[tuple(int(x) for x in cells[ci])] = ci
        for ci in range(n_cells):
            cx, cy, cz = (int(x) for x in cells[ci])
            for dx, dy, dz in [(0, 0, 0)] + offsets:
                cj = grid.get((cx + dx, cy + dy, cz + dz))
                if cj is None:
                    continue
                ids_a = order_faces[starts[ci]:starts[ci] + counts[ci]]
                ids_b = order_faces[starts[cj]:starts[cj] + counts[cj]]
                for pi in ids_a.tolist():
                    for pj in ids_b.tolist():
                        if pi == pj:
                            continue
                        diff = cent[pi] - cent[pj]
                        if float((diff * diff).sum()) > thr_sq:
                            continue
                        if float((normals[pi] * normals[pj]).sum()) <= normal_dot:
                            continue
                        oi, oj = int(fid[pi]), int(fid[pj])
                        if oi == oj:
                            continue
                        si = face_pos_set(oi)
                        sj = face_pos_set(oj)
                        if si != sj and not si.isdisjoint(sj):
                            continue
                        if faces_geometrically_overlap(
                                points, face_verts[oi],
                                face_verts[oj], normals[pi]):
                            bad.add(oi)
                            bad.add(oj)
    return sorted(bad)


def run_scene_z_fighting(snaps, threshold: float):
    """Cross-object pass via the vendored core (findings, pairs)."""
    if not snaps or len(snaps) < 2:
        return {}, {}
    return _core_zf.check_z_fighting_inter_scene(
        snaps,
        threshold=threshold,
        normal_dot=Z_FIGHT_NORMAL_DOT,
        max_total_faces=Z_FIGHT_MAX_TOTAL_FACES_INTER,
    )


def apply_inter_pairs(targets, pairs):
    """Reset inter results on every target, then inject scene pairs.

    targets -- iterable of (owner, checker); checker must provide
               clear_inter_results() and add_inter_results(faces, other).
    pairs   -- {(owner, other): set(face_idx)} from run_scene_z_fighting.
    Returns number of (owner, other) entries injected.
    """
    target_map = {}
    for owner, checker in targets:
        target_map[owner] = checker
        clear = getattr(checker, "clear_inter_results", None)
        if clear is not None:
            clear()
    injected = 0
    for (owner, other), faces in pairs.items():
        checker = target_map.get(owner)
        if checker is None or not faces:
            continue
        checker.add_inter_results(faces, other)
        injected += 1
    return injected
