# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
"""Behaviour the frozen Windows build (cx_Freeze) depends on."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

from tuxemon import log
from tuxemon.combat import assistant_client
from tuxemon.constants.paths import LIBDIR, mods_folder
from tuxemon.database.bootstrap import anchor_mod_base_path
from tuxemon.database.yaml_utils import load_yaml
from tuxemon.state.loader import module_names


def test_mods_folder_is_next_to_the_package():
    assert mods_folder == (LIBDIR.parent / "mods").resolve()


def test_relative_mod_base_path_ignores_working_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    assert Path(anchor_mod_base_path("mods")) == mods_folder


def test_absolute_mod_base_path_is_kept(tmp_path):
    assert anchor_mod_base_path(str(tmp_path)) == str(tmp_path)


def test_module_names_include_compiled_modules(tmp_path):
    names = (
        "world.pyc",
        "combat.py",
        "start.py",
        "start.pyc",
        "__init__.pyc",
        "notes.txt",
    )
    for name in names:
        (tmp_path / name).touch()
    (tmp_path / "__pycache__").mkdir()

    assert module_names(tmp_path, skip="__init__") == [
        "combat",
        "start",
        "world",
    ]


def test_source_checkout_starts_server_with_python(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)

    assert assistant_client._server_command() == (
        sys.executable,
        ["-m", "tuxemon.combat.assistant_server"],
    )


def test_frozen_build_starts_server_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "run_tuxemon.exe"))

    command, args = assistant_client._server_command()

    assert Path(command) == tmp_path / "tuxemon_assistant_server.exe"
    assert args == []


def test_build_config_builds_the_server_executable():
    config = load_yaml(LIBDIR.parent / "buildconfig" / "build_config.yaml")
    extras = {
        extra["target_name"]: extra["script"]
        for extra in config["extra_executables"]
    }

    script = extras[assistant_client._FROZEN_SERVER_NAME]
    assert (LIBDIR.parent / script).is_file()


def test_frozen_build_does_not_run_git(monkeypatch):
    check_output = Mock(side_effect=AssertionError("git was started"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(log.subprocess, "check_output", check_output)

    assert log.get_git_hash() == "N/A"
    check_output.assert_not_called()


def load_build_check():
    path = LIBDIR.parent / "buildconfig" / "check_frozen_build.py"
    spec = importlib.util.spec_from_file_location("check_frozen_build", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_check_reports_modules_missing_from_the_build(tmp_path):
    effects = tmp_path / "tuxemon" / "core" / "effects"
    effects.mkdir(parents=True)
    (tmp_path / "tuxemon" / "main.py").touch()
    (effects / "damage.py").touch()
    lib = tmp_path / "lib"
    (lib / "tuxemon").mkdir(parents=True)
    (lib / "tuxemon" / "main.pyc").touch()

    missing = load_build_check().missing_modules(tmp_path, lib)

    assert missing == [Path("tuxemon") / "core" / "effects" / "damage.py"]


def test_mod_imports_lists_modules_only_the_mods_use(tmp_path):
    rules = tmp_path / "team10" / "rules.py"
    rules.parent.mkdir()
    rules.write_text(
        "from __future__ import annotations\n"
        "import uuid, code\n"
        "from collections.abc import Callable\n"
        "from tuxemon.session import Session\n"
        "from mods.team10.pvp import handlers\n"
        "from .states import pvp_lobby\n",
        encoding="utf-8",
    )
    test = tmp_path / "team10" / "tests" / "test_pvp.py"
    test.parent.mkdir()
    test.write_text("import pytest\n", encoding="utf-8")

    names = load_build_check().mod_imports(tmp_path)

    assert names == ["code", "collections.abc", "uuid"]
