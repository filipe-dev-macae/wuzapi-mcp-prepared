import importlib

import pytest


MODULES = (
    "attendance_bridge",
    "attendance_media",
    "backup",
    "bridge",
    "cli_runner",
    "client",
    "connector",
    "local_carousel",
    "media_worker",
    "result",
)


@pytest.mark.parametrize("module_name", MODULES)
def test_public_namespace_is_the_same_module_as_legacy(module_name):
    legacy = importlib.import_module(f"attendance_core.{module_name}")
    public = importlib.import_module(f"wuzapi_attendance.{module_name}")

    assert public is legacy
