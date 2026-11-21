"""Compatibilidade entre o namespace público e o módulo histórico."""
from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("attendance_core.attendance_bridge")
_sys.modules[__name__] = _module
