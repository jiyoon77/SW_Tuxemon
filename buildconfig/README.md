Scripts for building releases of Tuxemon go here.

WARNING!  The build scripts are designed to be run in a dedicated VM.
They will add and remove packages and could leave your OS in a bad
state.  You should not use them on your personal computer.  Use in a vm
or container.

## Windows (cx_Freeze + NSIS)

These are the steps `.github/workflows/installer_windows.yml` runs. They
only install Python packages, so they are fine on a personal computer.
Use a virtual environment that holds nothing else: cx_Freeze bundles what
it finds installed. From the project root, with Python 3.10 or newer:

    python -m pip install -e ".[mcp]"
    python -m pip install cx-freeze pyyaml
    copy buildconfig\setup_cx_freeze.py setup_cx_freeze.py
    copy buildconfig\build_config.yaml build_config.yaml
    python setup_cx_freeze.py build
    python buildconfig/check_frozen_build.py

The last command checks that every tuxemon module is in the build. Plugin
modules are found by scanning folders at run time, so the game starts even
when some are missing, but their effects and behaviors do nothing.

The game is written to `build\exe.win-amd64-3.x\`:

* `run_tuxemon.exe`: the game
* `tuxemon_assistant_server.exe`: the battle assistant's MCP server, started
  by the game when a question is asked
* `lib\`: the frozen packages, with `lib\mods` next to `lib\tuxemon`

The folder runs from any place and can be zipped as it is. To build
`tuxemon-installer.exe` from it, install NSIS and run
`buildconfig\build_installer.bat`.

The battle assistant (H during a battle) asks Gemini. It needs the
`TUXEMON_LLM_API_KEY` environment variable on the player's computer.
