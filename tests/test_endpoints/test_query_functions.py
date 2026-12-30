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

"""`ancestors(...)`/`descendants(...)`, `spouses_of(...)`/`siblings_of(...)`
and `enclosed_by(...)`/`encloses(...)` in GOQL expressions, through the query endpoints and the `MatchesQuery`
filter rule, on the example tree.

The owner's requests take the SQL path and a guest's the proxied one; the
example tree has no private people, so both must give the same answers
(privacy itself is tested in `tests/test_query_functions.py`).

In the example tree, I0044 (Lewis Anderson Garner) is recorded with a
custom relationship to both his parents, so he has no birth ancestors; of
his children with I0045, I0624 is his birth child (adopted by her) and
I0625 hers (adopted by him). Its places go country > state > county >
city: Cook County (P0160) holds Chicago (P1175), in Illinois (P0078), in
the USA (P0957); Fulton County (P0347) holds Canton (P1140), where four
events happened.
"""

import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from gramps_webapi.api.resources import query_functions as query_functions_module
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_OWNER

from . import BASE_URL, get_test_client
from .util import fetch_header

ROLES = (ROLE_OWNER, ROLE_GUEST)


class TestQueryFunctions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def _ids(self, role, url, where_expr, **body):
        rv = self.client.post(
            BASE_URL + url,
            json={
                "where_expr": where_expr,
                "select": ["gramps_id"],
                "limit": 500,
                **body,
            },
            headers=fetch_header(self.client, role=role),
        )
        self.assertEqual(rv.status_code, 200, rv.json)
        return [item["gramps_id"] for item in rv.json["items"]]

    def _same_for_every_role(self, url, where_expr, **body):
        results = [sorted(self._ids(role, url, where_expr, **body)) for role in ROLES]
        self.assertEqual(results[0], results[1], where_expr)
        return set(results[0])

    def test_ancestors(self):
        found = self._same_for_every_role(
            "/people/query/", "handle in ancestors(gramps_id='I0044')"
        )
        self.assertTrue({"I0106", "I0107", "I0104", "I0105"} <= found)
        self.assertNotIn("I0044", found)
        self.assertEqual(
            self._same_for_every_role(
                "/people/query/",
                "handle in ancestors(gramps_id='I0044', generations=1)",
            ),
            {"I0106", "I0107"},
        )

    def test_blood_only(self):
        self.assertEqual(
            self._same_for_every_role(
                "/people/query/",
                "handle in ancestors(gramps_id='I0044', blood_only=True)",
            ),
            set(),
        )
        children = self._same_for_every_role(
            "/people/query/", "handle in descendants(gramps_id='I0044', generations=1)"
        )
        blood = self._same_for_every_role(
            "/people/query/",
            "handle in descendants(gramps_id='I0044', generations=1, blood_only=True)",
        )
        self.assertTrue({"I0624", "I0625"} <= children)
        self.assertIn("I0624", blood)
        self.assertNotIn("I0625", blood)
        self.assertEqual(children - blood, {"I0625"})

    def test_descendants_are_the_ancestors_turned_around(self):
        for gramps_id in sorted(
            self._same_for_every_role(
                "/people/query/",
                "handle in descendants(gramps_id='I0106', generations=2)",
            )
        )[:5]:
            self.assertIn(
                "I0106",
                self._same_for_every_role(
                    "/people/query/",
                    f"handle in ancestors(gramps_id='{gramps_id}', generations=2)",
                ),
            )

    def test_min_generations_leaves_out_the_nearer_ones(self):
        within = self._same_for_every_role(
            "/people/query/", "handle in ancestors(gramps_id='I0044', generations=3)"
        )
        nearer = self._same_for_every_role(
            "/people/query/", "handle in ancestors(gramps_id='I0044', generations=1)"
        )
        self.assertEqual(
            self._same_for_every_role(
                "/people/query/",
                "handle in ancestors(gramps_id='I0044', generations=3, min_generations=2)",
            ),
            within - nearer,
        )

    def test_with_spouses_adds_the_spouses_of_everyone_found(self):
        expr = "descendants(gramps_id='I0106', generations=2)"
        self.assertEqual(
            self._same_for_every_role(
                "/people/query/",
                "handle in descendants(gramps_id='I0106', generations=2, with_spouses=True)",
            ),
            self._same_for_every_role(
                "/people/query/",
                f"handle in {expr} or "
                f"any(f.father in {expr} or f.mother in {expr} for f in families)",
            ),
        )

    def test_spouses_of_and_siblings_of_match_the_long_forms(self):
        for gramps_id in ("I0044", "I0045", "I0106", "I0624"):
            self.assertEqual(
                self._same_for_every_role(
                    "/people/query/", f"handle in spouses_of(gramps_id='{gramps_id}')"
                ),
                self._same_for_every_role(
                    "/people/query/",
                    f"gramps_id != '{gramps_id}' and any(f.father.gramps_id == "
                    f"'{gramps_id}' or f.mother.gramps_id == '{gramps_id}' "
                    "for f in families)",
                ),
                gramps_id,
            )
            self.assertEqual(
                self._same_for_every_role(
                    "/people/query/", f"handle in siblings_of(gramps_id='{gramps_id}')"
                ),
                self._same_for_every_role(
                    "/people/query/",
                    f"any(s.gramps_id == '{gramps_id}' for s in siblings)",
                ),
                gramps_id,
            )
            # half-siblings share a birth parent, so step-parents are left out
            parents = (
                f"ancestors(gramps_id='{gramps_id}', generations=1, blood_only=True)"
            )
            self.assertEqual(
                self._same_for_every_role(
                    "/people/query/",
                    f"handle in siblings_of(gramps_id='{gramps_id}', half=True)",
                ),
                self._same_for_every_role(
                    "/people/query/",
                    f"gramps_id != '{gramps_id}' and any(f.father in {parents} "
                    f"or f.mother in {parents} for f in parent_families)",
                )
                | self._same_for_every_role(
                    "/people/query/",
                    f"any(s.gramps_id == '{gramps_id}' for s in siblings)",
                ),
                gramps_id,
            )
        self.assertEqual(
            self._same_for_every_role(
                "/people/query/", "handle in spouses_of(gramps_id=['I0044', 'I0045'])"
            ),
            {"I0044", "I0045"},
        )

    def test_on_links_and_in_loops(self):
        self.assertEqual(
            self._same_for_every_role(
                "/families/query/",
                "father in ancestors(gramps_id='I0044', generations=1)",
            ),
            {"F0018"},
        )
        self.assertIn(
            "F0017",
            self._same_for_every_role(
                "/families/query/",
                "any(c in descendants(gramps_id='I0044', generations=1) for c in children)",
            ),
        )

    def test_with_env_select_and_order_by(self):
        header = fetch_header(self.client)
        rv = self.client.get(
            BASE_URL + "/people/?gramps_id=I0106&keys=handle", headers=header
        )
        robert = rv.json[0]["handle"]
        for role in ROLES:
            rv = self.client.post(
                BASE_URL + "/families/query/",
                json={
                    "where_expr": "father == Env.HOME",
                    "env": {"HOME": robert},
                    "select": [
                        "gramps_id",
                        "len([c for c in children if c in ancestors(gramps_id='I0624')]) as n",
                    ],
                    "order_by": [
                        "-len([c for c in children if c in ancestors(gramps_id='I0624')])"
                    ],
                },
                headers=fetch_header(self.client, role=role),
            )
            self.assertEqual(rv.status_code, 200, rv.json)
            self.assertEqual(rv.json["items"][0], {"gramps_id": "F0018", "n": 1})

    def test_mistakes_are_invalid_queries(self):
        for role in ROLES:
            rv = self.client.post(
                BASE_URL + "/people/query/",
                json={"where_expr": "handle in ancestors(gramps_id='I0044', gens=2)"},
                headers=fetch_header(self.client, role=role),
            )
            self.assertEqual(rv.status_code, 422)
            self.assertEqual(
                rv.json["error"]["messages"]["json"]["where_expr"],
                [
                    "ancestors() has no argument gens; did you mean generations? "
                    "(takes: gramps_id or handle, generations, min_generations, blood_only)"
                ],
            )

    def test_matches_query_rule(self):
        rules = {
            "rules": [
                {
                    "name": "MatchesQuery",
                    "values": ["handle in ancestors(gramps_id='I0044', generations=1)"],
                }
            ]
        }
        for role in ROLES:
            rv = self.client.get(
                BASE_URL
                + "/people/?"
                + urlencode({"rules": json.dumps(rules), "keys": "gramps_id"}),
                headers=fetch_header(self.client, role=role),
            )
            self.assertEqual(rv.status_code, 200, rv.json)
            self.assertEqual(
                sorted(p["gramps_id"] for p in rv.json), ["I0106", "I0107"]
            )
        rules["rules"][0]["values"] = ["handle in ancestors(gramps_id='I0044', gens=1)"]
        rv = self.client.get(
            BASE_URL + "/people/?" + urlencode({"rules": json.dumps(rules)}),
            headers=fetch_header(self.client),
        )
        self.assertEqual(rv.status_code, 422)
        self.assertIn("did you mean generations", json.dumps(rv.json))

    def test_reads_are_limited_even_when_nothing_is_returned(self):
        """Walks past the end of the tree return nothing but still read
        I0106's descendants; different calls each pay, so a request can't
        get around the limit by writing many of them."""
        calls = " or ".join(
            f"handle in descendants(gramps_id='I0106', min_generations={1000 + i})"
            for i in range(20)
        )
        for role in ROLES:
            self.assertEqual(self._ids(role, "/people/query/", calls), [])
            with patch.object(query_functions_module, "MAX_READS", 100):
                rv = self.client.post(
                    BASE_URL + "/people/query/",
                    json={"where_expr": calls},
                    headers=fetch_header(self.client, role=role),
                )
            self.assertEqual(rv.status_code, 422)
            self.assertIn("went past the 100 people", json.dumps(rv.json))

    def test_a_filters_rules_share_the_read_limit(self):
        call = "handle in descendants(gramps_id='I0106', min_generations={})"
        one = {"rules": [{"name": "MatchesQuery", "values": [call.format(1000)]}]}
        many = {
            "function": "or",
            "rules": [
                {"name": "MatchesQuery", "values": [call.format(1000 + i)]}
                for i in range(20)
            ],
        }
        for role in ROLES:
            with patch.object(query_functions_module, "MAX_READS", 100):
                rv = self.client.get(
                    BASE_URL + "/people/?" + urlencode({"rules": json.dumps(one)}),
                    headers=fetch_header(self.client, role=role),
                )
                self.assertEqual(rv.status_code, 200, rv.json)
                self.assertEqual(rv.json, [])
                rv = self.client.get(
                    BASE_URL + "/people/?" + urlencode({"rules": json.dumps(many)}),
                    headers=fetch_header(self.client, role=role),
                )
            self.assertEqual(rv.status_code, 422, rv.json)
            self.assertIn("went past the 100 people", json.dumps(rv.json))

    def test_enclosed_by_and_encloses(self):
        self.assertEqual(
            self._same_for_every_role(
                "/places/query/", "handle in enclosed_by(gramps_id='P0160')"
            ),
            {"P1175"},
        )
        self.assertEqual(
            self._same_for_every_role(
                "/places/query/", "handle in encloses(gramps_id='P1175')"
            ),
            {"P0160", "P0078", "P0957"},
        )
        self.assertEqual(
            self._same_for_every_role(
                "/events/query/", "place in enclosed_by(gramps_id='P0347')"
            ),
            {"E0332", "E0736", "E3079", "E3082"},
        )
        # every event in Illinois: in a place inside it, at any depth
        in_illinois = self._same_for_every_role(
            "/events/query/", "place in enclosed_by(gramps_id='P0078')"
        )
        self.assertEqual(len(in_illinois), 205)
        self.assertTrue({"E0332", "E1803"} <= in_illinois)

    def test_enclosed_by_alone_is_still_the_link(self):
        self.assertEqual(
            self._same_for_every_role(
                "/places/query/", "enclosed_by.gramps_id == 'P0160'"
            ),
            {"P1175"},
        )
        for role in ROLES:
            rv = self.client.post(
                BASE_URL + "/places/query/",
                json={"where_expr": "handle in enclosed_by"},
                headers=fetch_header(self.client, role=role),
            )
            self.assertEqual(rv.status_code, 422)
            self.assertEqual(
                rv.json["error"]["messages"]["json"]["where_expr"],
                [
                    "after `in`, enclosed_by needs its parentheses: "
                    "enclosed_by(gramps_id='P0001') is the function; enclosed_by "
                    "on its own is a link to one record, not a list"
                ],
            )
