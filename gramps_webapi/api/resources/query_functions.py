#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      Douglas Blank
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

"""The functions GOQL expressions can call here: `ancestors(...)` and
`descendants(...)` through families, `enclosed_by(...)` and `encloses(...)`
through places.

    handle in ancestors(gramps_id='I0044')
    father in descendants(handle=Env.HOME_PERSON, generations=3)
    handle in ancestors(gramps_id='I0044', blood_only=True)
    handle in descendants(gramps_id=['I0044', 'I0051'])
    place in enclosed_by(gramps_id='P0042')
    handle in encloses(gramps_id='P0101')

GOQL can't climb a tree itself, so it hands each call to these functions
before the query runs and uses the handles they return as a list (see
`gramps_object_query_language.functions`).

Privacy: they read through the database the query runs against, with
`FamilyLinkGraph.from_db`, so a proxy or `RestrictedDb` decides who is in
the tree. A person the user can't see is left out, and so is everyone
reached only through them: the walk stops there. A starting person who is
hidden gets the same empty answer as one who doesn't exist. Only handles
are returned.

`ancestors` and `descendants` can start from several people at once, up to
MAX_START: the walk then starts from all of them together, so ancestry
they share is read once, and each person found is returned once. A
starting person is in the answer when another one reaches them (in
`ancestors(gramps_id=['kid', 'dad'])`, dad is kid's ancestor).

`blood_only=True` follows only birth links -- a child's `frel`/`mrel` of
Birth -- leaving out adoptive, step and foster parents and children. It is
worked out from `FamilyLinkGraph.parent_code` (as the shortest-path filter
does) because the graph has no blood-only walk of its own; if Gramps core
gains one, only `_parents`/`_children` below change.

`enclosed_by(gramps_id='P0042')` is every place inside P0042 at any depth
(its towns, their villages, ...), and `encloses(...)` every place a place
lies within (county, state, country). Like Gramps' "Places enclosed by
another place" rule they follow every place a place is listed as being
in, whatever the dates on those links, and neither counts the starting
place. The name `enclosed_by` is shared with a place's `enclosed_by`
link, the one place directly above; GOQL keeps the two apart (a call is
the function). A place the user can't see stops the walk the same way a
person does.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from gramps.gen.errors import HandleError
from gramps.gen.lib import Place
from gramps.gen.relationship import RelationshipCalculator
from gramps_object_query_language.functions import (
    Param,
    QueryFunction,
    QueryFunctionError,
)

from ...future_gramps.relationship_path import FamilyLinkGraph
from ...types import Handle

#: `gramps_id=`/`handle=` as GOQL passes them: a tuple, or (called
#: directly) one string; `None` for the one not given.
Starts = Optional[Union[str, Tuple[str, ...]]]

#: The most handles all of one query's calls may return together. Each
#: handle is bound into the query's SQL as a parameter of its own, so this
#: keeps a query well under SQLite's limit on them (32,766 in a stock
#: build), keeps the SQL quick, and bounds how much one request can make
#: the server walk. A call repeated with the same arguments counts once.
MAX_HANDLES = 10_000

#: The most people one `ancestors`/`descendants` call may start from. Each
#: is looked up before the walk; the walk itself is bounded by MAX_HANDLES.
MAX_START = 1_000

#: No `generations=` means every generation; MAX_HANDLES still ends a walk
#: that reaches too many people.
_GENERATIONS = Param("generations", int, None, min=1)
_BLOOD_ONLY = Param("blood_only", bool, False)

# only used for the codes parent_code returns
_CALC = RelationshipCalculator()
_BIRTH_CODES = (_CALC.REL_FATHER, _CALC.REL_MOTHER)


def _is_birth_link(graph: FamilyLinkGraph, child: Handle, parent: Handle) -> bool:
    return graph.parent_code(_CALC, child, parent) in _BIRTH_CODES


def _parents(graph: FamilyLinkGraph, handle: Handle, blood_only: bool) -> List[Handle]:
    return [
        parent
        for parent in graph.parents(handle)
        if not blood_only or _is_birth_link(graph, handle, parent)
    ]


def _children(graph: FamilyLinkGraph, handle: Handle, blood_only: bool) -> List[Handle]:
    return [
        child
        for child in graph.children(handle)
        if not blood_only or _is_birth_link(graph, child, handle)
    ]


def _start_record(
    db: Any, table: str, gramps_id: Optional[str], handle: Optional[str]
) -> Any:
    """The starting person or place, or `None` if it doesn't exist or the
    user can't see it -- the two look the same from outside."""
    try:
        if gramps_id is not None:
            return getattr(db, f"get_{table}_from_gramps_id")(gramps_id)
        return getattr(db, f"get_{table}_from_handle")(handle)
    except HandleError:
        return None


def _starts(db: Any, gramps_id: Starts, handle: Starts) -> List[Handle]:
    """The starting people's handles, in order, leaving out any that don't
    exist or the user can't see -- see `_start_record`. GOQL passes a
    tuple; one string is taken as a tuple of one."""
    by_id = gramps_id is not None
    names = gramps_id if by_id else handle
    if isinstance(names, str):
        names = (names,)
    starts: Dict[Handle, None] = {}  # in order, each once
    for name in names or ():
        if by_id:
            person = _start_record(db, "person", name, None)
        else:
            person = _start_record(db, "person", None, name)
        if person is not None:
            starts[person.handle] = None
    return list(starts)


def _too_many(name: str, kind: str, limit: int, hint: str) -> QueryFunctionError:
    """The error for a walk that reached more than `limit` records, `limit`
    being what is left of MAX_HANDLES after the query's other calls."""
    if limit == MAX_HANDLES:
        return QueryFunctionError(
            f"{name}() reached more than {MAX_HANDLES:,} {kind}; {hint}"
        )
    return QueryFunctionError(
        f"{name}() and this query's other calls reached more than "
        f"{MAX_HANDLES:,} records together; {hint}, or call fewer functions"
    )


def _walk(
    name: str,
    db: Any,
    step: Callable[[FamilyLinkGraph, Handle, bool], List[Handle]],
    gramps_id: Starts,
    handle: Starts,
    generations: Optional[int],
    blood_only: bool,
    limit: int,
) -> List[Handle]:
    """Everyone `generations` steps or fewer from any of the starting
    people (all generations if `None`), each once however many ways they
    are reached. A starting person is left out unless another one reaches
    them; one starting person alone is always left out. Raises
    QueryFunctionError past `limit` people."""
    starts = _starts(db, gramps_id, handle)
    if not starts:
        return []
    graph = FamilyLinkGraph.from_db(db)
    # `seen`: walked already, or about to be; `found`: the answer
    seen = set(starts)
    found: set = set()
    layer = starts
    climbed = 0
    while layer and (generations is None or climbed < generations):
        # a whole generation is read at once
        graph.read(layer)
        next_layer = []
        for person in layer:
            for other in step(graph, person, blood_only):
                if other not in found:
                    found.add(other)
                    if len(found) > limit:
                        raise _too_many(
                            name,
                            "people",
                            limit,
                            "give fewer generations, e.g. generations=5",
                        )
                if other not in seen:
                    seen.add(other)
                    next_layer.append(other)
        layer = next_layer
        climbed += 1
    if len(starts) == 1:
        # as before lists: not even if a loop in the tree leads back to them
        found.discard(starts[0])
    return sorted(found)


def _visible_place(db: Any, handle: Handle) -> Optional[Place]:
    """The place, or `None` if it doesn't exist or the user can't see it."""
    try:
        return db.get_place_from_handle(handle)
    except HandleError:
        return None


def _places_around(db: Any, place: Place) -> Iterator[Place]:
    """The places `place` is listed as being in, that the user can see."""
    for placeref in place.get_placeref_list():
        found = _visible_place(db, placeref.ref)
        if found is not None:
            yield found


def _places_inside(db: Any, place: Place) -> Iterator[Place]:
    """The places listed as being in `place`, that the user can see. Each
    is checked against its own list, since a proxy's backlinks can name
    places it then hides."""
    for _, handle in db.find_backlink_handles(place.handle, ["Place"]):
        found = _visible_place(db, handle)
        if found is not None and any(
            placeref.ref == place.handle for placeref in found.get_placeref_list()
        ):
            yield found


def _walk_places(
    name: str,
    db: Any,
    step: Callable[[Any, Place], Iterator[Place]],
    gramps_id: Optional[str],
    handle: Optional[str],
    limit: int,
) -> List[Handle]:
    """Every place reached from the starting place, at any depth, not
    counting it, each once however many ways it is reached (and however
    the places loop). Raises QueryFunctionError past `limit` places."""
    start = _start_record(db, "place", gramps_id, handle)
    if start is None:
        return []
    seen = {start.handle}
    layer = [start]
    while layer:
        next_layer = []
        for place in layer:
            for other in step(db, place):
                if other.handle not in seen:
                    seen.add(other.handle)
                    next_layer.append(other)
                    if len(seen) - 1 > limit:
                        raise _too_many(
                            name, "places", limit, "start from a smaller place"
                        )
        layer = next_layer
    seen.discard(start.handle)
    return sorted(seen)


def query_functions(db: Any) -> List[QueryFunction]:
    """`ancestors`, `descendants`, `enclosed_by` and `encloses`, reading
    through `db`, for GOQL's
    `functions=`. Make one list per request: it remembers each call's
    answer, so a call written in both `where_expr` and `select` walks the
    tree once, and its calls share MAX_HANDLES between them.

    With `db=None` the calls answer an empty list without reading anything,
    for checking an expression's arguments before it's run.
    """
    answers: Dict[Tuple[Any, ...], List[Handle]] = {}

    def left() -> int:
        """What is left of MAX_HANDLES after the answers so far."""
        return MAX_HANDLES - sum(len(answer) for answer in answers.values())

    def function(name, step, help_text):
        def call(gramps_id=None, handle=None, generations=None, blood_only=False):
            if db is None:
                return []
            key = (name, gramps_id, handle, generations, blood_only)
            if key not in answers:
                answers[key] = _walk(
                    name,
                    db,
                    step,
                    gramps_id,
                    handle,
                    generations,
                    blood_only,
                    left(),
                )
            return answers[key]

        return QueryFunction(
            name,
            "Person",
            (_GENERATIONS, _BLOOD_ONLY),
            "Person",
            call,
            help_text,
            max_start=MAX_START,
        )

    def place_function(name, step, help_text):
        def call(gramps_id=None, handle=None):
            if db is None:
                return []
            key = (name, gramps_id, handle)
            if key not in answers:
                answers[key] = _walk_places(name, db, step, gramps_id, handle, left())
            return answers[key]

        return QueryFunction(name, "Place", (), "Place", call, help_text)

    return [
        function("ancestors", _parents, "Parents, grandparents and so on"),
        function("descendants", _children, "Children, grandchildren and so on"),
        place_function(
            "enclosed_by", _places_inside, "Places inside it: towns, villages and so on"
        ),
        place_function(
            "encloses", _places_around, "Places around it: county, country and so on"
        ),
    ]
