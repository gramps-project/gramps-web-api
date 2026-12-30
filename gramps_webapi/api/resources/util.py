#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2025 David Straub
# Copyright (C) 2020      Christopher Horn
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

"""Gramps utility functions."""

from __future__ import annotations

import copy
import gzip
import logging
import os
import re
from functools import lru_cache
from hashlib import sha256
from http import HTTPStatus
from typing import Any, Callable, Literal, Optional, TypeAlias, TypeVar, Union, cast

import gramps
import gramps.gen.lib
import gramps_gedcom7
import jsonschema
from celery import Task
from flask import Response, current_app, request
from gramps.gen.config import config
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.db import KEY_TO_CLASS_MAP, DbTxn
from gramps.gen.db.base import DbReadBase, DbWriteBase
from gramps.gen.db.dbconst import TXNADD, TXNDEL, TXNUPD
from gramps.gen.db.utils import make_database
from gramps.gen.display.place import PlaceDisplay
from gramps.gen.errors import HandleError
from gramps.gen.lib import (
    Citation,
    Date,
    Event,
    EventRoleType,
    Family,
    Media,
    Person,
    Place,
    PlaceType,
    Repository,
    Source,
    Span,
)

# from gramps.gen.lib.serialize import to_json
from gramps.gen.lib.json_utils import object_to_dict, object_to_string, remove_object
from gramps.gen.lib.primaryobj import BasicPrimaryObject as GrampsObject
from gramps.gen.plug import BasePluginManager
from gramps.gen.relationship import get_relationship_calculator
from gramps.gen.soundex import soundex
from gramps.gen.types import FamilyHandle, PersonHandle
from gramps.gen.utils.db import (
    get_birth_or_fallback,
    get_death_or_fallback,
    get_divorce_or_fallback,
    get_marriage_or_fallback,
)
from gramps.gen.utils.grampslocale import GrampsLocale
from gramps.gen.utils.id import create_id
from gramps.gen.utils.location import get_location_list
from gramps.gen.utils.place import conv_lat_lon

from ...const import DISABLED_IMPORTERS, SEX_FEMALE, SEX_MALE, SEX_OTHER, SEX_UNKNOWN
from ...future_gramps.relationship_path import (
    FamilyLinkGraph,
    LinkType,
    _label,
    _parse_blood,
)
from ...types import FilenameOrPath, Handle, TransactionJson
from ..media import get_media_handler
from ..name_format import format_name, format_person_name, get_tree_name_displayer
from ..util import (
    ImportUser,
    UserTaskProgress,
    abort_with_message,
    get_db_handle,
    get_tree_from_jwt,
)
from .db_backend import SINGLE_TREE_DBAPI_CLASS_NAMES

pd = PlaceDisplay()
_ = glocale.translation.gettext
_LOG = logging.getLogger(__name__)


def get_object_or_none(
    db_handle: DbReadBase, class_name: str, handle: Optional[str]
) -> Optional[GrampsObject]:
    """Get an object by handle, or None if it is missing or not available.

    Databases raise `HandleError` for missing objects, while proxies and
    `RestrictedDb` return None for objects they hide.
    """
    if not handle:
        return None
    try:
        return db_handle.method("get_%s_from_handle", class_name)(handle)
    except HandleError:
        return None


PersonOrFamily = TypeVar("PersonOrFamily", Person, Family)


def get_fallback_event(
    get_event: Callable[[DbReadBase, PersonOrFamily], Optional[Event]],
    db_handle: DbReadBase,
    obj: PersonOrFamily,
) -> Optional[Event]:
    """Call one of Gramps' `get_*_or_fallback` functions.

    Return None instead of raising `HandleError` for a broken event reference.
    """
    try:
        return get_event(db_handle, obj)
    except HandleError:
        return None


def get_person_by_handle(db_handle: DbReadBase, handle: Handle) -> Union[Person, dict]:
    """Safe get person by handle."""
    try:
        person = db_handle.get_person_from_handle(handle)
        if person is None:
            return {}
        return person
    except HandleError:
        return {}


def get_place_by_handle(db_handle: DbReadBase, handle: Handle) -> Union[Place, dict]:
    """Safe get place by handle."""
    try:
        place = db_handle.get_place_from_handle(handle)
        if place is None:
            return {}
        return place
    except HandleError:
        return {}


def get_family_by_handle(
    db_handle: DbReadBase, handle: Handle, args: Optional[dict] = None
) -> Union[Family, dict]:
    """Get a family and optional extended attributes."""
    try:
        obj = db_handle.get_family_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    args = args or {}
    if "extend" in args:
        obj.extended = get_extended_attributes(db_handle, obj, args)
        if "all" in args["extend"] or "father" in args["extend"]:
            obj.extended["father"] = get_person_by_handle(db_handle, obj.father_handle)
        if "all" in args["extend"] or "mother" in args["extend"]:
            obj.extended["mother"] = get_person_by_handle(db_handle, obj.mother_handle)
    return obj


def get_source_by_handle(
    db_handle: DbReadBase, handle: Handle, args: Optional[dict] = None
) -> Union[Source, dict]:
    """Get a source and optional extended attributes."""
    try:
        obj = db_handle.get_source_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    args = args or {}
    if "extend" in args:
        obj.extended = get_extended_attributes(db_handle, obj, args)
    return obj


def get_sex_profile(person: Person) -> str:
    """Get character substitution for enumerated sex."""
    if person.gender == person.MALE:
        return SEX_MALE
    if person.gender == person.FEMALE:
        return SEX_FEMALE
    if person.gender == person.OTHER:
        return SEX_OTHER
    return SEX_UNKNOWN


def get_family_name_localized(
    family: Family,
    db_handle: DbReadBase,
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
) -> str:
    """
    Get a localized family name for display.

    This is a locale-aware version of gramps.gen.utils.db.family_name()
    that properly translates the "and" connector based on the requested locale.

    Args:
        family: The Family object
        db_handle: Database handle
        locale: The locale to use for translation (default: server locale)
        name_format: Optional Gramps name format string for the spouses' names

    Returns:
        A formatted family name string with proper locale translation
    """
    father = None
    father_handle = family.get_father_handle()
    if father_handle:
        father = get_person_by_handle(db_handle, father_handle) or None

    mother = None
    mother_handle = family.get_mother_handle()
    if mother_handle:
        mother = get_person_by_handle(db_handle, mother_handle) or None

    name_displayer = get_tree_name_displayer(db_handle, locale)
    if father and mother:
        fname = format_person_name(father, name_format, name_displayer)
        mname = format_person_name(mother, name_format, name_displayer)
        # Use the provided locale for translation instead of server default
        return locale.translation.gettext("%(father)s and %(mother)s") % {
            "father": fname,
            "mother": mname,
        }
    if father:
        return format_person_name(father, name_format, name_displayer)
    if mother:
        return format_person_name(mother, name_format, name_displayer)
    return locale.translation.gettext("unknown")


def get_participant_from_event_localized(
    db_handle: DbReadBase,
    event_handle: Handle,
    locale: GrampsLocale = glocale,
    all_: bool = False,
    name_format: Optional[str] = None,
) -> str:
    """
    Get the participant name(s) from an event with proper locale translation.

    This is a locale-aware version of gramps.gen.utils.db.get_participant_from_event()
    that properly translates family names based on the requested locale.

    Args:
        db_handle: Database handle
        event_handle: Handle of the event
        locale: The locale to use for translation (default: server locale)
        all_: If True, return all participants; if False, add ellipsis for multiple
        name_format: Optional Gramps name format string for participant names

    Returns:
        A formatted string of participant name(s)
    """
    name_displayer = get_tree_name_displayer(db_handle, locale)
    participant = ""
    ellipses = False
    result_list = list(
        db_handle.find_backlink_handles(
            event_handle, include_classes=["Person", "Family"]
        )
    )

    # obtain handles without duplicates
    people = set([x[1] for x in result_list if x[0] == "Person"])
    families = set([x[1] for x in result_list if x[0] == "Family"])

    for person_handle in people:
        try:
            person = db_handle.get_person_from_handle(person_handle)
        except HandleError:
            continue
        if not person:
            continue
        for event_ref in person.get_event_ref_list():
            if event_handle == event_ref.ref and event_ref.get_role().is_primary():
                if participant:
                    if all_:
                        name = format_person_name(person, name_format, name_displayer)
                        participant += f", {name}"
                    else:
                        ellipses = True
                else:
                    participant = format_person_name(
                        person, name_format, name_displayer
                    )
                break
        if ellipses:
            break

    if ellipses:
        return locale.translation.gettext("%s, ...") % participant

    for family_handle in families:
        try:
            family = db_handle.get_family_from_handle(family_handle)
        except HandleError:
            continue
        if not family:
            continue
        for event_ref in family.get_event_ref_list():
            if event_handle == event_ref.ref and event_ref.get_role().is_family():
                if participant:
                    if all_:
                        family_name = get_family_name_localized(
                            family, db_handle, locale, name_format=name_format
                        )
                        participant += f", {family_name}"
                    else:
                        ellipses = True
                else:
                    participant = get_family_name_localized(
                        family, db_handle, locale, name_format=name_format
                    )
                break
        if ellipses:
            break

    if ellipses:
        return locale.translation.gettext("%s, ...") % participant
    return participant


def preload_event_backlinks(
    db_handle: DbReadBase,
) -> Optional[dict[Handle, list[tuple[str, Handle]]]]:
    """Bulk-load every Event's Person/Family (obj_class, obj_handle)
    backlinks in one query, for get_event_participants_for_handle() to
    consult via `backlink_index` instead of calling find_backlink_handles()
    once per event -- see that function's docstring, and
    search/indexer.py's reindex_full(), the intended caller (many events,
    each needing its own participant list, in one pass).

    Filtered to obj_class Person/Family at the SQL level: those are the
    only classes get_event_participants_for_handle() ever consults (only
    Person and Family carry an EventRef), so anything else referencing an
    Event -- there isn't any today, but nothing enforces that -- would
    otherwise inflate the in-memory index for rows no caller reads.

    Reaches into db_handle.dbapi directly rather than going through
    find_backlink_handles() event by event, so only DBAPI-backed
    backends (sqlite, postgresql, sharedpostgresql -- anything sharing
    the reference table's (obj_handle, obj_class, ref_handle, ref_class)
    shape) support this. Returns None for anything else (no `dbapi`
    attribute), so callers must fall back to the per-event query path on
    a None result.

    Tree scoping: a `.dbapi.treeid` (SharedPostgreSQL) scopes the query
    explicitly. Its absence is only trusted to mean "no tree scoping
    needed" for the known single-tree-per-database backends in
    `db_backend.SINGLE_TREE_DBAPI_CLASS_NAMES` (SQLite, the single-user
    PostgreSQL addon; shared with object_query.py's `_resolve_treeid()`,
    which faces the identical hazard for its own raw SQL against
    `.dbapi`) -- anything else falls back to `None` (the safe, per-event
    path) rather than guessing, since guessing wrong here means silently
    mixing another tenant's event participants into this tree's index,
    not just an error.
    """
    dbapi = getattr(db_handle, "dbapi", None)
    if dbapi is None:
        return None
    treeid = getattr(dbapi, "treeid", None)
    if treeid is None and type(db_handle).__name__ not in SINGLE_TREE_DBAPI_CLASS_NAMES:
        return None
    # obj_class filter matches find_backlink_handles(include_classes=[...])'s
    # scope in get_event_participants_for_handle(): only Person/Family carry
    # an EventRef, so only those obj_class rows are ever consulted. A
    # literal IN-list (not a bound param) since the values are fixed, not
    # user input -- keeps the param list identical to an unfiltered query.
    sql = (
        "SELECT ref_handle, obj_class, obj_handle FROM reference "
        "WHERE ref_class = ? AND obj_class IN ('Person', 'Family')"
    )
    params: list = ["Event"]
    if treeid is not None:
        sql += " AND treeid = ?"
        params.append(treeid)
    index: dict[Handle, list[tuple[str, Handle]]] = {}
    with dbapi.cursor() as cur:
        cur.execute(sql, params)
        while True:
            rows = cur.fetchmany()
            if not rows:
                break
            for ref_handle, obj_class, obj_handle in rows:
                index.setdefault(ref_handle, []).append((obj_class, obj_handle))
    return index


def get_event_participants_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    locale: GrampsLocale = glocale,
    backlink_index: Optional[dict[Handle, list[tuple[str, Handle]]]] = None,
) -> dict[Literal["people", "families"], list[tuple[EventRoleType, Person | Family]]]:
    """Get event participants given a handle.

    `backlink_index`, if given (see preload_event_backlinks()), is
    consulted instead of calling db_handle.find_backlink_handles() --
    useful for a caller that looks up participants for many events in
    one pass (e.g. a full search reindex), where querying per event
    would otherwise mean one query per event in the tree.
    """
    result: dict[
        Literal["people", "families"], list[tuple[EventRoleType, Person | Family]]
    ] = {
        "people": [],
        "families": [],
    }
    seen = set()  # to avoid duplicates
    backrefs = (
        backlink_index.get(handle, [])
        if backlink_index is not None
        else db_handle.find_backlink_handles(
            handle, include_classes=["Person", "Family"]
        )
    )
    for class_name, backref_handle in backrefs:
        if backref_handle in seen:
            continue
        seen.add(backref_handle)
        if class_name == "Person":
            try:
                person = db_handle.get_person_from_handle(backref_handle)
            except HandleError:
                continue
            if not person:
                continue
            for event_ref in person.get_event_ref_list():
                if handle == event_ref.ref:
                    result["people"].append(
                        (
                            event_ref.get_role(),
                            person,
                        )
                    )
        elif class_name == "Family":
            try:
                family = db_handle.get_family_from_handle(backref_handle)
            except HandleError:
                continue
            if not family:
                continue
            for event_ref in family.get_event_ref_list():
                if handle == event_ref.ref:
                    result["families"].append(
                        (
                            event_ref.get_role(),
                            family,
                        )
                    )
    return result


def get_event_participants_profile_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
) -> dict:
    """Get event participants given a handle."""
    event_participants = get_event_participants_for_handle(
        db_handle=db_handle,
        handle=handle,
        locale=locale,
    )
    result: dict[str, list[dict[str, Any]]] = {"people": [], "families": []}

    for role, person in event_participants["people"]:
        person_profile = get_person_profile_for_object(
            db_handle,
            cast(Person, person),
            args=[],
            locale=locale,
            name_format=name_format,
        )
        role_str = locale.translation.sgettext(role.xml_str())
        result["people"].append({"role": role_str, "person": person_profile})
    for role, family in event_participants["families"]:
        person_profile = get_family_profile_for_object(
            db_handle,
            cast(Family, family),
            args=[],
            locale=locale,
            name_format=name_format,
        )
        role_str = locale.translation.sgettext(role.xml_str())
        result["families"].append({"role": role_str, "family": person_profile})
    return result


def get_event_summary_from_object(
    db_handle: DbReadBase,
    event: Event,
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
):
    """Get a summary of an Event."""
    handle = event.get_handle()
    try:
        participant = get_participant_from_event_localized(
            db_handle, handle, locale, name_format=name_format
        )
    except HandleError:
        # Bad handle in database - return event type only
        participant = ""
    event_type = locale.translation.sgettext(event.type.xml_str())
    if not participant:
        return event_type
    return f"{event_type} - {participant}"


def display_date(date: Optional[Date], locale: GrampsLocale = glocale) -> str:
    """Format a date, tolerating one that Gramps cannot display.

    A date whose `dateval` is too short for its `modifier` makes the date
    displayer raise IndexError (see `_validate_date`). Such dates are rejected
    on the way in, but a tree may still hold ones written before that check
    existed, and one of them must not take down a whole profile response or a
    search index update.
    """
    if date is None:
        # `probably_alive_range` returns None for a date it cannot infer, and
        # the date displayer has no answer for that either.
        return ""
    try:
        return locale.date_displayer.display(date)
    except IndexError:
        # every way a malformed date breaks the displayer surfaces as an
        # IndexError -- it indexes tuples by modifier, quality and calendar,
        # and slices `dateval` for the stop half of a range. Anything else is
        # a real bug and has to propagate rather than turn into a blank date.
        #
        # log the shape of the date but never its values: the log must not
        # retain family tree data.
        _LOG.warning(
            "Cannot display date with modifier %s and %s value(s)",
            date.modifier,
            len(date.dateval),
        )
        return date.text or ""


def get_event_profile_for_object(
    db_handle: DbReadBase,
    event: Event,
    args: list[str],
    base_event: Union[Event, None] = None,
    label: str = "span",
    locale: GrampsLocale = glocale,
    role: Optional[str] = None,
    name_format: Optional[str] = None,
    precision: int = 3,
) -> dict:
    """Get event profile given an Event."""
    result = {
        "type": locale.translation.sgettext(event.type.xml_str()),
        "date": display_date(event.date, locale),
        "place": pd.display_event(db_handle, event),
        "place_name": get_place_name_for_event(db_handle, event),
        "summary": get_event_summary_from_object(
            db_handle, event, locale=locale, name_format=name_format
        ),
    }
    if role is not None:
        result["role"] = role
    if "all" in args or "participants" in args:
        result["participants"] = get_event_participants_profile_for_handle(
            db_handle,
            event.handle,
            locale=locale,
            name_format=name_format,
        )
    if "all" in args or "ratings" in args:
        count, confidence = get_rating(db_handle, event)
        result["citations"] = count
        result["confidence"] = confidence
    if base_event is not None:
        result[label] = (
            Span(base_event.date, event.date)
            .format(precision=precision, dlocale=locale)
            .strip("()")
        )
    return result


def get_place_name_for_event(db_handle: DbReadBase, event: Event) -> str:
    """Get the name a place had at the date of an event."""
    place_handle = event.get_place_handle()
    if not place_handle:
        return ""
    try:
        place: Place = db_handle.get_place_from_handle(place_handle)
    except HandleError:
        return ""
    if not place:
        return ""
    # as in Gramps' place display, the first entry is the place itself,
    # named as it was at the event's date
    return get_location_list(db_handle, place, event.get_date_object())[0][0]


def get_event_profile_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    args: list,
    base_event: Union[Event, None] = None,
    label: str = "span",
    locale: GrampsLocale = glocale,
    role: Optional[str] = None,
    name_format: Optional[str] = None,
    precision: int = 3,
) -> dict:
    """Get event profile given a handle."""
    try:
        obj = db_handle.get_event_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    return get_event_profile_for_object(
        db_handle,
        obj,
        args=args,
        base_event=base_event,
        label=label,
        locale=locale,
        role=role,
        name_format=name_format,
        precision=precision,
    )


def get_birth_profile(
    db_handle: DbReadBase,
    person: Person,
    args: Union[list, None] = None,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
) -> tuple[dict, Union[Event, None]]:
    """Return best available birth information for a person."""
    try:
        event = get_birth_or_fallback(db_handle, person)
    except HandleError as exc:
        _LOG.warning("Broken event reference for person %s: %s", person.handle, exc)
        return {}, None
    if event is None:
        return {}, None
    args = args or []
    return (
        get_event_profile_for_object(
            db_handle, event, args=args, locale=locale, name_format=name_format
        ),
        event,
    )


def get_death_profile(
    db_handle: DbReadBase,
    person: Person,
    args: Union[list, None] = None,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
) -> tuple[dict, Union[Event, None]]:
    """Return best available death information for a person."""
    try:
        event = get_death_or_fallback(db_handle, person)
    except HandleError as exc:
        _LOG.warning("Broken event reference for person %s: %s", person.handle, exc)
        return {}, None
    if event is None:
        return {}, None
    args = args or []
    return (
        get_event_profile_for_object(
            db_handle, event, args=args, locale=locale, name_format=name_format
        ),
        event,
    )


def get_marriage_profile(
    db_handle: DbReadBase,
    family: Family,
    args: Union[list, None] = None,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
) -> tuple[dict, Union[Event, None]]:
    """Return best available marriage information for a couple."""
    event = get_fallback_event(get_marriage_or_fallback, db_handle, family)
    if event is None:
        return {}, None
    args = args or []
    return (
        get_event_profile_for_object(
            db_handle, event, args=args, locale=locale, name_format=name_format
        ),
        event,
    )


def get_divorce_profile(
    db_handle: DbReadBase,
    family: Family,
    args: list | None = None,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
) -> tuple[dict, Event | None]:
    """Return best available divorce information for a couple."""
    event = get_fallback_event(get_divorce_or_fallback, db_handle, family)
    if event is None:
        return {}, None
    args = args or []
    return (
        get_event_profile_for_object(
            db_handle, event, args=args, locale=locale, name_format=name_format
        ),
        event,
    )


def _format_place_type(
    place_type: PlaceType, locale: GrampsLocale = glocale
) -> dict[str, Any]:
    """Format a place type."""
    return locale.translation.sgettext(place_type.xml_str())


def get_place_coordinates(place: Place) -> tuple[float | None, float | None]:
    """Get a place's latitude and longitude as floats, or None if invalid."""
    latitude, longitude = conv_lat_lon(place.lat, place.long, format="D.D8")
    if latitude and longitude:
        return float(latitude), float(longitude)
    return None, None


def get_place_profile_for_object(
    db_handle: DbReadBase,
    place: Place,
    locale: GrampsLocale = glocale,
    parent_places: bool = True,
) -> dict[str, Any]:
    """Get place profile given a Place."""
    latitude, longitude = get_place_coordinates(place)
    profile = {
        "gramps_id": place.gramps_id,
        "type": _format_place_type(place.get_type(), locale=locale),
        "name": place.get_name().value,
        "alternate_names": [
            place_name.value for place_name in place.get_alternative_names()
        ],
        "alternate_place_names": [
            {
                "value": place_name.value,
                "date_str": display_date(place_name.date, locale),
            }
            for place_name in place.get_alternative_names()
        ],
        "lat": latitude,
        "long": longitude,
    }
    if parent_places:
        parent_places_handles = []
        _place = place
        handle = None
        while True:
            for placeref in _place.get_placeref_list():
                handle = placeref.ref
                break
            if handle is None or handle in parent_places_handles:
                break
            _place = None
            try:
                _place = db_handle.get_place_from_handle(handle)
            except HandleError:
                break
            if _place is None:
                break
            parent_places_handles.append(handle)

        parent_places_value = []
        for parent_place in parent_places_handles:
            try:
                place_value = db_handle.get_place_from_handle(parent_place)
                if place_value is None:
                    continue
                parent_places_value.append(
                    get_place_profile_for_object(
                        db_handle=db_handle,
                        place=place_value,
                        locale=locale,
                        parent_places=False,
                    )
                )
            except HandleError:
                continue
        profile["parent_places"] = parent_places_value

        direct_parent_places_value = []
        for place_ref in place.get_placeref_list():
            try:
                place_value = db_handle.get_place_from_handle(place_ref.ref)
                if place_value is None:
                    continue
                direct_parent_places_value.append(
                    {
                        "place": get_place_profile_for_object(
                            db_handle=db_handle,
                            place=place_value,
                            locale=locale,
                            parent_places=False,
                        ),
                        "date_str": display_date(place_ref.date, locale),
                    }
                )
            except HandleError:
                continue
        profile["direct_parent_places"] = direct_parent_places_value
    return profile


def get_place_profile_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    locale: GrampsLocale = glocale,
    parent_places: bool = True,
) -> Union[Media, dict]:
    """Get place profile given a handle."""
    obj = get_place_by_handle(db_handle, handle)
    return get_place_profile_for_object(
        db_handle, obj, locale=locale, parent_places=parent_places
    )


def get_person_name_profile_for_object(
    db_handle: DbReadBase,
    person: Person,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
) -> dict[str, Any]:
    """Get the names-only person profile, which needs no database lookups."""
    name_displayer = get_tree_name_displayer(db_handle, locale)
    return {
        "handle": person.handle,
        "gramps_id": person.gramps_id,
        "sex": get_sex_profile(person),
        "name_given": name_displayer.display_given(person),
        "name_surname": person.primary_name.get_surname(),
        "name_display": format_person_name(person, name_format, name_displayer),
        "name_suffix": person.primary_name.get_suffix(),
        # aligned by index with person.alternate_names
        "alternate_names_display": [
            format_name(name, name_format, name_displayer)
            for name in person.alternate_names
        ],
    }


def get_person_profile_for_object(
    db_handle: DbReadBase,
    person: Person,
    args: list,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
    precision: int = 3,
) -> dict[str, Any]:
    """Get person profile given a Person."""
    if args and all(arg == "name" for arg in args):
        return get_person_name_profile_for_object(
            db_handle, person, locale=locale, name_format=name_format
        )
    options = []
    if "all" in args or "ratings" in args:
        options.append("ratings")
    birth, birth_event = get_birth_profile(
        db_handle, person, args=options, locale=locale, name_format=name_format
    )
    death, death_event = get_death_profile(
        db_handle, person, args=options, locale=locale, name_format=name_format
    )
    if "all" in args or "age" in args:
        options.append("age")
        if birth_event is not None:
            birth["age"] = locale.translation.ngettext(
                "{number_of} day", "{number_of} days", 0
            ).format(number_of=0)
            if death_event is not None:
                death["age"] = (
                    Span(birth_event.date, death_event.date)
                    .format(precision=precision, dlocale=locale)
                    .strip("()")
                )
    profile = get_person_name_profile_for_object(
        db_handle, person, locale=locale, name_format=name_format
    )
    profile["birth"] = birth
    profile["death"] = death
    profile["addresses"] = [
        {"date_str": locale.date_displayer.display(address.date)}
        for address in person.address_list
    ]
    if "all" in args or "span" in args:
        options.append("span")
    if "all" in args or "events" in args:
        options.append("events")
        if "age" not in args and "all" not in args:
            birth_event = None
        profile["events"] = [
            get_event_profile_for_handle(
                db_handle,
                event_ref.ref,
                args=options,
                base_event=birth_event,
                label="age",
                locale=locale,
                role=locale.translation.sgettext(event_ref.get_role().xml_str()),
                name_format=name_format,
                precision=precision,
            )
            for event_ref in person.event_ref_list
        ]
    if "all" in args or "families" in args:
        primary_parent_family_handle = person.get_main_parents_family_handle()
        profile["primary_parent_family"] = get_family_profile_for_handle(
            db_handle,
            primary_parent_family_handle,
            options,
            locale=locale,
            name_format=name_format,
            precision=precision,
        )
        profile["other_parent_families"] = []
        for handle in person.parent_family_list:
            if handle != primary_parent_family_handle:
                profile["other_parent_families"].append(
                    get_family_profile_for_handle(
                        db_handle,
                        handle,
                        options,
                        locale=locale,
                        name_format=name_format,
                        precision=precision,
                    )
                )
        profile["families"] = [
            get_family_profile_for_handle(
                db_handle,
                handle,
                options,
                locale=locale,
                name_format=name_format,
                precision=precision,
            )
            for handle in person.family_list
        ]
    return profile


def get_person_profile_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    args: list,
    locale: GrampsLocale = glocale,
    name_format: str | None = None,
    precision: int = 3,
) -> dict[str, Any]:
    """Get person profile given a handle."""
    try:
        obj = db_handle.get_person_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    return get_person_profile_for_object(
        db_handle,
        obj,
        args,
        locale=locale,
        name_format=name_format,
        precision=precision,
    )


def get_family_profile_for_object(
    db_handle: DbReadBase,
    family: Family,
    args: list[str],
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
    precision: int = 3,
) -> dict[str, Any]:
    """Get family profile given a Family."""
    options = []
    if "all" in args or "ratings" in args:
        options.append("ratings")
    marriage, marriage_event = get_marriage_profile(
        db_handle, family, args=options, locale=locale, name_format=name_format
    )
    divorce, divorce_event = get_divorce_profile(
        db_handle, family, args=options, locale=locale, name_format=name_format
    )
    if "all" in args or "span" in args:
        if marriage_event is not None:
            marriage["span"] = locale.translation.ngettext(
                "{number_of} day", "{number_of} days", 0
            ).format(number_of=0)
            if divorce_event is not None:
                divorce["span"] = (
                    Span(marriage_event.date, divorce_event.date)
                    .format(precision=precision, dlocale=locale)
                    .strip("()")
                )
    if "all" in args or "age" in args:
        options.append("age")
    profile = {
        "handle": family.handle,
        "gramps_id": family.gramps_id,
        "father": get_person_profile_for_handle(
            db_handle,
            family.father_handle,
            options,
            locale=locale,
            name_format=name_format,
            precision=precision,
        ),
        "mother": get_person_profile_for_handle(
            db_handle,
            family.mother_handle,
            options,
            locale=locale,
            name_format=name_format,
            precision=precision,
        ),
        "relationship": locale.translation.sgettext(family.type.xml_str()),
        "marriage": marriage,
        "divorce": divorce,
        "children": [
            get_person_profile_for_handle(
                db_handle,
                child_ref.ref,
                options,
                locale=locale,
                name_format=name_format,
                precision=precision,
            )
            for child_ref in family.child_ref_list
        ],
    }
    if profile["father"]:
        if profile["father"]["name_surname"] or profile["father"]["name_given"]:
            profile["family_surname"] = profile["father"]["name_surname"]
        elif profile["mother"]:
            profile["family_surname"] = profile["mother"]["name_surname"]
    elif profile["mother"]:
        profile["family_surname"] = profile["mother"]["name_surname"]
    else:
        profile["family_surname"] = ""
    if "all" in args or "events" in args:
        if "span" not in args and "all" not in args:
            marriage_event = None
        profile["events"] = [
            get_event_profile_for_handle(
                db_handle,
                event_ref.ref,
                args=options,
                base_event=marriage_event,
                label="span",
                locale=locale,
                name_format=name_format,
                precision=precision,
            )
            for event_ref in family.event_ref_list
        ]
    return profile


def get_family_profile_for_handle(
    db_handle: DbReadBase,
    handle: Handle,
    args: list,
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
    precision: int = 3,
) -> dict[str, Any]:
    """Get family profile given a handle."""
    try:
        obj = db_handle.get_family_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    return get_family_profile_for_object(
        db_handle,
        obj,
        args,
        locale=locale,
        name_format=name_format,
        precision=precision,
    )


def get_citation_profile_for_object(
    db_handle: DbReadBase,
    citation: Citation,
    args: list,
    locale: GrampsLocale = glocale,
) -> Citation:
    """Get citation profile given a Citation."""
    source = get_source_by_handle(db_handle, citation.source_handle)
    return {
        "source": (
            {
                "author": source.author,
                "title": source.title,
                "pubinfo": source.pubinfo,
                "gramps_id": source.gramps_id,
            }
            if isinstance(source, Source)
            else {}
        ),
        "gramps_id": citation.gramps_id,
        "date": display_date(citation.date, locale),
        "page": citation.page,
    }


def get_citation_profile_for_handle(
    db_handle: DbReadBase, handle: Handle, args: list, locale: GrampsLocale = glocale
) -> Union[Family, dict]:
    """Get citation profile given a handle."""
    try:
        obj = db_handle.get_citation_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    return get_citation_profile_for_object(db_handle, obj, args, locale=locale)


def get_media_profile_for_object(
    db_handle: DbReadBase, media: Media, args: list, locale: GrampsLocale = glocale
) -> Media:
    """Get media profile given Media."""
    return {
        "gramps_id": media.gramps_id,
        "date": display_date(media.date, locale),
    }


def get_media_profile_for_handle(
    db_handle: DbReadBase, handle: Handle, args: list, locale: GrampsLocale = glocale
) -> Union[Media, dict]:
    """Get media profile given a handle."""
    try:
        obj = db_handle.get_media_from_handle(handle)
        if obj is None:
            return {}
    except HandleError:
        return {}
    return get_media_profile_for_object(db_handle, obj, args, locale=locale)


def get_repository_profile_for_object(
    db_handle: DbReadBase,
    repository: Repository,
    args: list,
    locale: GrampsLocale = glocale,
) -> dict[str, Any]:
    """Get repository profile given a Repository."""
    return {
        "handle": repository.handle,
        "gramps_id": repository.gramps_id,
        "name": repository.name,
        "type": locale.translation.sgettext(repository.type.xml_str()),
        "addresses": [
            {"date_str": locale.date_displayer.display(address.date)}
            for address in repository.address_list
        ],
    }


def catch_handle_error(method, handle):
    """Execute method on handle and return an empty dict on HandleError."""
    try:
        return method(handle)
    except HandleError:
        return {}


def get_extended_attributes(
    db_handle: DbReadBase, obj: GrampsObject, args: Optional[dict] = None
) -> dict:
    """Get extended attributes for a GrampsObject."""
    args = args or {}
    result: dict[str, list | dict[str, Any]] = {}
    do_all = False
    if "all" in args["extend"]:
        do_all = True
    if (do_all or "child_ref_list" in args["extend"]) and hasattr(
        obj, "child_ref_list"
    ):
        result["children"] = [
            catch_handle_error(db_handle.get_person_from_handle, child_ref.ref)
            for child_ref in obj.child_ref_list
        ]
    if (do_all or "citation_list" in args["extend"]) and hasattr(obj, "citation_list"):
        result["citations"] = [
            catch_handle_error(db_handle.get_citation_from_handle, handle)
            for handle in obj.citation_list
        ]
    if (do_all or "event_ref_list" in args["extend"]) and hasattr(
        obj, "event_ref_list"
    ):
        result["events"] = [
            catch_handle_error(db_handle.get_event_from_handle, event_ref.ref)
            for event_ref in obj.event_ref_list
        ]
    if (do_all or "media_list" in args["extend"]) and hasattr(obj, "media_list"):
        result["media"] = [
            catch_handle_error(db_handle.get_media_from_handle, media_ref.ref)
            for media_ref in obj.media_list
        ]
    if (do_all or "note_list" in args["extend"]) and hasattr(obj, "note_list"):
        result["notes"] = [
            catch_handle_error(db_handle.get_note_from_handle, handle)
            for handle in obj.note_list
        ]
    if (do_all or "person_ref_list" in args["extend"]) and hasattr(
        obj, "person_ref_list"
    ):
        result["people"] = [
            catch_handle_error(db_handle.get_person_from_handle, person_ref.ref)
            for person_ref in obj.person_ref_list
        ]
    if (do_all or "placeref_list" in args["extend"]) and hasattr(obj, "placeref_list"):
        result["places"] = [
            catch_handle_error(db_handle.get_place_from_handle, place_ref.ref)
            for place_ref in obj.placeref_list
        ]
    if (do_all or "reporef_list" in args["extend"]) and hasattr(obj, "reporef_list"):
        result["repositories"] = [
            catch_handle_error(db_handle.get_repository_from_handle, repo_ref.ref)
            for repo_ref in obj.reporef_list
        ]
    if (do_all or "tag_list" in args["extend"]) and hasattr(obj, "tag_list"):
        result["tags"] = [
            catch_handle_error(db_handle.get_tag_from_handle, handle)
            for handle in obj.tag_list
        ]
    if (do_all or "backlinks" in args["extend"]) and hasattr(obj, "backlinks"):
        result["backlinks"] = {}
        for class_name, backlinks in obj.backlinks.items():
            result["backlinks"][class_name] = [
                catch_handle_error(
                    db_handle.method("get_%s_from_handle", class_name.upper()), handle
                )
                for handle in backlinks
            ]
    return result


def get_backlinks(db_handle: DbReadBase, handle: Handle) -> dict[str, list[Handle]]:
    """Get backlinks to a handle.

    Will return a dictionary of the form
    `{'object_type': ['handle1', 'handle2', ...], ...}`
    """
    backlinks: dict[str, list[Handle]] = {}
    for obj_type, target_handle in db_handle.find_backlink_handles(handle):
        key = obj_type.lower()
        if key not in backlinks:
            backlinks[key] = []
        backlinks[key].append(target_handle)
    return backlinks


def _get_person_or_none(
    db_handle: DbReadBase, handle: Handle, referrer: GrampsObject
) -> Optional[Person]:
    """Get a person by handle, returning None if the reference is broken."""
    try:
        return db_handle.get_person_from_handle(handle)
    except HandleError as exc:
        _LOG.warning(
            "Broken person reference for %s %s: %s",
            referrer.__class__.__name__.lower(),
            referrer.handle,
            exc,
        )
        return None


def get_soundex(
    db_handle: DbReadBase, obj: GrampsObject, gramps_class_name: str
) -> str:
    """Return soundex code."""
    if gramps_class_name == "Family":
        person = None
        if obj.father_handle is not None:
            person = _get_person_or_none(db_handle, obj.father_handle, obj)
        if person is None and obj.mother_handle is not None:
            person = _get_person_or_none(db_handle, obj.mother_handle, obj)
        if person is None:
            return ""
    else:
        person = obj
    return soundex(person.get_primary_name().get_surname())


def get_reference_profile_for_object(
    db_handle: DbReadBase,
    obj: GrampsObject,
    locale: GrampsLocale = glocale,
    name_format: Optional[str] = None,
) -> dict:
    """Return reference profiles for an object."""
    profile = {}
    # get backlink handles
    if hasattr(obj, "backlinks"):
        backlink_handles = obj.backlinks
    else:
        # if not computed yet, do it now
        backlink_handles = get_backlinks(db_handle, obj.handle)
    if "person" in backlink_handles:
        profile["person"] = [
            get_person_profile_for_handle(
                db_handle,
                handle,
                args=[],
                locale=locale,
                name_format=name_format,
            )
            for handle in backlink_handles["person"]
        ]
    if "family" in backlink_handles:
        profile["family"] = [
            get_family_profile_for_handle(
                db_handle,
                handle,
                args=[],
                locale=locale,
                name_format=name_format,
            )
            for handle in backlink_handles["family"]
        ]
    if "event" in backlink_handles:
        profile["event"] = [
            get_event_profile_for_handle(
                db_handle,
                handle,
                args=[],
                locale=locale,
                name_format=name_format,
            )
            for handle in backlink_handles["event"]
        ]
    if "media" in backlink_handles:
        profile["media"] = [
            get_media_profile_for_handle(db_handle, handle, args=[], locale=locale)
            for handle in backlink_handles["media"]
        ]
    if "citation" in backlink_handles:
        profile["citation"] = [
            get_citation_profile_for_handle(db_handle, handle, args=[], locale=locale)
            for handle in backlink_handles["citation"]
        ]
    if "place" in backlink_handles:
        profile["place"] = [
            get_place_profile_for_handle(db_handle, handle, locale=locale)
            for handle in backlink_handles["place"]
        ]
    return profile


def get_rating(db_handle: DbReadBase, obj: GrampsObject) -> tuple[int, int]:
    """Return rating based on citations."""
    count = 0
    confidence = 0
    if hasattr(obj, "citation_list"):
        count = len(obj.citation_list)
        if hasattr(obj, "extended") and "citations" in obj.extended:
            for citation in obj.extended["citations"]:
                if citation.confidence > confidence:
                    confidence = citation.confidence
        else:
            for handle in obj.citation_list:
                try:
                    citation = db_handle.get_citation_from_handle(handle)
                except HandleError as exc:
                    _LOG.warning(
                        "Broken citation reference for %s %s: %s",
                        obj.__class__.__name__.lower(),
                        obj.handle,
                        exc,
                    )
                    continue
                if citation.confidence > confidence:
                    confidence = citation.confidence
    return count, confidence


def has_handle(
    db_handle: DbWriteBase,
    obj: GrampsObject,
) -> bool:
    """Check if an object with the same class and handle exists in the DB."""
    obj_class = obj.__class__.__name__.lower()
    method = db_handle.method("has_%s_handle", obj_class)
    return method(obj.handle)


def has_gramps_id(
    db_handle: DbWriteBase,
    obj: GrampsObject,
) -> bool:
    """Check if an object with the same class and handle exists in the DB."""
    if not hasattr(obj, "gramps_id"):  # needed for tags
        return False
    obj_class = obj.__class__.__name__.lower()
    method = db_handle.method("has_%s_gramps_id", obj_class)
    return method(obj.gramps_id)


def add_object(
    db_handle: DbWriteBase,
    obj: GrampsObject,
    trans: DbTxn,
    fail_if_exists: bool = False,
):
    """Commit a Gramps object to the database.

    If `fail_if_exists` is true, raises a ValueError if an object of
    the same type exists with the same handle or same Gramps ID.

    In the case of a family object, also updates the referenced handles
    in the corresponding person objects.
    """
    if db_handle.readonly:
        # adding objects is forbidden on a read-only db!
        abort_with_message(HTTPStatus.FORBIDDEN, "Forbidden: database is read-only")
    obj_class = obj.__class__.__name__.lower()
    if fail_if_exists:
        if has_handle(db_handle, obj):
            raise ValueError("Handle already exists.")
        if has_gramps_id(db_handle, obj):
            raise ValueError("Gramps ID already exists.")
    try:
        add_method = db_handle.method("add_%s", obj_class)
        if obj_class == "family":
            # need to add handle if not present yet!
            if not obj.handle:
                obj.handle = create_id()
            add_family_update_refs(db_handle=db_handle, obj=obj, trans=trans)
        return add_method(obj, trans)
    except AttributeError:
        raise ValueError("Database does not support writing.")


def _get_referenced_person(db_handle: DbWriteBase, handle: Handle) -> Person:
    """Get a person newly referenced by a family, or fail with 422."""
    try:
        return db_handle.get_person_from_handle(handle)
    except HandleError:
        abort_with_message(
            422, f"Family references a person that does not exist: {handle}"
        )


def add_family_update_refs(
    db_handle: DbWriteBase,
    obj: Family,
    trans: DbTxn,
) -> None:
    """Update the `family_list` and `parent_family_list` of family members.

    Case where the family is new.
    """
    # add family handle to parents
    for handle in [obj.get_father_handle(), obj.get_mother_handle()]:
        if handle:
            parent = _get_referenced_person(db_handle, handle)
            parent.add_family_handle(obj.handle)
            db_handle.commit_person(parent, trans)
    # for each child, add the family handle to the child
    for ref in obj.get_child_ref_list():
        child = _get_referenced_person(db_handle, ref.ref)
        child.add_parent_family_handle(obj.handle)
        db_handle.commit_person(child, trans)


# validation errors echo client input back; cap what goes into the response.
MAX_VALIDATION_ERROR_LENGTH = 200

# The Gramps schema neither requires `ref` nor forbids an empty one, so a
# reference with no target is stored as `ref = None` and breaks the XML export.
# See https://github.com/gramps-project/gramps-web-api/issues/479
REF_CLASSES = frozenset(
    {"ChildRef", "EventRef", "MediaRef", "PersonRef", "PlaceRef", "RepoRef"}
)


# `Date.set()` requires four values in `dateval` for a simple date and eight
# for a compound one (range or span), but the Gramps JSON schema puts no length
# constraint on `dateval` and `data_to_object` bypasses `set()`. A compound date
# carrying only four values is therefore stored as-is and then raises IndexError
# in `Date.get_stop_date()` every time it is displayed -- in the search indexer
# as well as in every `?profile=` response.
DATEVAL_MIN_LENGTH = {
    Date.MOD_NONE: 4,
    Date.MOD_BEFORE: 4,
    Date.MOD_AFTER: 4,
    Date.MOD_ABOUT: 4,
    Date.MOD_FROM: 4,
    Date.MOD_TO: 4,
    Date.MOD_RANGE: 8,
    Date.MOD_SPAN: 8,
}

# what `complete_gramps_object_dict` fills in when `dateval` is missing
EMPTY_DATEVAL = list(Date.EMPTY)


def _validate_date(value: dict[str, Any], path: str) -> None:
    """Check that a serialized date holds enough values for its modifier."""
    # a partial date dict is allowed, so validate what completion will fill in
    modifier = value.get("modifier", Date.MOD_NONE)
    minimum = DATEVAL_MIN_LENGTH.get(modifier)
    if minimum is None:
        # text-only or an unknown modifier: `dateval` is not read for display
        return
    dateval = value.get("dateval", EMPTY_DATEVAL)
    if not isinstance(dateval, list) or len(dateval) < minimum:
        raise ValueError(
            f"{path}: 'Date' with modifier {modifier} requires at least"
            f" {minimum} values in 'dateval'"
        )


def _gramps_class(class_name: str):
    """Resolve a Gramps object class by name, or None.

    `_class` is client-controlled, so this runs before the caches below: an
    unknown name must not be memoized, or a client could grow a worker's
    memory without bound by sending distinct invalid class names.
    """
    # `_class` is client-supplied and need not be a string: `getattr` would
    # raise TypeError, which the endpoints do not catch (a 500 instead of 400)
    if not isinstance(class_name, str):
        return None
    obj_cls = getattr(gramps.gen.lib, class_name, None)
    # module attributes like `person` or `__path__` resolve but are not classes
    if obj_cls is None or not hasattr(obj_cls, "get_schema"):
        return None
    return obj_cls


def _computed_keys(class_name: str) -> frozenset[str]:
    """Return keys a Gramps class computes as properties but does not store.

    The object endpoints emit these when serializing (e.g. `Date.year`), so a
    client echoing back an object it read sends them. They cannot be stored --
    `set_object_state` would keep them in the instance `__dict__` as stray
    attributes -- so normalization drops them instead.
    """
    if _gramps_class(class_name) is None:
        return frozenset()
    return _computed_keys_cached(class_name)


@lru_cache(maxsize=None)
def _computed_keys_cached(class_name: str) -> frozenset[str]:
    """Compute `_computed_keys` for a name already known to be a class."""
    obj_cls = _gramps_class(class_name)
    # `__dict__` rather than the MRO on purpose: this mirrors what the encoder
    # emits (`GrampsJSONEncoder.extract_object` also iterates the object's own
    # class dict), so exactly the keys a read can produce are dropped. Anything
    # else stays, to be rejected rather than silently discarded.
    properties = {
        key[2 + key.find("__") :] if key.startswith("_") else key
        for key, value in obj_cls.__dict__.items()
        if isinstance(value, property)
    }
    return frozenset(properties - _class_keys(class_name))


def _class_keys(class_name: str) -> frozenset[str]:
    """Return the keys a Gramps class defines in its dict representation.

    Empty if the name is not a Gramps object class, so callers can skip the
    check rather than reject.
    """
    if _gramps_class(class_name) is None:
        return frozenset()
    return _class_keys_cached(class_name)


@lru_cache(maxsize=None)
def _class_keys_cached(class_name: str) -> frozenset[str]:
    """Compute `_class_keys` for a name already known to be a class."""
    return frozenset(object_to_dict(_gramps_class(class_name)()))


def _validate_keys(value: dict[str, Any], class_name: str, path: str) -> None:
    """Reject keys that the class does not define.

    The Gramps schemas do not set `additionalProperties`, so jsonschema accepts
    unknown keys. Gramps deserializes by updating the instance `__dict__`, so
    such a key would be committed to the database as a stray attribute that no
    code reads and that breaks consumers iterating over the keys (e.g. the diff
    used to restore a backup).
    """
    known_keys = _class_keys(class_name)
    if not known_keys:
        return
    unknown_keys = sorted(key for key in value if key not in known_keys)
    if unknown_keys:
        names = ", ".join(repr(key) for key in unknown_keys)
        if len(names) > MAX_VALIDATION_ERROR_LENGTH:
            names = names[:MAX_VALIDATION_ERROR_LENGTH] + "..."
        raise ValueError(f"{path}: unknown {class_name} keys: {names}")


def _validate_embedded(value: Any, path: str = "$") -> None:
    """Check recursively that embedded ref and date objects are displayable.

    Raises ValueError naming the offending path, like jsonschema does.
    """
    if isinstance(value, dict):
        class_name = value.get("_class")
        if isinstance(class_name, str):
            _validate_keys(value, class_name, path)
        if class_name in REF_CLASSES and not value.get("ref"):
            raise ValueError(f"{path}: '{class_name}' requires a non-empty 'ref'")
        if class_name == "Date":
            _validate_date(value, path)
        for key, item in value.items():
            _validate_embedded(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _validate_embedded(item, f"{path}[{i}]")


def validate_object_dict(obj_dict: dict[str, Any]) -> None:
    """Validate a dict representation of a Gramps object vs. its schema.

    Raises ValueError if the object does not conform to its schema, including
    if it (or an embedded object) has a key the class does not define.
    """
    class_name = obj_dict.get("_class")
    obj_cls = (
        getattr(gramps.gen.lib, class_name, None)
        if isinstance(class_name, str)
        else None
    )
    # module attributes like `person` or `__path__` resolve but are not classes.
    if obj_cls is None or not hasattr(obj_cls, "get_schema"):
        # name the class: a batch POST reports no index, so it is the only
        # way to tell which of the submitted objects was rejected.
        name = repr(class_name)[:MAX_VALIDATION_ERROR_LENGTH]
        raise ValueError(f"unknown object class {name}")
    schema = obj_cls.get_schema()

    obj_dict_fixed = {k: v for k, v in obj_dict.items() if k != "complete"}

    # Gramps 5.2 added Person.OTHER = 3, but the JSON schema still caps gender
    # at 2. Patch the schema to allow the actual maximum value.
    # This patch can be removed once https://github.com/gramps-project/gramps/pull/2213
    # is merged and a new Gramps version is released.
    other = getattr(obj_cls, "OTHER", None)
    if (
        other is not None
        and obj_dict_fixed.get("gender") == other
        and schema.get("properties", {}).get("gender", {}).get("maximum") is not None
        and other > schema["properties"]["gender"]["maximum"]
    ):
        # `get_schema()` may return an object shared across calls (e.g. a
        # cached class-level schema); never mutate it in place, since that
        # would leak this one-off patch into every other caller. Copy it
        # first, since we only need a locally patched view for validation.
        schema = copy.deepcopy(schema)
        schema["properties"]["gender"]["maximum"] = other

    try:
        jsonschema.validate(obj_dict_fixed, schema)
    except jsonschema.exceptions.ValidationError as exc:
        # log the constraint but not the value: the client gets its own payload
        # echoed back, the log must not retain family tree data.
        current_app.logger.warning(
            "Schema validation failed: %s does not satisfy %s",
            exc.json_path,
            exc.validator,
        )
        message = f"{exc.json_path}: {exc.message}"
        if len(message) > MAX_VALIDATION_ERROR_LENGTH:
            message = message[:MAX_VALIDATION_ERROR_LENGTH] + "..."
        raise ValueError(message) from exc

    _validate_embedded(obj_dict_fixed)


def xml_to_locale(gramps_type_name: str, string: str) -> str:
    """Translate and XML string type name to a localized type name."""
    gramps_type = getattr(gramps.gen.lib, gramps_type_name)
    typ = gramps_type()
    typ.set_from_xml_str(string)
    return str(typ)


def _set_type_from_string(type_obj, string_value: str) -> None:
    """Set a GrampsType from either its XML string or its display string.

    Clients send the XML string (e.g. "Bas Mitzvah"), but some send the
    display string, which differs for a few types (e.g. "Bat Mitzvah").
    Display strings are in the server locale, which is always English.

    This function first tries ``set_from_xml_str()`` which handles XML
    strings via ``_E2IMAP``. If the string is not recognized (i.e. falls
    back to Custom), it tries ``set()`` which handles display strings via
    ``_S2IMAP``.
    """
    type_obj.set_from_xml_str(string_value)
    if type_obj.is_custom() and string_value not in type_obj._E2IMAP:
        # set_from_xml_str didn't recognize it — try display string
        type_obj.set(string_value)


def fix_object_dict(object_dict: dict, class_name: Optional[str] = None):
    """Restore a Gramps object in simplified representation to its full form.

    This restores in particular:
    - class names
    - Gramps types are turned from strings into dictionaries
    - Gramps type names are translated to the default Gramps locale
    """
    d_out = {}
    class_name = class_name or object_dict.get("_class")
    if not class_name:
        raise ValueError("No class name specified!")
    d_out["_class"] = class_name
    computed_keys = _computed_keys(class_name)
    for k, v in object_dict.items():
        # the normalized class name wins: a nested `_class` from the payload
        # must not override the one derived from the parent key
        if k == "_class":
            continue
        # computed properties are emitted on read but cannot be stored
        if k in computed_keys:
            continue
        # convert type back to dict and translate type name
        if k in ["type", "place_type", "media_type", "frel", "mrel"] or (
            k == "name" and class_name == "StyledTextTag"
        ):
            if isinstance(v, str):
                if class_name == "Family":
                    _class = "FamilyRelType"
                elif class_name == "RepoRef":
                    _class = "SourceMediaType"
                else:
                    _class = f"{class_name}Type"
                type_cls = getattr(gramps.gen.lib, _class, None)
                if type_cls is None:
                    # no such Gramps type, e.g. `type` on a Person: keep the
                    # value so validation rejects the key with a 400
                    d_out[k] = v
                else:
                    obj = type_cls()
                    _set_type_from_string(obj, v)
                    d_out[k] = object_to_dict(obj)
            else:
                d_out[k] = v
        elif k == "role":
            if isinstance(v, str):
                _class = "EventRoleType"
                obj = gramps.gen.lib.__dict__[_class]()
                _set_type_from_string(obj, v)
                d_out[k] = object_to_dict(obj)
            else:
                d_out[k] = v
        elif k == "origintype":
            if isinstance(v, str):
                _class = "NameOriginType"
                obj = gramps.gen.lib.__dict__[_class]()
                _set_type_from_string(obj, v)
                d_out[k] = object_to_dict(obj)
            else:
                d_out[k] = v
        elif k in ["rect", "mother_handle", "father_handle", "famc"] and not v:
            d_out[k] = None
        elif isinstance(v, dict):
            d_out[k] = fix_object_dict(v, _get_class_name(class_name, k))
        elif isinstance(v, list):
            d_out[k] = [
                (
                    fix_object_dict(item, _get_class_name(class_name, k))
                    if isinstance(item, dict)
                    else item
                )
                for item in v
            ]
        elif k in ["complete"]:
            pass
        elif k == "date" and v is None:
            # date = None not allowed in Gramps 6.0
            d_out[k] = {"_class": "Date", "dateval": [0, 0, 0, False]}
        else:
            d_out[k] = v
    return d_out


def _get_class_name(super_name, key_name) -> str:
    """Get the correct Gramps class name for a given key in a class dict."""
    if key_name == "date":
        return "Date"
    if key_name == "media_list":
        return "MediaRef"
    if key_name == "child_ref_list":
        return "ChildRef"
    if key_name == "event_ref_list":
        return "EventRef"
    if key_name == "address_list":
        return "Address"
    if key_name == "urls":
        return "Url"
    if key_name == "lds_ord_list":
        return "LdsOrd"
    if key_name == "person_ref_list":
        return "PersonRef"
    if key_name == "surname_list":
        return "Surname"
    if key_name == "text":
        return "StyledText"
    if key_name == "place_type":
        return "PlaceType"
    if key_name == "alt_loc":
        return "Location"
    if key_name == "reporef_list":
        return "RepoRef"
    if key_name == "placeref_list":
        return "PlaceRef"
    if key_name == "tags":
        return "StyledTextTag"
    if (key_name == "name" and super_name == "Place") or key_name == "alt_names":
        return "PlaceName"
    if key_name in ["primary_name", "alternate_names"]:
        return "Name"
    if key_name == "attribute_list" and (
        super_name == "Citation" or super_name == "Source"
    ):
        return "SrcAttribute"
    elif key_name == "attribute_list":
        return "Attribute"
    raise ValueError(f"Unknown classes: {super_name}, {key_name}")


def update_object(
    db_handle: DbWriteBase,
    obj: GrampsObject,
    trans: DbTxn,
):
    """Commit a modified Gramps object to the database.

    Fails with a ValueError if the object with this handle does not
    exist, or if another object of the same type exists with the
    same Gramps ID.
    """
    if db_handle.readonly:
        # updating objects is forbidden on a read-only db!
        abort_with_message(HTTPStatus.FORBIDDEN, "Forbidden: database is read-only")
    obj_class = obj.__class__.__name__.lower()
    if not has_handle(db_handle, obj):
        raise ValueError("Cannot be used for new objects.")
    if hasattr(obj, "gramps_id") and not obj.gramps_id:
        # if the Gramps ID is empty, set it to the old one!
        handle_func = db_handle.method("get_%s_from_handle", obj_class)
        obj_old = handle_func(obj.handle)
        obj.set_gramps_id(obj_old.gramps_id)
    try:
        commit_method = db_handle.method("commit_%s", obj_class)
        if obj_class == "family":
            handle_func = db_handle.method("get_%s_from_handle", obj_class)
            obj_old = handle_func(obj.handle)
            update_family_update_refs(
                db_handle=db_handle, obj_old=obj_old, obj=obj, trans=trans
            )
        elif obj_class == "person":
            db_handle.set_birth_death_index(obj)
        elif obj_class == "event":
            # When an event type changes (e.g. Death → Birth), the birth_ref_index
            # and death_ref_index on all referring persons must be recomputed.
            # Fetch the old event to decide whether a birth/death-relevant type
            # change has occurred before paying the cost of scanning backlinks.
            old_event = db_handle.get_event_from_handle(obj.handle)
            old_type = old_event.get_type()
            new_type = obj.get_type()
            type_affects_indices = old_type != new_type and (
                old_type.is_birth()
                or old_type.is_death()
                or new_type.is_birth()
                or new_type.is_death()
            )
            # Commit the event first so that set_birth_death_index reads the new type.
            result = commit_method(obj, trans)
            if type_affects_indices:
                for _, person_handle in db_handle.find_backlink_handles(
                    obj.handle, include_classes=["Person"]
                ):
                    try:
                        person = db_handle.get_person_from_handle(person_handle)
                    except HandleError:
                        # Stale backlink or concurrently deleted person; skip.
                        continue
                    if person is None:
                        continue
                    old_birth = person.birth_ref_index
                    old_death = person.death_ref_index
                    db_handle.set_birth_death_index(person)
                    if (
                        person.birth_ref_index != old_birth
                        or person.death_ref_index != old_death
                    ):
                        db_handle.commit_person(person, trans)
            return result
        return commit_method(obj, trans)
    except AttributeError as exc:
        raise ValueError("Database does not support writing.") from exc


def update_family_update_refs(
    db_handle: DbWriteBase,
    obj_old: Family,
    obj: Family,
    trans: DbTxn,
) -> None:
    """Update the `family_list` and `parent_family_list` of family members.

    Case where the family was modified.
    """
    _fix_parent_handles(
        db_handle, obj, obj_old.get_father_handle(), obj.get_father_handle(), trans
    )
    _fix_parent_handles(
        db_handle, obj, obj_old.get_mother_handle(), obj.get_mother_handle(), trans
    )
    # fix child handles
    orig_set = set(r.ref for r in obj_old.get_child_ref_list())
    new_set = set(r.ref for r in obj.get_child_ref_list())

    # remove the family from children which have been removed
    for ref in orig_set - new_set:
        try:
            person = db_handle.get_person_from_handle(ref)
        except HandleError:
            # nothing to update for a reference that is already broken
            continue
        person.remove_parent_family_handle(obj.handle)
        db_handle.commit_person(person, trans)

    # add the family to children which have been added
    for ref in new_set - orig_set:
        person = _get_referenced_person(db_handle, ref)
        person.add_parent_family_handle(obj.handle)
        db_handle.commit_person(person, trans)


def _fix_parent_handles(
    db_handle: DbWriteBase, obj: Family, orig_handle, new_handle, trans
) -> None:
    if orig_handle != new_handle:
        if orig_handle:
            try:
                person = db_handle.get_person_from_handle(orig_handle)
            except HandleError:
                # nothing to update for a reference that is already broken
                person = None
            if person is not None:
                person.family_list.remove(obj.handle)
                db_handle.commit_person(person, trans)
        if new_handle:
            person = _get_referenced_person(db_handle, new_handle)
            person.family_list.append(obj.handle)
            db_handle.commit_person(person, trans)


def transaction_to_json(transaction: DbTxn) -> TransactionJson:
    """Return a JSON representation of a database transaction."""
    out = []
    for recno in transaction.get_recnos(reverse=False):
        key, action, handle, old_data, new_data = transaction.get_record(recno)
        try:
            obj_cls_name = KEY_TO_CLASS_MAP[key]
        except KeyError:
            continue  # this happens for references
        trans_dict = {TXNUPD: "update", TXNDEL: "delete", TXNADD: "add"}
        item = {
            "type": trans_dict[action],
            "handle": handle,
            "_class": obj_cls_name,
            "old": None if old_data is None else remove_object(old_data),
            "new": None if new_data is None else remove_object(new_data),
        }
        out.append(item)
    return out


def reverse_transaction(transaction_list: TransactionJson) -> TransactionJson:
    """Reverse a JSON representation of a database transaction."""
    transaction_reversed = []
    type_reversed = {"add": "delete", "delete": "add", "update": "update"}
    for item in reversed(transaction_list):
        item_reversed = {
            "type": type_reversed[item["type"]],
            "handle": item["handle"],
            "_class": item["_class"],
            "old": item["new"],
            "new": item["old"],
        }
        transaction_reversed.append(item_reversed)
    return transaction_reversed


def hash_object(obj: GrampsObject) -> str:
    """Generate a SHA256 hash for a Gramps object's data."""
    data = object_to_string(obj).encode()
    return sha256(data).hexdigest()


def filter_missing_files(objects: list[Media]) -> list[Media]:
    """Filter media objects returning only ones where the file is missing."""
    tree = get_tree_from_jwt()
    db_handle = get_db_handle()
    handler = get_media_handler(db_handle, tree=tree)
    objects_existing = handler.filter_existing_files(objects, db_handle=db_handle)
    handles_existing = set(obj.handle for obj in objects_existing)
    return [obj for obj in objects if obj.handle not in handles_existing]


# A person's ancestor, or a family without recorded parents standing in for
# them, by the family's handle (see `_Ancestry`)
_Ancestor: TypeAlias = Union[PersonHandle, FamilyHandle]


def _parents(
    graph: FamilyLinkGraph, person: PersonHandle
) -> list[tuple[_Ancestor, bool, bool]]:
    """Return a person's parents as (ancestor, birth child, is a person).

    A parent family without recorded parents is returned instead of its
    parents. `FamilyLinkGraph` has no public way to get a person's parent
    families, so this reads its private data.
    """
    graph.read([person])
    birth: dict[_Ancestor, bool] = {}
    families: set[_Ancestor] = set()
    for family, mother_birth, father_birth in graph._parent_families.get(person, []):
        father, mother, _ = graph._families[family]
        if father is None and mother is None:
            birth[family] = mother_birth and father_birth
            families.add(family)
        for parent, parent_birth in ((father, father_birth), (mother, mother_birth)):
            if parent:
                birth[parent] = birth.get(parent, False) or parent_birth
    return [
        (ancestor, birth[ancestor], ancestor not in families)
        for ancestor in sorted(birth)
    ]


def _in_family_of(
    graph: FamilyLinkGraph,
    ancestor: _Ancestor,
    child1: PersonHandle,
    child2: PersonHandle,
) -> bool:
    """Return True if two children share a parent family in which the ancestor
    is a parent, or which the ancestor stands in for.

    Reads the private data of `FamilyLinkGraph`, like `_parents`.
    """
    graph.read([child1])
    for family, _, _ in graph._parent_families.get(child1, []):
        father, mother, children = graph._families[family]
        if child2 in children and ancestor in (family, father, mother):
            return True
    return False


class _Ancestry:
    """A person's ancestors, by the generations up to them.

    Children of a family without recorded parents are siblings all the same,
    as in Gramps, so such a family is an ancestor one generation up, in place
    of the parents. It never ends up in a labelled chain: both lines leave it
    through children of that family, which becomes a sibling step.
    """

    def __init__(self, handle: PersonHandle) -> None:
        self.generations: dict[_Ancestor, int] = {handle: 0}
        # ancestor -> (child, is their birth child) on shortest lines down
        self.children: dict[_Ancestor, list[tuple[_Ancestor, bool]]] = {}
        # ancestor -> whether a shortest line down has only birth links
        self.birth_line: dict[_Ancestor, bool] = {handle: True}
        # the people found in the last generation, whose parents are next
        self.layer: list[PersonHandle] = [handle]

    def add(
        self, child: PersonHandle, parent: _Ancestor, birth: bool, generation: int
    ) -> bool:
        """Add the parent of a child in the generation below. Return True if
        the parent is new."""
        known = self.generations.get(parent)
        if known is not None and known < generation:
            return False  # not on a shortest line through this child
        self.children.setdefault(parent, []).append((child, birth))
        self.birth_line[parent] = self.birth_line.get(parent, False) or (
            birth and self.birth_line[child]
        )
        if known is None:
            self.generations[parent] = generation
            return True
        return False

    def line_down(self, ancestor: _Ancestor) -> list[_Ancestor]:
        """Return a shortest line from an ancestor down to the person.

        Like Gramps, it prefers a line with only birth links. Choosing a
        birth child at each step isn't enough: the line through a birth
        child can still have an adoption further down.
        """
        line = [ancestor]
        while self.generations[line[-1]] > 0:
            children = sorted(self.children[line[-1]])
            line.append(
                next(
                    (
                        child
                        for child, birth in children
                        if birth and self.birth_line[child]
                    ),
                    children[0][0],
                )
            )
        return line


def _nearest_common_ancestors(
    graph: FamilyLinkGraph,
    handle1: PersonHandle,
    handle2: PersonHandle,
    depth: int,
) -> tuple[_Ancestry, _Ancestry, list[_Ancestor]]:
    """Find the common ancestors with the fewest generations in all.

    Returns each person's ancestry and the nearest common ancestors, in
    handle order. A person can be the other's common ancestor. The
    ancestries are complete up to the nearest common ancestors.

    Goes up both trees together, one generation at a time and fewer than
    `depth` generations, and stops once the nearest common ancestors are
    known, so close relatives don't need all ancestors up to `depth`.
    """
    ancestry1, ancestry2 = _Ancestry(handle1), _Ancestry(handle2)
    # the fewest generations in all to a common ancestor found so far
    rank: int | None = None
    for generation in range(1, depth):
        # A common ancestor not found yet is at least this many generations
        # up on one side. Stopping only when the best found is fewer keeps
        # all the common ancestors that tie with it, to choose between them.
        if rank is not None and rank < generation:
            break
        if not ancestry1.layer and not ancestry2.layer:
            break
        graph.read([*ancestry1.layer, *ancestry2.layer])
        for ancestry, other in ((ancestry1, ancestry2), (ancestry2, ancestry1)):
            next_layer = []
            for person in ancestry.layer:
                for parent, birth, is_person in _parents(graph, person):
                    if not ancestry.add(person, parent, birth, generation):
                        continue
                    if is_person:
                        next_layer.append(parent)
                    other_generation = other.generations.get(parent)
                    if other_generation is not None and (
                        rank is None or generation + other_generation < rank
                    ):
                        rank = generation + other_generation
            ancestry.layer = next_layer
    nearest = sorted(
        ancestor
        for ancestor, generation in ancestry1.generations.items()
        if ancestor in ancestry2.generations
        and generation + ancestry2.generations[ancestor] == rank
    )
    return ancestry1, ancestry2, nearest


def get_one_relationship(
    db_handle: DbReadBase,
    person1: Person,
    person2: Person,
    depth: int,
    locale: GrampsLocale = glocale,
) -> tuple[str, int, int]:
    """Get the most relevant relationship like Gramps' `get_one_relationship`.

    Returns the relationship string and the number of generations from each
    person to the common ancestor, which are -1 for partners, the same person
    and unrelated people. A common ancestor must be fewer than `depth`
    generations away from either person.

    Like Gramps, it looks for common ancestors, but it reads only the
    ancestors of the two people, a generation at a time, rather than the
    whole tree. The relationship is labelled as for /relations/.../paths.
    """
    # Only used for the relationship strings and codes of the locale's
    # language; the search is done below.
    calc = get_relationship_calculator(reinit=True, clocale=locale)
    calc._locale = locale  # as set by get_one_relationship, used by is_spouse

    # Like Gramps, partners are reported as partners even if also related by
    # blood. The search below only follows parent links.
    if person1.handle == person2.handle:
        return "", -1, -1
    spouse_string = calc.is_spouse(db_handle, person1, person2)
    if spouse_string:
        return spouse_string, -1, -1

    graph = FamilyLinkGraph.from_db(db_handle)
    ancestry1, ancestry2, nearest = _nearest_common_ancestors(
        graph, PersonHandle(person1.handle), PersonHandle(person2.handle), depth
    )
    if not nearest:
        return "", -1, -1

    best = None
    for ancestor in nearest:
        line1 = ancestry1.line_down(ancestor)
        line2 = ancestry2.line_down(ancestor)
        # The chain from person1 up and down to person2, in the shape of a
        # blood path from find_connections. When the two lines leave the
        # ancestor through children of one of the ancestor's families, a
        # sibling step replaces the ancestor, so that the relationship is
        # through that family (full siblings, first cousins, ...) rather than
        # one parent.
        through_family = (
            len(line1) > 1
            and len(line2) > 1
            and _in_family_of(graph, ancestor, line1[1], line2[1])
        )
        if through_family:
            people = line1[:0:-1] + line2[1:]
            links = (
                [LinkType.PARENT] * (len(line1) - 2)
                + [LinkType.SIBLING]
                + [LinkType.CHILD] * (len(line2) - 2)
            )
        else:
            people = line1[::-1] + line2[1:]
            links = [LinkType.PARENT] * (len(line1) - 1) + [LinkType.CHILD] * (
                len(line2) - 1
            )
        # A family standing in for parents is replaced by a sibling step, and
        # the chain has the shape of a blood path, so neither check should
        # fail; if unexpected data makes one fail, skip the ancestor.
        if not all(person in graph for person in people):
            continue
        parsed = _parse_blood(calc, graph, people, links)
        if parsed is None:
            continue
        generations1, generations2, rel_a, rel_b = parsed
        # Like Gramps, among ancestors tied on the fewest generations prefer
        # a direct line, then birth over step or adoptive, then a couple over
        # one parent (first cousin over half first cousin). Gramps' remaining
        # order depends on its search, so prefer the more even split, then
        # fewer generations on person1's side, rather than handle order.
        key = (
            generations1 > 0 and generations2 > 0,
            not (calc.only_birth(rel_a) and calc.only_birth(rel_b)),
            not through_family,
            max(generations1, generations2),
            generations1,
        )
        if best is None or key < best[0]:
            best = (key, people, links, generations1, generations2)
    if best is None:
        return "", -1, -1
    _, people, links, generations1, generations2 = best
    label = _label(calc, db_handle, graph, people, links) or ""
    return label, generations1, generations2


def get_importers(extension: str | None = None):
    """Extract and return list of importers."""
    importers = []
    plugin_manager = BasePluginManager.get_instance()
    for plugin in plugin_manager.get_import_plugins():
        if extension is not None and extension != plugin.get_extension():
            continue
        if plugin.get_extension() in DISABLED_IMPORTERS:
            continue
        importer = {
            "name": plugin.get_name(),
            "description": plugin.get_description(),
            "extension": plugin.get_extension(),
            "module": plugin.get_module_name(),
        }
        importers.append(importer)
    return importers


def detect_gedcom_major_version(path: str) -> int:
    """Detect the GEDCOM version from a GEDCOM file.

    Args:
        path: Path to the GEDCOM file.

    Returns:
        The major version number (e.g., 5 or 7). Returns 0 if not found.

    This function parses the GEDCOM file header looking for the HEAD.GEDC.VERS
    tag. Other VERS tags in the header, like the exporting software's version
    in HEAD.SOUR.VERS, are ignored. It uses latin-1 encoding which is
    compatible with both GEDCOM 5.x (ANSEL) and GEDCOM 7.x (UTF-8) files.
    """
    with open(path, encoding="latin-1") as f:
        in_head = False
        in_gedc = False
        for i, line in enumerate(f):
            if i == 0:
                # UTF-8 byte order mark, decoded as latin-1
                line = line.removeprefix("\xef\xbb\xbf")
            parts = line.strip().split(maxsplit=2)
            if len(parts) < 2:
                continue

            level, tag = parts[0], parts[1]

            if level == "0":
                if tag == "HEAD":
                    in_head = True
                elif in_head:
                    break

            elif level == "1":
                in_gedc = in_head and tag == "GEDC"

            elif in_gedc and level == "2" and tag == "VERS" and len(parts) == 3:
                version = parts[2]
                match = re.search(r"\d+", version)
                gedcom_major_version = int(match.group()) if match else 0
                return gedcom_major_version

    return 0


def remove_mediapath_from_gramps_xml(file_name: FilenameOrPath) -> None:
    """Remove the <mediapath> tag from a Gramps XML file.

    This function handles both compressed (.gramps with gzip) and uncompressed
    Gramps XML files. The <mediapath> tag can cause import failures and needs
    to be removed before import.

    Args:
        file_name: Path to the Gramps XML file.
    """
    # Try to read as gzipped file first
    try:
        with gzip.open(file_name, "rb") as f:
            content = f.read()
        is_compressed = True
    except (OSError, gzip.BadGzipFile):
        # Not gzipped or can't read as gzip: fall back to plain file
        with open(file_name, "rb") as f:
            content = f.read()
        is_compressed = False

    # Remove the mediapath tag using regex
    # Match <mediapath>...</mediapath> or <mediapath/> (empty tag)
    # The pattern handles both multiline and single-line cases
    pattern = rb"<mediapath\s*>.*?</mediapath\s*>|<mediapath\s*/>"
    content_modified = re.sub(pattern, b"", content, flags=re.DOTALL)

    # Write back to the file
    if is_compressed:
        with gzip.open(file_name, "wb") as f:
            f.write(content_modified)
    else:
        with open(file_name, "wb") as f:
            f.write(content_modified)


MAX_IMPORT_REPORT_CHARS = 100_000


def truncate_import_report(
    messages: list[str], max_chars: int = MAX_IMPORT_REPORT_CHARS
) -> list[str]:
    """Truncate importer diagnostics to a size safe to keep in a task result.

    The GEDCOM importer emits its whole report as a single message with one
    line per problem, so its size is unbounded in the size of a bad input file
    and would otherwise end up verbatim in the Celery result backend. The
    report is truncated at line boundaries, keeping both ends: the beginning
    carries the importer's summary line, the end the most consequential
    findings - the GEDCOM importer only reports the records it had to
    synthesise for missing references after all line-level problems. A
    message counting the omitted lines takes the place of the middle.
    """
    if sum(len(message) for message in messages) <= max_chars:
        return messages
    # (message index, line) pairs, so kept lines can be regrouped by message
    lines = [
        (index, line)
        for index, message in enumerate(messages)
        for line in message.split("\n")
    ]
    budget = max_chars * 2 // 3
    head_end = 0
    while head_end < len(lines) and len(lines[head_end][1]) + 1 <= budget:
        budget -= len(lines[head_end][1]) + 1
        head_end += 1
    # the tail gets the rest, including what the head left unused
    budget += max_chars - max_chars * 2 // 3
    tail_start = len(lines)
    while tail_start > head_end and len(lines[tail_start - 1][1]) + 1 <= budget:
        budget -= len(lines[tail_start - 1][1]) + 1
        tail_start -= 1
    omitted = tail_start - head_end
    return [
        *_group_lines(lines[:head_end]),
        f"[Report truncated: {omitted} further lines omitted.]",
        *_group_lines(lines[tail_start:]),
    ]


def _group_lines(lines: list[tuple[int, str]]) -> list[str]:
    """Join consecutive lines from the same message back into one message."""
    messages: list[str] = []
    previous = None
    for index, line in lines:
        if index == previous:
            messages[-1] += "\n" + line
        else:
            messages.append(line)
            previous = index
    return messages


def _hide_dir(message: str, file_name: FilenameOrPath) -> str:
    """Strip the directory of `file_name` from an importer's message.

    Keeps the server's directory layout out of responses, consistent with
    `ErrorRaisingMixin.hidden_dir` for Gramps' own importers.
    """
    return message.replace(os.path.dirname(str(file_name)) + os.sep, "")


def run_import(
    db_handle: DbWriteBase,
    file_name: FilenameOrPath,
    extension: str,
    delete: bool = True,
    task: Optional[Task] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> list[str]:
    """Import a file.

    Returns the importer's diagnostic messages, if it emitted any, truncated to
    `MAX_IMPORT_REPORT_CHARS`. The GEDCOM 5.x importer reports every line it
    could not parse this way, the GEDCOM 7 importer everything it left out.
    Other importers generally return an empty list.

    Gramps' own importers report progress to `task`; the GEDCOM 7 importer
    calls `progress_cb` with the current and total number of steps instead.
    """
    if extension.lower() == "ged" and detect_gedcom_major_version(str(file_name)) == 7:
        try:
            report = gramps_gedcom7.import_gedcom(
                input_file=file_name, db=db_handle, progress=progress_cb
            )
        except ValueError as e:
            # ValueError indicates invalid file format or encoding (e.g., not UTF-8)
            abort_with_message(
                422, f"Invalid GEDCOM file: {_hide_dir(str(e), file_name)}"
            )
        except Exception as e:
            # Unexpected errors - log for debugging
            current_app.logger.exception("GEDCOM7 import failed with unexpected error")
            abort_with_message(500, f"Import failed: {_hide_dir(str(e), file_name)}")
        finally:
            if delete:
                try:
                    os.remove(file_name)
                except OSError as e:
                    # Log but don't let cleanup failures mask the import error
                    current_app.logger.warning(
                        f"Failed to delete temporary file {file_name}: {e}"
                    )
        return truncate_import_report(report.messages())
    if extension.lower() == "gramps":
        # Remove mediapath tag from Gramps XML files before import
        # This is necessary because the mediapath tag can cause import failures
        try:
            remove_mediapath_from_gramps_xml(file_name)
        except Exception as e:
            # Log the error but continue with import attempt
            current_app.logger.warning(
                f"Failed to remove mediapath tag from {file_name}: {e}"
            )
    plugin_manager = BasePluginManager.get_instance()
    for plugin in plugin_manager.get_import_plugins():
        if extension == plugin.get_extension():
            import_function = plugin.get_import_function()
            user: ImportUser | UserTaskProgress
            if task:
                user = UserTaskProgress(task=task)
            else:
                user = ImportUser()
            user.hidden_dir = os.path.dirname(str(file_name))
            user.error_messages = []
            try:
                result = import_function(db_handle, str(file_name), user)
            finally:
                if delete:
                    try:
                        os.remove(file_name)
                    except OSError as e:
                        # don't let cleanup failures mask the importer's error
                        current_app.logger.warning(
                            f"Failed to delete temporary file {file_name}: {e}"
                        )
            if not result:
                # The importers report unreadable input (corrupt file, invalid
                # XML, unsupported version) via notify_error and an empty
                # result, so this is the client's file, not a server fault.
                abort_with_message(
                    422, "\n\n".join(["Import failed", *user.error_messages])
                )
            return truncate_import_report(user.error_messages + user.info_messages)
    return []


def dry_run_import(
    file_name: FilenameOrPath,
    extension: str,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Optional[dict[str, Any]]:
    """Import a file into an in-memory database.

    Returns the resulting object counts plus the importer's diagnostic
    messages under `messages`, so a dry run can show what the real import
    would complain about before anything is written to the tree.
    `progress_cb` is passed on to `run_import`.
    """
    db_handle = make_database("sqlite")
    db_handle.load(":memory:")
    db_handle.set_feature("skip-import-additions", True)
    db_handle.set_prefixes(
        config.get("preferences.iprefix"),
        config.get("preferences.oprefix"),
        config.get("preferences.fprefix"),
        config.get("preferences.sprefix"),
        config.get("preferences.cprefix"),
        config.get("preferences.pprefix"),
        config.get("preferences.eprefix"),
        config.get("preferences.rprefix"),
        config.get("preferences.nprefix"),
    )
    try:
        messages = run_import(
            db_handle=db_handle,
            file_name=file_name,
            extension=extension,
            delete=False,
            progress_cb=progress_cb,
        )
        return {
            "people": db_handle.get_number_of_people(),
            "families": db_handle.get_number_of_families(),
            "sources": db_handle.get_number_of_sources(),
            "citations": db_handle.get_number_of_citations(),
            "events": db_handle.get_number_of_events(),
            "media": db_handle.get_number_of_media(),
            "places": db_handle.get_number_of_places(),
            "repositories": db_handle.get_number_of_repositories(),
            "notes": db_handle.get_number_of_notes(),
            "tags": db_handle.get_number_of_tags(),
            "messages": messages,
        }
    finally:
        db_handle.close()


def normalize_etag(etag: str | None) -> str | None:
    """Normalize an Etag"""
    if not etag:
        return None
    # Remove weak validator (W/) and suffix like :zstd or -gzip
    if "/" in etag:
        etag = etag.split("/", 1)[1]
    if ":" in etag:
        etag = etag.split(":", 1)[0]
    elif "-" in etag:
        etag = etag.split("-", 1)[0]
    etag = etag.strip('"')
    return etag


def etag_unchanged(etag: str) -> bool:
    """Check whether the if none match header agrees with the current etag.

    The header may carry a comma-separated list of validators. The wildcard
    `*` is not treated as a match.
    """
    header = request.headers.get("If-None-Match")
    if not header:
        return False
    return any(
        normalize_etag(candidate.strip()) == etag for candidate in header.split(",")
    )


def return_304_if_unchanged(response: Response, etag: str) -> Response:
    """Change the response status to 304 if the if none match header agrees
    with the current etag."""
    if etag_unchanged(etag):
        response.status = "304"
        response.response = ""
    return response
