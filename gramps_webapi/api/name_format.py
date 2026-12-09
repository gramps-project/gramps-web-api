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

"""Validation and use of custom name format strings."""

import re
from typing import Optional

from gramps.gen.display.name import NameDisplay
from gramps.gen.display.name import displayer as default_name_displayer
from gramps.gen.lib import Name, Person, Surname
from marshmallow import ValidationError

from ..const import (
    NAME_FORMAT_CACHE_MAX_SIZE,
    NAME_FORMAT_MAX_LENGTH,
    NAME_FORMAT_REGEXP,
)

_NAME_FORMAT_PATTERN = re.compile(NAME_FORMAT_REGEXP)


def _sample_name() -> Name:
    """Return a name with every part that a format string can refer to."""
    name = Name()
    name.set_first_name("Given")
    name.set_title("Title")
    name.set_suffix("Suffix")
    name.set_call_name("Call")
    name.set_nick_name("Nick")
    name.set_family_nick_name("Famnick")
    surname = Surname()
    surname.set_prefix("Prefix")
    surname.set_surname("Surname")
    surname.set_connector("Connector")
    name.add_surname(surname)
    return name


def validate_name_format(name_format: str) -> None:
    """Raise a ValidationError if a name format string is not allowed."""
    if len(name_format) > NAME_FORMAT_MAX_LENGTH:
        raise ValidationError(
            f"Name format must be at most {NAME_FORMAT_MAX_LENGTH} characters."
        )
    if not _NAME_FORMAT_PATTERN.match(name_format):
        raise ValidationError("Name format contains characters that are not allowed.")
    cache = NameDisplay.format_funcs
    if name_format not in cache and len(cache) >= NAME_FORMAT_CACHE_MAX_SIZE:
        # Gramps rebuilds cached functions on demand, so clearing is safe
        cache.clear()
    # Gramps logs a SyntaxError and falls back to a function named "errfn",
    # which returns an error text instead of a name; catch both outcomes here
    try:
        NameDisplay().format_str(_sample_name(), name_format)
    except Exception as exc:
        raise ValidationError("Name format is not valid.") from exc
    if getattr(cache.get(name_format), "__name__", "") == "errfn":
        raise ValidationError("Name format is not valid.")


def _has_text(name: Name) -> bool:
    """Return whether any part of a name that a format can show is filled."""
    return any(
        [name.first_name, name.title, name.suffix, name.call, name.nick, name.famnick]
    ) or any(
        surname.surname or surname.prefix or surname.connector
        for surname in name.surname_list
    )


def format_name(
    name: Name,
    name_format: Optional[str] = None,
    name_displayer: NameDisplay = default_name_displayer,
) -> str:
    """Format a name with a format string, or with the name's own display."""
    if name_format:
        # Gramps keeps literal characters such as "-" for an empty name
        if not _has_text(name):
            return ""
        return name_displayer.format_str(name, name_format)
    return name_displayer.display_name(name)


def format_person_name(
    person: Person,
    name_format: Optional[str] = None,
    name_displayer: NameDisplay = default_name_displayer,
) -> str:
    """Format a person's primary name, as `NameDisplay.display` does by default."""
    if name_format:
        return format_name(person.get_primary_name(), name_format, name_displayer)
    return name_displayer.display(person)
