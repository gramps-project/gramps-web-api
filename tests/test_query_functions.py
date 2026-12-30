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

"""Tests for the GOQL functions `ancestors(...)`/`descendants(...)` and
`spouses_of(...)`/`siblings_of(...)` (`api/resources/query_functions.py`), on a
small purpose-built tree:

    great_grandpa (G0)
          |
    grandpa (G1) + grandma (G2, private)     grandpa (G1) + step_grandma (G3)
                 |                                       |
                dad (D1)          +                   mom (M1)
                                  |
                 kid (K1, birth child), adoptee (K2, adopted by both)

`grandpa` is reached through both parents (pedigree collapse), and
`great_grandpa` only through the private `grandma`.
`dad` and `mom` are half-brother and sister (grandpa's), `kid` and
`adoptee` brother and sister.

`enclosed_by(...)`/`encloses(...)` get their own tree of places, `places`
below.
"""

import pytest
from flask import Flask
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import make_database
from gramps.gen.lib import ChildRef, ChildRefType, Family, Person, Place, PlaceRef
from gramps.gen.proxy import PrivateProxyDb
from gramps_object_query_language.functions import QueryFunctionError
from gramps_object_query_language.query import EVENT, PERSON, PLACE
from gramps_object_query_language.query_lang import (
    QueryLangError,
    compile_expr_for_spec,
)

from gramps_webapi.api.access import AccessPolicy, RestrictedDb
from gramps_webapi.api.resources import query_functions as query_functions_module
from gramps_webapi.api.resources.query_functions import query_functions
from gramps_webapi.future_gramps import apply_patches

GUEST = AccessPolicy(view_private=False)


@pytest.fixture(scope="module")
def tree():
    apply_patches()
    db = make_database("sqlite")
    db.load(":memory:")
    people = {}
    with DbTxn("tree", db) as trans:
        for key, gramps_id, gender, private in (
            ("great_grandpa", "G0", Person.MALE, False),
            ("grandpa", "G1", Person.MALE, False),
            ("grandma", "G2", Person.FEMALE, True),
            ("step_grandma", "G3", Person.FEMALE, False),
            ("dad", "D1", Person.MALE, False),
            ("mom", "M1", Person.FEMALE, False),
            ("kid", "K1", Person.MALE, False),
            ("adoptee", "K2", Person.FEMALE, False),
        ):
            person = Person()
            person.set_gramps_id(gramps_id)
            person.set_gender(gender)
            person.set_privacy(private)
            db.add_person(person, trans)
            people[key] = person

        def family(gramps_id, father, mother, children):
            family = Family()
            family.set_gramps_id(gramps_id)
            if father:
                family.set_father_handle(people[father].handle)
            if mother:
                family.set_mother_handle(people[mother].handle)
            for child, rel in children:
                ref = ChildRef()
                ref.set_reference_handle(people[child].handle)
                ref.set_father_relation(rel)
                ref.set_mother_relation(rel)
                family.add_child_ref(ref)
            db.add_family(family, trans)
            for child, _ in children:
                people[child].add_parent_family_handle(family.handle)
                db.commit_person(people[child], trans)
            for parent in (father, mother):
                if parent:
                    people[parent].add_family_handle(family.handle)
                    db.commit_person(people[parent], trans)

        birth, adopted = ChildRefType.BIRTH, ChildRefType.ADOPTED
        family("F0", "great_grandpa", None, [("grandma", birth)])
        family("F1", "grandpa", "grandma", [("dad", birth)])
        family("F2", "grandpa", "step_grandma", [("mom", birth)])
        family("F3", "dad", "mom", [("kid", birth), ("adoptee", adopted)])
    handles = {key: person.handle for key, person in people.items()}
    yield db, handles
    db.close()


def _call(db, name, **arguments):
    [function] = [f for f in query_functions(db) if f.name == name]
    return function.call(**arguments)


def _keys(handles, found):
    by_handle = {handle: key for key, handle in handles.items()}
    return {by_handle[handle] for handle in found}


ALL_ANCESTORS = {"dad", "mom", "grandpa", "grandma", "step_grandma", "great_grandpa"}


@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        ("ancestors", {"gramps_id": "K1"}, ALL_ANCESTORS),
        ("ancestors", {"gramps_id": "K1", "generations": 1}, {"dad", "mom"}),
        (
            "ancestors",
            {"gramps_id": "K1", "generations": 2},
            ALL_ANCESTORS - {"great_grandpa"},
        ),
        # adopted by both parents: no birth ancestors at all
        ("ancestors", {"gramps_id": "K2"}, ALL_ANCESTORS),
        ("ancestors", {"gramps_id": "K2", "blood_only": True}, set()),
        ("ancestors", {"gramps_id": "K1", "blood_only": True}, ALL_ANCESTORS),
        ("ancestors", {"gramps_id": "G0"}, set()),
        ("descendants", {"gramps_id": "G1"}, {"dad", "mom", "kid", "adoptee"}),
        ("descendants", {"gramps_id": "G1", "blood_only": True}, {"dad", "mom", "kid"}),
        ("descendants", {"gramps_id": "G1", "generations": 1}, {"dad", "mom"}),
        ("descendants", {"gramps_id": "G0"}, {"grandma", "dad", "kid", "adoptee"}),
        ("descendants", {"gramps_id": "K1"}, set()),
        # a start that doesn't exist
        ("ancestors", {"gramps_id": "NOPE"}, set()),
        ("ancestors", {"handle": "NOPE"}, set()),
    ],
)
def test_walks(tree, name, arguments, expected):
    db, handles = tree
    found = _call(db, name, **arguments)
    assert _keys(handles, found) == expected
    # each person once, in a stable order
    assert found == sorted(set(found))


def test_by_handle_is_the_same_as_by_gramps_id(tree):
    db, handles = tree
    assert _call(db, "ancestors", handle=handles["kid"]) == _call(
        db, "ancestors", gramps_id="K1"
    )


@pytest.fixture(params=["PrivateProxyDb", "RestrictedDb"])
def guest_db(request, tree):
    db, _ = tree
    return (
        PrivateProxyDb(db)
        if request.param == "PrivateProxyDb"
        else RestrictedDb(db, GUEST)
    )


def test_a_private_person_stops_the_walk(tree, guest_db):
    """Through a proxy, private `grandma` is left out, and so is
    `great_grandpa`, reached only through her."""
    _, handles = tree
    assert _keys(handles, _call(guest_db, "ancestors", gramps_id="K1")) == {
        "dad",
        "mom",
        "grandpa",
        "step_grandma",
    }
    assert _keys(handles, _call(guest_db, "descendants", gramps_id="G0")) == set()


def test_a_hidden_start_is_the_same_as_a_missing_one(tree, guest_db):
    _, handles = tree
    assert _call(guest_db, "ancestors", gramps_id="G2") == []
    assert _call(guest_db, "descendants", handle=handles["grandma"]) == []
    assert _call(guest_db, "ancestors", gramps_id="NOPE") == []


def test_too_many_people_is_an_error_the_writer_sees(tree, monkeypatch):
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_HANDLES", 3)
    with pytest.raises(QueryFunctionError) as raised:
        _call(db, "ancestors", gramps_id="K1")
    assert str(raised.value) == (
        "ancestors() reached more than 3 people; give fewer generations, e.g. generations=5"
    )
    # within the limit is fine
    assert len(_call(db, "ancestors", gramps_id="K1", generations=1)) == 2
    with pytest.raises(QueryLangError, match="reached more than 3 people"):
        compile_expr_for_spec(
            PERSON, "handle in ancestors(gramps_id='K1')", functions=query_functions(db)
        )


def test_one_querys_calls_share_the_limit(tree, monkeypatch):
    """The limit is on all of one query's calls together, since every
    handle they return is bound into its SQL; a call repeated with the
    same arguments counts once."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_HANDLES", 4)
    # ancestors(K1, generations=1) is dad and mom: 2, however often written
    compile_expr_for_spec(
        PERSON,
        "handle in ancestors(gramps_id='K1', generations=1)"
        " or handle in ancestors(gramps_id='K1', generations=1)"
        " or handle in ancestors(gramps_id='K1', generations=1)",
        functions=query_functions(db),
    )
    # descendants(G1) is dad, mom, kid and the adoptee: 4 on its own, 6 with
    # the 2 above
    assert len(_call(db, "descendants", gramps_id="G1")) == 4
    with pytest.raises(QueryLangError) as raised:
        compile_expr_for_spec(
            PERSON,
            "handle in ancestors(gramps_id='K1', generations=1)"
            " or handle in descendants(gramps_id='G1')",
            functions=query_functions(db),
        )
    assert "and this query's other calls reached more than 4 records together" in (
        str(raised.value)
    )


# --- several starting people ----------------------------------------------

DADS_AND_MOMS_ANCESTORS = {"grandpa", "grandma", "step_grandma", "great_grandpa"}


@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        # everyone either one reaches; grandpa, reached from both, once
        ("ancestors", {"gramps_id": ("D1", "M1")}, DADS_AND_MOMS_ANCESTORS),
        (
            "descendants",
            {"gramps_id": ("G0", "G3"), "generations": 1},
            {"grandma", "mom"},
        ),
        # a starting person another one reaches is in the answer
        ("ancestors", {"gramps_id": ("K1", "D1")}, ALL_ANCESTORS),
        ("descendants", {"gramps_id": ("G1", "D1")}, {"dad", "mom", "kid", "adoptee"}),
        # one not reached from another isn't
        (
            "ancestors",
            {"gramps_id": ("D1", "M1"), "generations": 1},
            {"grandpa", "grandma", "step_grandma"},
        ),
        # a tuple of one is the same as the string; a missing start drops out
        ("ancestors", {"gramps_id": ("K1",)}, ALL_ANCESTORS),
        ("ancestors", {"gramps_id": ("NOPE", "M1")}, {"grandpa", "step_grandma"}),
        ("ancestors", {"gramps_id": ()}, set()),
    ],
)
def test_walks_from_several(tree, name, arguments, expected):
    db, handles = tree
    found = _call(db, name, **arguments)
    assert _keys(handles, found) == expected
    assert found == sorted(set(found))


def test_several_by_handle_are_the_same_as_by_gramps_id(tree):
    db, handles = tree
    assert _call(db, "ancestors", handle=(handles["dad"], handles["mom"])) == _call(
        db, "ancestors", gramps_id=("D1", "M1")
    )


def test_a_hidden_start_among_several_drops_out(tree, guest_db):
    """Private `grandma` is neither a start nor reached: dad's only visible
    ancestor is grandpa, and great_grandpa is only above grandma."""
    _, handles = tree
    assert _keys(handles, _call(guest_db, "ancestors", gramps_id=("G2", "D1"))) == {
        "grandpa"
    }


def test_reads_count_even_when_nothing_is_returned(tree, monkeypatch):
    """descendants(G0) looks up great_grandpa and reads grandma, dad, kid
    and the adoptee: 5 reads, whether or not min_generations leaves them
    all out."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_READS", 5)
    assert _call(db, "descendants", gramps_id="G0", min_generations=1000) == []
    monkeypatch.setattr(query_functions_module, "MAX_READS", 4)
    with pytest.raises(QueryFunctionError) as raised:
        _call(db, "descendants", gramps_id="G0", min_generations=1000)
    assert str(raised.value) == (
        "descendants() went past the 4 people one request's functions may "
        "read; give fewer generations, start from fewer people, or call fewer "
        "functions"
    )


def test_starting_people_count_toward_the_budget(tree, monkeypatch):
    """Each name is looked up, found or not."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_READS", 3)
    with pytest.raises(QueryFunctionError, match="went past the 3 people"):
        _call(db, "ancestors", gramps_id=("NO1", "NO2", "NO3", "NO4"))


def test_a_querys_calls_share_the_budget(tree, monkeypatch):
    """Calls that differ only in their arguments each pay for what they
    read; a repeated call pays once."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_READS", 10)
    repeated = " or ".join(
        ["handle in descendants(gramps_id='G0', min_generations=1000)"] * 3
    )
    compile_expr_for_spec(PERSON, repeated, functions=query_functions(db))
    different = " or ".join(
        f"handle in descendants(gramps_id='G0', min_generations={1000 + i})"
        for i in range(3)
    )
    with pytest.raises(QueryLangError, match="went past the 10 people"):
        compile_expr_for_spec(PERSON, different, functions=query_functions(db))


def test_a_request_shares_one_budget(tree, monkeypatch):
    """Within a request every list of functions -- one per filter rule,
    say -- draws on the same budget; outside one, each list has its own."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_READS", 8)
    for _ in range(3):
        _call(db, "descendants", gramps_id="G0", min_generations=1000)
    with Flask(__name__).test_request_context():
        _call(db, "descendants", gramps_id="G0", min_generations=1000)
        with pytest.raises(QueryFunctionError, match="went past the 8 people"):
            _call(db, "descendants", gramps_id="G0", min_generations=1000)
    with Flask(__name__).test_request_context():
        _call(db, "descendants", gramps_id="G0", min_generations=1000)


def test_several_starts_count_each_person_once_toward_the_limit(tree, monkeypatch):
    """dad's ancestors (3) and mom's (2) are 5 written as two calls, but
    grandpa is both: 4 people from one call."""
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_HANDLES", 4)
    compile_expr_for_spec(
        PERSON,
        "handle in ancestors(gramps_id=['D1', 'M1'])",
        functions=query_functions(db),
    )
    with pytest.raises(QueryLangError, match="reached more than 4 records together"):
        compile_expr_for_spec(
            PERSON,
            "handle in ancestors(gramps_id='D1') or handle in ancestors(gramps_id='M1')",
            functions=query_functions(db),
        )


def test_a_list_in_goql_is_one_walk(tree, monkeypatch):
    db, handles = tree
    walks = []
    walk = query_functions_module._walk
    monkeypatch.setattr(
        query_functions_module,
        "_walk",
        lambda *a, **k: walks.append(a) or walk(*a, **k),
    )
    where = compile_expr_for_spec(
        PERSON,
        "handle in ancestors(gramps_id=['M1', 'D1', 'M1'])",
        functions=query_functions(db),
    )
    assert len(walks) == 1
    assert walks[0][3] == ("D1", "M1")
    assert where is not None


def test_at_most_max_start_people(tree, monkeypatch):
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_START", 2)
    with pytest.raises(QueryLangError, match="starts from at most 2 people at once"):
        compile_expr_for_spec(
            PERSON,
            "handle in ancestors(gramps_id=['D1', 'M1', 'K1'])",
            functions=query_functions(db),
        )


def test_the_places_still_take_one():
    [enclosed_by] = [f for f in query_functions(None) if f.name == "enclosed_by"]
    assert enclosed_by.max_start == 1


def test_no_generations_means_all_of_them():
    """Without generations= a walk goes as deep as the tree does, past any
    fixed number of generations; generations= has no upper bound."""
    apply_patches()
    db = make_database("sqlite")
    db.load(":memory:")
    depth = 60
    with DbTxn("line", db) as trans:
        line = []
        for number in range(depth + 1):
            person = Person()
            person.set_gramps_id(f"L{number}")
            db.add_person(person, trans)
            line.append(person)
        # L0 is the child of L1, the child of L2, ...
        for child, parent in zip(line, line[1:]):
            family = Family()
            family.set_father_handle(parent.handle)
            ref = ChildRef()
            ref.set_reference_handle(child.handle)
            family.add_child_ref(ref)
            db.add_family(family, trans)
            child.add_parent_family_handle(family.handle)
            db.commit_person(child, trans)
            parent.add_family_handle(family.handle)
            db.commit_person(parent, trans)
    try:
        assert len(_call(db, "ancestors", gramps_id="L0")) == depth
        assert len(_call(db, "descendants", gramps_id=f"L{depth}")) == depth
        where = compile_expr_for_spec(
            PERSON,
            "handle in ancestors(gramps_id='L0', generations=55)",
            functions=query_functions(db),
        )
        assert len(where.values) == 55
    finally:
        db.close()


def test_one_list_walks_each_call_once(tree, monkeypatch):
    db, _ = tree
    walks = []
    walk = query_functions_module._walk
    monkeypatch.setattr(
        query_functions_module,
        "_walk",
        lambda *args: walks.append(args) or walk(*args),
    )
    functions = query_functions(db)
    for _ in range(2):
        compile_expr_for_spec(
            PERSON, "handle in ancestors(gramps_id='K1')", functions=functions
        )
    assert len(walks) == 1
    compile_expr_for_spec(
        PERSON,
        "handle in ancestors(gramps_id='K1', generations=1)",
        functions=functions,
    )
    assert len(walks) == 2


def test_without_a_database_calls_are_only_checked(tree):
    functions = query_functions(None)
    where = compile_expr_for_spec(
        PERSON, "handle in ancestors(gramps_id='K1')", functions=functions
    )
    assert repr(where) == "In('handle', [])"
    with pytest.raises(QueryLangError, match="did you mean generations"):
        compile_expr_for_spec(
            PERSON, "handle in ancestors(gramps_id='K1', gens=2)", functions=functions
        )


# --- min_generations, with_spouses, spouses and siblings --------------------


@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        # grandpa is two generations up whichever parent it's through
        (
            "ancestors",
            {"gramps_id": "K1", "min_generations": 2},
            {"grandpa", "grandma", "step_grandma", "great_grandpa"},
        ),
        ("ancestors", {"gramps_id": "K1", "min_generations": 3}, {"great_grandpa"}),
        (
            "ancestors",
            {"gramps_id": "K1", "min_generations": 2, "generations": 2},
            {"grandpa", "grandma", "step_grandma"},
        ),
        ("descendants", {"gramps_id": "G1", "min_generations": 2}, {"kid", "adoptee"}),
        # counted from the nearest starting person: grandpa and grandma are
        # dad's parents, and dad is one generation from kid
        (
            "ancestors",
            {"gramps_id": ("K1", "D1"), "min_generations": 2},
            {"step_grandma", "great_grandpa"},
        ),
        # spouses of everyone found: grandma's (grandpa) and dad's (mom)
        (
            "descendants",
            {"gramps_id": "G0", "with_spouses": True},
            {"grandma", "grandpa", "dad", "mom", "kid", "adoptee"},
        ),
        (
            "descendants",
            {"gramps_id": "G0", "generations": 1, "with_spouses": True},
            {"grandma", "grandpa"},
        ),
        # not the starting person's own spouse
        (
            "descendants",
            {"gramps_id": "G3", "with_spouses": True},
            {"mom", "dad", "kid", "adoptee"},
        ),
        ("spouses_of", {"gramps_id": "G1"}, {"grandma", "step_grandma"}),
        ("spouses_of", {"gramps_id": "D1"}, {"mom"}),
        ("spouses_of", {"gramps_id": "K1"}, set()),
        # a couple chosen together: each is the other's spouse
        ("spouses_of", {"gramps_id": ("D1", "M1")}, {"dad", "mom"}),
        ("spouses_of", {"gramps_id": ("D1", "G3")}, {"mom", "grandpa"}),
        ("siblings_of", {"gramps_id": "K1"}, {"adoptee"}),
        ("siblings_of", {"gramps_id": "D1"}, set()),
        ("siblings_of", {"gramps_id": "D1", "half": True}, {"mom"}),
        ("siblings_of", {"gramps_id": "K1", "half": True}, {"adoptee"}),
        ("siblings_of", {"gramps_id": ("K1", "K2")}, {"kid", "adoptee"}),
        ("siblings_of", {"gramps_id": ("D1", "M1"), "half": True}, {"dad", "mom"}),
        ("siblings_of", {"gramps_id": ("D1", "NOPE")}, set()),
    ],
)
def test_relatives(tree, name, arguments, expected):
    db, handles = tree
    found = _call(db, name, **arguments)
    assert _keys(handles, found) == expected
    assert found == sorted(set(found))


def test_relatives_through_a_proxy(tree, guest_db):
    """Private `grandma` is nobody's spouse or sister, and great_grandpa,
    reached only through her, isn't anyone's spouse's relative either."""
    _, handles = tree
    assert _keys(handles, _call(guest_db, "spouses_of", gramps_id="G1")) == {
        "step_grandma"
    }
    assert _keys(
        handles, _call(guest_db, "siblings_of", gramps_id="D1", half=True)
    ) == {"mom"}
    assert _keys(
        handles, _call(guest_db, "descendants", gramps_id="G1", with_spouses=True)
    ) == {"dad", "mom", "kid", "adoptee"}
    assert _call(guest_db, "spouses_of", gramps_id="G2") == []


@pytest.fixture(scope="module")
def step_family():
    """
    a + b                 s + b            s + w
      |                     |                |
      c (birth)         c (step to s),     t (birth)
                        h (birth)

    `h` is `c`'s half-brother (both `b`'s); `t` is only a step-sibling,
    through `c`'s stepfather `s`.
    """
    apply_patches()
    db = make_database("sqlite")
    db.load(":memory:")
    people = {}
    birth, step = ChildRefType.BIRTH, ChildRefType.STEPCHILD
    with DbTxn("step", db) as trans:
        for key in ("a", "b", "s", "w", "c", "h", "t"):
            person = Person()
            person.set_gramps_id(key.upper())
            db.add_person(person, trans)
            people[key] = person
        for father, mother, children in (
            ("a", "b", [("c", birth, birth)]),
            ("s", "b", [("c", step, birth), ("h", birth, birth)]),
            ("s", "w", [("t", birth, birth)]),
        ):
            family = Family()
            family.set_father_handle(people[father].handle)
            family.set_mother_handle(people[mother].handle)
            for child, frel, mrel in children:
                ref = ChildRef()
                ref.set_reference_handle(people[child].handle)
                ref.set_father_relation(frel)
                ref.set_mother_relation(mrel)
                family.add_child_ref(ref)
            db.add_family(family, trans)
            for child, _, _ in children:
                people[child].add_parent_family_handle(family.handle)
            for parent in (father, mother):
                people[parent].add_family_handle(family.handle)
        for person in people.values():
            db.commit_person(person, trans)
    yield db, {key: person.handle for key, person in people.items()}
    db.close()


def test_half_siblings_are_not_step_siblings(step_family):
    db, handles = step_family
    assert _keys(handles, _call(db, "siblings_of", gramps_id="C")) == {"h"}
    assert _keys(handles, _call(db, "siblings_of", gramps_id="C", half=True)) == {"h"}
    # t is s's birth child, so h and t are half-siblings
    assert _keys(handles, _call(db, "siblings_of", gramps_id="H", half=True)) == {
        "c",
        "t",
    }


def test_min_generations_past_generations_is_an_error(tree):
    for db in (tree[0], None):
        [ancestors] = [f for f in query_functions(db) if f.name == "ancestors"]
        with pytest.raises(QueryFunctionError, match="min_generations=3 is more"):
            ancestors.call(gramps_id="K1", generations=2, min_generations=3)


def test_too_many_spouses_is_an_error_the_writer_sees(tree, monkeypatch):
    db, _ = tree
    monkeypatch.setattr(query_functions_module, "MAX_HANDLES", 1)
    with pytest.raises(QueryFunctionError, match="start from fewer people"):
        _call(db, "spouses_of", gramps_id="G1")


@pytest.mark.parametrize(
    "expr",
    [
        "handle in spouses_of(gramps_id=['D1', 'M1'])",
        "handle in siblings_of(gramps_id='D1', half=True)",
        "handle in descendants(gramps_id='G0', with_spouses=True, min_generations=2)",
        "handle in ancestors(gramps_id='K1', min_generations=2, generations=3)",
    ],
)
def test_the_new_options_compile(tree, expr):
    db, _ = tree
    where = compile_expr_for_spec(PERSON, expr, functions=query_functions(db))
    assert where.values


def test_with_spouses_is_for_descendants_only(tree):
    with pytest.raises(QueryLangError, match="with_spouses"):
        compile_expr_for_spec(
            PERSON,
            "handle in ancestors(gramps_id='K1', with_spouses=True)",
            functions=query_functions(None),
        )


# --- places -----------------------------------------------------------------


@pytest.fixture(scope="module")
def places():
    """
        usa (U0)
          |
        illinois (S1)  ------------------------.
          |                                     |
        cook (C1)        metro (M1)          dupage (C2, private)
          |  `--------.    |                    |
        chicago (T1, in both cook and metro)  naperville (T2)

    plus `here` (L1) and `there` (L2), each listed as being in the other.
    """
    apply_patches()
    db = make_database("sqlite")
    db.load(":memory:")
    found = {}
    with DbTxn("places", db) as trans:
        for key, gramps_id, private in (
            ("usa", "U0", False),
            ("illinois", "S1", False),
            ("cook", "C1", False),
            ("metro", "M1", False),
            ("dupage", "C2", True),
            ("chicago", "T1", False),
            ("naperville", "T2", False),
            ("here", "L1", False),
            ("there", "L2", False),
        ):
            place = Place()
            place.set_gramps_id(gramps_id)
            place.set_privacy(private)
            db.add_place(place, trans)
            found[key] = place
        for child, parents in (
            ("illinois", ["usa"]),
            ("cook", ["illinois"]),
            ("dupage", ["illinois"]),
            ("chicago", ["cook", "metro"]),
            ("naperville", ["dupage"]),
            ("here", ["there"]),
            ("there", ["here"]),
        ):
            for parent in parents:
                placeref = PlaceRef()
                placeref.set_reference_handle(found[parent].handle)
                found[child].add_placeref(placeref)
            db.commit_place(found[child], trans)
    handles = {key: place.handle for key, place in found.items()}
    yield db, handles
    db.close()


@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        (
            "enclosed_by",
            {"gramps_id": "U0"},
            {"illinois", "cook", "dupage", "chicago", "naperville"},
        ),
        (
            "enclosed_by",
            {"gramps_id": "S1"},
            {"cook", "dupage", "chicago", "naperville"},
        ),
        ("enclosed_by", {"gramps_id": "C1"}, {"chicago"}),
        # chicago is in metro as well as cook
        ("enclosed_by", {"gramps_id": "M1"}, {"chicago"}),
        ("enclosed_by", {"gramps_id": "T1"}, set()),
        ("encloses", {"gramps_id": "T1"}, {"cook", "metro", "illinois", "usa"}),
        ("encloses", {"gramps_id": "T2"}, {"dupage", "illinois", "usa"}),
        ("encloses", {"gramps_id": "U0"}, set()),
        # places that loop end
        ("enclosed_by", {"gramps_id": "L1"}, {"there"}),
        ("encloses", {"gramps_id": "L1"}, {"there"}),
        ("enclosed_by", {"gramps_id": "NOPE"}, set()),
        ("encloses", {"handle": "NOPE"}, set()),
    ],
)
def test_place_walks(places, name, arguments, expected):
    db, handles = places
    found = _call(db, name, **arguments)
    assert _keys(handles, found) == expected
    assert found == sorted(set(found))


def test_a_place_by_handle_is_the_same_as_by_gramps_id(places):
    db, handles = places
    assert _call(db, "encloses", handle=handles["chicago"]) == _call(
        db, "encloses", gramps_id="T1"
    )


@pytest.fixture(params=["PrivateProxyDb", "RestrictedDb"])
def guest_places(request, places):
    db, _ = places
    return (
        PrivateProxyDb(db)
        if request.param == "PrivateProxyDb"
        else RestrictedDb(db, GUEST)
    )


def test_a_private_place_stops_the_walk(places, guest_places):
    """Through a proxy, private `dupage` is left out, and so is
    `naperville`, inside only it; from `naperville` nothing is above."""
    _, handles = places
    assert _keys(handles, _call(guest_places, "enclosed_by", gramps_id="S1")) == {
        "cook",
        "chicago",
    }
    assert _call(guest_places, "encloses", gramps_id="T2") == []
    assert _call(guest_places, "enclosed_by", gramps_id="C2") == []
    assert _call(guest_places, "encloses", handle=handles["dupage"]) == []


def test_too_many_places_is_an_error_the_writer_sees(places, monkeypatch):
    db, _ = places
    monkeypatch.setattr(query_functions_module, "MAX_HANDLES", 2)
    with pytest.raises(QueryFunctionError) as raised:
        _call(db, "enclosed_by", gramps_id="U0")
    assert str(raised.value) == (
        "enclosed_by() reached more than 2 places; start from a smaller place"
    )
    assert len(_call(db, "enclosed_by", gramps_id="C1")) == 1


def test_enclosed_by_the_function_and_the_link(places):
    """With the function supplied, `enclosed_by` alone is still the link to
    the place directly above; the call is the function; and `in` without
    the parentheses is a mistake GOQL points out."""
    db, _ = places
    functions = query_functions(db)
    called = compile_expr_for_spec(
        PLACE, "handle in enclosed_by(gramps_id='C1')", functions=functions
    )
    assert repr(called) == repr(
        compile_expr_for_spec(
            PLACE, f"handle in {_call(db, 'enclosed_by', gramps_id='C1')!r}"
        )
    )
    for link in ("enclosed_by.gramps_id == 'C1'", "enclosed_by == None"):
        assert repr(compile_expr_for_spec(PLACE, link, functions=functions)) == repr(
            compile_expr_for_spec(PLACE, link)
        )
    compile_expr_for_spec(
        EVENT, "place in enclosed_by(gramps_id='S1')", functions=functions
    )
    with pytest.raises(QueryLangError, match="enclosed_by needs its parentheses"):
        compile_expr_for_spec(PLACE, "handle in enclosed_by", functions=functions)
