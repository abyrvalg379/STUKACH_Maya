# -*- coding: utf-8 -*-
"""
STUKACH for Maya — Pipeline asset validation system.

Usage (Maya Script Editor or shelf button):
    import MAYA_STUKACH
    MAYA_STUKACH.launch()
"""
__version__ = "1.3.0"
__author__  = "Maksim Kovalev"

from .ui import launch, close

__all__ = ["launch", "close"]
