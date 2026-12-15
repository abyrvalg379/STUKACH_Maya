# -*- coding: utf-8 -*-
"""Public-safe masking for Debug Info log lines (Blender parity).

Debug Info goes to the clipboard and from there into public issues — scene
object, shape and material names must not leak with it.  The on-disk session
log keeps the real names (it never leaves the machine and is needed for
post-mortems).

Pure Python, no Maya imports — unit-tested without a DCC.
"""
from __future__ import annotations

from typing import Iterable, List, Tuple


def name_masks(names_with_tags: Iterable[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Normalise (name, tag) pairs into a longest-first replacement list.

    A DAG path or a namespaced name also contributes its leaf / short part so
    log lines that mention the short form are masked too.  Names shorter than
    3 characters are skipped (too likely to corrupt ordinary words), matching
    the Blender sanitizer rule.
    """
    seen = {}
    for raw, tag in names_with_tags:
        if not raw:
            continue
        candidates = [raw]
        leaf = raw.split("|")[-1]
        if leaf != raw:
            candidates.append(leaf)
        for cand in list(candidates):
            if ":" in cand:
                short = cand.rsplit(":", 1)[-1]
                if short != cand:
                    candidates.append(short)
        for cand in candidates:
            cand = cand.strip()
            if len(cand) >= 3 and cand not in seen:
                seen[cand] = tag
    return sorted(seen.items(), key=lambda item: len(item[0]), reverse=True)


def sanitize_log_line(line: str, masks: Iterable[Tuple[str, str]]) -> str:
    """Replace known scene names in one log line with their category tags."""
    if not line:
        return line
    for name, tag in masks:
        if name in line:
            line = line.replace(name, tag)
    return line
