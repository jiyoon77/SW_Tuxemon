# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
"""team10: the translation cache is rebuilt when the .po it came from changes."""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tuxemon.locale.locale import TranslatorManager, _source_hash_path


@pytest.fixture
def files(tmp_path):
    po = tmp_path / "game" / "base.po"
    po.parent.mkdir()
    po.write_text('msgid "pvp_menu"\nmsgstr "PvP"\n', encoding="utf-8")
    mo = tmp_path / "cache" / "base.mo"
    mo.parent.mkdir()
    return po, mo


def manager() -> TranslatorManager:
    return TranslatorManager.__new__(TranslatorManager)


def should_compile(po, mo, force=False) -> bool:
    return manager()._should_compile_translation(
        SimpleNamespace(path=po), mo, force
    )


def build(po, mo) -> None:
    mo.write_bytes(b"compiled")
    TranslatorManager._write_source_hash(po, mo)


def test_missing_cache_is_compiled(files):
    po, mo = files
    assert should_compile(po, mo)


def test_cache_from_an_older_game_without_hash_is_compiled(files):
    po, mo = files
    mo.write_bytes(b"compiled by an older version")
    assert should_compile(po, mo)


def test_cache_built_from_the_same_po_is_kept(files):
    po, mo = files
    build(po, mo)
    assert not should_compile(po, mo)


def test_changed_po_is_compiled_even_when_the_cache_is_newer(files):
    po, mo = files
    build(po, mo)
    po.write_text(
        'msgid "pvp_menu"\nmsgstr "PvP"\n\nmsgid "dialog_skip_hint"\nmsgstr "Esc"\n',
        encoding="utf-8",
    )
    # The cache was written after the .po (e.g. by another copy of the game).
    os.utime(po, (1_000_000_000, 1_000_000_000))
    assert should_compile(po, mo)


def test_forced_recompile(files):
    po, mo = files
    build(po, mo)
    assert should_compile(po, mo, force=True)


def test_compiling_records_the_po_hash(files, monkeypatch):
    po, mo = files
    tm = manager()
    tm.locale_finder = MagicMock()
    tm.locale_finder.search_locales.return_value = [
        SimpleNamespace(
            path=po, locale="ko_KR", category="LC_MESSAGES", domain="base"
        )
    ]
    tm.gettext_compiler = MagicMock()
    tm.gettext_compiler.get_mo_path.return_value = mo
    tm.gettext_compiler.compile_gettext.side_effect = lambda src, dst: (
        dst.write_bytes(b"mo")
    )

    tm.collect_and_compile_translations()
    tm.collect_and_compile_translations()

    assert tm.gettext_compiler.compile_gettext.call_count == 1
    assert _source_hash_path(mo).is_file()
