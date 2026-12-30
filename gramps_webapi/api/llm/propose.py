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

"""Pydantic AI tools that propose changes for the user to approve.

The tools never write to the database. Each one adds a change to the
proposal and dry-runs all changes proposed so far, so later changes can
build on earlier ones and errors are reported to the model right away.

The model describes changes in a format of its own, close to the rendered
records it reads: Gramps IDs instead of handles, dates as text, and
convenience fields such as a person's birth. Fields that are not given are
kept, list items are added, and nothing the format cannot express is lost.
"""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from gramps.gen.datehandler import parser
from gramps.gen.db import DbTxn
from gramps.gen.db.base import DbWriteBase
from gramps.gen.errors import HandleError
from gramps.gen.lib import (
    ChildRef,
    Citation,
    Date,
    Event,
    EventRef,
    EventRoleType,
    EventType,
    Family,
    FamilyRelType,
    Note,
    NoteType,
    Person,
    Place,
    PlaceRef,
    PlaceType,
    Source,
    StyledText,
)
from gramps.gen.lib.grampstype import GrampsType
from gramps.gen.utils.id import create_id
from gramps.gen.utils.place import conv_lat_lon
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_ai import RunContext

from ...types import TransactionJson
from ..dry_run import dry_run
from ..resources.delete import delete_object_in_transaction
from ..resources.util import add_object, update_object
from ..util import get_logger
from .deps import AgentDeps, Change, Recipe
from .tools import log_tool_call

WRITE_PROPOSALS_PROMPT = """

You can propose changes to the database with the propose_change, propose_delete and propose_changes tools. Use propose_changes for several related changes, e.g. a new person and the family they belong to: it proposes them together, or not at all. Only propose changes when the user explicitly asks for a modification. Always look up the records involved before proposing a change, and if more than one record could be meant, ask the user which one instead of proposing anything. To cite a source, first add a citation (and the source, if it is not in the database), then reference the citation's Gramps ID. Likewise, if a place is not in the database, search for it and the places it lies in, add only the missing places, each enclosed by the next larger one, then reference the place's Gramps ID. To change a record, send only the fields that change. If any part of the request can't be expressed with the fields of the tools, propose nothing and tell the user what you can't do; they can make that change in the app themselves. Never put information into a field it doesn't belong in. Proposed changes are not applied: the user reviews and approves them in the app, so never claim that a change has been made. After proposing, describe the changes in plain language."""

DATE_HELP = (
    "date in English, e.g. '3 May 1850', 'about 1842', 'before 1900' or "
    "'between 1840 and 1845'; empty string to clear"
)


class _Data(BaseModel):
    """Base of the format: fields it doesn't have are errors, not ignored."""

    model_config = ConfigDict(extra="forbid")


class Fact(_Data):
    """An event of a person or family, e.g. a birth or marriage."""

    date: str | None = Field(default=None, description=DATE_HELP)
    place: str | None = Field(
        default=None,
        description="Gramps ID of an existing place; empty string to clear",
    )
    description: str | None = None
    citations: list[str] | None = Field(
        default=None, description="Gramps IDs of citations to add"
    )


class OtherEvent(Fact):
    """An event of a type without a field of its own, e.g. an occupation."""

    event_type: str = Field(
        description="standard event type in English, e.g. 'Baptism', 'Burial', "
        "'Occupation', 'Residence'"
    )


class PersonData(_Data):
    """A person."""

    object_type: Literal["person"]
    given_name: str | None = None
    surname: str | None = None
    call_name: str | None = Field(
        default=None, description="the given name the person was known by"
    )
    nickname: str | None = None
    title: str | None = Field(default=None, description="e.g. 'Dr.' or 'Sir'")
    suffix: str | None = Field(default=None, description="e.g. 'Jr.' or 'III'")
    gender: Literal["male", "female", "unknown"] | None = Field(
        default=None,
        description="set it whenever the request implies it, e.g. 'son', "
        "'daughter', 'wife' or 'husband'",
    )
    birth: Fact | None = None
    death: Fact | None = None
    events: list[OtherEvent] | None = Field(
        default=None, description="other events to add"
    )
    citations: list[str] | None = Field(
        default=None, description="Gramps IDs of citations to add"
    )
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


class FamilyData(_Data):
    """A family: a couple and their children."""

    object_type: Literal["family"]
    father: str | None = Field(default=None, description="Gramps ID of a person")
    mother: str | None = Field(default=None, description="Gramps ID of a person")
    children: list[str] | None = Field(
        default=None, description="Gramps IDs of children to add"
    )
    relationship: Literal["Married", "Unmarried", "Civil Union", "Unknown"] | None = (
        None
    )
    marriage: Fact | None = None
    events: list[OtherEvent] | None = Field(
        default=None, description="other events to add, e.g. 'Divorce'"
    )
    citations: list[str] | None = Field(
        default=None, description="Gramps IDs of citations to add"
    )
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


class EventData(Fact):
    """An existing event. New events are added to a person or family."""

    object_type: Literal["event"]
    event_type: str | None = Field(
        default=None, description="standard event type in English"
    )
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


class SourceData(_Data):
    """A source, e.g. a parish register or a book."""

    object_type: Literal["source"]
    title: str | None = Field(default=None, description="required for new sources")
    author: str | None = None
    publication_info: str | None = None
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


class CitationData(_Data):
    """A citation: where in a source something was found."""

    object_type: Literal["citation"]
    source: str | None = Field(
        default=None,
        description="Gramps ID of the source; required for new citations",
    )
    page: str | None = Field(
        default=None, description="location within the source, e.g. 'p. 12'"
    )
    date: str | None = Field(default=None, description=DATE_HELP)
    confidence: Literal["very low", "low", "normal", "high", "very high"] | None = None
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


class NoteData(_Data):
    """A note, e.g. a transcript or research notes."""

    object_type: Literal["note"]
    text: str | None = Field(default=None, description="required for new notes")
    note_type: str | None = Field(
        default=None,
        description="standard note type in English, e.g. 'General', "
        "'Research', 'Transcript'",
    )


class PlaceData(_Data):
    """A place, e.g. a city or a parish, usually inside another place."""

    object_type: Literal["place"]
    name: str | None = Field(
        default=None,
        description="the place's own name without the places it lies in, e.g. "
        "'Copenhagen', not 'Copenhagen, Denmark'; required for new places",
    )
    place_type: str | None = Field(
        default=None,
        description="standard place type in English, e.g. 'City', 'Village', "
        "'Parish', 'County', 'State', 'Country'",
    )
    enclosed_by: str | None = Field(
        default=None,
        description="Gramps ID of the place it lies in, e.g. the country of a "
        "city; added to the places it lies in",
    )
    latitude: str | None = Field(
        default=None, description="e.g. '55.68'; give it with the longitude"
    )
    longitude: str | None = Field(
        default=None, description="e.g. '12.57'; give it with the latitude"
    )
    citations: list[str] | None = Field(
        default=None, description="Gramps IDs of citations to add"
    )
    notes: list[str] | None = Field(
        default=None, description="Gramps IDs of notes to add"
    )


ObjectData = Annotated[
    PersonData
    | FamilyData
    | EventData
    | PlaceData
    | SourceData
    | CitationData
    | NoteData,
    Field(discriminator="object_type"),
]

CONFIDENCE = {
    "very low": Citation.CONF_VERY_LOW,
    "low": Citation.CONF_LOW,
    "normal": Citation.CONF_NORMAL,
    "high": Citation.CONF_HIGH,
    "very high": Citation.CONF_VERY_HIGH,
}

GENDER = {
    "male": Person.MALE,
    "female": Person.FEMALE,
    "unknown": Person.UNKNOWN,
}


class ProposalError(ValueError):
    """A proposed change cannot be applied."""


# a reference to the record added by an earlier change of the same list, e.g. #1
PLACEHOLDER = re.compile(r"#(\d+)")

# while a list of changes is applied: placeholder -> handle of the new record
_placeholders: ContextVar[dict[str, str] | None] = ContextVar(
    "placeholders", default=None
)


def _get_placeholder(db: DbWriteBase, class_name: str, placeholder: str) -> Any:
    """Get the record added by an earlier change of the list, or fail."""
    handle = (_placeholders.get() or {}).get(placeholder)
    if handle is None:
        raise ProposalError(
            f"'{placeholder}' does not refer to a record added earlier in the "
            "same list of changes."
        )
    try:
        return db.method("get_%s_from_handle", class_name)(handle)
    except HandleError as exc:
        raise ProposalError(
            f"'{placeholder}' does not refer to a {class_name.lower()}."
        ) from exc


def _get(db: DbWriteBase, class_name: str, gramps_id: str) -> Any:
    """Get an object by its Gramps ID or a placeholder, or fail."""
    if PLACEHOLDER.fullmatch(gramps_id):
        return _get_placeholder(db, class_name, gramps_id)
    obj = db.method("get_%s_from_gramps_id", class_name)(gramps_id)
    if obj is None:
        raise ProposalError(
            f"No {class_name.lower()} found with Gramps ID '{gramps_id}'."
        )
    return obj


def _handle(db: DbWriteBase, class_name: str, gramps_id: str) -> str:
    """Get the handle of an object by its Gramps ID; empty for no ID."""
    return _get(db, class_name, gramps_id).handle if gramps_id else ""


def _parse_date(text: str) -> Date:
    """Parse a date, or fail. An empty text gives an empty date."""
    date = parser.parse(text)
    if text and not date.is_valid():
        raise ProposalError(f"Cannot parse the date '{text}'. Use e.g. {DATE_HELP}.")
    return date


def _standard_type(type_class: type[GrampsType], name: str) -> GrampsType:
    """Get a standard Gramps type by its English name, or fail."""
    for xml_str in type_class().get_standard_xml():
        if xml_str.lower() == name.strip().lower():
            gramps_type = type_class()
            gramps_type.set_from_xml_str(xml_str)
            return gramps_type
    raise ProposalError(
        f"Unknown type '{name}'. Use one of: "
        + ", ".join(type_class().get_standard_xml())
    )


def _add_references(
    db: DbWriteBase, obj: Any, class_name: str, gramps_ids: list[str] | None
) -> None:
    """Add citations or notes to an object, unless it has them already."""
    for gramps_id in gramps_ids or []:
        handle = _handle(db, class_name, gramps_id)
        if class_name == "Citation":
            obj.add_citation(handle)
        else:
            obj.add_note(handle)


def _set_fact(db: DbWriteBase, event: Event, fact: Fact) -> None:
    """Set the fields of an event that are given."""
    if fact.date is not None:
        event.set_date_object(_parse_date(fact.date))
    if fact.place is not None:
        event.set_place_handle(_handle(db, "Place", fact.place))
    if fact.description is not None:
        event.set_description(fact.description)
    _add_references(db, event, "Citation", fact.citations)


def _add_event(
    db: DbWriteBase,
    trans: DbTxn,
    obj: Person | Family,
    event_type: EventType,
    fact: Fact,
) -> None:
    """Add a new event to a person (as primary) or family (as family)."""
    event = Event()
    event.set_handle(create_id())
    event.set_type(event_type)
    _set_fact(db, event, fact)
    add_object(db, event, trans)
    event_ref = EventRef()
    event_ref.set_reference_handle(event.handle)
    if isinstance(obj, Family):
        event_ref.set_role(EventRoleType(EventRoleType.FAMILY))
    obj.add_event_ref(event_ref)


def _set_event_of_type(
    db: DbWriteBase,
    trans: DbTxn,
    obj: Person | Family,
    event_type: int,
    fact: Fact,
) -> None:
    """Change the event of a type, e.g. the birth, or add it if there is none.

    For a person, the event is the one the birth or death index points to; for
    a family, the first one of the type in which the family has the family
    role.
    """
    event_ref = None
    if isinstance(obj, Person):
        event_ref = (
            obj.get_birth_ref()
            if event_type == EventType.BIRTH
            else obj.get_death_ref()
        )
    else:
        for ref in obj.get_event_ref_list():
            event = db.get_event_from_handle(ref.ref)
            if event.get_type() == event_type and ref.get_role().is_family():
                event_ref = ref
                break
    if event_ref is None:
        _add_event(db, trans, obj, EventType(event_type), fact)
        return
    event = db.get_event_from_handle(event_ref.ref)
    _set_fact(db, event, fact)
    update_object(db, event, trans)


def _set_events(
    db: DbWriteBase, trans: DbTxn, obj: Person | Family, events: list[OtherEvent]
) -> None:
    """Add other events to a person or family, unless they exist already."""
    fields = (
        {EventType.MARRIAGE: "marriage"}
        if isinstance(obj, Family)
        else {EventType.BIRTH: "birth", EventType.DEATH: "death"}
    )
    existing = [db.get_event_from_handle(ref.ref) for ref in obj.get_event_ref_list()]
    for other in events:
        event_type = _standard_type(EventType, other.event_type)
        if event_type.value in fields:
            raise ProposalError(
                f"Use the {fields[event_type.value]} field for a "
                f"{event_type.xml_str()} event, not events."
            )
        date = _parse_date(other.date or "")
        for event in existing:
            if (
                event.get_type() == event_type
                and event.get_date_object().is_equal(date)
                and event.get_description() == (other.description or "")
            ):
                raise ProposalError(
                    f"The {event_type.xml_str()} event {event.gramps_id} exists "
                    "already. Events are added, so only send new ones; change "
                    "existing events through their own Gramps ID."
                )
        _add_event(db, trans, obj, event_type, other)


def _apply_person(
    db: DbWriteBase, trans: DbTxn, person: Person, data: PersonData
) -> None:
    """Set the given fields of a person, without committing it."""
    name = person.get_primary_name()
    if data.given_name is not None:
        name.set_first_name(data.given_name)
    if data.surname is not None:
        name.get_primary_surname().set_surname(data.surname)
    if data.call_name is not None:
        name.set_call_name(data.call_name)
    if data.nickname is not None:
        name.set_nick_name(data.nickname)
    if data.title is not None:
        name.set_title(data.title)
    if data.suffix is not None:
        name.set_suffix(data.suffix)
    if data.gender is not None:
        person.set_gender(GENDER[data.gender])
    if data.birth is not None:
        _set_event_of_type(db, trans, person, EventType.BIRTH, data.birth)
    if data.death is not None:
        _set_event_of_type(db, trans, person, EventType.DEATH, data.death)
    _set_events(db, trans, person, data.events or [])
    _add_references(db, person, "Citation", data.citations)
    _add_references(db, person, "Note", data.notes)
    # the indices of new birth or death events
    db.set_birth_death_index(person)


def _apply_family(
    db: DbWriteBase, trans: DbTxn, family: Family, data: FamilyData
) -> None:
    """Set the given fields of a family, without committing it."""
    if data.father is not None:
        family.set_father_handle(_handle(db, "Person", data.father) or None)
    if data.mother is not None:
        family.set_mother_handle(_handle(db, "Person", data.mother) or None)
    existing = {ref.ref for ref in family.get_child_ref_list()}
    for gramps_id in data.children or []:
        handle = _handle(db, "Person", gramps_id)
        if handle not in existing:
            child_ref = ChildRef()
            child_ref.set_reference_handle(handle)
            family.add_child_ref(child_ref)
    if data.relationship is not None:
        family.set_relationship(_standard_type(FamilyRelType, data.relationship))
    if data.marriage is not None:
        _set_event_of_type(db, trans, family, EventType.MARRIAGE, data.marriage)
    _set_events(db, trans, family, data.events or [])
    _add_references(db, family, "Citation", data.citations)
    _add_references(db, family, "Note", data.notes)


def _apply_event(db: DbWriteBase, event: Event, data: EventData) -> None:
    """Set the given fields of an event, without committing it."""
    if data.event_type is not None:
        event.set_type(_standard_type(EventType, data.event_type))
    _set_fact(db, event, data)
    _add_references(db, event, "Note", data.notes)


def _enclose(db: DbWriteBase, place: Place, gramps_id: str) -> None:
    """Add a place that encloses the place, unless it does already."""
    enclosing = _get(db, "Place", gramps_id)
    # the place must not end up enclosing itself
    handle, seen = enclosing.handle, set()
    while handle and handle not in seen:
        if handle == place.handle:
            raise ProposalError(
                f"Place {gramps_id} lies in this place, so it cannot enclose it."
            )
        seen.add(handle)
        refs = db.get_place_from_handle(handle).get_placeref_list()
        handle = refs[0].ref if refs else ""
    if enclosing.handle in {ref.ref for ref in place.get_placeref_list()}:
        return
    place_ref = PlaceRef()
    place_ref.set_reference_handle(enclosing.handle)
    place.add_placeref(place_ref)


def _check_new_place(db: DbWriteBase, data: PlaceData) -> None:
    """Fail if the new place exists already, in the tree or the proposal.

    A place with the same name and type is the same place if both lie in the
    same place, or either lies in no place. Places of the same name in
    different places, e.g. two cities called Springfield, are not.
    """
    name = (data.name or "").strip().casefold()
    place_type = _standard_type(PlaceType, data.place_type) if data.place_type else None
    enclosing = _handle(db, "Place", data.enclosed_by or "")
    for place in db.iter_places():
        if place.get_name().get_value().strip().casefold() != name:
            continue
        if place_type is not None and place.get_type() != place_type:
            continue
        enclosed_by = {ref.ref for ref in place.get_placeref_list()}
        if enclosing and enclosed_by and enclosing not in enclosed_by:
            continue
        raise ProposalError(
            f"The place {place.gramps_id} ({place.get_name().get_value()}) exists "
            "already. Reference it instead, or change it by its Gramps ID, e.g. "
            "to set the place it lies in."
        )


def _apply_place(db: DbWriteBase, place: Place, data: PlaceData) -> None:
    """Set the given fields of a place, without committing it."""
    if data.name is not None:
        place.get_name().set_value(data.name)
    if data.place_type is not None:
        place.set_type(_standard_type(PlaceType, data.place_type))
    if data.enclosed_by is not None:
        _enclose(db, place, data.enclosed_by)
    if data.latitude is not None or data.longitude is not None:
        latitude, longitude = conv_lat_lon(
            data.latitude or "", data.longitude or "", "D.D8"
        )
        if latitude is None or longitude is None:
            raise ProposalError(
                "Give the latitude and longitude together, in degrees, "
                "e.g. '55.68' and '12.57'."
            )
        place.set_latitude(latitude)
        place.set_longitude(longitude)
    _add_references(db, place, "Citation", data.citations)
    _add_references(db, place, "Note", data.notes)


def _apply_source(db: DbWriteBase, source: Source, data: SourceData) -> None:
    """Set the given fields of a source, without committing it."""
    if data.title is not None:
        source.set_title(data.title)
    if data.author is not None:
        source.set_author(data.author)
    if data.publication_info is not None:
        source.set_publication_info(data.publication_info)
    _add_references(db, source, "Note", data.notes)


def _apply_citation(db: DbWriteBase, citation: Citation, data: CitationData) -> None:
    """Set the given fields of a citation, without committing it."""
    if data.source is not None:
        citation.set_reference_handle(_handle(db, "Source", data.source))
    if data.page is not None:
        citation.set_page(data.page)
    if data.date is not None:
        citation.set_date_object(_parse_date(data.date))
    if data.confidence is not None:
        citation.set_confidence_level(CONFIDENCE[data.confidence])
    _add_references(db, citation, "Note", data.notes)


def _apply_note(note: Note, data: NoteData) -> None:
    """Set the given fields of a note, without committing it."""
    if data.text is not None:
        note.set_styledtext(StyledText(data.text))
    if data.note_type is not None:
        note.set_type(_standard_type(NoteType, data.note_type))


NEW_OBJECTS = {
    "person": Person,
    "family": Family,
    "place": Place,
    "source": Source,
    "citation": Citation,
    "note": Note,
}


def _apply(db: DbWriteBase, trans: DbTxn, obj: Any, data: ObjectData) -> None:
    """Set the given fields of an object, without committing it."""
    if isinstance(data, PersonData):
        _apply_person(db, trans, obj, data)
    elif isinstance(data, FamilyData):
        _apply_family(db, trans, obj, data)
    elif isinstance(data, EventData):
        _apply_event(db, obj, data)
    elif isinstance(data, PlaceData):
        _apply_place(db, obj, data)
    elif isinstance(data, SourceData):
        _apply_source(db, obj, data)
    elif isinstance(data, CitationData):
        _apply_citation(db, obj, data)
    else:
        _apply_note(obj, data)


def _check_required(data: ObjectData) -> None:
    """Fail if a field required for new objects is missing."""
    if isinstance(data, PersonData) and not (data.given_name or data.surname):
        # usually meant to change an existing person
        raise ProposalError(
            "A new person needs a given name or surname. To change an existing "
            "person, e.g. to add an event, pass their Gramps ID."
        )
    if isinstance(data, PlaceData) and not data.name:
        raise ProposalError("A new place needs a name.")
    if isinstance(data, SourceData) and not data.title:
        raise ProposalError("A new source needs a title.")
    if isinstance(data, CitationData) and not data.source:
        raise ProposalError("A new citation needs a source.")
    if isinstance(data, NoteData) and not data.text:
        raise ProposalError("A new note needs a text.")


def _effect(transaction: TransactionJson) -> list[tuple]:
    """What a transaction changes, apart from the last-changed timestamps."""

    def state(obj: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if obj is None else {k: v for k, v in obj.items() if k != "change"}

    effect = []
    for item in transaction:
        old, new = state(item["old"]), state(item["new"])
        if item["type"] == "update" and old == new:
            continue
        effect.append((item["type"], item["_class"], item["handle"], new))
    return effect


def _propose(
    ctx: RunContext[AgentDeps],
    tool: str,
    recipe: Recipe,
    summaries: list[str],
) -> TransactionJson | str:
    """Add a change to the proposal if all changes so far can be applied.

    Returns the dry-run transaction, or an error message for the model.
    """
    proposal = ctx.deps.proposal
    if proposal is None:
        # the tools are only registered when proposals are allowed
        return "Proposing changes is not enabled."
    if ctx.deps.progress_callback:
        ctx.deps.progress_callback(tool, "Preparing changes...")
    changes = [*proposal.changes, build_change(recipe)]

    def apply(db: DbWriteBase, trans: DbTxn) -> None:
        for each in changes:
            each(db, trans)

    try:
        transaction = dry_run(ctx.deps.tree, ctx.deps.user_id, apply)
    except ValueError as exc:
        # includes ProposalError and errors of add_object/update_object
        return f"Nothing was proposed: {exc}"
    except Exception:  # pylint: disable=broad-except
        get_logger().exception("Error while preparing a proposal in %s", tool)
        return "Nothing was proposed: an unexpected error occurred."
    if _effect(transaction) == _effect(proposal.transaction):
        return "Nothing was proposed: this would not change anything."
    proposal.changes = changes
    proposal.recipes = [*proposal.recipes, recipe]
    proposal.summaries.extend(summaries)
    proposal.transaction = transaction
    return transaction


def _new_gramps_id(transaction: TransactionJson, handle: str) -> str:
    """The Gramps ID a new object got in the dry run."""
    return next(
        item["new"]["gramps_id"] for item in transaction if item["handle"] == handle
    )


def _resolve(value: Any, gramps_ids: dict[str, str]) -> Any:
    """Replace the placeholders in the data by the Gramps IDs they stand for."""
    if isinstance(value, dict):
        return {key: _resolve(item, gramps_ids) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, gramps_ids) for item in value]
    if isinstance(value, str):
        return gramps_ids.get(value, value)
    return value


def _describe(data: ObjectData, gramps_ids: dict[str, str] | None = None) -> str:
    """The given fields of the data, for the summary."""
    fields = data.model_dump(exclude_none=True, exclude={"object_type"})
    return json.dumps(_resolve(fields, gramps_ids or {}), ensure_ascii=False)


def _check_add(data: ObjectData) -> None:
    """Fail if the data cannot describe a new object."""
    if isinstance(data, EventData):
        raise ProposalError("add events through the person or family they belong to.")
    _check_required(data)


def _check_update(data: ObjectData) -> None:
    """Fail if the data changes nothing."""
    if not data.model_dump(exclude_none=True, exclude={"object_type"}):
        raise ProposalError("no field to change was given.")


def _add_change(data: ObjectData, handle: str) -> Change:
    """The change that adds a new object with the given handle."""

    def change(db: DbWriteBase, trans: DbTxn) -> None:
        if isinstance(data, PlaceData):
            # the database includes the places proposed earlier
            _check_new_place(db, data)
        obj = NEW_OBJECTS[data.object_type]()
        obj.set_handle(handle)
        _apply(db, trans, obj, data)
        add_object(db, obj, trans)

    return change


def _update_change(data: ObjectData, gramps_id: str) -> Change:
    """The change that changes an existing object."""
    class_name = data.object_type.capitalize()

    def change(db: DbWriteBase, trans: DbTxn) -> None:
        obj = _get(db, class_name, gramps_id)
        _apply(db, trans, obj, data)
        update_object(db, obj, trans)

    return change


def _delete_change(object_type: str, gramps_id: str) -> Change:
    """The change that deletes an object."""
    class_name = object_type.capitalize()

    def change(db: DbWriteBase, trans: DbTxn) -> None:
        obj = _get(db, class_name, gramps_id)
        delete_object_in_transaction(db, obj.handle, class_name, trans)

    return change


_OBJECT_DATA: TypeAdapter[ObjectData] = TypeAdapter(ObjectData)


def _dump(data: ObjectData) -> dict[str, Any]:
    """The given fields of the data, to be stored in a recipe."""
    return data.model_dump(mode="json", exclude_none=True)


def build_change(recipe: Recipe) -> Change:
    """The change a recipe describes.

    Recipes can be stored, so a proposal can be rebuilt in a later request.
    The data is validated again, and new objects keep their handles.
    """
    op = recipe["op"]
    if op == "list":
        return _list_change(
            [(build_change(item), item.get("handle", "")) for item in recipe["items"]]
        )
    if op == "delete":
        return _delete_change(recipe["object_type"], recipe["gramps_id"])
    data = _OBJECT_DATA.validate_python(recipe["data"])
    if op == "add":
        return _add_change(data, recipe["handle"])
    return _update_change(data, recipe["gramps_id"])


def _add_recipe(data: ObjectData) -> Recipe:
    """The recipe of adding a new object, with a new handle."""
    return {"op": "add", "data": _dump(data), "handle": create_id()}


def _update_recipe(data: ObjectData, gramps_id: str) -> Recipe:
    return {"op": "update", "data": _dump(data), "gramps_id": gramps_id}


def _delete_recipe(object_type: str, gramps_id: str) -> Recipe:
    return {"op": "delete", "object_type": object_type, "gramps_id": gramps_id}


def _add(ctx: RunContext[AgentDeps], data: ObjectData) -> str:
    """Propose adding a new object."""
    try:
        _check_add(data)
    except ProposalError as exc:
        return f"Nothing was proposed: {exc}"
    recipe = _add_recipe(data)
    result = _propose(
        ctx,
        "propose_change",
        recipe,
        [f"Add {data.object_type}: {_describe(data)}"],
    )
    if isinstance(result, str):
        return result
    gramps_id = _new_gramps_id(result, recipe["handle"])
    return f"Proposed (not applied yet): add {data.object_type} {gramps_id}."


def _update(ctx: RunContext[AgentDeps], data: ObjectData, gramps_id: str) -> str:
    """Propose changing an existing object."""
    try:
        _check_update(data)
    except ProposalError as exc:
        return f"Nothing was proposed: {exc}"
    summary = f"Change {data.object_type} {gramps_id}: {_describe(data)}"
    result = _propose(ctx, "propose_change", _update_recipe(data, gramps_id), [summary])
    if isinstance(result, str):
        return result
    return f"Proposed (not applied yet): change {data.object_type} {gramps_id}."


@log_tool_call
def propose_change(
    ctx: RunContext[AgentDeps], data: ObjectData, gramps_id: str = ""
) -> str:
    """Propose adding a new record, or changing an existing one.

    Nothing is written: the user reviews and approves the change in the app.
    Without a Gramps ID, a new person, family, place, source, citation or note
    is added; events are added through the person or family they belong to
    (birth, death, marriage or events). With a Gramps ID, the existing person,
    family, event, place, source, citation or note is changed: only the fields given
    are changed, and list items are added to the existing ones. For a
    person's birth or death, or a family's marriage, the existing event is
    changed, or a new one is added if there is none. A changed event changes
    for everyone who shares it. References to other records use their Gramps
    IDs, including records added by earlier proposals.

    Args:
        data: The fields of the new record, or the fields to change
        gramps_id: Gramps ID of the record to change (e.g., "I0044"); empty
            to add a new record

    Returns:
        What was proposed, including a new record's Gramps ID, or why nothing
        was proposed.
    """
    if gramps_id:
        return _update(ctx, data, gramps_id)
    return _add(ctx, data)


ObjectType = Literal["person", "family", "event", "place", "source", "citation", "note"]


@log_tool_call
def propose_delete(
    ctx: RunContext[AgentDeps],
    object_type: ObjectType,
    gramps_id: str,
) -> str:
    """Propose deleting a person, family, event, place, source, citation or note.

    Nothing is written: the user reviews and approves the change in the app.
    References to the object are removed from other records. Only propose
    this if the user explicitly asked to delete this record.

    Args:
        object_type: Type of the object to delete
        gramps_id: Gramps ID of the object (e.g., "E0123")

    Returns:
        What was proposed, or why nothing was proposed.
    """
    summary = f"Delete {object_type} {gramps_id}"
    result = _propose(
        ctx, "propose_delete", _delete_recipe(object_type, gramps_id), [summary]
    )
    if isinstance(result, str):
        return result
    return f"Proposed (not applied yet): delete {object_type} {gramps_id}."


PLACEHOLDER_HELP = "or '#n' for the record added by change n of the same list"

MAX_CHANGES = 50


class ChangeItem(_Data):
    """Add a record, or change an existing one, as propose_change does."""

    op: Literal["change"]
    data: ObjectData = Field(
        description="the fields of the new record, or the fields to change; "
        f"references take Gramps IDs, {PLACEHOLDER_HELP}"
    )
    gramps_id: str = Field(
        default="",
        description=f"Gramps ID of the record to change, {PLACEHOLDER_HELP}; "
        "empty to add a new record",
    )


class DeleteItem(_Data):
    """Delete a record, as propose_delete does."""

    op: Literal["delete"]
    object_type: ObjectType
    gramps_id: str = Field(description=f"Gramps ID of the record, {PLACEHOLDER_HELP}")


ListItem = Annotated[ChangeItem | DeleteItem, Field(discriminator="op")]
ChangeList = Annotated[list[ListItem], Field(min_length=1, max_length=MAX_CHANGES)]


def _list_change(items: list[tuple[Change, str]]) -> Change:
    """One change that applies a list of changes in order.

    Each item is a change and the handle of the object it adds, if any. While
    the list is applied, '#n' refers to the object added by change n.
    """

    def change(db: DbWriteBase, trans: DbTxn) -> None:
        placeholders: dict[str, str] = {}
        token = _placeholders.set(placeholders)
        try:
            for number, (each, handle) in enumerate(items, 1):
                try:
                    each(db, trans)
                except ValueError as exc:
                    raise ProposalError(f"Change {number}: {exc}") from exc
                if handle:
                    placeholders[f"#{number}"] = handle
        finally:
            _placeholders.reset(token)

    return change


def _summary(item: ChangeItem | DeleteItem, gramps_ids: dict[str, str]) -> str:
    """The summary of a change of a list, with placeholders resolved."""
    if isinstance(item, DeleteItem):
        gramps_id = gramps_ids.get(item.gramps_id, item.gramps_id)
        return f"Delete {item.object_type} {gramps_id}"
    if not item.gramps_id:
        return f"Add {item.data.object_type}: {_describe(item.data, gramps_ids)}"
    gramps_id = gramps_ids.get(item.gramps_id, item.gramps_id)
    return (
        f"Change {item.data.object_type} {gramps_id}: "
        f"{_describe(item.data, gramps_ids)}"
    )


@log_tool_call
def propose_changes(
    ctx: RunContext[AgentDeps],
    changes: ChangeList,
) -> str:
    """Propose a list of changes at once: additions, changes and deletions.

    Nothing is written: the user reviews and approves the changes in the app.
    Each change works as in propose_change (op "change") or propose_delete
    (op "delete"). The changes are applied in order and proposed together, or
    not at all. A record added by an earlier change of the list has no Gramps
    ID yet: refer to it as '#n', where n is the number of that change,
    counted from 1. For example, to add a child to a family, add the person
    in change 1 and give the family the children ["#1"] in change 2.

    Args:
        changes: The changes, in the order they are applied

    Returns:
        What was proposed, with the Gramps IDs of new records, or why nothing
        was proposed.
    """
    items: list[Recipe] = []
    for number, item in enumerate(changes, 1):
        try:
            if isinstance(item, DeleteItem):
                items.append(_delete_recipe(item.object_type, item.gramps_id))
            elif item.gramps_id:
                _check_update(item.data)
                items.append(_update_recipe(item.data, item.gramps_id))
            else:
                _check_add(item.data)
                items.append(_add_recipe(item.data))
        except ProposalError as exc:
            return f"Nothing was proposed: Change {number}: {exc}"
    result = _propose(ctx, "propose_changes", {"op": "list", "items": items}, [])
    if isinstance(result, str):
        return result
    gramps_ids = {
        f"#{number}": _new_gramps_id(result, item["handle"])
        for number, item in enumerate(items, 1)
        if item["op"] == "add"
    }
    # the summaries are only known now, with the new Gramps IDs
    assert ctx.deps.proposal is not None  # else _propose returned an error
    ctx.deps.proposal.summaries.extend(_summary(item, gramps_ids) for item in changes)
    lines = []
    for number, item in enumerate(changes, 1):
        placeholder = f"#{number}"
        if isinstance(item, ChangeItem) and placeholder in gramps_ids:
            what = f"add {item.data.object_type} {gramps_ids[placeholder]}"
        elif isinstance(item, DeleteItem):
            gramps_id = gramps_ids.get(item.gramps_id, item.gramps_id)
            what = f"delete {item.object_type} {gramps_id}"
        else:
            gramps_id = gramps_ids.get(item.gramps_id, item.gramps_id)
            what = f"change {item.data.object_type} {gramps_id}"
        lines.append(f"{number}. {what}")
    return "Proposed (not applied yet):\n" + "\n".join(lines)
