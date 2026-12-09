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

"""Translation of the strings that only Gramps Web API has.

Strings that Gramps itself has are translated with Gramps' own catalog,
through GrampsLocale. This catalog holds the rest, such as e-mails and the
pages the server renders itself.

Modules that use it bind ``_ = get_translation(locale).gettext`` locally and
do not also use Gramps' ``_``: scripts/update_translations.sh extracts every
``_()`` call of the modules that call get_translation.
"""

from __future__ import annotations

import gettext
from functools import lru_cache
from pathlib import Path

DOMAIN = "gramps-webapi"
LOCALE_DIR = Path(__file__).parent / "locale"


def get_translation(locale: str | None) -> gettext.NullTranslations:
    """Return the translation of the backend's own strings into a language.

    ``locale`` is a language code as used by Gramps, e.g. ``"de"`` or
    ``"pt_BR"``. Without one, or without a catalog for it, the strings stay
    in English, the language of the server's own Gramps locale.
    """
    if not locale:
        return gettext.NullTranslations()
    return _load_translation(locale)


def html_lang(translation: gettext.NullTranslations) -> str:
    """Return the HTML ``lang`` value for text from a translation."""
    # the loaded catalog's header, so a fallback such as "de_AT" to "de", or
    # to English without a catalog, names the language actually shown
    return translation.info().get("language", "en").replace("_", "-")


@lru_cache(maxsize=64)
def _load_translation(locale: str) -> gettext.NullTranslations:
    # gettext also tries the bare language, so "pt_BR" can use a "pt" catalog
    return gettext.translation(
        DOMAIN, localedir=LOCALE_DIR, languages=[locale], fallback=True
    )
