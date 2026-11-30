# SPDX-License-Identifier: GPL-3.0
# team10: two headless games battle over a real websocket (host + guest).
#
# The other PvP tests replace the network with a fake one. These start two
# processes (net_player.py) on a free local port, so they catch problems in
# the real join / register / relay / disconnect path. ~30 s each.
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
STAGGER_SECONDS = 5


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start(role: str, port: int, seconds: int, quit_turn: int = 0) -> subprocess.Popen[str]:
    args = [sys.executable, "-X", "utf8", "-m", "mods.team10.tests.net_player", role, str(port), str(seconds)]
    if quit_turn:
        args.append(str(quit_turn))
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.Popen(
        args, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8"
    )


def finish(proc: subprocess.Popen[str]) -> tuple[list[dict], str]:
    try:
        out, _ = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    lines = [json.loads(line[2:]) for line in out.splitlines() if line.startswith("@@")]
    return lines, out


def battle(host_quit: int = 0, guest_quit: int = 0) -> tuple[list[dict], list[dict], str]:
    port = free_port()
    host = start("host", port, 90, host_quit)
    # Every game recompiles the translations into ~/.tuxemon/cache at start;
    # two starting at once can collide on Windows (PermissionError).
    time.sleep(STAGGER_SECONDS)
    guest = start("guest", port, 90, guest_quit)
    guest_lines, guest_out = finish(guest)
    host_lines, host_out = finish(host)
    return host_lines, guest_lines, host_out + "\n" + guest_out


def last(lines: list[dict], key: str) -> dict:
    found = [line for line in lines if key in line]
    assert found, f"no {key!r} line"
    return found[-1]


@pytest.mark.slow
def test_two_games_find_each_other_and_finish_a_battle():
    host, guest, out = battle()
    assert "Traceback" not in out, out
    assert last(host, "players")["players"] == ["GUEST"]
    assert last(guest, "players")["players"] == ["HOST"]
    # each side is told once how to start a battle
    for lines in (host, guest):
        assert [line["message"] for line in lines if "message" in line].count("pvp_player_joined") == 1

    host_end, guest_end = last(host, "battle"), last(guest, "battle")
    assert host_end["battle"] and guest_end["battle"]
    # same HP on both screens after every step
    assert host_end["trail"] == guest_end["trail"]
    assert len(host_end["trail"]) > 1
    # one side won, the other lost
    texts = host_end["results"] + guest_end["results"]
    assert len(texts) == 2
    assert sum("이겼습니다" in t or "won" in t.lower() for t in texts) == 1
    # both players are back in the world with their own character on the map
    for end in (host_end, guest_end):
        assert end["on_map"], end
        assert end["top"][0] == "WorldState", end


@pytest.mark.slow
def test_guest_leaves_mid_battle_and_host_wins():
    host, guest, out = battle(guest_quit=1)
    assert "Traceback" not in out, out
    assert any(line.get("quit") for line in guest)
    alerts = [line["alert"] for line in host if "alert" in line]
    assert any("GUEST" in a and ("나갔습니다" in a or "left" in a) for a in alerts), alerts


@pytest.mark.slow
def test_host_leaves_mid_battle_and_guest_wins():
    host, guest, out = battle(host_quit=1)
    assert "Traceback" not in out, out
    assert any(line.get("quit") for line in host)
    alerts = [line["alert"] for line in guest if "alert" in line]
    assert any("HOST" in a and ("나갔습니다" in a or "left" in a) for a in alerts), alerts
