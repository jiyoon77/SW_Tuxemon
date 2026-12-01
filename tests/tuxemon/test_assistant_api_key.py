# SPDX-License-Identifier: GPL-3.0
"""team10: where the battle assistant finds the Gemini API key."""

import sys

import pytest

from tuxemon.combat import assistant_gemini
from tuxemon.combat.assistant_gemini import API_KEY_ENV, API_KEY_FILE


@pytest.fixture
def frozen_exe(tmp_path, monkeypatch):
    """Pretend to run as the packaged exe in tmp_path."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "run_tuxemon.exe"))
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    return tmp_path


def test_environment_wins_over_the_file(frozen_exe, monkeypatch):
    (frozen_exe / API_KEY_FILE).write_text("file-key", encoding="utf-8")
    monkeypatch.setenv(API_KEY_ENV, " env-key ")
    assert assistant_gemini.load_api_key() == "env-key"


def test_exe_reads_the_file_next_to_it(frozen_exe):
    # Notepad may save a BOM and a trailing newline.
    (frozen_exe / API_KEY_FILE).write_text("﻿file-key\r\n", encoding="utf-8")
    assert assistant_gemini.load_api_key() == "file-key"


def test_exe_without_key_file_has_no_key(frozen_exe):
    assert assistant_gemini.load_api_key() == ""


def test_source_run_ignores_key_files(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    (tmp_path / API_KEY_FILE).write_text("file-key", encoding="utf-8")
    assert assistant_gemini.load_api_key() == ""
