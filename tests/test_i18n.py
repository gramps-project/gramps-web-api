#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#

"""Tests for the translation of the backend's own strings."""

from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
from array import array
from contextlib import contextmanager
from gettext import GNUTranslations
from pathlib import Path
from unittest.mock import patch

import pytest

from gramps_webapi import i18n
from gramps_webapi.i18n import DOMAIN, get_translation, html_lang

REPO_ROOT = Path(__file__).resolve().parent.parent

GERMAN = {
    "Confirm your e-mail address": "Bestätige deine E-Mail-Adresse",
    "Reset your Gramps password": "Setze dein Gramps-Passwort zurück",
    "Reset password": "Passwort zurücksetzen",
    "Something went wrong. Please try again.": "Etwas ist schiefgelaufen.",
    "E-mail address confirmation": "Bestätigung der E-Mail-Adresse",
    "Welcome to Gramps Web": "Willkommen bei Gramps Web",
    "Set your password": "Lege dein Passwort fest",
    "This link has expired": "Dieser Link ist abgelaufen",
}


def write_mo(path: Path, messages: dict[str, str], language: str) -> None:
    """Write a gettext .mo file, so tests need no GNU gettext tools."""
    # the header declares UTF-8; without it gettext assumes ASCII
    header = f"Language: {language}\nContent-Type: text/plain; charset=UTF-8\n"
    catalog = {"": header, **messages}
    keys = sorted(catalog)
    ids = strs = b""
    offsets = []
    for key in keys:
        msgid, msgstr = key.encode(), catalog[key].encode()
        offsets.append((len(ids), len(msgid), len(strs), len(msgstr)))
        ids += msgid + b"\0"
        strs += msgstr + b"\0"
    # layout: header, table of msgids, table of msgstrs, msgids, msgstrs
    key_start = 7 * 4 + 16 * len(keys)
    value_start = key_start + len(ids)
    key_table, value_table = [], []
    for id_offset, id_len, str_offset, str_len in offsets:
        key_table += [id_len, id_offset + key_start]
        value_table += [str_len, str_offset + value_start]
    header = struct.pack(
        "Iiiiiii", 0x950412DE, 0, len(keys), 7 * 4, 7 * 4 + len(keys) * 8, 0, 0
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(
        header + array("i", key_table + value_table).tobytes() + ids + strs
    )


@contextmanager
def german_catalog_only():
    """Serve only the German catalog of GERMAN, in place of the shipped ones."""
    with tempfile.TemporaryDirectory() as locale_dir:
        write_mo(
            Path(locale_dir) / "de" / "LC_MESSAGES" / f"{DOMAIN}.mo", GERMAN, "de"
        )
        # loaded catalogs are cached by language, so start and end empty
        i18n._load_translation.cache_clear()
        try:
            with patch.object(i18n, "LOCALE_DIR", Path(locale_dir)):
                yield
        finally:
            i18n._load_translation.cache_clear()


@pytest.fixture
def german_catalog():
    with german_catalog_only():
        yield


@pytest.mark.usefixtures("german_catalog")
def test_get_translation():
    assert get_translation("de").gettext("Reset password") == "Passwort zurücksetzen"
    # a regional variant falls back to the bare language
    assert get_translation("de_AT").gettext("Reset password") == "Passwort zurücksetzen"
    # untranslated strings stay in English
    assert get_translation("de").gettext("Submit") == "Submit"


@pytest.mark.usefixtures("german_catalog")
@pytest.mark.parametrize("locale", [None, "", "fr", "en"])
def test_get_translation_english(locale):
    assert get_translation(locale).gettext("Reset password") == "Reset password"


SHIPPED_PO_FILES = sorted(
    (REPO_ROOT / "gramps_webapi" / "locale").glob(f"*/LC_MESSAGES/{DOMAIN}.po")
)


@pytest.mark.skipif(shutil.which("msgfmt") is None, reason="needs GNU gettext")
@pytest.mark.parametrize("po", SHIPPED_PO_FILES, ids=lambda p: p.parts[-3])
def test_shipped_catalog_compiled(po, tmp_path):
    """Each translation ships with a .mo file that matches its .po file."""
    compiled = tmp_path / "compiled.mo"
    subprocess.run(["msgfmt", "-o", str(compiled), str(po)], check=True)
    # compared by content, as .mo files differ between gettext versions
    with open(po.with_suffix(".mo"), "rb") as shipped, open(compiled, "rb") as fresh:
        assert GNUTranslations(shipped)._catalog == GNUTranslations(fresh)._catalog


def test_shipped_catalog_used():
    """The server finds the shipped catalogs, with no test catalog in place."""
    assert SHIPPED_PO_FILES
    assert get_translation("de").gettext("Reset password") != "Reset password"


@pytest.mark.parametrize(
    "locale, lang",
    [("pt_BR", "pt-BR"), ("de_AT", "de"), ("ko", "en"), (None, "en")],
)
def test_html_lang(locale, lang):
    """Pages name the language of the catalog used, after any fallback."""
    assert html_lang(get_translation(locale)) == lang


@pytest.mark.skipif(shutil.which("xgettext") is None, reason="needs GNU gettext")
def test_template_up_to_date():
    """The .pot file contains exactly the strings of the code."""
    result = subprocess.run(
        [str(REPO_ROOT / "scripts" / "update_translations.sh"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
