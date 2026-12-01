#!/usr/bin/python
"""
Build the Windows binary package using cx_Freeze (Python 3.10+).

Do NOT run from a virtual environment.
"""

import logging
import os
import sys
from pathlib import Path

from cx_Freeze import Executable, setup

from tuxemon.database.yaml_utils import load_yaml

# Ensure tuxemon package is discoverable when run from buildconfig/
BASE_DIR = Path(__file__).resolve().parent
sys.path.append(str(BASE_DIR))

logger = logging.getLogger(__name__)

# Prevent SDL from opening a window during build
os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["SDL_AUDIODRIVER"] = "disk"


def load_config(config_file: str = "build_config.yaml"):
    config_path = BASE_DIR / config_file
    try:
        return load_yaml(config_path)
    except FileNotFoundError:
        logger.error(f"Configuration file not found: {config_path}")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Error loading configuration: {e}")
        sys.exit(1)


def all_modules(package_dir: Path) -> list[str]:
    """
    Name every module below a package folder.

    cx_Freeze only walks folders that have an __init__.py. Several tuxemon
    folders have none (core, event/behaviors, ...) and the modules in them
    are loaded as plugins at run time, so no import leads to them either.
    Without this list the technique effects, core conditions and event
    behaviors are left out of the build.
    """
    names = []
    for path in sorted(package_dir.rglob("*.py")):
        parts = path.relative_to(package_dir.parent).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names.append(".".join(parts))
    return names


if __name__ == "__main__":
    import tuxemon

    # Run from the project root (the script is copied there to build).
    ROOT = Path.cwd()
    sys.path.insert(0, str(ROOT / "buildconfig"))
    from check_frozen_build import mod_imports

    config = load_config()

    build_exe_options = {
        "packages": config["packages"],
        "excludes": config["excludes"],
        "includes": config["includes"]
        + all_modules(Path(tuxemon.__file__).resolve().parent)
        + mod_imports(ROOT / "mods"),
        "include_files": config["include_files"],
        # python312.dll and the executable need vcruntime140.dll. Ship it,
        # or the game does not start on a computer without the Visual C++
        # runtime installed.
        "include_msvcr": True,
    }

    executables = [
        Executable(
            config["executable"],  # run_tuxemon.py
            base=config["base"],
            icon=config["icon"],
            # No target_name → cx_Freeze outputs run_tuxemon.exe
        )
    ]
    # Helper programs the game starts as separate processes
    for extra in config.get("extra_executables", []):
        executables.append(
            Executable(
                extra["script"],
                base=extra.get("base", "console"),
                target_name=extra["target_name"],
                icon=config["icon"],
            )
        )

    setup(
        name=config["name"],
        version=config["version"],
        description=config["description"],
        options={"build_exe": build_exe_options},
        executables=executables,
    )

    logger.info("Build completed successfully.")
