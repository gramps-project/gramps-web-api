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

"""Tests for get_one_relationship, compared with Gramps' calculator."""

import itertools
import unittest
from typing import Any, ClassVar

from gramps.gen.db import DbTxn
from gramps.gen.db.utils import make_database
from gramps.gen.lib import ChildRef, ChildRefType, Family, FamilyRelType, Person
from gramps.gen.relationship import get_relationship_calculator

from gramps_webapi.api.resources.util import get_one_relationship
from gramps_webapi.future_gramps import apply_patches
from gramps_webapi.future_gramps.relationship_path import (
    FamilyLinkGraph,
    find_connections,
    label_path,
)

M, F = Person.MALE, Person.FEMALE

# generations below the top couple on each of the two deep lines
LINE = 22


def setUpModule():
    apply_patches()


class OneRelationshipTest(unittest.TestCase):
    """Test get_one_relationship on a tree with deep lines.

    A couple has two children, each the start of a line of LINE generations,
    so the ends of the lines are LINE generations from the couple and
    (LINE - 1)th cousins. The couple also has an adopted child, the father a
    child with a second partner, and two people on the lines a child
    together (pedigree collapse).

    "t1" is adopted by "l1" and a birth child of "r1"; "t2" is the other way
    round. Siblings "s1" and "s2" are children of a family without recorded
    parents, and have the children "n1" and "n2".
    """

    db: ClassVar[Any]
    adoptions: ClassVar[set[tuple[str, str]]]
    people: ClassVar[dict[str, Person]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.db = make_database("sqlite")
        cls.db.load(":memory:")
        handles = {}
        names = [("top_f", M), ("top_m", F), ("second", F), ("half", M)]
        names += [("adopted", F), ("collapse", M), ("t1", M), ("t2", M)]
        names += [("s1", M), ("s2", F), ("n1", M), ("n2", F)]
        names += [(f"l{i}", M) for i in range(1, LINE + 1)]
        names += [(f"r{i}", F) for i in range(1, LINE + 1)]
        with DbTxn("Create tree", cls.db) as trans:
            for name, gender in names:
                person = Person()
                person.set_gender(gender)
                handles[name] = cls.db.add_person(person, trans)
            families: list[tuple[str | None, str | None, list[str]]] = [
                ("top_f", "top_m", ["l1", "r1", "adopted"]),
                ("top_f", "second", ["half"]),
                ("l3", "r3", ["collapse"]),
                ("l1", None, ["t1", "t2"]),
                (None, "r1", ["t1", "t2"]),
                (None, None, ["s1", "s2"]),
                ("s1", None, ["n1"]),
                (None, "s2", ["n2"]),
            ]
            families += [(f"l{i}", None, [f"l{i + 1}"]) for i in range(1, LINE)]
            families += [(None, f"r{i}", [f"r{i + 1}"]) for i in range(1, LINE)]
            # (child, parent) -> adopted
            cls.adoptions = {("t1", "l1"), ("t2", "r1")}
            for father, mother, children in families:
                cls._add_family(trans, handles, father, mother, children)
        cls.people = {
            name: cls.db.get_person_from_handle(handle)
            for name, handle in handles.items()
        }

    @classmethod
    def _add_family(cls, trans, handles, father, mother, children) -> None:
        family = Family()
        family.set_relationship(FamilyRelType.MARRIED)
        if father:
            family.set_father_handle(handles[father])
        if mother:
            family.set_mother_handle(handles[mother])
        for child in children:
            ref = ChildRef()
            ref.set_reference_handle(handles[child])
            if child == "adopted" or (child, father or mother) in cls.adoptions:
                ref.set_mother_relation(ChildRefType.ADOPTED)
                ref.set_father_relation(ChildRefType.ADOPTED)
            family.add_child_ref(ref)
        family_handle = cls.db.add_family(family, trans)
        for parent in (father, mother):
            if parent:
                person = cls.db.get_person_from_handle(handles[parent])
                person.add_family_handle(family_handle)
                cls.db.commit_person(person, trans)
        for child in children:
            person = cls.db.get_person_from_handle(handles[child])
            person.add_parent_family_handle(family_handle)
            cls.db.commit_person(person, trans)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.db.close()

    def _get(self, name1: str, name2: str, depth: int) -> tuple[str, int, int]:
        return get_one_relationship(
            self.db, self.people[name1], self.people[name2], depth
        )

    def _gramps(self, name1: str, name2: str, depth: int) -> tuple[str, int, int]:
        calc = get_relationship_calculator(reinit=True)
        calc.set_depth(depth)
        return calc.get_one_relationship(
            self.db, self.people[name1], self.people[name2], extra_info=True
        )

    def test_deep_ancestor(self):
        """A direct ancestor more than 15 generations up is found."""
        rel = self._get(f"l{LINE}", "top_f", depth=LINE + 1)
        self.assertEqual(rel, self._gramps(f"l{LINE}", "top_f", depth=LINE + 1))
        self.assertEqual(rel[1:], (LINE, 0))
        self.assertTrue(rel[0])

    def test_deep_cousins(self):
        """Cousins more than 15 links apart are found."""
        rel = self._get(f"l{LINE}", f"r{LINE}", depth=LINE + 1)
        self.assertEqual(rel, self._gramps(f"l{LINE}", f"r{LINE}", depth=LINE + 1))
        self.assertEqual(rel[1:], (LINE, LINE))

    def test_depth_limits_each_side(self):
        """A common ancestor must be fewer than depth generations away."""
        self.assertEqual(self._get(f"l{LINE}", "top_f", depth=LINE), ("", -1, -1))
        rel = self._get(f"l{LINE}", "l1", depth=LINE)
        self.assertEqual(rel[1:], (LINE - 1, 0))

    def test_same_as_gramps(self):
        """Every pair gives the same result as Gramps' calculator."""
        names = ["top_f", "top_m", "second", "half", "adopted", "collapse"]
        names += ["l1", "l2", "l4", "l5", "r1", "r2", "r4", "r5", f"l{LINE}"]
        for name1, name2 in itertools.permutations(names, 2):
            for depth in (3, 6, LINE + 1):
                with self.subTest(name1=name1, name2=name2, depth=depth):
                    self.assertEqual(
                        self._get(name1, name2, depth),
                        tuple(self._gramps(name1, name2, depth)),
                    )

    def test_birth_line_preferred(self):
        """An adoption further down a line doesn't hide a birth line.

        Both lines from "top_f" down to t1 and t2 start with a birth child,
        so the choice must look further down. One of t1 and t2 takes the
        adoptive line first, whichever handle sorts first.
        """
        for name1, name2 in (("t1", "half"), ("half", "t1"), ("t2", "half")):
            with self.subTest(name1=name1, name2=name2):
                rel = self._get(name1, name2, depth=6)
                self.assertEqual(rel, tuple(self._gramps(name1, name2, depth=6)))
                self.assertNotIn("step", rel[0])

    def test_family_without_parents(self):
        """Children of a family without recorded parents are siblings."""
        cases = {
            ("s1", "s2"): ("sister", 1, 1),
            ("s2", "s1"): ("brother", 1, 1),
            ("s1", "n2"): ("niece", 1, 2),
            ("n2", "s1"): ("uncle", 2, 1),
            ("n1", "n2"): ("first cousin", 2, 2),
        }
        for (name1, name2), expected in cases.items():
            with self.subTest(name1=name1, name2=name2):
                rel = self._get(name1, name2, depth=6)
                self.assertEqual(rel, expected)
                self.assertEqual(rel, tuple(self._gramps(name1, name2, depth=6)))
        # the family counts as a generation, as in Gramps
        self.assertEqual(self._get("n1", "n2", depth=2), ("", -1, -1))


def _build(
    people: list[tuple[str, int]],
    families: list[tuple[str | None, str | None, list[str], set[str]]],
) -> tuple[Any, dict[str, Person]]:
    """Return a database with the people and the families as (father,
    mother, children, adopted children), and the people by name."""
    db = make_database("sqlite")
    db.load(":memory:")
    handles = {}
    with DbTxn("Create tree", db) as trans:
        for name, gender in people:
            person = Person()
            person.set_gender(gender)
            handles[name] = db.add_person(person, trans)
        for father, mother, children, adopted in families:
            family = Family()
            family.set_relationship(FamilyRelType.MARRIED)
            if father:
                family.set_father_handle(handles[father])
            if mother:
                family.set_mother_handle(handles[mother])
            for child in children:
                ref = ChildRef()
                ref.set_reference_handle(handles[child])
                if child in adopted:
                    ref.set_mother_relation(ChildRefType.ADOPTED)
                    ref.set_father_relation(ChildRefType.ADOPTED)
                family.add_child_ref(ref)
            family_handle = db.add_family(family, trans)
            for parent in (father, mother):
                if parent:
                    person = db.get_person_from_handle(handles[parent])
                    person.add_family_handle(family_handle)
                    db.commit_person(person, trans)
            for child in children:
                person = db.get_person_from_handle(handles[child])
                person.add_parent_family_handle(family_handle)
                db.commit_person(person, trans)
    return db, {name: db.get_person_from_handle(h) for name, h in handles.items()}


class TiedAncestorsTest(unittest.TestCase):
    """Test choosing between nearest common ancestors with the same number
    of generations in all, and the family a sibling step goes through."""

    def _check(self, db, people, name1, name2, expected, gramps=True):
        rel = get_one_relationship(db, people[name1], people[name2], 6)
        self.assertEqual(rel, expected)
        if gramps:
            calc = get_relationship_calculator(reinit=True)
            calc.set_depth(6)
            self.assertEqual(
                rel,
                tuple(
                    calc.get_one_relationship(
                        db, people[name1], people[name2], extra_info=True
                    )
                ),
            )

    def test_couple_over_one_parent(self):
        """Through a couple at (2, 2) rather than one parent at (1, 3)."""
        # "a" is p1's father and p2's great-grandfather through another
        # partner; the couple "b" + "bw" are grandparents of both
        people = [("a", M), ("aw", F), ("p1", M), ("mo", F), ("b", M), ("bw", F)]
        people += [("x", M), ("xw", F), ("y", F), ("z", M), ("p2", M)]
        db, people_by_name = _build(
            people,
            [
                ("a", "mo", ["p1"], set()),
                ("a", "aw", ["x"], set()),
                ("x", "xw", ["y"], set()),
                ("b", "bw", ["mo", "z"], set()),
                ("z", "y", ["p2"], set()),
            ],
        )
        self._check(db, people_by_name, "p1", "p2", ("first cousin", 2, 2))
        self._check(db, people_by_name, "p2", "p1", ("first cousin", 2, 2))
        db.close()

    def test_even_split(self):
        """Between two couples, the more even split in both directions.

        Gramps' choice here depends on the direction, so only one direction
        is compared with it.
        """
        people = [("a", M), ("aw", F), ("p1", M), ("pf", M), ("mo", F)]
        people += [("b", M), ("bw", F), ("x", M), ("xw", F), ("y", F)]
        people += [("z", M), ("p2", M)]
        db, people_by_name = _build(
            people,
            [
                ("a", "aw", ["p1", "x"], set()),
                ("pf", "mo", ["p1"], set()),
                ("x", "xw", ["y"], set()),
                ("b", "bw", ["mo", "z"], set()),
                ("z", "y", ["p2"], set()),
            ],
        )
        self._check(db, people_by_name, "p1", "p2", ("first cousin", 2, 2))
        self._check(
            db, people_by_name, "p2", "p1", ("first cousin", 2, 2), gramps=False
        )
        db.close()

    def test_sibling_step_through_ancestors_family(self):
        """Half siblings through "a" who were both adopted by another couple
        are related through "a", by birth, not through the adoptive family."""
        people = [("a", M), ("b", F), ("c", F), ("g", M), ("h", F), ("c1", M)]
        people += [("c2", F), ("k1", M), ("k2", F), ("w1", F), ("h2", M)]
        db, people_by_name = _build(
            people,
            [
                ("a", "b", ["c1"], set()),
                ("a", "c", ["c2"], set()),
                ("g", "h", ["c1", "c2"], {"c1", "c2"}),
                ("c1", "w1", ["k1"], set()),
                ("h2", "c2", ["k2"], set()),
            ],
        )
        self._check(db, people_by_name, "k1", "k2", ("half first cousin", 2, 2))
        self._check(db, people_by_name, "k1", "c2", ("half-aunt", 2, 1))
        db.close()


class HalfRelationshipTest(unittest.TestCase):
    """Test relatives through half siblings, and through siblings that may be
    half siblings but have a parent who is not recorded."""

    def _check(self, families, expected):
        """Check the most direct relationship, Gramps' own answer, and the
        labels at the end of every path between two people."""
        names = dict.fromkeys(
            name
            for father, mother, children in families
            for name in (father, mother, *children)
            if name
        )
        db, people = _build(
            [(name, F if name.startswith("f_") else M) for name in names],
            [
                (father, mother, children, set())
                for father, mother, children in families
            ],
        )
        self.addCleanup(db.close)
        graph = FamilyLinkGraph.from_db(db)
        calc = get_relationship_calculator(reinit=True)
        for (name1, name2), relationship in expected.items():
            with self.subTest(name1=name1, name2=name2):
                person1, person2 = people[name1], people[name2]
                self.assertEqual(
                    get_one_relationship(db, person1, person2, 6)[0], relationship
                )
                self.assertEqual(
                    calc.get_one_relationship(db, person1, person2), relationship
                )
                paths = find_connections(graph, person1.handle, person2.handle)
                self.assertTrue(paths)
                self.assertEqual(
                    {label_path(calc, db, graph, path)[-1] for path in paths},
                    {relationship},
                )

    def test_half(self):
        """The sons of a man and two wives, and their children."""
        self._check(
            [
                ("john", "f_mary", ["richard"]),
                ("john", "f_ann", ["thomas"]),
                ("richard", "f_elizabeth", ["james"]),
                ("thomas", "f_jane", ["f_emily"]),
            ],
            {
                ("richard", "thomas"): "half-brother",
                ("james", "thomas"): "half-uncle",
                ("thomas", "james"): "half-nephew",
                ("james", "f_emily"): "half first cousin",
            },
        )

    def test_unknown_parent(self):
        """The same with only one wife recorded: they may be full siblings."""
        self._check(
            [
                ("john", "f_mary", ["richard"]),
                ("john", None, ["thomas"]),
                ("richard", "f_elizabeth", ["james"]),
                ("thomas", "f_jane", ["f_emily"]),
            ],
            {
                ("richard", "thomas"): "brother",
                ("james", "thomas"): "uncle",
                ("thomas", "james"): "nephew",
                ("james", "f_emily"): "first cousin",
            },
        )
