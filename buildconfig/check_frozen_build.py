#!/usr/bin/env python3
"""Check that a cx_Freeze build holds every tuxemon module and the mods.

Plugins (technique effects, event actions, behaviors, states) are found by
scanning folders at run time. A module that is missing from the build does
not stop the game from starting: the effect or behavior is silently gone.

Run from the project root after the build:
    python buildconfig/check_frozen_build.py
"""

import sys
from pathlib import Path


def missing_modules(root: Path, lib: Path) -> list[Path]:
    """Source modules under tuxemon/ that have no compiled file in lib/."""
    return [
        source.relative_to(root)
        for source in sorted((root / "tuxemon").rglob("*.py"))
        if not (lib / source.relative_to(root).with_suffix(".pyc")).is_file()
    ]


def main() -> int:
    root = Path.cwd()
    builds = sorted((root / "build").glob("exe.*"))
    if not builds:
        print("No cx_Freeze build found under build/exe.*")
        return 1

    lib = builds[0] / "lib"
    problems = [str(path) for path in missing_modules(root, lib)]
    if not (lib / "mods" / "tuxemon" / "mod.yaml").is_file():
        problems.append("lib/mods/tuxemon/mod.yaml")
    # The executable and python3x.dll load the Visual C++ runtime first.
    if builds[0].name.startswith("exe.win") and not any(
        builds[0].rglob("vcruntime140.dll")
    ):
        problems.append("vcruntime140.dll (Visual C++ runtime)")

    for problem in problems:
        print(f"missing from the build: {problem}")
    print(f"{builds[0].name}: {len(problems)} file(s) missing")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
