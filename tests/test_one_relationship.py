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
    """

    db: ClassVar[Any]
    people: ClassVar[dict[str, Person]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.db = make_database("sqlite")
        cls.db.load(":memory:")
        handles = {}
        names = [("top_f", M), ("top_m", F), ("second", F), ("half", M)]
        names += [("adopted", F), ("collapse", M)]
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
            ]
            families += [(f"l{i}", None, [f"l{i + 1}"]) for i in range(1, LINE)]
            families += [(None, f"r{i}", [f"r{i + 1}"]) for i in range(1, LINE)]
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
            if child == "adopted":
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
