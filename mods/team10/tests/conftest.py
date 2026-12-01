# SPDX-License-Identifier: GPL-3.0
# team10: shared fixtures. Everything runs without a window.
from __future__ import annotations

import os

import pytest

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")


@pytest.fixture(scope="session")
def client():
    """
    One HeadlessClient for all team10 tests (each client starts a server on
    port 40081, so a second one would fail to bind).
    """
    import pygame

    from tuxemon.headless_client import HeadlessClient
    from tuxemon.prepare import headless_init
    from tuxemon.session import local_session
    from tuxemon.user_config import CONFIG

    c = HeadlessClient(CONFIG.copy(), headless_init())
    local_session.set_client(c)
    if pygame.display.get_surface() is None:
        pygame.display.set_mode((1, 1))  # Item.create converts its icon (dummy driver: no window)
    return c
