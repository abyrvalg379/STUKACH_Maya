# -*- coding: utf-8 -*-
"""Pure-Python tests for MAYA_STUKACH.sanitizer (no Maya needed).

Run: py tests/test_debug_sanitizer.py
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "MAYA_STUKACH", "sanitizer.py")
spec = importlib.util.spec_from_file_location("stukach_sanitizer", PATH)
sanitizer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sanitizer)

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


print("[name_masks]")
masks = sanitizer.name_masks([
    ("|grp|frame", "<object>"),
    ("frame", "<object>"),
    ("frameShape", "<mesh>"),
    ("cube", "<object>"),
    ("ab", "<object>"),
    ("ns:chair_mat", "<material>"),
    ("ns:chair_mat", "<material>"),
])
keys = [k for k, _ in masks]
check("frame" in keys and "|grp|frame" in keys, "short and DAG-path forms are collected")
check("frameShape" in keys, "mesh name is collected")
check("chair_mat" in keys and "ns:chair_mat" in keys,
      "namespaced material contributes both forms")
check("ab" not in keys, "names shorter than 3 chars are skipped")
check(keys == sorted(keys, key=len, reverse=True), "masks are longest-first")
check(len(keys) == len(set(keys)), "names are deduplicated")

print("[sanitize_log_line]")
line = "10:00:01 validating |grp|frame and frameShape (material ns:chair_mat)"
masked = sanitizer.sanitize_log_line(line, masks)
check("frame" not in masked, "object name is masked")
check("frameShape" not in masked, "longest name is masked before its prefix")
check("chair_mat" not in masked, "material name is masked")
check(masked.count("<object>") == 1 and masked.count("<mesh>") == 1
      and masked.count("<material>") == 1, "category tags are inserted")
check(sanitizer.sanitize_log_line("ab normal word", masks) == "ab normal word",
      "short names do not corrupt ordinary words")
check(sanitizer.sanitize_log_line("", masks) == "", "empty line is safe")

print("=" * 50)
if FAILURES:
    print("DEBUG_SANITIZER_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("DEBUG_SANITIZER_RESULT: PASS")
sys.exit(0)
