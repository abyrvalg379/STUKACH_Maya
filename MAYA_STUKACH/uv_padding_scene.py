# -*- coding: utf-8 -*-
"""Pure-Python orchestration for Maya's cross-object uv_padding pass.

The Maya DCC layer only collects the snapshots of tracked objects with
uv_padding enabled and passes them here; this module owns the core call
parameters and the reset/write-back contract, so it can be tested without
Maya (run: py tests/test_uv_padding_scene_maya.py).
"""
from stukach_core.checks import uv as _core_uv

# Same defaults as Blender's UV Padding preferences.
UV_PADDING_TEX_SIZE = 4096
UV_PADDING_SHELL_PX = 16
UV_PADDING_TILE_PX = 8
UV_PADDING_MAX_POLYS = 50_000


def run_scene_padding(snaps, tex_size=None, shell_px=None, tile_px=None,
                      max_polys=None):
    """Run core cross-object uv_padding over {owner: MeshSnapshot}."""
    if not snaps:
        return {}, {}
    return _core_uv.check_uv_padding_scene(
        snaps,
        tex_size=UV_PADDING_TEX_SIZE if tex_size is None else int(tex_size),
        shell_px=UV_PADDING_SHELL_PX if shell_px is None else int(shell_px),
        tile_px=UV_PADDING_TILE_PX if tile_px is None else int(tile_px),
        max_polys=(UV_PADDING_MAX_POLYS if max_polys is None
                   else int(max_polys)),
    )


def apply_padding_findings(targets, snaps, findings, write_finding):
    """Reset every target and write its finding back to its own checker.

    targets      -- iterable of (owner, checker)
    snaps        -- {owner: MeshSnapshot}
    findings     -- {owner: Finding} from run_scene_padding
    write_finding-- callable(checker, snap, finding) in the DCC layer
    Returns the number of checkers that received a finding (including clean
    count=0 findings, which carry the OK metric).
    """
    written = 0
    for owner, checker in targets:
        checker.reset()
        finding = findings.get(owner)
        if finding is not None:
            write_finding(checker, snaps.get(owner), finding)
            written += 1
    return written
