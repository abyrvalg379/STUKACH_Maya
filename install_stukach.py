# -*- coding: utf-8 -*-
"""
STUKACH Maya Installer — drag & drop into Maya viewport or run from Script Editor.

What it does:
  1. Copies MAYA_STUKACH/ to Maya scripts directory
  2. Copies stukachDrawOverride.mll to Maya plug-ins directory
  3. Adds STUKACH shelf button (+ shelf guard in userSetup.py: the button
     is auto-restored at every Maya start if the shelf loses it)
  4. Installs numpy/scipy if missing (optional)
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import subprocess

import maya.cmds as cmds

# ── Paths ─────────────────────────────────────────────────────────────────────

_SCRIPTS_DIR = cmds.internalVar(userScriptDir=True).rstrip("/").rstrip("\\")
_PLUGINS_DIR = os.path.join(os.path.dirname(_SCRIPTS_DIR), "plug-ins")
_ICONS_DIR  = os.path.join(os.path.dirname(_SCRIPTS_DIR), "prefs", "icons")
_MAYA_SCRIPTS_DST = os.path.join(_SCRIPTS_DIR, "MAYA_STUKACH")

# Source directory — auto-detect from this file or fallback to known path
try:
    _SRC_DIR = os.path.dirname(os.path.abspath(__file__))
except NameError:
    # drag&drop exec may not define __file__ - point STUKACH_MAYA_SRC at the
    # folder holding MAYA_STUKACH/ (the repository work/maya tree)
    _SRC_DIR = os.environ.get("STUKACH_MAYA_SRC", "")


def _read_package_version() -> str:
    """Read MAYA_STUKACH/__init__.py __version__ without importing the UI."""
    path = os.path.join(_SRC_DIR, "MAYA_STUKACH", "__init__.py")
    try:
        with open(path, "r", encoding="utf-8") as f:
            m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']',
                          f.read(), re.MULTILINE)
        return m.group(1) if m else "0.0.0"
    except Exception:
        return "0.0.0"


_VERSION = _read_package_version()

_PYTHON_PACKAGE = os.path.join(_SRC_DIR, "MAYA_STUKACH")
# C++ plugin: distributive layout first (plug-ins/ next to this script),
# dev build tree second (work/maya/stukach_draw/build/Release/).
_CPP_PLUGIN_CANDIDATES = (
    os.path.join(_SRC_DIR, "plug-ins", "stukachDrawOverride.mll"),
    os.path.join(_SRC_DIR, "stukach_draw", "build", "Release", "stukachDrawOverride.mll"),
)
_CPP_PLUGIN = next(
    (p for p in _CPP_PLUGIN_CANDIDATES if os.path.exists(p)),
    _CPP_PLUGIN_CANDIDATES[0],
)
_CPP_PLUGIN_DST = os.path.join(_PLUGINS_DIR, "stukachDrawOverride.mll")

# Иконка логотипа STUKACH для шельфа. Копируется в prefs/icons/, после чего
# доступна по голому имени через -image в shelfButton.
_SHELF_ICON_SRC = os.path.join(_SRC_DIR, "icons", "stukach_shelf_logo.png")
_SHELF_ICON_NAME = "stukach_shelf_logo.png"


def _copy_tree(src: str, dst: str) -> int:
    """Copy directory tree, overwriting existing. Returns file count."""
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    return sum(len(files) for _, _, files in os.walk(dst))


def _install_plugin_safe(src: str, dst: str) -> str:
    """
    Копирование C++ плагина с защитой от блокировки Windows.

    На Windows загруженный .mll/.dll нельзя перезаписать (PermissionError).
    Стратегия:
      1) выгрузить плагин из Maya если загружен
      2) попытаться скопировать напрямую
      3) если файл заблокирован — переименовать старый в *.pending_delete,
         скопировать новый, старый удалится при следующем старте Maya
    Возвращает: путь назначения или raise Exception с понятным сообщением.
    """
    plugin_name = os.path.basename(dst)

    # 1) Выгрузить если загружен
    try:
        if cmds.pluginInfo(plugin_name, query=True, loaded=True):
            cmds.unloadPlugin(plugin_name, force=True)
    except Exception:
        pass

    os.makedirs(os.path.dirname(dst), exist_ok=True)

    # 2) Пробуем напрямую
    try:
        shutil.copy2(src, dst)
        return dst
    except PermissionError:
        pass

    # 3) Файл заблокирован — переносим старый в сторону, копируем новый
    try:
        pending = dst + ".pending_delete"
        if os.path.exists(pending):
            try:
                os.remove(pending)
            except Exception:
                pass
        os.rename(dst, pending)
        shutil.copy2(src, dst)
        return dst
    except Exception as e:
        raise RuntimeError(
            "Плагин '%s' заблокирован. Закройте Maya и запустите установщик заново. "
            "(подробности: %s)" % (plugin_name, e)
        )


def _install_deps():
    """Install numpy + scipy via mayapy pip."""
    mayapy = os.path.join(os.path.dirname(sys.executable), "mayapy.exe")
    if not os.path.exists(mayapy):
        mayapy = sys.executable
    try:
        subprocess.check_call([mayapy, "-m", "pip", "install", "numpy", "scipy"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def _install_icon():
    """Скопировать иконку логотипа в prefs/icons/.

    Maya ищет иконки по голому имени в нескольких путях, prefs/icons — главный из них.
    После копирования иконка доступна как image="stukach_shelf_logo.png" в shelfButton.
    Возвращает True если иконка установлена, False если источник не найден.
    """
    if not os.path.exists(_SHELF_ICON_SRC):
        return False
    try:
        os.makedirs(_ICONS_DIR, exist_ok=True)
        dst = os.path.join(_ICONS_DIR, _SHELF_ICON_NAME)
        shutil.copy2(_SHELF_ICON_SRC, dst)
        return True
    except Exception:
        return False


def _add_shelf_button():
    """Add STUKACH button to the Custom shelf."""
    custom = "Custom"
    if not cmds.shelfLayout(custom, exists=True):
        custom = cmds.shelfLayout(custom, parent="ShelfLayout")

    # Remove old button if exists
    for btn in (cmds.shelfLayout(custom, query=True, childArray=True) or []):
        if cmds.shelfButton(btn, exists=True) and cmds.shelfButton(btn, query=True, label=True) == "STUKACH":
            cmds.deleteUI(btn)

    # Hot-reload + launch command
    scripts_path = _SCRIPTS_DIR.replace("\\", "/")
    plugin_path = _CPP_PLUGIN_DST.replace("\\", "/")
    cmd = (
        "import sys, maya.cmds as cmds; "
        "sys.path.insert(0, '{scripts}'); "
        "[sys.modules.pop(k, None) for k in list(sys.modules) if 'MAYA_STUKACH' in k]; "
        "[cmds.loadPlugin('{plugin}', quiet=True) for _ in [0] if __import__('os').path.exists('{plugin}')]; "
        "import MAYA_STUKACH; MAYA_STUKACH.launch()"
    ).format(scripts=scripts_path, plugin=plugin_path)

    # Иконка: своя если установлена в prefs/icons/ или есть в дистрибутиве
    # (installer копирует её до этого шага, но подстраховываемся), иначе Maya.
    icon = (_SHELF_ICON_NAME
            if (os.path.exists(os.path.join(_ICONS_DIR, _SHELF_ICON_NAME))
                or os.path.exists(_SHELF_ICON_SRC))
            else "commandButton.png")

    cmds.shelfButton(
        parent=custom,
        label="STUKACH",
        annotation="STUKACH v%s — mesh validation (hot-reload)" % _VERSION,
        image=icon,
        image1=icon,
        command=cmd,
        sourceType="python",
    )
    return cmd


_GUARD_BEGIN = "# >>> STUKACH shelf guard >>>"
_GUARD_END = "# <<< STUKACH shelf guard <<<"

# Блок, вшиваемый в userSetup.py: при каждом старте Maya пересоздаёт кнопку
# STUKACH, если шельф её потерял (Maya переписывает shelf_Custom.mel при
# закрытии из памяти сессии). Повторная установка заменяет блок по маркерам,
# существующая кнопка не дублируется.
_GUARD_TEMPLATE = _GUARD_BEGIN + """
def _stukach_shelf_guard():
    import os
    import maya.cmds as cmds
    try:
        if not cmds.shelfLayout("Custom", exists=True):
            cmds.shelfLayout("Custom", parent="ShelfLayout")
        for btn in (cmds.shelfLayout("Custom", query=True, childArray=True) or []):
            if (cmds.shelfButton(btn, exists=True)
                    and cmds.shelfButton(btn, query=True, label=True) == "STUKACH"):
                return
        base = cmds.internalVar(userScriptDir=True).rstrip("/")
        icon = "stukach_shelf_logo.png"
        if not os.path.exists(os.path.join(os.path.dirname(base), "prefs", "icons", icon)):
            icon = "commandButton.png"
        cmd = %s
        cmds.shelfButton(parent="Custom", label="STUKACH",
                         annotation="STUKACH v__STUKACH_VERSION__ — mesh validation (hot-reload)",
                         image=icon, image1=icon, command=cmd, sourceType="python")
    except Exception:
        pass

try:
    import maya.utils
    maya.utils.executeDeferred(_stukach_shelf_guard)
except Exception:
    pass
""" + _GUARD_END


def _patch_user_setup(cmd, results):
    """Вшить shelf-guard в userSetup.py (замена блока по маркерам)."""
    us_path = os.path.join(_SCRIPTS_DIR, "userSetup.py")
    guard = _GUARD_TEMPLATE.replace("__STUKACH_VERSION__", _VERSION) % repr(cmd)
    try:
        if os.path.exists(us_path):
            with open(us_path, "r", encoding="utf-8") as f:
                src = f.read()
        else:
            src = ""
        start = src.find(_GUARD_BEGIN)
        if start != -1 and src.find(_GUARD_END, start) != -1:
            end = src.find(_GUARD_END, start)
            src = src[:start] + guard + src[end + len(_GUARD_END):]
        elif src:
            src = src.rstrip() + "\n\n\n" + guard
        else:
            src = guard + "\n"
        with open(us_path, "w", encoding="utf-8") as f:
            f.write(src)
        results.append("userSetup.py: shelf guard installed")
    except Exception as e:
        results.append("userSetup.py: FAILED — %s" % e)


def install():
    """Run the full installation."""
    results = []

    # 1. Copy Python package
    n = _copy_tree(_PYTHON_PACKAGE, _MAYA_SCRIPTS_DST)
    results.append("Python package: %d files -> %s" % (n, _MAYA_SCRIPTS_DST))

    # 1b. Copy the DCC-free validation core (vendored, NOT pip)
    _CORE_PACKAGE = os.path.join(_SRC_DIR, "stukach_core")
    if os.path.isdir(_CORE_PACKAGE):
        n = _copy_tree(_CORE_PACKAGE, os.path.join(_SCRIPTS_DIR, "stukach_core"))
        results.append("stukach_core: %d files -> %s" % (
            n, os.path.join(_SCRIPTS_DIR, "stukach_core")))

    # 2. Copy C++ plugin (с защитой от блокировки загруженного .mll)
    if os.path.exists(_CPP_PLUGIN):
        try:
            _install_plugin_safe(_CPP_PLUGIN, _CPP_PLUGIN_DST)
            # Перезагрузить плагин в текущем сеансе, чтобы STUKACH мог работать сразу
            try:
                cmds.loadPlugin(_CPP_PLUGIN_DST, quiet=True)
            except Exception:
                pass
            results.append("C++ plugin: -> %s" % _CPP_PLUGIN_DST)
        except Exception as e:
            results.append("C++ plugin: FAILED — %s" % e)
    else:
        results.append("C++ plugin: NOT FOUND at %s (build with CMake first)" % _CPP_PLUGIN)

    # 3. Install shelf icon (до добавления кнопки — чтобы та её нашла)
    if _install_icon():
        results.append("Shelf icon: -> %s" % os.path.join(_ICONS_DIR, _SHELF_ICON_NAME))
    else:
        results.append("Shelf icon: NOT FOUND at %s (button uses stock icon)" % _SHELF_ICON_SRC)

    # 4. Add shelf button
    cmd = _add_shelf_button()
    results.append("Shelf button: added to Custom shelf")

    # 4b. Patch userSetup.py — shelf guard (авто-рестарт кнопки при каждом старте Maya)
    _patch_user_setup(cmd, results)

    # 5. Install deps
    if _install_deps():
        results.append("Dependencies: numpy + scipy installed")
    else:
        results.append("Dependencies: pip failed (install manually: mayapy -m pip install numpy scipy)")

    # Report
    msg = ("STUKACH v%s installed!\n\n" % _VERSION) + "\n".join("  " + r for r in results)
    cmds.confirmDialog(title="STUKACH Installer", message=msg, button=["OK"])
    print("[STUKACH] " + msg.replace("\n", " | "))


# Auto-run when dragged into viewport
install()
