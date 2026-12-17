#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026       David Straub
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

"""Tests for the ConnectionPathBetween person filter rule using example_gramps."""

import json
import unittest
from urllib.parse import quote

from gramps.gen.db import DbTxn
from gramps.gen.db.utils import make_database
from gramps.gen.lib import ChildRef, ChildRefType, Family, Person

from gramps_webapi.api.resources.filters import ConnectionPathBetween

from . import BASE_URL, get_test_client
from .util import fetch_header

HANDLE1 = "9BXKQC1PVLPYFMD6IX"
HANDLE2 = "ORFKQC4KLWEGTGR19L"
COUSIN1 = "B8TJQC53HJXOGXK8F7"
COUSIN2 = "C7WJQCN97IE7EBWY8H"


class TestConnectionPathBetween(unittest.TestCase):
    """Test cases for the ConnectionPathBetween rule."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()
        cls.headers = fetch_header(cls.client)
        cls.id1 = cls._get(f"/people/{HANDLE1}")["gramps_id"]
        cls.id2 = cls._get(f"/people/{HANDLE2}")["gramps_id"]

    @classmethod
    def _get(cls, path: str):
        rv = cls.client.get(BASE_URL + path, headers=cls.headers)
        assert rv.status_code == 200, rv.json
        return rv.json

    def _matches(self, values: list) -> set[str]:
        rules = {"rules": [{"name": "ConnectionPathBetween", "values": values}]}
        people = self._get(f"/people/?keys=handle&rules={quote(json.dumps(rules))}")
        return {person["handle"] for person in people}

    def _parents(self, handle: str, birth_only: bool = False) -> set[str]:
        """Return the parents of a person in all their parent families."""
        result = set()
        for family in self._get(f"/people/{handle}")["parent_family_list"]:
            family = self._get(f"/families/{family}")
            ref = next(r for r in family["child_ref_list"] if r["ref"] == handle)
            result.update(
                parent
                for parent, rel in (
                    (family["father_handle"], ref["frel"]),
                    (family["mother_handle"], ref["mrel"]),
                )
                if parent and (not birth_only or rel == "Birth")
            )
        return result

    def _shortest_paths(
        self,
        blood_only: bool = False,
        handle1: str = HANDLE1,
        handle2: str = HANDLE2,
    ) -> set[str]:
        """Return the people on the shortest paths of the paths endpoint,
        and the parents shared by siblings on them."""
        query = "?blood_only=true" if blood_only else ""
        paths = self._get(f"/relations/{handle1}/{handle2}/paths{query}")
        shortest = min(len(path["steps"]) for path in paths)
        result = set()
        for path in paths:
            if len(path["steps"]) > shortest:
                continue
            steps = path["steps"]
            result.update(step["handle"] for step in steps)
            for previous, step in zip(steps, steps[1:]):
                if step["link"] == "sibling":
                    result |= self._parents(
                        previous["handle"], blood_only
                    ) & self._parents(step["handle"], blood_only)
        return result

    def test_all_links(self):
        """Without the third value, the shortest chains over all links match."""
        matches = self._matches([self.id1, self.id2])
        self.assertIn(HANDLE1, matches)
        self.assertIn(HANDLE2, matches)
        self.assertEqual(matches, self._shortest_paths())
        # an explicit false is the same as leaving the value out
        self.assertEqual(self._matches([self.id1, self.id2, False]), matches)

    def test_blood_only(self):
        """With the third value, only blood chains match."""
        ids = [self._get(f"/people/{h}")["gramps_id"] for h in (COUSIN1, COUSIN2)]
        matches = self._matches(ids + [True])
        self.assertIn(COUSIN1, matches)
        self.assertIn(COUSIN2, matches)
        self.assertEqual(
            matches, self._shortest_paths(True, handle1=COUSIN1, handle2=COUSIN2)
        )

    def test_blood_only_by_birth(self):
        """Chains through adoptive or step links are no blood chains."""
        # all chains between these two people pass an adoptive or step link
        self.assertTrue(self._matches([self.id1, self.id2]))
        self.assertEqual(self._matches([self.id1, self.id2, True]), set())

    def test_cousins(self):
        """The grandparents two cousins share are matched."""
        # cousin -> parent -> sibling of the parent -> cousin
        expected = {COUSIN1, COUSIN2}
        for parent1 in self._parents(COUSIN1):
            for parent2 in self._parents(COUSIN2):
                grandparents = self._parents(parent1) & self._parents(parent2)
                if grandparents:
                    expected |= {parent1, parent2} | grandparents
        self.assertGreater(len(expected), 4)
        ids = [self._get(f"/people/{h}")["gramps_id"] for h in (COUSIN1, COUSIN2)]
        self.assertEqual(self._matches(ids + [True]), expected)
        self.assertEqual(self._matches(ids), expected)

    def test_partners(self):
        """Partners are connected, but not by blood."""
        father = self._get(f"/people/{HANDLE1}?extend=primary_parent_family")[
            "extended"
        ]["primary_parent_family"]["father_handle"]
        family = self._get(f"/people/{father}")["family_list"][0]
        mother = self._get(f"/families/{family}")["mother_handle"]
        ids = [
            self._get(f"/people/{handle}")["gramps_id"] for handle in (father, mother)
        ]
        self.assertEqual(self._matches(ids), {father, mother})
        self.assertEqual(self._matches(ids + [True]), set())

    def test_same_person(self):
        """A person is connected only to themselves."""
        self.assertEqual(self._matches([self.id1, self.id1]), {HANDLE1})

    def test_unknown_id(self):
        """An unknown Gramps ID matches nobody."""
        self.assertEqual(self._matches([self.id1, "doesnotexist"]), set())

    def test_adoptive_parent_of_siblings(self):
        """Blood siblings' shared adoptive parent only matches over all links."""
        db = make_database("sqlite")
        db.load(":memory:")
        try:
            people = {}
            with DbTxn("Create tree", db) as trans:
                for name in ("father", "mother", "adoptive", "sib1", "sib2"):
                    person = Person()
                    person.set_gramps_id(name)
                    people[name] = db.add_person(person, trans)
                # sib1 and sib2 are birth children of father and mother,
                # and both adopted by adoptive
                for parent, rel in (
                    ("father", ChildRefType.BIRTH),
                    ("adoptive", ChildRefType.ADOPTED),
                ):
                    family = Family()
                    family.set_father_handle(people[parent])
                    family.set_mother_handle(people["mother"])
                    for child in ("sib1", "sib2"):
                        ref = ChildRef()
                        ref.set_reference_handle(people[child])
                        ref.set_father_relation(rel)
                        family.add_child_ref(ref)
                    family_handle = db.add_family(family, trans)
                    for name in (parent, "mother"):
                        person = db.get_person_from_handle(people[name])
                        person.add_family_handle(family_handle)
                        db.commit_person(person, trans)
                    for name in ("sib1", "sib2"):
                        person = db.get_person_from_handle(people[name])
                        person.add_parent_family_handle(family_handle)
                        db.commit_person(person, trans)

            def matches(values: list) -> set[str]:
                rule = ConnectionPathBetween(values)
                rule.prepare(db, None)
                return {
                    name
                    for name, handle in people.items()
                    if handle in rule.selected_handles
                }

            self.assertEqual(
                matches(["sib1", "sib2", "1"]), {"sib1", "sib2", "father", "mother"}
            )
            self.assertEqual(
                matches(["sib1", "sib2"]),
                {"sib1", "sib2", "father", "mother", "adoptive"},
            )
        finally:
            db.close()

    def test_rule_listed(self):
        """The rule is listed with two person IDs and a boolean."""
        rules = self._get("/filters/people?rules=ConnectionPathBetween")["rules"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(
            rules[0]["types"],
            [
                {"type": "id", "namespace": "Person"},
                {"type": "id", "namespace": "Person"},
                {"type": "boolean"},
            ],
        )
