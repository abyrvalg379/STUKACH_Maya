# -*- coding: utf-8 -*-
"""Headless mayapy regression for Maya UI-parity preset helpers + descriptions.

Run: mayapy tests/test_ui_parity_maya.py
"""
import os
import sys
import tempfile

import maya.standalone
maya.standalone.initialize(name="python")

import maya.cmds as cmds  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from MAYA_STUKACH import core, manager, ui  # noqa: E402

FAILURES = []


def check(cond, msg):
    if cond:
        print("  ok   - %s" % msg)
    else:
        FAILURES.append(msg)
        print("  FAIL - %s" % msg)


print("[descriptions]")
check(set(ui._CHECK_DISPLAY_NAMES) <= set(ui.CHECK_DESCRIPTIONS),
      "every Maya check has a description")
check(ui._check_category_name("uv_padding") == "Uv",
      "category mapping resolves uv_padding")
check(bool(ui._check_description("uv_padding")), "uv_padding description is non-empty")

print("[preset roundtrip + active/default]")
cmds.file(new=True, force=True)
mc = manager.MayaCheck
mc._enabled_checks = {k: False for k in core.CHECK_TYPES}
mc._enabled_checks["uv_padding"] = True
mc._enabled_checks["uv_overlap"] = True
core.NamingPolicy.set_prefix("prop_")
core.NamingPolicy.set_suffix("_geo")
mc.save_preset("maya_parity_test")
check("maya_parity_test" in mc.list_presets(), "preset saved in scene fileInfo")
check(mc.active_preset() == "maya_parity_test", "saved preset becomes active")
mc._enabled_checks = {k: False for k in core.CHECK_TYPES}
core.NamingPolicy.set_prefix("")
core.NamingPolicy.set_suffix("")
check(mc.load_preset("maya_parity_test"), "preset loads by name")
check(mc._enabled_checks.get("uv_padding") and mc._enabled_checks.get("uv_overlap")
      and not mc._enabled_checks.get("triangles"),
      "preset restores the enabled check set")
check(core.NamingPolicy.get_prefix() == "prop_"
      and core.NamingPolicy.get_suffix() == "_geo",
      "preset restores naming prefix/suffix")
check(mc.toggle_default_preset() is True
      and mc.default_preset() == "maya_parity_test",
      "toggle_default_preset marks the active preset as default")
first_prompt = mc.take_default_preset_prompt()
second_prompt = mc.take_default_preset_prompt()
check(first_prompt == "maya_parity_test" and second_prompt == "",
      "default-preset prompt fires once per scene key")

print("[export / import / delete]")
tmp_path = os.path.join(tempfile.gettempdir(), "stukach_parity_test_preset.json")
if os.path.exists(tmp_path):
    os.remove(tmp_path)
check(mc.export_preset("maya_parity_test", tmp_path) and os.path.isfile(tmp_path),
      "preset exported to JSON")
cmds.file(new=True, force=True)
check("maya_parity_test" not in mc.list_presets(), "new scene has no preset yet")
imported = mc.import_preset(tmp_path)
check(imported == "maya_parity_test", "preset imported with its name")
check(mc.load_preset(imported), "imported preset loads")
check(mc._enabled_checks.get("uv_padding"), "imported preset carries checks")
mc.delete_preset(imported)
check(imported not in mc.list_presets(), "delete_preset removes fileInfo preset")
check(mc.active_preset() != imported, "deleting active preset clears active name")
check(mc.default_preset() != imported, "deleting default preset clears default name")
try:
    os.remove(tmp_path)
except Exception:
    pass

print("=" * 50)
if FAILURES:
    print("UI_PARITY_MAYA_RESULT: FAIL (%d)" % len(FAILURES))
    for msg in FAILURES:
        print("  - " + msg)
    sys.exit(1)
print("UI_PARITY_MAYA_RESULT: PASS")
sys.exit(0)
