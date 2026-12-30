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

"""Tests for validating and applying custom name formats."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from gramps.gen.config import config
from gramps.gen.const import GRAMPS_LOCALE
from gramps.gen.display.name import NameDisplay
from gramps.gen.lib import Name, Person, Surname
from marshmallow import ValidationError

from gramps_webapi.api import name_format as name_format_module
from gramps_webapi.api.name_format import (
    format_name,
    get_name_displayer,
    validate_name_format,
)
from gramps_webapi.api.resources.util import get_person_name_profile_for_object
from gramps_webapi.const import NAME_FORMAT_CACHE_MAX_SIZE, NAME_FORMAT_MAX_LENGTH


def _name(first: str, surname: str) -> Name:
    """Return a name with a given name and one surname."""
    name = Name()
    name.set_first_name(first)
    if surname:
        surname_obj = Surname()
        surname_obj.set_surname(surname)
        name.add_surname(surname_obj)
    return name


@pytest.mark.parametrize("char", ["-", "/", "،"])
def test_new_characters_are_literal_text(char):
    """Each newly allowed character comes out of format_str unchanged."""
    name_format = f"%l{char}%f{char}"
    validate_name_format(name_format)
    formatted = NameDisplay().format_str(_name("John", "Doe"), name_format)
    assert formatted == f"Doe{char}John{char}"


@pytest.mark.parametrize(
    "name_format",
    [
        "%f %l %s",
        "%l, %f %s",
        '%f "%n" %l',
        "%f (%x) %M",
        "%l، %f %s",
        "%0m %1m %2m",
    ],
)
def test_valid_formats_are_accepted(name_format):
    """Built-in style formats pass validation."""
    validate_name_format(name_format)


@pytest.mark.parametrize(
    "name_format",
    [
        # a single quote can close a string literal in the generated code
        "'%f'",
        "%l,'' %f",
        "%l,'@'%f",
        "%l,'-'%f",
        "%l,'/'%f",
        # a backslash or letters outside codes stay forbidden
        "%l\\%f",
        "%f x %l",
        "!%l, %f",
        # a percent sign must start a known code
        "%l %",
        "%l %z",
    ],
)
def test_break_out_formats_are_rejected(name_format):
    """Formats that could change the generated code are rejected."""
    with pytest.raises(ValidationError):
        validate_name_format(name_format)


def test_length_limit():
    """Formats longer than the limit are rejected."""
    validate_name_format(" " * NAME_FORMAT_MAX_LENGTH)
    with pytest.raises(ValidationError):
        validate_name_format(" " * (NAME_FORMAT_MAX_LENGTH + 1))


def test_formats_that_do_not_compile_are_rejected():
    """A format that fails to compile or to run is rejected, not formatted."""
    # loosen the pattern so the compile and run checks are reached
    loose = re.compile(r"^[%a-zA-Z ,'@]*$")
    with patch.object(name_format_module, "_NAME_FORMAT_PATTERN", loose):
        # SyntaxError in the generated code: Gramps falls back to "errfn"
        with pytest.raises(ValidationError):
            validate_name_format(",'%f")
        # compiles, but the injected operator fails when the function runs
        with pytest.raises(ValidationError):
            validate_name_format("%l,'@'%f")


def test_compiled_format_cache_is_capped():
    """The compiled-format cache is cleared once it reaches its size limit."""
    cache = NameDisplay.format_funcs
    saved = dict(cache)
    try:
        cache.clear()
        for i in range(NAME_FORMAT_CACHE_MAX_SIZE):
            cache[f"dummy{i}"] = None
        validate_name_format("%f %l")
        assert list(cache) == ["%f %l"]
        # a format already in the cache does not clear it
        validate_name_format("%f %l")
        assert list(cache) == ["%f %l"]
    finally:
        cache.clear()
        cache.update(saved)


def _person_with_alternate_names() -> Person:
    """Return a person with three alternate names, the second one empty."""
    person = Person()
    person.set_primary_name(_name("Lewis", "Garner"))
    person.add_alternate_name(_name("Louis", "Garner"))
    person.add_alternate_name(Name())
    louie = _name("Louie", "Garner")
    louie.set_display_as(Name.FNLN)
    person.add_alternate_name(louie)
    return person


def test_alternate_names_display_is_aligned_by_index():
    """Alternate names keep their order, and an empty name gives ''."""
    db_handle = SimpleNamespace(name_formats=[])
    person = _person_with_alternate_names()
    profile = get_person_name_profile_for_object(db_handle, person)
    # without a format, each name's own display_as is respected
    assert profile["alternate_names_display"] == [
        "Garner, Louis",
        "",
        "Louie Garner",
    ]
    profile = get_person_name_profile_for_object(db_handle, person, name_format="%f-%l")
    assert profile["alternate_names_display"] == ["Louis-Garner", "", "Louie-Garner"]
    assert profile["name_display"] == "Lewis-Garner"


def _config_callback_count() -> int:
    """Return how many callbacks the global Gramps config holds."""
    return sum(
        len(callbacks)
        for settings in config.callbacks.values()
        for callbacks in settings.values()
    )


def test_profiles_and_validation_do_not_leak_name_displayers():
    """Repeated profiles and validations register no config callbacks."""
    db_handle = SimpleNamespace(name_formats=[])
    person = _person_with_alternate_names()
    get_person_name_profile_for_object(db_handle, person)
    validate_name_format("%f %l")
    before = _config_callback_count()
    for _ in range(50):
        get_person_name_profile_for_object(db_handle, person, name_format="%l, %f")
        validate_name_format("%f %l")
    assert _config_callback_count() == before


def test_name_displayers_are_shared_by_language_and_formats():
    """One displayer serves each language and set of tree name formats."""
    custom = [(-1, "Custom", "%f/%l", True)]
    displayer = get_name_displayer(GRAMPS_LOCALE, [])
    assert get_name_displayer(GRAMPS_LOCALE, []) is displayer
    custom_displayer = get_name_displayer(GRAMPS_LOCALE, custom)
    assert custom_displayer is not displayer
    assert get_name_displayer(GRAMPS_LOCALE, [list(custom[0])]) is custom_displayer
    # the tree's own formats are applied to its displayer only
    assert any(num == -1 for num, *_ in custom_displayer.get_name_format())
    assert not any(num == -1 for num, *_ in displayer.get_name_format())


def test_tree_name_format_replaces_the_default_only():
    """The tree's format is the default, and display_as is still respected."""
    custom = [(-1, "Custom", "%f/%l", True)]
    displayer = get_name_displayer(GRAMPS_LOCALE, custom, "%l-%f")
    assert get_name_displayer(GRAMPS_LOCALE, custom, "%l-%f") is displayer
    assert get_name_displayer(GRAMPS_LOCALE, custom) is not displayer
    name = _name("John", "Doe")
    assert format_name(name, name_displayer=displayer) == "Doe-John"
    name.set_display_as(-1)
    assert format_name(name, name_displayer=displayer) == "John/Doe"
    # no literal characters for an empty name
    assert format_name(Name(), name_displayer=displayer) == ""
