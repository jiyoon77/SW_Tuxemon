# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
import sys
from pathlib import Path

import pygame
import pytest
from _pytest.mark.structures import ParameterSet


@pytest.fixture(scope="module", autouse=True)
def pygame_init():
    pygame.init()
    pygame.display.set_mode((800, 600))
    yield
    pygame.quit()


@pytest.fixture
def mcp_server_processes(monkeypatch):
    pytest.importorskip("mcp")
    from mcp.client import stdio

    processes = []
    spawn = stdio._create_platform_compatible_process

    async def track_process(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(
        stdio, "_create_platform_compatible_process", track_process
    )
    return processes


@pytest.fixture(scope="module")
def battle_assets():
    from tuxemon.core.asset import init_assets
    from tuxemon.database.runtime import db
    from tuxemon.element import Element, ElementTypesHandler
    from tuxemon.shape import Shape
    from tuxemon.taste import Taste

    with pytest.MonkeyPatch.context() as patch:
        for table in (
            "element",
            "shape",
            "taste",
            "technique",
            "monster",
            "item",
            "status",
        ):
            patch.setitem(db.database, table, {})
            db.load(table)
        patch.setattr(Element, "_elements", {})
        patch.setattr(ElementTypesHandler, "_multiplier_cache", {})
        patch.setattr(Shape, "_shapes", {})
        patch.setattr(Taste, "_tastes", {})
        init_assets()
        yield


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Enhance test reports with better error messages."""
    outcome = yield
    rep = outcome.get_result()

    if rep.failed and call.when == "call":
        pass


def pytest_collection_modifyitems(items):
    """Checks every test for missing pytest.param IDs"""
    errors = set()

    for item in items:
        for marker in item.iter_markers(name="parametrize"):
            params = marker.args[1]
            for i, param in enumerate(params):
                if isinstance(param, ParameterSet):
                    if param.id is None:
                        file_info = f"{item.location[0]}:{item.location[1]}"
                        errors.add(f"  - {file_info}: Missing id at index {i}")
                else:
                    file_info = f"{item.location[0]}:{item.location[1]}"
                    errors.add(
                        f"  - {file_info}: Param at index {i} is not a ParameterSet"
                    )

    if errors:
        pytest.exit(
            "\n[ID CHECK FAILED]:\n" + "\n".join(sorted(errors)),
            returncode=1,
        )


TUXEMON_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TUXEMON_ROOT))
