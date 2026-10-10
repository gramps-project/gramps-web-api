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

"""Tests for the POST /api/people/query/ endpoint using example_gramps."""

import string
import unittest
from unittest.mock import patch

from gramps.gen.proxy.proxybase import ProxyDbBase
from gramps_object_query_language.evaluator import RawDataReader

from gramps_webapi.api.resources.object_query import (
    run_query_with_total as _real_run_query_with_total,
)
from gramps_webapi.api.util import get_db_handle
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_OWNER

from . import BASE_URL, get_object_count, get_test_client
from .util import fetch_header

TEST_URL = BASE_URL + "/people/query/"

_ASCII_NOCASE_TABLE = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _ascii_nocase_key(value: str) -> str:
    """ASCII-only case fold, matching SQLite's built-in `NOCASE` collation --
    gramps-object-query-language's default for text `ORDER BY` columns when
    no explicit `collation` is requested.
    """
    return value.translate(_ASCII_NOCASE_TABLE)


class _FakeNonPrivateProxy(ProxyDbBase):
    """Minimal stand-in for a non-privacy proxy (e.g. `LivingProxyDb`).

    Deliberately skips `ProxyDbBase.__init__`'s bookmark/name-format wiring
    -- it only needs to be recognized as *some* `ProxyDbBase`, to exercise
    the endpoint's proxied dispatch path. Defines no `include_*`/`sanitize_*`
    overrides of its own, so `ProxyDbBase`'s own defaults (pass everything
    through) apply -- this proxy filters nothing, so a query through it
    should return exactly what an unproxied query would.
    """

    def __init__(self, db):
        self.db = self.basedb = db


class TestPeopleQuery(unittest.TestCase):
    """Test cases for the fast, SQL-pushed-down Person query endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()
        cls.maxDiff = None

    def _fetch_all(self, header, body_without_paging, page_size=200):
        """Page through the endpoint via keyset pagination, collecting all rows.

        Needed because example_gramps has more people than the endpoint's
        max `limit` (1000), so a single request can't retrieve everything.
        """
        body = dict(body_without_paging)
        body.setdefault("order_by", ["handle"])
        body["limit"] = page_size
        items = []
        after = None
        while True:
            if after is not None:
                body["after"] = after
            rv = self.client.post(TEST_URL, json=body, headers=header)
            self.assertEqual(rv.status_code, 200)
            items.extend(rv.json["items"])
            after = rv.json["next_after"]
            if after is None:
                return items

    def test_requires_token(self):
        rv = self.client.post(TEST_URL, json={})
        self.assertEqual(rv.status_code, 401)

    def test_non_private_proxy_database_routes_through_proxied_path(self):
        # get_db_handle() never actually constructs anything other than the
        # raw db or a PrivateProxyDb today -- but the endpoint must not
        # *assume* that. Any `ProxyDbBase` (e.g. a future LivingProxyDb)
        # must be queryable correctly: dispatch goes through Gramps' own
        # Filter/Rule machinery (proxied_query.run_query) rather than a
        # second, SQL-side reimplementation of that proxy's rules -- so
        # results reflect whatever *this* proxy actually filters, not a
        # hardcoded assumption about which proxy types are "safe" to bypass.
        header = fetch_header(self.client)

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        with patch(
            "gramps_webapi.api.resources.object_query.get_db_handle",
            side_effect=fake_get_db_handle,
        ):
            items = self._fetch_all(header, {"select": ["handle"]})
        # This fake proxy filters nothing, so it must match the unproxied
        # SQL path's result exactly.
        self.assertEqual(len(items), get_object_count("people"))

    def test_default_query_returns_all_people(self):
        header = fetch_header(self.client)
        items = self._fetch_all(header, {"select": ["handle"]})
        self.assertEqual(len(items), get_object_count("people"))

    def test_total_count_omitted_by_default(self):
        # Matches the rest of the API's convention (objects.py/emit.py/
        # history.py): total count is an X-Total-Count response header, not
        # a body field -- and it's opt-in here since, unlike those endpoints,
        # it costs a genuinely separate COUNT(*) query.
        header = fetch_header(self.client)
        rv = self.client.post(TEST_URL, json={"limit": 5}, headers=header)
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn("X-Total-Count", rv.headers)

    def test_total_count_reflects_all_matching_rows_not_just_this_page(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle"], "limit": 5, "count": True},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(rv.json["items"]), 5)  # capped by limit
        self.assertEqual(int(rv.headers["X-Total-Count"]), get_object_count("people"))

    def test_total_count_respects_where_filter(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "where_expr": "gender == 1",
                "limit": 5,
                "count": True,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        all_items = self._fetch_all(header, {"select": ["handle"]})
        total_count = int(rv.headers["X-Total-Count"])
        self.assertGreater(total_count, 0)
        self.assertLess(total_count, len(all_items))

    def test_total_count_stable_across_pages(self):
        header = fetch_header(self.client)
        body = {
            "select": ["handle"],
            "order_by": ["handle"],
            "limit": 5,
            "count": True,
        }
        rv1 = self.client.post(TEST_URL, json=body, headers=header)
        body_page2 = dict(body, after=rv1.json["next_after"])
        rv2 = self.client.post(TEST_URL, json=body_page2, headers=header)
        self.assertEqual(rv1.headers["X-Total-Count"], rv2.headers["X-Total-Count"])
        self.assertEqual(int(rv1.headers["X-Total-Count"]), get_object_count("people"))

    def test_select_restricts_returned_columns(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", "surname"], "limit": 5},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        for item in rv.json["items"]:
            self.assertEqual(set(item), {"handle", "surname"})

    def test_where_eq_filters_rows(self):
        header = fetch_header(self.client)
        all_items = self._fetch_all(header, {"select": ["handle"]})
        male_items = self._fetch_all(
            header,
            {
                "select": ["handle"],
                "where_expr": "gender == 1",
            },
        )
        self.assertGreater(len(male_items), 0)
        self.assertLess(len(male_items), len(all_items))

    def test_unknown_column_in_where_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"where_expr": "not_a_column == 1"},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_unknown_column_in_select_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL, json={"select": ["not_a_column"]}, headers=header
        )
        self.assertEqual(rv.status_code, 422)

    def test_unknown_column_in_order_by_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"order_by": ["not_a_column"]},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_in_requires_nonempty_list(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"where_expr": "gender in []"},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def _some_handles(self, header, n):
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "order_by": ["handle"],
                "limit": n,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        return [item["handle"] for item in rv.json["items"]]

    def _env_query(self, header, where_expr, env, **extra):
        return self.client.post(
            TEST_URL,
            json={"select": ["handle"], "where_expr": where_expr, "env": env, **extra},
            headers=header,
        )

    def test_env_single_value(self):
        header = fetch_header(self.client)
        handle = self._some_handles(header, 1)[0]
        rv = self._env_query(
            header, "handle == Env.HOME_PERSON", {"HOME_PERSON": handle}
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual([i["handle"] for i in rv.json["items"]], [handle])

    def test_env_list_and_empty_list(self):
        header = fetch_header(self.client)
        handles = self._some_handles(header, 3)
        rv = self._env_query(header, "handle in Env.BOOKMARKS", {"BOOKMARKS": handles})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(sorted(i["handle"] for i in rv.json["items"]), sorted(handles))
        rv = self._env_query(header, "handle in Env.BOOKMARKS", {"BOOKMARKS": []})
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.json["items"], [])
        rv = self._env_query(
            header, "handle not in Env.BOOKMARKS", {"BOOKMARKS": []}, count=True
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(int(rv.headers["X-Total-Count"]), get_object_count("people"))

    def test_env_value_with_quotes_is_not_parsed(self):
        header = fetch_header(self.client)
        rv = self._env_query(
            header, "surname == Env.NAME", {"NAME": "x' or handle != '"}
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.json["items"], [])

    def test_env_errors_are_422(self):
        header = fetch_header(self.client)
        cases = [
            ("handle == Env.HOME", None, "unknown Env value"),
            ("handle == Env.HOME", {"OTHER": "x"}, "Env.OTHER"),
            ("handle == Env.BOOKMARKS", {"BOOKMARKS": ["a"]}, "is a list"),
            ("handle in Env.HOME", {"HOME": "a"}, "is a single value"),
            ("handle == Env.HOME", {"HOME": {"a": 1}}, "must be a string"),
            ("handle == Env", {}, "needs a name"),
        ]
        for where_expr, env, message in cases:
            with self.subTest(where_expr=where_expr, env=env):
                rv = self._env_query(header, where_expr, env)
                self.assertEqual(rv.status_code, 422)
                self.assertIn(message, str(rv.json))

    def _on_both_paths(self, header, body):
        """`body`'s response on the SQL path, then on the proxied path."""

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        responses = [self.client.post(TEST_URL, json=body, headers=header)]
        with patch(
            "gramps_webapi.api.resources.object_query.get_db_handle",
            side_effect=fake_get_db_handle,
        ):
            responses.append(self.client.post(TEST_URL, json=body, headers=header))
        return responses

    def test_env_value_of_the_wrong_type_is_422(self):
        header = fetch_header(self.client)
        cases = [
            ("len(event_ref_list) > Env.N", {"N": "a"}, "cannot compare"),
            ("gramps_id == Env.N", {"N": 3}, "cannot compare"),
            ("regex(gramps_id, Env.P)", {"P": "("}, "invalid regex pattern"),
        ]
        for where_expr, env, message in cases:
            body = {"where_expr": where_expr, "env": env}
            for rv in self._on_both_paths(header, body):
                with self.subTest(where_expr=where_expr):
                    self.assertEqual(rv.status_code, 422)
                    self.assertEqual(
                        rv.json["error"]["message"], "Invalid 'where_expr'"
                    )
                    self.assertIn(message, str(rv.json))

    def test_env_in_select_and_order_by(self):
        header = fetch_header(self.client)
        body = {
            "select": ["handle", "count(events, description == Env.D) as n"],
            "order_by": ["-count(events, description == Env.D)", "handle"],
            "env": {"D": "no such description"},
            "limit": 5,
        }
        for rv in self._on_both_paths(header, body):
            self.assertEqual(rv.status_code, 200)
            self.assertEqual([i["n"] for i in rv.json["items"]], [0] * 5)

    def test_env_nothing_uses_is_422_without_where_expr(self):
        header = fetch_header(self.client)
        for body in (
            {"env": {"BOOKMARKS": ["a"]}},
            {"where_expr": "", "env": {"BOOKMARKS": ["a"]}},
            {"select": ["handle"], "env": {"BOOKMARKS": ["a"]}},
        ):
            for rv in self._on_both_paths(header, body):
                with self.subTest(body=body):
                    self.assertEqual(rv.status_code, 422)
                    self.assertEqual(rv.json["error"]["message"], "Invalid 'env'")
        # An empty env has nothing to ignore; one a where_expr is given with
        # is the caller's to pass, used or not.
        for body in (
            {"env": {}},
            {"env": None},
            {"where_expr": "gender == Person.MALE", "env": {"HOME": "x"}},
        ):
            for rv in self._on_both_paths(header, body):
                with self.subTest(body=body):
                    self.assertEqual(rv.status_code, 200)

    def test_env_on_the_proxied_path(self):
        header = fetch_header(self.client)
        handles = self._some_handles(header, 2)

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        with patch(
            "gramps_webapi.api.resources.object_query.get_db_handle",
            side_effect=fake_get_db_handle,
        ):
            rv = self._env_query(
                header, "handle in Env.SELECTION", {"SELECTION": handles}
            )
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(
                sorted(i["handle"] for i in rv.json["items"]), sorted(handles)
            )
            rv = self._env_query(header, "handle in Env.SELECTION", {"SELECTION": []})
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.json["items"], [])

    def test_order_by_surname_is_sorted(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["surname"],
                "order_by": ["surname"],
                "limit": 1000,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        surnames = [item["surname"] or "" for item in rv.json["items"]]
        self.assertEqual(surnames, sorted(surnames, key=_ascii_nocase_key))

    def test_no_locale_uses_plain_codepoint_order_not_system_locale(self):
        # Regression test: requests without an explicit `locale` must sort by
        # plain ASCII-case-insensitive codepoint order (matching SQLite's own
        # built-in NOCASE default -- see gramps-object-query-language's
        # `_column_expr`), not silently apply the server process's system
        # locale collation. example_gramps includes "Álvarez", which a
        # locale-aware (e.g. en_US) collation sorts near "Alvarez" -- with
        # "A" names -- while ASCII-NOCASE order (and SQLite's NOCASE
        # collation) sorts it after all plain-ASCII names, since 'Á' > 'z'
        # by codepoint and NOCASE doesn't fold non-ASCII letters.
        header = fetch_header(self.client)
        items = self._fetch_all(
            header,
            {
                "select": ["surname"],
                "order_by": ["surname"],
            },
        )
        surnames = [item["surname"] or "" for item in items]
        self.assertEqual(surnames, sorted(surnames, key=_ascii_nocase_key))
        self.assertIn("Álvarez", surnames)
        # Under codepoint order, "Á" (U+00C1) sorts after all plain-ASCII
        # letters -- so "Álvarez" must come after "Andersen", not be
        # interleaved with the "A" names the way locale-aware collation
        # (which treats "Á" as close to "A") would place it.
        self.assertGreater(surnames.index("Álvarez"), surnames.index("Andersen"))

    def test_keyset_pagination_covers_all_rows_without_overlap(self):
        header = fetch_header(self.client)
        total = get_object_count("people")
        page_size = max(1, total // 3)

        seen_handles = []
        after = None
        for _ in range(total + 1):  # safety bound against an infinite loop
            body = {
                "select": ["handle"],
                "order_by": ["surname"],
                "limit": page_size,
            }
            if after is not None:
                body["after"] = after
            rv = self.client.post(TEST_URL, json=body, headers=header)
            self.assertEqual(rv.status_code, 200)
            handles = [item["handle"] for item in rv.json["items"]]
            seen_handles.extend(handles)
            after = rv.json["next_after"]
            if after is None:
                break

        self.assertEqual(len(seen_handles), total)
        self.assertEqual(len(set(seen_handles)), total)  # no duplicates/overlap

    def test_next_after_is_null_when_page_exactly_exhausts_results(self):
        # Regression test: a naive `len(rows) == limit` check can't tell "the
        # last page happens to be full" apart from "there's another page
        # coming", forcing a wasted follow-up request. Asking for exactly
        # as many rows as match in one page must report no next page.
        # Filtered to gender == FEMALE since example_gramps has more people
        # than the endpoint's max `limit` (1000) -- a where filter is needed
        # to get a matching count small enough to request in a single page.
        header = fetch_header(self.client)
        where_expr = "gender == 0"
        probe = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "where_expr": where_expr,
                "limit": 1,
                "count": True,
            },
            headers=header,
        )
        self.assertEqual(probe.status_code, 200)
        total = int(probe.headers["X-Total-Count"])
        self.assertLessEqual(total, 1000)  # fits in a single page

        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "where_expr": where_expr,
                "order_by": ["handle"],
                "limit": total,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(rv.json["items"]), total)
        self.assertIsNone(rv.json["next_after"])

    def test_invalid_after_cursor_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"after": "does-not-exist"},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_limit_out_of_range_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(TEST_URL, json={"limit": 0}, headers=header)
        self.assertEqual(rv.status_code, 422)
        rv = self.client.post(TEST_URL, json={"limit": 100000}, headers=header)
        self.assertEqual(rv.status_code, 422)

    def test_locale_sort_returns_sorted_results(self):
        header = fetch_header(self.client)
        items = self._fetch_all(
            header,
            {
                "select": ["surname"],
                "order_by": ["surname"],
                "locale": "de",
            },
        )
        # Locale collation can reorder relative to a plain Python sort (e.g.
        # accented characters), so just confirm the request succeeds and
        # returns every row -- exact ordering under German collation isn't
        # asserted here.
        self.assertEqual(len(items), get_object_count("people"))

    def test_unrecognized_locale_falls_back_to_default(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "order_by": ["surname"],
                "locale": "zz",
                "limit": 5,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)

    def test_locale_sort_does_not_apply_collate_to_non_text_columns(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "order_by": ["gender"],
                "locale": "de",
                "limit": 5,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)

    def test_locale_rejected_on_proxied_path(self):
        # The proxied path (`run_query`) sorts in plain Python order with no
        # `COLLATE` equivalent to the SQL path's `locale` param -- silently
        # ignoring `locale` there would return a different sort order than
        # the same request gets when unproxied, depending on the caller's
        # permissions alone. Must be rejected outright instead.
        header = fetch_header(self.client)

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        with patch(
            "gramps_webapi.api.resources.object_query.get_db_handle",
            side_effect=fake_get_db_handle,
        ):
            rv = self.client.post(
                TEST_URL,
                json={
                    "select": ["handle"],
                    "order_by": ["surname"],
                    "locale": "de",
                    "limit": 5,
                },
                headers=header,
            )
        self.assertEqual(rv.status_code, 422)

    def _proxied_calls(self, header, body, fake_proxy=True):
        """POST to the proxied path, returning (response, the keyword
        arguments of each `run_query_with_total` call). With `fake_proxy`,
        the database is a `_FakeNonPrivateProxy`; otherwise it is whatever
        the role gets."""

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        calls = []

        def counting_run_query(*args, **kwargs):
            calls.append(kwargs)
            return _real_run_query_with_total(*args, **kwargs)

        with (
            patch(
                "gramps_webapi.api.resources.object_query.get_db_handle",
                side_effect=fake_get_db_handle if fake_proxy else get_db_handle,
            ),
            patch(
                "gramps_webapi.api.resources.object_query.run_query_with_total",
                side_effect=counting_run_query,
            ),
        ):
            rv = self.client.post(TEST_URL, json=body, headers=header)
        return rv, calls

    def _count_with_call_tracking(self, header, body):
        """POST to the proxied path, returning (response, number of passes
        over the records, i.e. `run_query_with_total` calls)."""
        rv, calls = self._proxied_calls(header, body)
        return rv, len(calls)

    def test_restricted_db_is_read_as_raw_data(self):
        # RestrictedDb cleans raw data directly, so a guest's query reads it
        # raw; a Gramps proxy builds each object anyway, so it keeps the
        # default object reader.
        body = {"select": ["handle"], "limit": 2}
        rv, calls = self._proxied_calls(
            fetch_header(self.client, role=ROLE_GUEST), body, fake_proxy=False
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0]["reader"], RawDataReader)
        rv, calls = self._proxied_calls(fetch_header(self.client), body)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["reader"])

    def test_proxied_count_when_the_first_page_is_the_whole_result(self):
        # When the (over-fetched) first page already contains every match,
        # the total is the number of rows returned.
        header = fetch_header(self.client)
        rv, call_count = self._count_with_call_tracking(
            header,
            {
                "select": ["handle"],
                "where_expr": "gramps_id == 'I00000'",
                "limit": 50,
                "count": True,
            },
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(int(rv.headers["X-Total-Count"]), len(rv.json["items"]))
        self.assertEqual(call_count, 1)  # no second, unlimited count query

    def test_proxied_count_comes_from_the_same_pass_when_paginated(self):
        # A page that does *not* contain every match still gets the full
        # total from the one pass that found the page -- no second,
        # unlimited query over every record.
        header = fetch_header(self.client)
        rv, call_count = self._count_with_call_tracking(
            header,
            {"select": ["handle"], "limit": 2, "count": True},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(int(rv.headers["X-Total-Count"]), get_object_count("people"))
        self.assertEqual(call_count, 1)

    def test_private_people_excluded_without_permission(self):
        # ROLE_GUEST lacks PERM_VIEW_PRIVATE; ROLE_OWNER has it. (ROLE_MEMBER
        # is *not* a valid "lacks PERM_VIEW_PRIVATE" role in this codebase --
        # PERMISSIONS[ROLE_MEMBER] already grants it, per auth/const.py.)
        header_owner = fetch_header(self.client, role=ROLE_OWNER)
        header_guest = fetch_header(self.client, role=ROLE_GUEST)

        # example_gramps ships with no private people, so create one --
        # otherwise this check would pass vacuously regardless of whether
        # privacy filtering actually works.
        handle = "test_query_private_person"
        rv = self.client.post(
            BASE_URL + "/people/",
            json={"_class": "Person", "handle": handle, "private": True},
            headers=header_owner,
        )
        self.assertEqual(rv.status_code, 201)
        try:
            owner_items = self._fetch_all(header_owner, {"select": ["handle"]})
            guest_items = self._fetch_all(header_guest, {"select": ["handle"]})
            owner_handles = {item["handle"] for item in owner_items}
            guest_handles = {item["handle"] for item in guest_items}

            self.assertIn(handle, owner_handles)
            self.assertNotIn(handle, guest_handles)
            self.assertEqual(len(owner_handles) - len(guest_handles), 1)
        finally:
            self.client.delete(BASE_URL + f"/people/{handle}", headers=header_owner)

    def test_guest_sees_private_parts_like_missing_ones(self):
        """For a guest, a private name doesn't match and a private person's
        handle is as invalid a cursor as a nonexistent one."""
        header_owner = fetch_header(self.client, role=ROLE_OWNER)
        header_guest = fetch_header(self.client, role=ROLE_GUEST)
        private_handle = "test_query_private_cursor"
        name_handle = "test_query_private_name"
        surname = "QuerySecretSurname"
        for payload in (
            {"_class": "Person", "handle": private_handle, "private": True},
            {
                "_class": "Person",
                "handle": name_handle,
                "primary_name": {
                    "_class": "Name",
                    "private": True,
                    "surname_list": [{"_class": "Surname", "surname": surname}],
                },
            },
        ):
            rv = self.client.post(
                BASE_URL + "/people/", json=payload, headers=header_owner
            )
            self.assertEqual(rv.status_code, 201)
        try:
            for after in (private_handle, "test_query_missing_cursor"):
                rv = self.client.post(
                    TEST_URL,
                    json={
                        "order_by": ["handle"],
                        "after": after,
                    },
                    headers=header_guest,
                )
                self.assertEqual(rv.status_code, 422, after)
            body = {
                "select": ["handle"],
                "where_expr": f"surname == {surname!r}",
                "count": True,
            }
            rv = self.client.post(TEST_URL, json=body, headers=header_owner)
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.json["items"], [{"handle": name_handle}])
            rv = self.client.post(TEST_URL, json=body, headers=header_guest)
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.json["items"], [])
            self.assertEqual(rv.headers["X-Total-Count"], "0")
        finally:
            for handle in (private_handle, name_handle):
                self.client.delete(BASE_URL + f"/people/{handle}", headers=header_owner)

    def test_guest_cannot_see_private_related_records(self):
        """For a guest, related records are read cleaned too: a private place
        or event can't be matched, selected or counted through the person."""
        header_owner = fetch_header(self.client, role=ROLE_OWNER)
        header_guest = fetch_header(self.client, role=ROLE_GUEST)
        surname = "QueryRelatedPrivacy"
        secret_place = "QuerySecretPlace"
        secret_event = "QuerySecretEvent"
        birth = {"_class": "EventType", "string": "Birth"}
        place_handle = "test_query_private_place"
        public_event = "test_query_event_at_private_place"
        private_event = "test_query_private_event"
        at_private_place = "test_query_born_at_private_place"
        private_birth = "test_query_private_birth"

        def person(handle, event_handles):
            return {
                "_class": "Person",
                "handle": handle,
                "primary_name": {
                    "_class": "Name",
                    "surname_list": [{"_class": "Surname", "surname": surname}],
                },
                "event_ref_list": [
                    {"_class": "EventRef", "ref": event_handle}
                    for event_handle in event_handles
                ],
                "birth_ref_index": 0,
            }

        records = [
            (
                "places",
                {
                    "_class": "Place",
                    "handle": place_handle,
                    "title": secret_place,
                    "private": True,
                },
            ),
            (
                "events",
                {
                    "_class": "Event",
                    "handle": public_event,
                    "type": birth,
                    "place": place_handle,
                },
            ),
            (
                "events",
                {
                    "_class": "Event",
                    "handle": private_event,
                    "type": birth,
                    "description": secret_event,
                    "private": True,
                },
            ),
            ("people", person(at_private_place, [public_event])),
            ("people", person(private_birth, [private_event, public_event])),
        ]
        created = []
        try:
            for endpoint, payload in records:
                rv = self.client.post(
                    BASE_URL + f"/{endpoint}/", json=payload, headers=header_owner
                )
                self.assertEqual(rv.status_code, 201, payload["handle"])
                created.append((endpoint, payload["handle"]))

            def handles(header, condition):
                rv = self.client.post(
                    TEST_URL,
                    json={
                        "select": ["handle"],
                        "where_expr": f"surname == '{surname}' and {condition}",
                        "count": True,
                    },
                    headers=header,
                )
                self.assertEqual(rv.status_code, 200, condition)
                self.assertEqual(
                    rv.headers["X-Total-Count"], str(len(rv.json["items"]))
                )
                return {item["handle"] for item in rv.json["items"]}

            for condition, owner_match in (
                (f"birth.place.title == '{secret_place}'", at_private_place),
                (f"birth.description == '{secret_event}'", private_birth),
                (
                    f"any(e for e in events if e.description == '{secret_event}')",
                    private_birth,
                ),
                ("len(events) == 2", private_birth),
            ):
                self.assertEqual(
                    handles(header_owner, condition), {owner_match}, condition
                )
                self.assertEqual(handles(header_guest, condition), set(), condition)

            select = [
                "handle",
                "birth.place.title",
                "birth.description",
                "count(events) as n_events",
            ]
            body = {"select": select, "where_expr": f"surname == '{surname}'"}
            owner = {
                item["handle"]: item for item in self._fetch_all(header_owner, body)
            }
            guest = {
                item["handle"]: item for item in self._fetch_all(header_guest, body)
            }
            self.assertEqual(owner[at_private_place]["birth.place.title"], secret_place)
            self.assertEqual(owner[private_birth]["birth.description"], secret_event)
            self.assertEqual(owner[private_birth]["n_events"], 2)
            # Both people are public, so the guest sees them, but not the
            # private place or event.
            self.assertEqual(set(guest), {at_private_place, private_birth})
            self.assertIsNone(guest[at_private_place]["birth.place.title"])
            self.assertNotEqual(guest[private_birth]["birth.description"], secret_event)
            self.assertEqual(guest[private_birth]["n_events"], 1)
            self.assertNotIn(secret_place, str(guest))
            self.assertNotIn(secret_event, str(guest))
        finally:
            for endpoint, handle in reversed(created):
                self.client.delete(
                    BASE_URL + f"/{endpoint}/{handle}", headers=header_owner
                )

    # --- path expressions (gramps-object-query-language >= 0.4.0) ------------

    def test_select_path_expression(self):
        """A path as a `select` entry, in the same grammar `where_expr` uses
        for a comparison's column side.
        """
        header = fetch_header(self.client)
        items = self._fetch_all(header, {"select": ["handle", "birth.place.title"]})
        for item in items:
            self.assertEqual(set(item), {"handle", "birth.place.title"})
        # Not vacuous: somebody in the example tree has a birth place.
        self.assertTrue(
            any(item["birth.place.title"] is not None for item in items),
            "no birth place resolved -- the test would pass vacuously",
        )

    def test_select_path_expression_with_alias(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", "birth.place.title as birthplace"], "limit": 5},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        for item in rv.json["items"]:
            self.assertEqual(set(item), {"handle", "birthplace"})

    def test_select_values_have_schema_types(self):
        """Selected values have the type Gramps' schema gives them, on the
        SQL path (owner) as on the proxied path (guest): booleans as
        true/false rather than 0/1, numbers as numbers, objects parsed.
        """
        select = [
            "handle",
            "private",
            "primary_name.private",
            "primary_name.first_name",
            "birth.private",
            "birth.date.sortval",
            "birth.date",
        ]
        types = {
            "private": bool,
            "primary_name.private": bool,
            "primary_name.first_name": str,
            "birth.private": bool,
            "birth.date.sortval": int,
            "birth.date": dict,
        }
        owner = self._fetch_all(
            fetch_header(self.client, role=ROLE_OWNER), {"select": select}
        )
        guest = self._fetch_all(
            fetch_header(self.client, role=ROLE_GUEST), {"select": select}
        )
        for items in (owner, guest):
            for item in items:
                for key, expected in types.items():
                    if item[key] is not None:
                        self.assertIs(type(item[key]), expected, (key, item[key]))
        # Not vacuous: somebody has a birth date.
        self.assertTrue(any(item["birth.date.sortval"] for item in owner))
        # A public person reads the same either way.
        guest_by_handle = {item["handle"]: item for item in guest}
        compared = 0
        for item in owner:
            if item["private"] or item["handle"] not in guest_by_handle:
                continue
            if item["birth.private"] or item["primary_name.private"]:
                continue  # removed or replaced for the guest
            self.assertEqual(item, guest_by_handle[item["handle"]])
            compared += 1
        self.assertGreater(compared, 0)

    def test_non_string_select_entry_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", {"json_path": ["birth", "date", "sortval"]}]},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_order_by_object_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"order_by": [{"column": "surname", "direction": "asc"}]},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_order_by_direction_and_bad_entries(self):
        header = fetch_header(self.client)

        def handles(order_by):
            rv = self.client.post(
                TEST_URL,
                json={"select": ["handle"], "order_by": order_by, "limit": 20},
                headers=header,
            )
            self.assertEqual(rv.status_code, 200, rv.json)
            return [item["handle"] for item in rv.json["items"]]

        ascending = handles(["handle"])
        descending = handles(["-handle"])
        self.assertEqual(ascending, sorted(ascending))
        self.assertEqual(descending, sorted(descending, reverse=True))
        self.assertNotEqual(ascending, descending)
        for bad in ["surname as s", "surname desc", "--surname", "gender > 1"]:
            rv = self.client.post(TEST_URL, json={"order_by": [bad]}, headers=header)
            self.assertEqual(rv.status_code, 422, bad)

    def test_query_errors_are_structured(self):
        """A GOQL error is a short `message` naming the body field, with
        GOQL's own text in `messages`, keyed like a marshmallow schema
        error -- by field, and by entry index for a list field. The same
        on the SQL and the proxied path.
        """
        header = fetch_header(self.client)
        cases = [
            ({"where_expr": "not_a_column == 1"}, "where_expr", None),
            ({"where_expr": "gender =="}, "where_expr", None),
            ({"where_expr": "handle == Env.HOME"}, "where_expr", None),
            ({"select": ["handle", "not_a_column"]}, "select", "1"),
            ({"select": ["surname", "surname"]}, "select", None),
            ({"select": ["gramps_id as handle"]}, "select", "0"),
            ({"order_by": ["surname", "-", "given_name"]}, "order_by", "1"),
        ]

        def fake_get_db_handle(readonly=True):
            db = get_db_handle(readonly=readonly)
            base = db.basedb if isinstance(db, ProxyDbBase) else db
            return _FakeNonPrivateProxy(base)

        for proxied in (False, True):
            for body, field, index in cases:
                with self.subTest(proxied=proxied, body=body):
                    if proxied:
                        with patch(
                            "gramps_webapi.api.resources.object_query.get_db_handle",
                            side_effect=fake_get_db_handle,
                        ):
                            rv = self.client.post(TEST_URL, json=body, headers=header)
                    else:
                        rv = self.client.post(TEST_URL, json=body, headers=header)
                    self.assertEqual(rv.status_code, 422)
                    error = rv.json["error"]
                    self.assertEqual(error["code"], 422)
                    self.assertEqual(error["type"], "invalid_query")
                    self.assertEqual(error["message"], f"Invalid '{field}'")
                    details = error["messages"]["json"]
                    self.assertEqual(list(details), [field])
                    detail = details[field]
                    if index is not None:
                        self.assertEqual(list(detail), [index])
                        detail = detail[index]
                    self.assertEqual(len(detail), 1)
                    self.assertIsInstance(detail[0], str)
                    self.assertTrue(detail[0])

    def test_json_where_body_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"where": [{"column": "gender", "op": "eq", "value": 1}]},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_select_count_of_collection(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", "count(events) as n_events"], "limit": 10},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        counts = [item["n_events"] for item in rv.json["items"]]
        self.assertTrue(all(isinstance(count, int) for count in counts))
        self.assertTrue(any(count > 0 for count in counts))

    def test_select_composite_value_is_decoded(self):
        """A whole Date struct comes back as an object, not as JSON text --
        SQLite's json_extract hands composites back encoded.
        """
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", "birth.date"], "limit": 20},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        dates = [item["birth.date"] for item in rv.json["items"] if item["birth.date"]]
        self.assertTrue(dates, "no birth dates resolved -- test would pass vacuously")
        for date in dates:
            self.assertIsInstance(date, dict)

    def test_select_scalar_string_is_not_decoded(self):
        """Regression: a scalar JSON value must not be JSON-decoded. A name
        of "123" is the string "123", not the integer 123.
        """
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"select": ["handle", "primary_name.first_name"], "limit": 50},
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        names = [
            item["primary_name.first_name"]
            for item in rv.json["items"]
            if item["primary_name.first_name"] is not None
        ]
        self.assertTrue(names, "no given names resolved -- test would pass vacuously")
        for name in names:
            self.assertIsInstance(name, str)

    def test_unknown_path_in_select_rejected_with_field_names(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL, json={"select": ["primary_name.frist_name"]}, headers=header
        )
        self.assertEqual(rv.status_code, 422)
        # The error names the field that would have worked, rather than
        # returning a column of nulls -- in the details, not the message.
        error = rv.json["error"]
        self.assertEqual(error["message"], "Invalid 'select'")
        (detail,) = error["messages"]["json"]["select"]["0"]
        self.assertIn("frist_name", detail)

    def test_order_by_path_expression(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle", "birth.date.sortval"],
                # People with no recorded birth date sort first (NULL is the
                # smallest value), so filter to those that have one --
                # otherwise the first page is all nulls and proves nothing.
                "where_expr": "birth.date.sortval > 0",
                "order_by": ["birth.date.sortval"],
                "limit": 30,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        sortvals = [
            item["birth.date.sortval"]
            for item in rv.json["items"]
            if item["birth.date.sortval"] is not None
        ]
        self.assertTrue(sortvals, "no sortvals resolved -- test would pass vacuously")
        self.assertEqual(sortvals, sorted(sortvals))

    def test_order_by_path_expression_paginates(self):
        """Keyset pagination over a path sort column: the cursor row's value
        can't be read by interpolating a column name, so this exercises the
        compiled `after` lookup as well as the seek predicate.
        """
        header = fetch_header(self.client)
        body = {
            "select": ["handle", "birth.date.sortval"],
            "where_expr": "birth.date.sortval > 0",
            "order_by": ["birth.date.sortval"],
            "limit": 10,
        }
        walked = []
        after = None
        for _ in range(5):
            page_body = dict(body, after=after) if after else body
            rv = self.client.post(TEST_URL, json=page_body, headers=header)
            self.assertEqual(rv.status_code, 200)
            walked.extend(item["handle"] for item in rv.json["items"])
            after = rv.json["next_after"]
            if not after:
                break
        self.assertEqual(len(walked), len(set(walked)), "a row repeated across pages")

        unpaged = self.client.post(
            TEST_URL, json=dict(body, limit=len(walked)), headers=header
        ).json["items"]
        self.assertEqual(walked, [item["handle"] for item in unpaged])

    def test_order_by_unknown_path_rejected(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={"order_by": ["primary_name.frist_name"]},
            headers=header,
        )
        self.assertEqual(rv.status_code, 422)

    def test_where_path_expression_as_plain_string_column(self):
        header = fetch_header(self.client)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle"],
                "where_expr": "birth.date.sortval > 0",
                "limit": 10,
            },
            headers=header,
        )
        self.assertEqual(rv.status_code, 200)
        self.assertTrue(rv.json["items"])

    def test_order_by_path_expression_on_the_proxied_path(self):
        """A guest hits `_post_proxied` (no SQL push-down), which sorts in
        Python instead. A path sort column has to work there too, and agree
        with the unproxied path's ordering.
        """
        header_guest = fetch_header(self.client, role=ROLE_GUEST)
        rv = self.client.post(
            TEST_URL,
            json={
                "select": ["handle", "birth.date.sortval"],
                "where_expr": "birth.date.sortval > 0",
                "order_by": ["birth.date.sortval"],
                "limit": 20,
            },
            headers=header_guest,
        )
        self.assertEqual(rv.status_code, 200)
        sortvals = [
            item["birth.date.sortval"]
            for item in rv.json["items"]
            if item["birth.date.sortval"] is not None
        ]
        self.assertTrue(sortvals, "no sortvals resolved -- test would pass vacuously")
        self.assertEqual(sortvals, sorted(sortvals))
