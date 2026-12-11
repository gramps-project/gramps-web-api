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
`descendants(...)`.

    handle in ancestors(gramps_id='I0044')
    father in descendants(handle=Env.HOME_PERSON, generations=3)
    handle in ancestors(gramps_id='I0044', blood_only=True)

GOQL can't climb a tree itself, so it hands each call to these functions
before the query runs and uses the handles they return as a list (see
`gramps_object_query_language.functions`).

Privacy: they read through the database the query runs against, with
`FamilyLinkGraph.from_db`, so a proxy or `RestrictedDb` decides who is in
the tree. A person the user can't see is left out, and so is everyone
reached only through them: the walk stops there. A starting person who is
hidden gets the same empty answer as one who doesn't exist. Only handles
are returned.

`blood_only=True` follows only birth links -- a child's `frel`/`mrel` of
Birth -- leaving out adoptive, step and foster parents and children. It is
worked out from `FamilyLinkGraph.parent_code` (as the shortest-path filter
does) because the graph has no blood-only walk of its own; if Gramps core
gains one, only `_parents`/`_children` below change.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from gramps.gen.errors import HandleError
from gramps.gen.relationship import RelationshipCalculator
from gramps_object_query_language.functions import (
    Param,
    QueryFunction,
    QueryFunctionError,
)

from ...future_gramps.relationship_path import FamilyLinkGraph
from ...types import Handle

#: The most generations a call may climb or descend; also the default, so
#: `ancestors(gramps_id=...)` alone means all of them.
MAX_GENERATIONS = 50

#: The most people one call may return. A query's list of handles is bound
#: into its SQL, so a much longer one makes every query using it slow.
MAX_PEOPLE = 10_000

_GENERATIONS = Param("generations", int, MAX_GENERATIONS, min=1, max=MAX_GENERATIONS)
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


def _start(
    db: Any, gramps_id: Optional[str], handle: Optional[str]
) -> Optional[Handle]:
    """The starting person's handle, or `None` if they don't exist or the
    user can't see them -- the two look the same from outside."""
    try:
        if gramps_id is not None:
            person = db.get_person_from_gramps_id(gramps_id)
        else:
            person = db.get_person_from_handle(handle)
    except HandleError:
        return None
    return person.handle if person else None


def _walk(
    name: str,
    db: Any,
    step: Callable[[FamilyLinkGraph, Handle, bool], List[Handle]],
    gramps_id: Optional[str],
    handle: Optional[str],
    generations: int,
    blood_only: bool,
) -> List[Handle]:
    """Everyone `generations` steps or fewer from the starting person, not
    counting them, each once however many ways they are reached."""
    start = _start(db, gramps_id, handle)
    if start is None:
        return []
    graph = FamilyLinkGraph.from_db(db)
    seen = {start}
    layer = [start]
    for _ in range(generations):
        # a whole generation is read at once
        graph.read(layer)
        next_layer = []
        for person in layer:
            for other in step(graph, person, blood_only):
                if other not in seen:
                    seen.add(other)
                    next_layer.append(other)
        if len(seen) - 1 > MAX_PEOPLE:
            raise QueryFunctionError(
                f"{name}() reached more than {MAX_PEOPLE:,} people; "
                f"give fewer generations, e.g. generations=5"
            )
        if not next_layer:
            break
        layer = next_layer
    seen.discard(start)
    return sorted(seen)


def query_functions(db: Any) -> List[QueryFunction]:
    """`ancestors` and `descendants`, reading through `db`, for GOQL's
    `functions=`. Make one list per request: it remembers each call's
    answer, so a call written in both `where_expr` and `select` walks the
    tree once.

    With `db=None` the calls answer an empty list without reading anything,
    for checking an expression's arguments before it's run.
    """
    answers: Dict[Tuple[Any, ...], List[Handle]] = {}

    def function(name, step, help_text):
        def call(
            gramps_id=None, handle=None, generations=MAX_GENERATIONS, blood_only=False
        ):
            if db is None:
                return []
            key = (name, gramps_id, handle, generations, blood_only)
            if key not in answers:
                answers[key] = _walk(
                    name, db, step, gramps_id, handle, generations, blood_only
                )
            return answers[key]

        return QueryFunction(
            name, "Person", (_GENERATIONS, _BLOOD_ONLY), "Person", call, help_text
        )

    return [
        function("ancestors", _parents, "Parents, grandparents and so on"),
        function("descendants", _children, "Children, grandchildren and so on"),
    ]
