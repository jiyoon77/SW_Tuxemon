#!/usr/bin/env python3
"""Check that a cx_Freeze build holds every tuxemon module and the mods.

Plugins (technique effects, event actions, behaviors, states) are found by
scanning folders at run time. A module that is missing from the build does
not stop the game from starting: the effect or behavior is silently gone.

Run from the project root after the build:
    python buildconfig/check_frozen_build.py
"""

import ast
import sys
from pathlib import Path


def mod_imports(mods_dir: Path) -> list[str]:
    """
    Modules imported by the Python files in the mods folder.

    The mods are copied as plain files (startup rules such as
    mods.team10.rules, mod states and commands), so cx_Freeze never sees
    their imports. A standard library module used only there would be
    missing from the build. Tests are not shipped code and are skipped.
    """
    names: set[str] = set()
    for path in sorted(mods_dir.rglob("*.py")):
        if "tests" in path.relative_to(mods_dir).parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names.add(node.module or "")
    return sorted(
        name
        for name in names
        if name
        and name != "__future__"
        and name.split(".")[0] not in ("mods", "tuxemon")
    )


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
