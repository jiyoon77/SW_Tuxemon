# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
from __future__ import annotations

from pathlib import Path

from tuxemon.constants.asset_loader import fetch_asset, fetch_mod_asset_roots
from tuxemon.constants.paths import mods_folder
from tuxemon.database.data import ModData
from tuxemon.database.loader import ModelLoader
from tuxemon.database.registry import validator
from tuxemon.database.utils import load_config
from tuxemon.database.validator import Validator
from tuxemon.db import load_model_map
from tuxemon.locale.locale import T
from tuxemon.user_config import CONFIG


def anchor_mod_base_path(base_path: str) -> str:
    """
    Resolve the mod base path of db_config.yaml.

    The file gives it relative ("mods"). Anchor it to the folder that holds
    mods instead of the current working directory, so the game also starts
    from a shortcut or from the Windows build.
    """
    if Path(base_path).is_absolute():
        return base_path
    return str(mods_folder.parent / base_path)


def bootstrap_database() -> ModData:
    """
    Fully initialize the Tuxemon database layer.
    """
    T.initialize_translations()
    fetch_mod_asset_roots(CONFIG)
    config_path = fetch_asset(mods_folder.as_posix(), "db_config.yaml")
    config = load_config(config_path)
    config.mod_base_path = anchor_mod_base_path(config.mod_base_path)
    model_map = load_model_map(config.model_map)
    loader = ModelLoader(model_map)
    db = ModData(config, loader)
    validator.set(Validator(db))
    return db
