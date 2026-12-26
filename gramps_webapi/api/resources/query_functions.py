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

"""The functions GOQL expressions can call here: `ancestors(...)`,
`descendants(...)`, `spouses_of(...)` and `siblings_of(...)` through families,
`enclosed_by(...)` and `encloses(...)` through places.

    handle in ancestors(gramps_id='I0044')
    father in descendants(handle=Env.HOME_PERSON, generations=3)
    handle in ancestors(gramps_id='I0044', blood_only=True)
    handle in descendants(gramps_id=['I0044', 'I0051'])
    handle in ancestors(gramps_id='I0044', min_generations=3)
    handle in descendants(gramps_id='I0044', with_spouses=True)
    handle in spouses_of(gramps_id='I0044')
    handle in siblings_of(gramps_id='I0044', half=True)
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

The four person functions can start from several people at once, up to
MAX_START: the walk then starts from all of them together, so ancestry
they share is read once, and each person found is returned once. A
starting person is in the answer when another one reaches them (in
`ancestors(gramps_id=['kid', 'dad'])`, dad is kid's ancestor; in
`spouses_of(gramps_id=['dad', 'mom'])`, both are).

`min_generations=N` leaves out the people nearer than N generations (so
`min_generations=2` starts at the grandparents or grandchildren), like
Gramps' "at least <N> generations away" rules. A person is counted by
their nearest link to the nearest starting person: one who is both a
grandparent and a great-grandparent (pedigree collapse) is two
generations away. Gramps' own rules count every way, so there they would
match `min_generations=3` too.

`with_spouses=True` (descendants only) adds the spouses and partners of
everyone found, like Gramps' "Descendant family members of <person>".

`spouses_of(...)` is everyone in a family with a starting person.
`siblings_of(...)` is the other children of a starting person's families
(the same parents, as in Gramps); `half=True` adds the birth children of
each birth parent, from their other families -- half-siblings, not
step-siblings.

`blood_only=True` follows only birth links -- a child's `frel`/`mrel` of
Birth -- leaving out adoptive, step and foster parents and children
(`FamilyLinkGraph`'s `birth_only=`).

`enclosed_by(gramps_id='P0042')` is every place inside P0042 at any depth
(its towns, their villages, ...), and `encloses(...)` every place a place
lies within (county, state, country). Like Gramps' "Places enclosed by
another place" rule they follow every place a place is listed as being
in, whatever the dates on those links, and neither counts the starting
place. The name `enclosed_by` is shared with a place's `enclosed_by`
link, the one place directly above; GOQL keeps the two apart (a call is
the function). A place the user can't see stops the walk the same way a
person does.

Limits: all of one query's calls return at most MAX_HANDLES handles
together, and all of one request's person calls read at most MAX_READS
people together (`ReadBudget`), whatever they return -- a walk past the
end of the tree, or from many starting people, costs what it reads.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from gramps.gen.errors import HandleError
from gramps.gen.lib import Place
from flask import has_request_context, request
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

#: The most handles all of one query's calls may return together, to keep
#: the query's SQL small and quick: each handle is bound as a parameter of
#: its own, every time its list is used. A call repeated with the same
#: arguments counts once.
MAX_HANDLES = 10_000

#: The most people all of one request's person calls may read together,
#: starting people included, whether or not they are returned. This is
#: what bounds the work one request can make the server do.
MAX_READS = 50_000

#: The most people one `ancestors`/`descendants` call may start from. Each
#: is looked up before the walk; the walk itself is bounded by MAX_READS.
MAX_START = 1_000

#: No `generations=` means every generation; MAX_HANDLES still ends a walk
#: that reaches too many people.
_GENERATIONS = Param("generations", int, None, min=1)
_MIN_GENERATIONS = Param("min_generations", int, None, min=1)
_BLOOD_ONLY = Param("blood_only", bool, False)
_WITH_SPOUSES = Param("with_spouses", bool, False)
_HALF = Param("half", bool, False)

#: Where a request keeps its ReadBudget.
_BUDGET_KEY = "gramps_webapi.query_functions.read_budget"


class ReadBudget:
    """How many more people a request's person functions may read
    (MAX_READS in all), shared by all their calls."""

    def __init__(self) -> None:
        self.left = MAX_READS

    def spend(self, count: int, name: str) -> None:
        """Count `count` more reads by `name()`; raises QueryFunctionError
        once the request has read more than MAX_READS."""
        self.left -= count
        if self.left < 0:
            raise QueryFunctionError(
                f"{name}() went past the {MAX_READS:,} people one "
                "request's functions may read; give fewer generations, "
                "start from fewer people, or call fewer functions"
            )


def request_budget() -> ReadBudget:
    """The current request's ReadBudget, or a new one outside a request.
    It is kept in the WSGI environ, which lives exactly as long as the
    request, so every query and filter rule in one request shares it."""
    if not has_request_context():
        return ReadBudget()
    return request.environ.setdefault(_BUDGET_KEY, ReadBudget())


def _parents(graph: FamilyLinkGraph, handle: Handle, blood_only: bool) -> List[Handle]:
    return graph.parents(handle, birth_only=blood_only)


def _children(graph: FamilyLinkGraph, handle: Handle, blood_only: bool) -> List[Handle]:
    return graph.children(handle, birth_only=blood_only)


def _spouses(graph: FamilyLinkGraph, handle: Handle) -> List[Handle]:
    return graph.spouses(handle)


def _siblings(graph: FamilyLinkGraph, handle: Handle) -> List[Handle]:
    return graph.siblings(handle)


def _half_siblings(graph: FamilyLinkGraph, handle: Handle) -> List[Handle]:
    """The children of the same families, and the birth children of each
    birth parent, from their other families: a step-parent's children
    are not half-siblings."""
    parents = graph.parents(handle, birth_only=True)
    graph.read(parents)
    found = dict.fromkeys(graph.siblings(handle))
    for parent in parents:
        found.update(dict.fromkeys(graph.children(parent, birth_only=True)))
    found.pop(handle, None)
    return list(found)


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


def _starts(
    name: str, db: Any, gramps_id: Starts, handle: Starts, budget: ReadBudget
) -> List[Handle]:
    """The starting people's handles, in order, leaving out any that don't
    exist or the user can't see -- see `_start_record`. GOQL passes a
    tuple; one string is taken as a tuple of one. Each lookup is a read."""
    by_id = gramps_id is not None
    names = gramps_id if by_id else handle
    if isinstance(names, str):
        names = (names,)
    budget.spend(len(names or ()), name)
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
    budget: ReadBudget,
    min_generations: Optional[int] = None,
    with_spouses: bool = False,
) -> List[Handle]:
    """Everyone `generations` steps or fewer from any of the starting
    people (all generations if `None`), and at least `min_generations`
    steps away by their nearest link, each once however many ways they
    are reached; with `with_spouses`, their spouses and partners too. A
    starting person is left out unless another one reaches them; one
    starting person alone is always left out. Raises QueryFunctionError
    past `limit` people, or past the request's `budget` of reads."""
    starts = _starts(name, db, gramps_id, handle, budget)
    if not starts:
        return []
    graph = FamilyLinkGraph.from_db(db)
    # `seen`: walked already, or about to be; `found`: the answer;
    # `reached`: the starting people another one has reached
    seen = set(starts)
    seen_starts = frozenset(starts)
    found: set = set()
    reached: set = set()

    def add(other: Handle) -> None:
        if other not in found:
            found.add(other)
            if len(found) > limit:
                raise _too_many(
                    name,
                    "people",
                    limit,
                    "give fewer generations, e.g. generations=5",
                )

    layer = starts
    climbed = 0
    while layer and (generations is None or climbed < generations):
        # a whole generation is read at once; the starting people were
        # paid for when looked up
        if climbed:
            budget.spend(len(layer), name)
        graph.read(layer)
        far_enough = min_generations is None or climbed + 1 >= min_generations
        next_layer = []
        for person in layer:
            for other in step(graph, person, blood_only):
                # counted where first reached, its nearest link
                if other not in seen:
                    seen.add(other)
                    next_layer.append(other)
                    if far_enough:
                        add(other)
                elif other in seen_starts and other not in reached:
                    reached.add(other)
                    if far_enough:
                        add(other)
        layer = next_layer
        climbed += 1
    if with_spouses:
        people = sorted(found)
        graph.read(people)
        for person in people:
            for partner in graph.spouses(person):
                add(partner)
    if len(starts) == 1:
        # as before lists: not even if a loop in the tree leads back to them
        found.discard(starts[0])
    return sorted(found)


def _relatives(
    name: str,
    db: Any,
    step: Callable[[FamilyLinkGraph, Handle], List[Handle]],
    gramps_id: Starts,
    handle: Starts,
    limit: int,
    budget: ReadBudget,
) -> List[Handle]:
    """The people one `step` from any of the starting people, each once.
    A starting person is left out unless another one reaches them. Raises
    QueryFunctionError past `limit` people, or past the request's `budget`
    of reads."""
    starts = _starts(name, db, gramps_id, handle, budget)
    if not starts:
        return []
    graph = FamilyLinkGraph.from_db(db)
    graph.read(starts)
    found: Dict[Handle, None] = {}
    for person in starts:
        for other in step(graph, person):
            if other != person and other not in found:
                found[other] = None
                if len(found) > limit:
                    raise _too_many(name, "people", limit, "start from fewer people")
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
    """`ancestors`, `descendants`, `spouses_of`, `siblings_of`,
    `enclosed_by` and `encloses`, reading through `db`, for GOQL's
    `functions=`. Make one list per request: it remembers each call's
    answer, so a call written in both `where_expr` and `select` walks the
    tree once, and its calls share MAX_HANDLES between them. The people
    they read count against the request's `ReadBudget`.

    With `db=None` the calls answer an empty list without reading anything,
    for checking an expression's arguments before it's run.
    """
    budget = request_budget()
    answers: Dict[Tuple[Any, ...], List[Handle]] = {}

    def left() -> int:
        """What is left of MAX_HANDLES after the answers so far."""
        return MAX_HANDLES - sum(len(answer) for answer in answers.values())

    def function(name, step, params, help_text):
        def call(
            gramps_id=None,
            handle=None,
            generations=None,
            min_generations=None,
            blood_only=False,
            with_spouses=False,
        ):
            if (
                generations is not None
                and min_generations is not None
                and min_generations > generations
            ):
                raise QueryFunctionError(
                    f"{name}()'s min_generations={min_generations} is more "
                    f"than its generations={generations}"
                )
            if db is None:
                return []
            key = (
                name,
                gramps_id,
                handle,
                generations,
                min_generations,
                blood_only,
                with_spouses,
            )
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
                    budget,
                    min_generations,
                    with_spouses,
                )
            return answers[key]

        return QueryFunction(
            name, "Person", params, "Person", call, help_text, max_start=MAX_START
        )

    def relatives_function(name, step, half_step, params, help_text):
        """`half_step` is the step for `half=True`, `None` if it has none."""

        def call(gramps_id=None, handle=None, half=False):
            if db is None:
                return []
            key = (name, gramps_id, handle, half)
            if key not in answers:
                chosen = half_step if half and half_step else step
                answers[key] = _relatives(
                    name, db, chosen, gramps_id, handle, left(), budget
                )
            return answers[key]

        return QueryFunction(
            name, "Person", params, "Person", call, help_text, max_start=MAX_START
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
        function(
            "ancestors",
            _parents,
            (_GENERATIONS, _MIN_GENERATIONS, _BLOOD_ONLY),
            "Parents, grandparents and so on",
        ),
        function(
            "descendants",
            _children,
            (_GENERATIONS, _MIN_GENERATIONS, _BLOOD_ONLY, _WITH_SPOUSES),
            "Children, grandchildren and so on",
        ),
        relatives_function(
            "spouses_of",
            _spouses,
            None,
            (),
            "Spouses and partners",
        ),
        relatives_function(
            "siblings_of",
            _siblings,
            _half_siblings,
            (_HALF,),
            "Brothers and sisters",
        ),
        place_function(
            "enclosed_by", _places_inside, "Places inside it: towns, villages and so on"
        ),
        place_function(
            "encloses", _places_around, "Places around it: county, country and so on"
        ),
    ]
