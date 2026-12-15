# STUKACH for Maya

Pipeline asset validator for Autodesk Maya. 46 checkers across 7 categories — topology, transforms, symmetry, UV, naming, materials, cleanup — plus a scene-units check, with a per-face viewport overlay, one-click fixes, and a Qt panel that docks into Maya's UI by default.

Part of the **STUKACH — Pipeline Asset Validation System**. The Blender version lives at [abyrvalg379/STUKACH](https://github.com/abyrvalg379/STUKACH).

**Author:** Maksim Kovalev · **Version:** 1.4.5 · **License:** GPL-3.0

*Документация на русском: [README.ru.md](README.ru.md)*

![STUKACH for Maya](screenshots/cover.png)

![STUKACH v1.1.0 docked in Maya](screenshots/panel_v1.1.0.png)

## Requirements

- Maya 2022+ (PySide2) or Maya 2025+ (PySide6) — built and tested on Maya 2025
- numpy, scipy (installed automatically to user site-packages by the installer)
- The bundled `stukachDrawOverride.mll` is built for **Maya 2025 / Windows x64**. For other Maya versions, compile the C++ plugin from source (see below) — the rest of the tool works without it via a display-layer fallback.

## Install (drag & drop)

1. Download `STUKACH_Maya_v*.zip` from the [latest release](https://github.com/abyrvalg379/STUKACH_Maya/releases/latest) and unpack.
2. Drag & drop `install_stukach.py` into the Maya viewport.
3. A **STUKACH** button appears on the *Custom* shelf — click it to open the panel.

The installer copies the package to `Documents/maya/2025/scripts/MAYA_STUKACH/`, the plugin to `Documents/maya/2025/plug-ins/`, and installs numpy/scipy into the Maya Python if missing.

## Checkers (46)

45 checks in 7 categories + **Scene Units** (scene-level, outside the category count).

| Category | # | Checks |
|---|---|---|
| **Topology** | 14 | non-manifold, boundary edges, isolated verts, duplicate verts, face aspect ratio, triangles, n-gons, poles, zero-area faces, z-fighting, sharp edges not hard, lamina, zero-length edges, starlike |
| **Transforms** | 6 | non-applied transforms, non-uniform scale, construction history, origin not at zero, uncentered pivots, parent geometry |
| **Symmetry** | 3 | X / Y / Z (numpy grid comparison) |
| **UV** | 10 | single UV set, UDIM ready, UDIM bounds, material per UDIM, UV overlap, UV micro-shell, UV stretch, texel density, UV padding, missing UVs |
| **Naming** | 6 | object naming, group naming, material numbering, duplicated names, shape names, trailing numbers |
| **Materials** | 3 | material suffix, material assignment, missing textures |
| **Cleanup** | 3 | freeze transform, delete history, unused data |
| **Scene** | 1 | scene units (linear unit must be meters) |

## Features

- **Viewport overlay** — per-face vertex colours (VP2 DrawOverride, C++ plugin) with edge/vertex/bbox modes; falls back to display layers when the plugin is absent.
- **Component cap** — a check that flags thousands of components (sharp edges on all-soft hardsurf can hit 300k+) keeps the honest count but stores a capped, evenly spread sample for the overlay; Select is disabled for such findings.
- **One-click fixes** — apply transforms, delete history, merge duplicates, and more, per check or per category.
- **Severity model** — BLOCKER / WARNING / INFO, asset status roll-up, publish pre-flight.
- **Ignore system** — silence a specific check on a specific object; excluded from all roll-ups.
- **Presets** — save/load check configurations.
- **Reports** — JSON / CSV / HTML export.
- **Live mode** — revalidates dirty objects every second; progressive validation keeps Maya responsive on heavy scenes.
- **Coordinator workstation flags** — via the «...» menu: «Start in Coordinator Mode» opens the panel in coordinator view; «Coordinator Lock» hides all fix actions in Coordinator Mode (curator reviews and reports, artist fixes).
- **Empty Groups** — scene-level scan for transforms with no children (clutter left after rebuilds/imports); select and delete manually.
- **Checkpoint** — store the validation snapshot inside the scene file and restore it after reopening.
- **USD pre-flight** — gate exports the same way as FBX.
- **Session log & Debug Info** — one click copies versions, state and the recent log to clipboard for bug reports.
- **Hot reload** — edit code, re-run, panel stays alive.

## Build the C++ plugin from source

```
cd stukach_draw
mkdir build && cd build
cmake .. -G "Visual Studio 17 2022" -A x64
cmake --build . --config Release
```

Requires VS 2022 Build Tools + CMake. Copy the resulting `stukachDrawOverride.mll` to `Documents/maya/<version>/plug-ins/`.

## Manual install

See `MAYA_STUKACH/ARCHITECTURE.md` for architecture details and manual installation steps.
