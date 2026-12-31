#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      Christopher Horn
# Copyright (C) 2025      David Straub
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

"""Tests for the /api/filters endpoints using example_gramps."""

import importlib.util
import json
import os
import struct
import sys
import tempfile
import uuid
import unittest
from unittest.mock import patch

import gramps.gen.filters.rules.person as person_rules
from gramps.gen.db.generic import DbGeneric
from gramps.gen.filters.rules import Rule
from gramps.gen.plug import BasePluginManager
from gramps.gen.utils.grampslocale import GrampsLocale
from jsonschema import validate

from gramps_webapi.api.resources.filters import (
    _RULE_CLASS_CACHE,
    get_addon_translation,
    get_rule_map,
)
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_OWNER
from gramps_webapi.const import GRAMPS_NAMESPACES

from . import BASE_URL, get_single_tree_test_client, get_test_client
from .checks import (
    check_filter_create_update_delete,
    check_filter_multi_tree_blocked,
    check_invalid_semantics,
    check_requires_token,
    check_resource_missing,
    check_success,
    get_openapi_schema_validator,
)
from .util import fetch_header

TEST_URL = BASE_URL + "/filters/"


class TestAllFilters(unittest.TestCase):
    """Test cases for the /api/filters endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_filters_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL)

    def test_get_filters_conforms_to_schema(self):
        """Test conforms to schema."""
        rv = check_success(self, TEST_URL)
        schema, resolver = get_openapi_schema_validator(self.client, "NamespaceFilters")

        for namespace in GRAMPS_NAMESPACES:
            self.assertIn(namespace, rv)
            validate(
                instance=rv[namespace],
                schema=schema,
                resolver=resolver,
            )

    def test_get_filters_validate_sematics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "?test")


class TestFilters(unittest.TestCase):
    """General test cases for the /api/filters/{namespace} endpoints."""

    #    These are safe to run in parallel, the create/update/delete ones
    #    must be serialized for now and are in separate test classes.

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_filters_namespace_requires_token(self):
        """Test authorization required."""
        rv = check_success(self, TEST_URL)
        for namespace in rv:
            check_requires_token(self, TEST_URL + namespace)

    def test_get_filters_namespace_missing_content(self):
        """Test response for missing resource."""
        check_resource_missing(self, TEST_URL + "nothing")

    def test_get_filters_namespace_validate_sematics(self):
        """Test invalid parameters and values."""
        for namespace in GRAMPS_NAMESPACES:
            check_invalid_semantics(self, TEST_URL + namespace + "?test")

    def test_get_filters_namespace_custom_filters_empty(self):
        """Test all namespaces have no custom filters yet."""
        for namespace in GRAMPS_NAMESPACES:
            rv = check_success(self, TEST_URL + namespace)
            self.assertEqual(rv["filters"], [])
            self.assertIn("rules", rv)

    def test_get_filters_namespace_rules_conform_to_schema(self):
        """Test all namespace rule sets conform to schema."""
        schema, resolver = get_openapi_schema_validator(
            self.client, "FilterRuleDescription"
        )

        for namespace in GRAMPS_NAMESPACES:
            rv = check_success(self, TEST_URL + namespace)
            for rule in rv["rules"]:
                validate(
                    instance=rule,
                    schema=schema,
                    resolver=resolver,
                )

    def test_get_filters_namespace_rules_validate_semantics(self):
        """Test invalid rule parameter for each namespace."""
        for namespace in GRAMPS_NAMESPACES:
            check_invalid_semantics(self, TEST_URL + namespace + "?rules", check="base")

    def test_get_filters_namespace_rule_missing_content(self):
        """Test response for missing rule content."""
        for namespace in GRAMPS_NAMESPACES:
            check_resource_missing(
                self, TEST_URL + namespace + "?rules=ReallyNotARealRule"
            )

    def test_get_filters_namespace_rule_expected_result(self):
        """Test that rule parameter returns expected result."""
        for namespace in GRAMPS_NAMESPACES:
            rv = check_success(self, TEST_URL + namespace + "?rules=HasTag")
            self.assertEqual(len(rv["rules"]), 1)
            self.assertEqual(rv["rules"][0]["rule"], "HasTag")

    def test_get_filters_namespace_filters_validate_semantics(self):
        """Test invalid rule parameter for each namespace."""
        for namespace in GRAMPS_NAMESPACES:
            check_invalid_semantics(
                self, TEST_URL + namespace + "?filters", check="base"
            )

    def test_get_filters_namespace_filters_missing_content(self):
        """Test response for missing filters content."""
        for namespace in GRAMPS_NAMESPACES:
            check_resource_missing(
                self, TEST_URL + namespace + "?filters=ReallyNotARealFilter"
            )
            check_resource_missing(self, TEST_URL + namespace + "/ReallyNotARealFilter")


class TestFiltersPeople(unittest.TestCase):
    """Test /api/filters/people in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "people")


class TestFiltersFamilies(unittest.TestCase):
    """Test /api/filters/families in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "families")


class TestFiltersEvents(unittest.TestCase):
    """Test /api/filters/events in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "events")


class TestFiltersPlaces(unittest.TestCase):
    """Test /api/filters/places in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "places")


class TestFiltersCitations(unittest.TestCase):
    """Test /api/filters/citations in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "citations")


class TestFiltersSources(unittest.TestCase):
    """Test /api/filters/sources in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "sources")


class TestFiltersRepositories(unittest.TestCase):
    """Test /api/filters/repositories in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "repositories")


class TestFiltersMedia(unittest.TestCase):
    """Test /api/filters/media in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "media")


class TestFiltersNotes(unittest.TestCase):
    """Test /api/filters/notes in multi-tree setup (write ops must be blocked)."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_filter_write_blocked_multi_tree(self):
        """Test that filter mutations return 405 in multi-tree setup."""
        check_filter_multi_tree_blocked(self, TEST_URL, "notes")


class TestFiltersPeopleSingleTree(unittest.TestCase):
    """Test /api/filters/people CRUD in single-tree setup."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_single_tree_test_client()

    def test_filter_create_update_delete(self):
        """Test creation, application, update, and deletion of filter."""
        check_filter_create_update_delete(self, BASE_URL, TEST_URL, "people")

    def test_saved_filter_with_matches_query(self):
        """Test a saved filter using a Web API rule reloads with the rule."""
        header = fetch_header(self.client)
        name = "PeopleMatchesQueryTestFilter"
        payload = {
            "name": name,
            "rules": [{"name": "MatchesQuery", "values": ["gramps_id == 'I0044'"]}],
        }
        rv = self.client.post(TEST_URL + "people", json=payload, headers=header)
        self.assertEqual(rv.status_code, 201)
        try:
            rv = check_success(self, TEST_URL + "people/" + name)
            self.assertEqual(rv["rules"][0]["name"], "MatchesQuery")
            rv = check_success(self, BASE_URL + "/people/?filter=" + name)
            self.assertEqual([person["gramps_id"] for person in rv], ["I0044"])
        finally:
            rv = self.client.delete(TEST_URL + "people/" + name, headers=header)
            self.assertEqual(rv.status_code, 200)

    def test_filter_write_requires_editor(self):
        """Test that POST, PUT, DELETE all require at least editor role."""
        from gramps_webapi.auth.const import ROLE_MEMBER

        header = fetch_header(self.client, role=ROLE_MEMBER)

        # POST blocked for non-editor on people
        payload = {
            "name": "PeoplePermissionTestFilter",
            "rules": [{"name": "HasTag", "values": ["ToDo"]}],
        }
        rv = self.client.post(TEST_URL + "people", json=payload, headers=header)
        self.assertEqual(rv.status_code, 403)

        # PUT blocked for non-editor on events (different namespace)
        payload = {
            "name": "EventsPermissionTestFilter",
            "rules": [{"name": "HasTag", "values": ["ToDo"]}],
        }
        rv = self.client.put(TEST_URL + "events", json=payload, headers=header)
        self.assertEqual(rv.status_code, 403)

        # DELETE blocked for non-editor on events
        rv = self.client.delete(
            TEST_URL + "events/EventsPermissionTestFilter", headers=header
        )
        self.assertEqual(rv.status_code, 403)

    def test_filter_create_rejects_invalid_rule_values(self):
        """Test that a custom filter with invalid rule values is not saved."""
        header = fetch_header(self.client)
        payload = {
            "name": "InvalidValuesTestFilter",
            "rules": [{"name": "HasTag", "values": [{"a": 1}]}],
        }
        rv = self.client.post(TEST_URL + "people", json=payload, headers=header)
        self.assertEqual(rv.status_code, 422)
        rv = self.client.get(
            TEST_URL + "people/InvalidValuesTestFilter", headers=header
        )
        self.assertEqual(rv.status_code, 404)

    def test_saved_filter_with_unparsable_value_returns_422(self):
        """Test that applying a saved filter whose rule cannot be evaluated returns 422."""
        header = fetch_header(self.client)
        name = "UnparsableValueTestFilter"
        payload = {
            "name": name,
            "rules": [{"name": "HasAddress", "values": ["x", "y"]}],
        }
        rv = self.client.post(TEST_URL + "people", json=payload, headers=header)
        self.assertEqual(rv.status_code, 201)
        try:
            rv = self.client.get(BASE_URL + "/people/?filter=" + name, headers=header)
            self.assertEqual(rv.status_code, 422)
            self.assertIn(
                f"Filter {name} could not be evaluated", rv.json["error"]["message"]
            )
        finally:
            self.client.delete(TEST_URL + "people/" + name, headers=header)


def make_handle() -> str:
    """Make a new valid handle."""
    return str(uuid.uuid4())


class TestSavedFilterErrorDetails(unittest.TestCase):
    """Saving and applying custom filters (single-tree only) with errors."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_single_tree_test_client()

    def test_saving_invalid_goql_is_rejected(self):
        header = fetch_header(self.client)
        name = "InvalidGoqlTestFilter"
        payload = {
            "name": name,
            "rules": [
                {"name": "HasNote"},
                {"name": "MatchesQuery", "values": ["not_a_field == 1"]},
            ],
        }
        for method in (self.client.post, self.client.put):
            rv = method(TEST_URL + "people", json=payload, headers=header)
            self.assertEqual(rv.status_code, 422)
            error = rv.json["error"]
            self.assertEqual(error["message"], "Invalid MatchesQuery expression")
            self.assertEqual(error["type"], "invalid_query")
            (detail,) = error["messages"]["json"]["rules"]["1"]["values"]["0"]
            self.assertIn("not_a_field", detail)
        rv = self.client.get(TEST_URL + "people/" + name, headers=header)
        self.assertEqual(rv.status_code, 404)

    def test_saved_filter_evaluation_error(self):
        header = fetch_header(self.client)
        name = "UnparsableValueDetailsTestFilter"
        payload = {
            "name": name,
            "rules": [{"name": "HasAddress", "values": ["x", "y"]}],
        }
        rv = self.client.post(TEST_URL + "people", json=payload, headers=header)
        self.assertEqual(rv.status_code, 201)
        try:
            rv = self.client.get(BASE_URL + "/people/?filter=" + name, headers=header)
            self.assertEqual(rv.status_code, 422)
            error = rv.json["error"]
            self.assertEqual(error["message"], f"Filter {name} could not be evaluated")
            (detail,) = error["messages"]["query"]["filter"]
            self.assertTrue(detail)
        finally:
            self.client.delete(TEST_URL + "people/" + name, headers=header)


class TestHasAssociationType(unittest.TestCase):
    """Test cases for the HasAssociationType filter."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_has_association_type(self):
        payload = {}
        # check authorization required to post to endpoint
        handle = make_handle()
        payload = {
            "_class": "Person",
            "handle": handle,
            "person_ref_list": [
                {
                    "_class": "PersonRef",
                    "rel": "DNA",
                    "ref": handle,  # self-reference, why not
                }
            ],
        }
        headers = fetch_header(self.client)
        url = '/api/people/?rules={"rules":[{"name":"HasAssociationType","values":["DNA"]}]}'
        # no result
        rv = self.client.get(url, headers=headers)
        assert rv.json == []
        # add person
        rv = self.client.post("/api/people/", json=payload, headers=headers)
        assert rv.status_code == 201
        # one result
        rv = self.client.get(url, headers=headers)
        assert rv.json
        assert rv.json[0]["handle"] == handle
        # no result for wrong type
        rv = self.client.get(url.replace("DNA", "NotDNA"), headers=headers)
        assert rv.json == []
        # delete person
        rv = self.client.delete(f"/api/people/{handle}", headers=headers)
        assert rv.status_code == 200
        # no result
        rv = self.client.get(url, headers=headers)
        assert rv.json == []


class TestIsReferencedByObjectType(unittest.TestCase):
    """Test cases for the IsReferencedByObjectType filter."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_is_referenced_by_object_type(self):
        """Test filtering media by the type of object referencing it."""
        media_handle = make_handle()
        person_handle = make_handle()
        headers = fetch_header(self.client)
        url = '/api/media/?rules={"rules":[{"name":"IsReferencedByObjectType","values":["Person"]}]}'
        url_event = '/api/media/?rules={"rules":[{"name":"IsReferencedByObjectType","values":["Event"]}]}'

        def handles(rv):
            return {obj["handle"] for obj in rv.json}

        # add media object (unreferenced) via /api/objects/
        media_payload = {"_class": "Media", "handle": media_handle}
        rv = self.client.post("/api/objects/", json=[media_payload], headers=headers)
        assert rv.status_code == 201

        # not yet referenced by any person → handle absent from Person filter
        rv = self.client.get(url, headers=headers)
        assert media_handle not in handles(rv)

        # not referenced by any event either
        rv = self.client.get(url_event, headers=headers)
        assert media_handle not in handles(rv)

        # add person with a media reference
        person_payload = {
            "_class": "Person",
            "handle": person_handle,
            "media_list": [{"_class": "MediaRef", "ref": media_handle}],
        }
        rv = self.client.post("/api/people/", json=person_payload, headers=headers)
        assert rv.status_code == 201

        # now the media handle appears in Person filter results
        rv = self.client.get(url, headers=headers)
        assert media_handle in handles(rv)

        # still absent from Event filter
        rv = self.client.get(url_event, headers=headers)
        assert media_handle not in handles(rv)

        # clean up
        rv = self.client.delete(f"/api/people/{person_handle}", headers=headers)
        assert rv.status_code == 200
        rv = self.client.delete(f"/api/media/{media_handle}", headers=headers)
        assert rv.status_code == 200

        # handle gone from Person filter after cleanup
        rv = self.client.get(url, headers=headers)
        assert media_handle not in handles(rv)


class TestExpandedRuleList(unittest.TestCase):
    """Previously excluded rules (not in editor_rule_list) are now available."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def test_match_id_of_rule_available_in_rule_list(self):
        """MatchIdOf appears in the people rule list."""
        headers = fetch_header(self.client)
        rv = self.client.get(
            BASE_URL + "/filters/people?rules=MatchIdOf", headers=headers
        )
        assert rv.status_code == 200
        assert rv.json["rules"][0]["rule"] == "MatchIdOf"

    def test_match_id_of_filters_by_gramps_id(self):
        """MatchIdOf returns the person with the given Gramps ID."""
        handle = make_handle()
        gramps_id = "I_TEST_MATCHID_" + handle[:8]
        headers = fetch_header(self.client)
        rv = self.client.post(
            "/api/people/",
            json={"_class": "Person", "handle": handle, "gramps_id": gramps_id},
            headers=headers,
        )
        assert rv.status_code == 201

        import json as _json

        rv = self.client.get(
            "/api/people/",
            query_string={
                "rules": _json.dumps(
                    {"rules": [{"name": "MatchIdOf", "values": [gramps_id]}]},
                    separators=(",", ":"),
                )
            },
            headers=headers,
        )
        assert rv.status_code == 200
        assert len(rv.json) == 1
        assert rv.json[0]["handle"] == handle

        rv = self.client.delete(f"/api/people/{handle}", headers=headers)
        assert rv.status_code == 200

    def test_search_name_rule_available(self):
        """SearchName appears in the people rule list."""
        headers = fetch_header(self.client)
        rv = self.client.get(
            BASE_URL + "/filters/people?rules=SearchName", headers=headers
        )
        assert rv.status_code == 200
        assert rv.json["rules"][0]["rule"] == "SearchName"


class TestNestedFilters(unittest.TestCase):
    """Inline nested filter composition using sub-filter specs inside rules."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        headers = fetch_header(cls.client)

        # Three fixtures: one with DNA association only, one with neither,
        # one with both DNA association and a known Gramps ID.
        cls.handle_dna = make_handle()
        cls.handle_no_dna = make_handle()
        cls.handle_dna_and_id = make_handle()
        cls.special_id = "I_NESTED_" + cls.handle_dna_and_id[:8]

        rv = cls.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": cls.handle_dna,
                "person_ref_list": [
                    {"_class": "PersonRef", "rel": "DNA", "ref": cls.handle_dna}
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

        rv = cls.client.post(
            "/api/people/",
            json={"_class": "Person", "handle": cls.handle_no_dna},
            headers=headers,
        )
        assert rv.status_code == 201

        rv = cls.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": cls.handle_dna_and_id,
                "gramps_id": cls.special_id,
                "person_ref_list": [
                    {
                        "_class": "PersonRef",
                        "rel": "DNA",
                        "ref": cls.handle_dna_and_id,
                    }
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

    @classmethod
    def tearDownClass(cls):
        headers = fetch_header(cls.client)
        for handle in [cls.handle_dna, cls.handle_no_dna, cls.handle_dna_and_id]:
            rv = cls.client.delete(f"/api/people/{handle}", headers=headers)
            assert rv.status_code in (200, 204), (
                f"Failed to delete fixture person {handle}: "
                f"unexpected status {rv.status_code}"
            )

    def _get_handles(self, filter_dict: dict) -> set:
        import json as _json

        headers = fetch_header(self.client)
        rv = self.client.get(
            "/api/people/",
            query_string={"rules": _json.dumps(filter_dict, separators=(",", ":"))},
            headers=headers,
        )
        assert rv.status_code == 200
        return {obj["handle"] for obj in rv.json}

    def _filter_status(self, filter_dict: dict) -> int:
        import json as _json

        headers = fetch_header(self.client)
        rv = self.client.get(
            "/api/people/",
            query_string={"rules": _json.dumps(filter_dict, separators=(",", ":"))},
            headers=headers,
        )
        return rv.status_code

    def test_or_nested_filter(self):
        """OR sub-filter: handle_dna OR handle_dna_and_id via MatchIdOf OR HasAssociationType."""
        # Rule 1: HasAssociationType=DNA  → matches handle_dna and handle_dna_and_id
        # Rule 2: MatchIdOf=special_id    → matches handle_dna_and_id only
        # OR result should include both DNA handles.
        result = self._get_handles(
            {
                "function": "or",
                "rules": [
                    {"name": "HasAssociationType", "values": ["DNA"]},
                    {"name": "MatchIdOf", "values": [self.special_id]},
                ],
            }
        )
        assert self.handle_dna in result
        assert self.handle_dna_and_id in result
        assert self.handle_no_dna not in result

    def test_and_nested_filter(self):
        """AND composition: HasAssociationType=DNA AND MatchIdOf=special_id."""
        result = self._get_handles(
            {
                "function": "and",
                "rules": [
                    {"name": "HasAssociationType", "values": ["DNA"]},
                    {"name": "MatchIdOf", "values": [self.special_id]},
                ],
            }
        )
        # Only handle_dna_and_id satisfies both
        assert self.handle_dna_and_id in result
        assert self.handle_dna not in result
        assert self.handle_no_dna not in result

    def test_inline_sub_filter(self):
        """Nested sub-filter: outer AND contains an inner OR sub-filter."""
        # Outer AND:
        #   - leaf: MatchIdOf=special_id              → only handle_dna_and_id
        #   - sub-filter OR: HasAssociationType=DNA   → handle_dna and handle_dna_and_id
        # AND of the two → only handle_dna_and_id
        result = self._get_handles(
            {
                "function": "and",
                "rules": [
                    {"name": "MatchIdOf", "values": [self.special_id]},
                    {
                        "function": "or",
                        "rules": [{"name": "HasAssociationType", "values": ["DNA"]}],
                    },
                ],
            }
        )
        assert self.handle_dna_and_id in result
        assert self.handle_dna not in result
        assert self.handle_no_dna not in result

    def test_invert_on_sub_filter(self):
        """invert on a sub-filter inverts that sub-filter's result."""
        # Outer AND:
        #   - leaf: HasAssociationType=DNA              → handle_dna, handle_dna_and_id
        #   - sub-filter OR + invert: NOT MatchIdOf     → everyone except handle_dna_and_id
        # AND → handle_dna only
        result = self._get_handles(
            {
                "function": "and",
                "rules": [
                    {"name": "HasAssociationType", "values": ["DNA"]},
                    {
                        "function": "or",
                        "invert": True,
                        "rules": [{"name": "MatchIdOf", "values": [self.special_id]}],
                    },
                ],
            }
        )
        assert self.handle_dna in result
        assert self.handle_dna_and_id not in result

    def test_invalid_rule_name_returns_404(self):
        """Unknown rule name in a nested filter returns 404."""
        assert (
            self._filter_status(
                {"rules": [{"name": "NonExistentRuleXYZ", "values": []}]}
            )
            == 404
        )

    def test_missing_name_and_rules_returns_422(self):
        """A rules item with neither 'name' nor 'rules' fails schema validation."""
        assert self._filter_status({"rules": [{"values": ["something"]}]}) == 422

    def _filter_error(self, filter_dict: dict) -> str:
        import json as _json

        headers = fetch_header(self.client)
        rv = self.client.get(
            "/api/people/",
            query_string={"rules": _json.dumps(filter_dict, separators=(",", ":"))},
            headers=headers,
        )
        assert rv.status_code == 422
        return rv.json["error"]["message"]

    def test_too_few_values_returns_422(self):
        """A rule that needs more values than given returns 422 when evaluated."""
        message = self._filter_error(
            {"rules": [{"name": "HasBirth", "values": ["1900"]}]}
        )
        assert "HasBirth could not be evaluated" in message

    def test_rule_with_defaults_accepts_missing_values(self):
        """Rules that define defaults for missing values still work without them."""
        self._get_handles({"rules": [{"name": "HasNote"}]})

    def test_invalid_regex_returns_422(self):
        """An invalid regular expression returns 422 naming the rule."""
        message = self._filter_error(
            {
                "rules": [
                    {
                        "name": "HasTextMatchingRegexpOf",
                        "values": ["(", "0"],
                        "regex": True,
                    }
                ]
            }
        )
        assert "HasTextMatchingRegexpOf could not be evaluated" in message

    def test_extra_values_are_ignored(self):
        """Values beyond the rule's labels are ignored, as Gramps does."""
        handles = self._get_handles(
            {"rules": [{"name": "MatchIdOf", "values": [self.special_id, "extra"]}]}
        )
        assert handles == {self.handle_dna_and_id}

    def test_non_scalar_extra_value_returns_422(self):
        """Extra values are type-checked even though they are ignored."""
        message = self._filter_error(
            {"rules": [{"name": "MatchIdOf", "values": [self.special_id, {"a": 1}]}]}
        )
        assert "strings, numbers or booleans" in message

    def test_missing_values_returns_422(self):
        """A rule that requires values but has none returns 422 when evaluated."""
        self._filter_error({"rules": [{"name": "MatchIdOf"}]})

    def test_non_scalar_value_returns_422(self):
        """A rule value that is not a string, number or boolean is rejected."""
        message = self._filter_error(
            {"rules": [{"name": "MatchIdOf", "values": [{"a": 1}]}]}
        )
        assert "strings, numbers or booleans" in message

    def test_numeric_value_is_coerced(self):
        """Numeric rule values are converted to strings."""
        rule = "IsLessThanNthGenerationAncestorOf"
        as_int = self._get_handles(
            {"rules": [{"name": rule, "values": [self.special_id, 2]}]}
        )
        as_str = self._get_handles(
            {"rules": [{"name": rule, "values": [self.special_id, "2"]}]}
        )
        assert as_int == as_str == {self.handle_dna_and_id}

    def test_unparsable_value_returns_422(self):
        """A value the rule cannot parse returns 422 naming the rule."""
        message = self._filter_error(
            {"rules": [{"name": "HasAddress", "values": ["x", "y"]}]}
        )
        assert "HasAddress could not be evaluated" in message

    def test_invalid_values_in_sub_filter_returns_422(self):
        """Rule values in nested sub-filters are validated before evaluation."""
        message = self._filter_error(
            {
                "rules": [
                    {"name": "MatchIdOf", "values": [self.special_id]},
                    {"rules": [{"name": "HasBirth", "values": [{"a": 1}, "", ""]}]},
                ]
            }
        )
        assert "HasBirth values must be strings, numbers or booleans" in message


class TestFilterErrorDetails(unittest.TestCase):
    """A filter error is a short `message`, with the error's own text in
    `messages` at the place in the request that caused it, keyed like a
    marshmallow schema error.
    """

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def _error(self, filter_dict: dict) -> dict:
        rv = self.client.get(
            BASE_URL + "/people/",
            query_string={"rules": json.dumps(filter_dict)},
            headers=fetch_header(self.client),
        )
        assert rv.status_code == 422, rv.json
        return rv.json["error"]

    def test_invalid_goql_expression(self):
        for expression, text in [
            ("primary_name.frist_name == 'x'", "unknown field 'frist_name'"),
            ("gramps_id ==", "invalid syntax"),
        ]:
            error = self._error(
                {"rules": [{"name": "MatchesQuery", "values": [expression]}]}
            )
            assert error["message"] == "Invalid MatchesQuery expression"
            assert error["type"] == "invalid_query"
            (detail,) = error["messages"]["query"]["rules"]["rules"]["0"]["values"]["0"]
            assert text in detail

    def test_goql_expression_missing(self):
        """A MatchesQuery without an expression is refused before anything
        is evaluated."""
        error = self._error({"rules": [{"name": "MatchesQuery", "values": []}]})
        assert error["message"] == "Invalid MatchesQuery expression"
        assert error["type"] == "invalid_query"
        assert error["messages"]["query"]["rules"]["rules"]["0"]["values"]

    def test_invalid_goql_in_sub_filter(self):
        """The path leads to the rule inside the nested filter, and the
        expression is rejected before anything is evaluated."""
        error = self._error(
            {
                "rules": [
                    {"name": "HasNote"},
                    {
                        "rules": [
                            {"name": "MatchesQuery", "values": ["gramps_id == 'x'"]},
                            {"name": "MatchesQuery", "values": ["not_a_field == 1"]},
                        ]
                    },
                ]
            }
        )
        assert error["message"] == "Invalid MatchesQuery expression"
        rule = error["messages"]["query"]["rules"]["rules"]["1"]["rules"]["1"]
        assert "not_a_field" in rule["values"]["0"][0]

    def test_rule_evaluation_error(self):
        """A rule that fails while evaluated names itself in `message`; the
        rule's own error is in `messages`, with no `type`."""
        error = self._error({"rules": [{"name": "HasAddress", "values": ["x", "y"]}]})
        assert error["message"] == "Rule HasAddress could not be evaluated"
        assert "type" not in error
        (detail,) = error["messages"]["query"]["rules"]["rules"]["0"]
        assert detail

    def test_schema_error_messages(self):
        error = self._error({"function": "xor", "rules": []})
        assert error["message"] == "Filter does not adhere to schema"
        messages = error["messages"]["query"]["rules"]
        assert set(messages) == {"function", "rules"}


class TestExcludedRules(unittest.TestCase):
    """Rules that cannot work in their namespace are not exposed."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def test_repository_has_attribute_not_listed(self):
        """Repository.HasAttribute is neither listed nor applicable."""
        headers = fetch_header(self.client)
        rv = self.client.get(
            TEST_URL + "repositories?rules=HasAttribute", headers=headers
        )
        assert rv.status_code == 404
        rv = self.client.get(
            "/api/repositories/",
            query_string={
                "rules": '{"rules":[{"name":"HasAttribute","values":["a","b"]}]}'
            },
            headers=headers,
        )
        assert rv.status_code == 404


class AddonRule(Rule):
    """Stands in for the rule of an addon."""

    name = "People of an addon"
    description = "Matches no person"
    category = "General filters"

    def apply_to_one(self, db, person):
        return False


class TestAddonRulesBeforeDatabase(unittest.TestCase):
    """Addon rules are available if /filters comes before loading a database."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def test_addon_rule_after_filters_request(self):
        """Building the rule map registers the plugins first."""
        headers = fetch_header(self.client)

        def reg_plugins(*args, **kwargs):
            # registering an addon adds its rules to the rule modules
            person_rules.AddonRule = AddonRule

        self.addCleanup(vars(person_rules).pop, "AddonRule", None)
        # as in a new process: no rules cached, no plugins registered
        with (
            patch.dict(_RULE_CLASS_CACHE, clear=True),
            patch("gramps_webapi.dbloader._plugins_registered", False),
            patch.object(BasePluginManager, "reg_plugins", side_effect=reg_plugins),
        ):
            rv = self.client.get(TEST_URL + "people?rules=AddonRule", headers=headers)
            assert rv.status_code == 200
            rv = self.client.get(
                "/api/people/",
                query_string={"rules": '{"rules":[{"name":"AddonRule"}]}'},
                headers=headers,
            )
            assert rv.status_code == 200
            assert rv.json == []


class TestCrossNamespaceFilters(unittest.TestCase):
    """Cross-namespace sub-filters using the namespace field on nested groups."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        headers = fetch_header(cls.client)

        cls.place_handle = make_handle()
        cls.other_place_handle = make_handle()
        cls.event_handle = make_handle()
        cls.other_event_handle = make_handle()
        cls.person_handle = make_handle()
        cls.person_no_match_handle = make_handle()
        cls.family_handle = make_handle()
        cls.family_no_match_handle = make_handle()

        # Two places with distinct titles
        rv = cls.client.post(
            "/api/places/",
            json={
                "_class": "Place",
                "handle": cls.place_handle,
                "name": {"_class": "PlaceName", "value": "XNS_TestPlace"},
            },
            headers=headers,
        )
        assert rv.status_code == 201

        rv = cls.client.post(
            "/api/places/",
            json={
                "_class": "Place",
                "handle": cls.other_place_handle,
                "name": {"_class": "PlaceName", "value": "XNS_OtherPlace"},
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Event at the test place
        rv = cls.client.post(
            "/api/events/",
            json={
                "_class": "Event",
                "handle": cls.event_handle,
                "place": cls.place_handle,
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Event at the other place
        rv = cls.client.post(
            "/api/events/",
            json={
                "_class": "Event",
                "handle": cls.other_event_handle,
                "place": cls.other_place_handle,
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Person with an event ref to the test event (matches filter)
        rv = cls.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": cls.person_handle,
                "event_ref_list": [
                    {
                        "_class": "EventRef",
                        "ref": cls.event_handle,
                        "role": {"_class": "EventRoleType", "string": "Primary"},
                    }
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Person with an event ref to the other event only (must not match filter)
        rv = cls.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": cls.person_no_match_handle,
                "event_ref_list": [
                    {
                        "_class": "EventRef",
                        "ref": cls.other_event_handle,
                        "role": {"_class": "EventRoleType", "string": "Primary"},
                    }
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Family with an event ref to the test event (matches filter)
        rv = cls.client.post(
            "/api/families/",
            json={
                "_class": "Family",
                "handle": cls.family_handle,
                "event_ref_list": [
                    {
                        "_class": "EventRef",
                        "ref": cls.event_handle,
                        "role": {"_class": "EventRoleType", "string": "Family"},
                    }
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

        # Family with an event ref to the other event only (must not match filter)
        rv = cls.client.post(
            "/api/families/",
            json={
                "_class": "Family",
                "handle": cls.family_no_match_handle,
                "event_ref_list": [
                    {
                        "_class": "EventRef",
                        "ref": cls.other_event_handle,
                        "role": {"_class": "EventRoleType", "string": "Family"},
                    }
                ],
            },
            headers=headers,
        )
        assert rv.status_code == 201

    @classmethod
    def tearDownClass(cls):
        headers = fetch_header(cls.client)
        for endpoint, handle in [
            ("/api/families/", cls.family_no_match_handle),
            ("/api/families/", cls.family_handle),
            ("/api/people/", cls.person_no_match_handle),
            ("/api/people/", cls.person_handle),
            ("/api/events/", cls.event_handle),
            ("/api/events/", cls.other_event_handle),
            ("/api/places/", cls.place_handle),
            ("/api/places/", cls.other_place_handle),
        ]:
            rv = cls.client.delete(f"{endpoint}{handle}", headers=headers)
            assert rv.status_code in (200, 204)

    def _query(self, endpoint: str, filter_dict: dict) -> tuple[int, set]:
        import json as _json

        headers = fetch_header(self.client)
        rv = self.client.get(
            endpoint,
            query_string={"rules": _json.dumps(filter_dict, separators=(",", ":"))},
            headers=headers,
        )
        handles = (
            {obj["handle"] for obj in rv.json} if isinstance(rv.json, list) else set()
        )
        return rv.status_code, handles

    def test_event_place_sub_filter(self):
        """Events filtered by a Place sub-filter (Event→Place bridge)."""
        status, handles = self._query(
            "/api/events/",
            {
                "rules": [
                    {
                        "namespace": "Place",
                        "rules": [{"name": "HasTitle", "values": ["XNS_TestPlace"]}],
                    }
                ]
            },
        )
        assert status == 200
        assert self.event_handle in handles
        assert self.other_event_handle not in handles

    def test_person_event_place_sub_filter(self):
        """People filtered by Event→Place deep sub-filter (Person→Event→Place)."""
        status, handles = self._query(
            "/api/people/",
            {
                "rules": [
                    {
                        "namespace": "Event",
                        "rules": [
                            {
                                "namespace": "Place",
                                "rules": [
                                    {"name": "HasTitle", "values": ["XNS_TestPlace"]}
                                ],
                            }
                        ],
                    }
                ]
            },
        )
        assert status == 200
        assert self.person_handle in handles
        assert self.person_no_match_handle not in handles

    def test_family_event_place_sub_filter(self):
        """Families filtered by Event→Place deep sub-filter (Family→Event→Place)."""
        status, handles = self._query(
            "/api/families/",
            {
                "rules": [
                    {
                        "namespace": "Event",
                        "rules": [
                            {
                                "namespace": "Place",
                                "rules": [
                                    {"name": "HasTitle", "values": ["XNS_TestPlace"]}
                                ],
                            }
                        ],
                    }
                ]
            },
        )
        assert status == 200
        assert self.family_handle in handles
        assert self.family_no_match_handle not in handles

    def test_unsupported_bridge_returns_400(self):
        """An unsupported namespace bridge returns 400."""
        status, _ = self._query(
            "/api/events/",
            {"rules": [{"namespace": "Person", "rules": [{"name": "AllPersons"}]}]},
        )
        assert status == 400


class TestGoqlRulesPrivacy(unittest.TestCase):
    """HasAssociationType and IsReferencedByObjectType respect privacy.

    The owner's query runs in SQL, the guest's is evaluated per object on
    the restricted database.
    """

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        headers = fetch_header(cls.client)
        cls.rel = "GoqlRuleRel" + make_handle()[:8]
        cls.target = make_handle()
        cls.public_assoc = make_handle()
        cls.private_assoc = make_handle()
        cls.public_media = make_handle()
        cls.private_media = make_handle()
        cls.public_referrer = make_handle()
        cls.private_referrer = make_handle()
        # media objects without a file, as POST /api/media/ uploads a file
        rv = cls.client.post(
            "/api/objects/",
            json=[
                {"_class": "Media", "handle": cls.public_media},
                {"_class": "Media", "handle": cls.private_media},
            ],
            headers=headers,
        )
        assert rv.status_code == 201
        cls.objects = [
            ("/api/people/", {"_class": "Person", "handle": cls.target}),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.public_assoc,
                    "person_ref_list": [
                        {"_class": "PersonRef", "rel": cls.rel, "ref": cls.target}
                    ],
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.private_assoc,
                    "person_ref_list": [
                        {
                            "_class": "PersonRef",
                            "rel": cls.rel,
                            "ref": cls.target,
                            "private": True,
                        }
                    ],
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.public_referrer,
                    "media_list": [{"_class": "MediaRef", "ref": cls.public_media}],
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.private_referrer,
                    "private": True,
                    "media_list": [{"_class": "MediaRef", "ref": cls.private_media}],
                },
            ),
        ]
        for endpoint, payload in cls.objects:
            rv = cls.client.post(endpoint, json=payload, headers=headers)
            assert rv.status_code == 201

    @classmethod
    def tearDownClass(cls):
        headers = fetch_header(cls.client)
        for endpoint, payload in reversed(cls.objects):
            rv = cls.client.delete(f"{endpoint}{payload['handle']}", headers=headers)
            assert rv.status_code in (200, 204)
        for handle in (cls.public_media, cls.private_media):
            rv = cls.client.delete(f"/api/media/{handle}", headers=headers)
            assert rv.status_code in (200, 204)

    def _handles(self, endpoint: str, rule: str, value: str, role: str) -> set:
        filter_dict = {"rules": [{"name": rule, "values": [value]}]}
        rv = self.client.get(
            endpoint,
            query_string={"rules": json.dumps(filter_dict)},
            headers=fetch_header(self.client, role=role),
        )
        assert rv.status_code == 200
        return {obj["handle"] for obj in rv.json}

    def test_has_association_type(self):
        owner = self._handles(
            "/api/people/", "HasAssociationType", self.rel, ROLE_OWNER
        )
        assert owner == {self.public_assoc, self.private_assoc}
        guest = self._handles(
            "/api/people/", "HasAssociationType", self.rel, ROLE_GUEST
        )
        assert guest == {self.public_assoc}

    def test_is_referenced_by_object_type(self):
        new_media = {self.public_media, self.private_media}
        owner = self._handles(
            "/api/media/", "IsReferencedByObjectType", "Person", ROLE_OWNER
        )
        assert owner & new_media == new_media
        guest = self._handles(
            "/api/media/", "IsReferencedByObjectType", "Person", ROLE_GUEST
        )
        assert guest & new_media == {self.public_media}
        # no media is referenced by a tag
        assert not self._handles(
            "/api/media/", "IsReferencedByObjectType", "Tag", ROLE_OWNER
        )


class TestMatchesQuery(unittest.TestCase):
    """Test cases for the MatchesQuery (GOQL expression) rule."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        headers = fetch_header(cls.client)
        suffix = make_handle()[:8]
        cls.public_id = "GOQL_PUBLIC_" + suffix
        cls.private_id = "GOQL_PRIVATE_" + suffix
        cls.description = "GOQL event " + suffix
        cls.event_handle = make_handle()
        cls.public_handle = make_handle()
        cls.private_handle = make_handle()
        cls.family_handle = make_handle()
        # a public person with a private primary name
        cls.secret_surname = "GOQLSecret" + suffix
        cls.secret_name_handle = make_handle()
        payloads = [
            (
                "/api/events/",
                {
                    "_class": "Event",
                    "handle": cls.event_handle,
                    "description": cls.description,
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.public_handle,
                    "gramps_id": cls.public_id,
                    "event_ref_list": [
                        {
                            "_class": "EventRef",
                            "ref": cls.event_handle,
                            "role": {"_class": "EventRoleType", "string": "Primary"},
                        }
                    ],
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.private_handle,
                    "gramps_id": cls.private_id,
                    "private": True,
                },
            ),
            (
                "/api/people/",
                {
                    "_class": "Person",
                    "handle": cls.secret_name_handle,
                    "primary_name": {
                        "_class": "Name",
                        "private": True,
                        "surname_list": [
                            {"_class": "Surname", "surname": cls.secret_surname}
                        ],
                    },
                },
            ),
            (
                "/api/families/",
                {
                    "_class": "Family",
                    "handle": cls.family_handle,
                    "father_handle": cls.public_handle,
                },
            ),
        ]
        for endpoint, payload in payloads:
            rv = cls.client.post(endpoint, json=payload, headers=headers)
            assert rv.status_code == 201

    @classmethod
    def tearDownClass(cls):
        headers = fetch_header(cls.client)
        for endpoint, handle in [
            ("/api/families/", cls.family_handle),
            ("/api/people/", cls.public_handle),
            ("/api/people/", cls.private_handle),
            ("/api/people/", cls.secret_name_handle),
            ("/api/events/", cls.event_handle),
        ]:
            rv = cls.client.delete(f"{endpoint}{handle}", headers=headers)
            assert rv.status_code in (200, 204)

    def _query(
        self, endpoint: str, filter_dict: dict, role: str = ROLE_OWNER
    ) -> tuple[int, set]:
        headers = fetch_header(self.client, role=role)
        rv = self.client.get(
            endpoint,
            query_string={"rules": json.dumps(filter_dict, separators=(",", ":"))},
            headers=headers,
        )
        handles = (
            {obj["handle"] for obj in rv.json} if isinstance(rv.json, list) else set()
        )
        return rv.status_code, handles

    def _rule(self, expression: str) -> dict:
        return {"rules": [{"name": "MatchesQuery", "values": [expression]}]}

    def test_rule_listed_in_every_namespace(self):
        """MatchesQuery is available in every namespace."""
        headers = fetch_header(self.client)
        for namespace in GRAMPS_NAMESPACES:
            rv = self.client.get(
                f"{TEST_URL}{namespace}?rules=MatchesQuery", headers=headers
            )
            assert rv.status_code == 200, namespace
            assert rv.json["rules"][0]["rule"] == "MatchesQuery"
            assert "<GOQL expression>" in rv.json["rules"][0]["name"]

    def test_owner_sees_private_match(self):
        """An unproxied database matches private objects."""
        expression = f"gramps_id in ['{self.public_id}', '{self.private_id}']"
        status, handles = self._query("/api/people/", self._rule(expression))
        assert status == 200
        assert handles == {self.public_handle, self.private_handle}

    def test_guest_does_not_see_private_match(self):
        """A privacy-proxied database only matches objects the proxy returns."""
        expression = f"gramps_id in ['{self.public_id}', '{self.private_id}']"
        status, handles = self._query(
            "/api/people/", self._rule(expression), role=ROLE_GUEST
        )
        assert status == 200
        assert handles == {self.public_handle}

    def test_related_object(self):
        """Expressions can follow relationships to other object types."""
        for role in (ROLE_OWNER, ROLE_GUEST):
            status, handles = self._query(
                "/api/families/",
                self._rule(f"father.gramps_id == '{self.public_id}'"),
                role=role,
            )
            assert status == 200
            assert handles == {self.family_handle}, role

    def test_collection(self):
        """Expressions can test a collection of related objects."""
        expression = f"any(e.description == '{self.description}' for e in events)"
        for role in (ROLE_OWNER, ROLE_GUEST):
            status, handles = self._query(
                "/api/people/", self._rule(expression), role=role
            )
            assert status == 200
            assert handles == {self.public_handle}, role

    def test_cross_namespace_sub_filter(self):
        """The rule works inside a sub-filter of another namespace."""
        status, handles = self._query(
            "/api/people/",
            {
                "rules": [
                    {
                        "namespace": "Event",
                        **self._rule(f"description == '{self.description}'"),
                    }
                ]
            },
        )
        assert status == 200
        assert handles == {self.public_handle}

    def test_invert(self):
        """The rule can be inverted."""
        status, handles = self._query(
            "/api/people/",
            {**self._rule(f"gramps_id == '{self.public_id}'"), "invert": True},
        )
        assert status == 200
        assert self.public_handle not in handles
        assert self.private_handle in handles

    def test_guest_does_not_match_private_name(self):
        """A guest's rule sees the sanitized name, also when inverted."""
        rule = self._rule(f"surname == '{self.secret_surname}'")
        status, handles = self._query("/api/people/", rule)
        assert status == 200
        assert self.secret_name_handle in handles
        status, handles = self._query("/api/people/", rule, role=ROLE_GUEST)
        assert status == 200
        assert self.secret_name_handle not in handles
        status, handles = self._query(
            "/api/people/", {**rule, "invert": True}, role=ROLE_GUEST
        )
        assert status == 200
        assert self.secret_name_handle in handles
        assert self.private_handle not in handles

    def test_list_loads_only_matching_objects(self):
        """A list filtered in SQL loads no other object."""
        loaded = []
        get_event_from_handle = DbGeneric.get_event_from_handle

        def get_event(db, handle):
            loaded.append(handle)
            return get_event_from_handle(db, handle)

        def iter_events(db):
            raise AssertionError("all events loaded")

        with (
            patch.object(DbGeneric, "get_event_from_handle", get_event),
            patch.object(DbGeneric, "iter_events", iter_events),
        ):
            status, handles = self._query(
                "/api/events/", self._rule(f"description == '{self.description}'")
            )
        assert status == 200
        assert handles == {self.event_handle}
        assert set(loaded) == {self.event_handle}

    def test_list_sorted_and_counted_after_filter(self):
        """A filtered list is sorted and paged as before."""
        headers = fetch_header(self.client)
        rules = json.dumps(self._rule("date.dateval[1] == 10"))
        rv = self.client.get(
            "/api/events/",
            query_string={"rules": rules, "keys": "gramps_id"},
            headers=headers,
        )
        assert rv.status_code == 200
        ids = [obj["gramps_id"] for obj in rv.json]
        assert len(ids) > 10
        assert ids == sorted(ids)
        rv = self.client.get(
            "/api/events/",
            query_string={
                "rules": rules,
                "keys": "gramps_id",
                "sort": "-gramps_id",
                "page": 2,
                "pagesize": 5,
            },
            headers=headers,
        )
        assert rv.status_code == 200
        assert rv.headers["X-Total-Count"] == str(len(ids))
        assert [obj["gramps_id"] for obj in rv.json] == ids[::-1][5:10]

    def test_invalid_expression_returns_422(self):
        """Unparsable expressions and unknown fields return 422."""
        for expression in ["gramps_id ==", "not_a_field == 1", ""]:
            status, _ = self._query("/api/people/", self._rule(expression))
            assert status == 422, expression

    def test_missing_value_returns_422(self):
        """A missing expression returns 422."""
        status, _ = self._query("/api/people/", {"rules": [{"name": "MatchesQuery"}]})
        assert status == 422


class TestRuleParamTypes(unittest.TestCase):
    """Rule descriptions include the type of each parameter."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def _types(self, namespace, rule):
        rv = check_success(self, f"{TEST_URL}{namespace}?rules={rule}")
        return rv["rules"][0]["types"]

    def test_one_type_per_label(self):
        """Every rule in every namespace has one type per label."""
        for namespace in GRAMPS_NAMESPACES:
            rv = check_success(self, TEST_URL + namespace)
            for rule in rv["rules"]:
                assert len(rule["types"]) == len(rule["labels"]), rule["rule"]

    def test_label_table_keys_are_used(self):
        """Every label in the table occurs in some rule (guards against typos)."""
        from gramps_webapi.api.resources.filter_param_types import _LABEL_TYPES
        from gramps_webapi.api.resources.filters import (
            _NAMESPACE_MODULES,
            get_rule_list,
        )

        labels = {
            label
            for namespace in _NAMESPACE_MODULES
            for rule_class in get_rule_list(namespace)
            for label in rule_class.labels
        }
        assert set(_LABEL_TYPES) - labels == set()

    def test_id_of_rule_namespace(self):
        """'ID:' refers to the rule's own namespace."""
        assert self._types("people", "IsAncestorOf") == [
            {"type": "id", "namespace": "Person"},
            {"type": "boolean"},
        ]
        assert self._types("places", "IsEnclosedBy")[0] == {
            "type": "id",
            "namespace": "Place",
        }

    def test_id_of_other_namespace(self):
        """IDs of other objects carry their namespace."""
        assert self._types("families", "FatherHasIdOf") == [
            {"type": "id", "namespace": "Person"}
        ]
        assert self._types("citations", "HasSourceIdOf") == [
            {"type": "id", "namespace": "Source"}
        ]

    def test_filter(self):
        """Filter name parameters carry the filter's namespace."""
        assert self._types("people", "MatchesEventFilter") == [
            {"type": "filter", "namespace": "Event"}
        ]
        assert self._types("events", "MatchesFilter") == [
            {"type": "filter", "namespace": "Event"}
        ]

    def test_gramps_types(self):
        """Gramps type parameters name the /types lists to fetch."""
        types = self._types("people", "HasEvent")
        assert types[0] == {
            "type": "gramps_type",
            "default_types": "event_types",
            "custom_types": "event_types",
        }
        assert types[1] == {"type": "date"}
        assert types[2] == {"type": "text"}
        assert types[5] == {"type": "boolean"}
        assert self._types("people", "HasAttribute")[0] == {
            "type": "gramps_type",
            "default_types": "attribute_types",
            "custom_types": "person_attribute_types",
        }
        assert self._types("repositories", "HasRepo")[1] == {
            "type": "gramps_type",
            "default_types": "repository_types",
            "custom_types": "repository_types",
        }

    def test_select(self):
        """Parameters with fixed values list them."""
        types = self._types("people", "HasNote")
        assert types[0] == {"type": "integer", "min": 0, "max": 999}
        assert [o["value"] for o in types[1]["options"]] == [
            "less than",
            "equal to",
            "greater than",
        ]
        options = self._types("media", "IsReferencedByObjectType")[0]["options"]
        assert {"value": "Person", "label": "Person"} in options

    def test_rule_specific_types(self):
        """Labels whose meaning depends on the rule get the rule's type."""
        assert self._types("places", "WithinArea") == [
            {"type": "id", "namespace": "Place"},
            {"type": "integer", "min": 0},
            {
                "type": "select",
                "options": [
                    {"value": "0", "label": "kilometers"},
                    {"value": "1", "label": "miles"},
                    {"value": "2", "label": "degrees"},
                ],
            },
        ]
        assert self._types("people", "HasAssociationType") == [{"type": "text"}]

    def test_goql(self):
        """The MatchesQuery expression is a GOQL query in every namespace."""
        assert self._types("people", "MatchesQuery") == [{"type": "goql"}]
        assert self._types("events", "MatchesQuery") == [{"type": "goql"}]

    def test_other_types(self):
        """Tags and change dates."""
        assert self._types("people", "HasTag") == [{"type": "tag"}]
        assert self._types("notes", "ChangedSince") == [
            {"type": "datetime"},
            {"type": "datetime"},
        ]


class TestRuleTranslation(unittest.TestCase):
    """Rule descriptions are translated into the requested locale."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        cls.translate = GrampsLocale(lang="de").translation.gettext

    def _rule(self, namespace, rule, query=""):
        rv = check_success(self, f"{TEST_URL}{namespace}?rules={rule}{query}")
        return rv["rules"][0]

    def test_without_locale_unchanged(self):
        """Without locale, rules are described by their class attributes."""
        for namespace in GRAMPS_NAMESPACES:
            rv = check_success(self, TEST_URL + namespace)
            rule_map = get_rule_map(GRAMPS_NAMESPACES[namespace])
            for rule in rv["rules"]:
                rule_class = rule_map[rule["rule"]]
                assert rule["name"] == rule_class.name
                assert rule["description"] == rule_class.description
                assert rule["category"] == rule_class.category
                assert rule["labels"] == rule_class.labels

    def test_with_locale(self):
        """Name, description, category and labels are translated."""
        rule = self._rule("people", "HasBirth", "&locale=de")
        expected = {
            "name": "People with the <birth data>",
            "description": "Matches people with birth data of a particular value",
            "category": "Event filters",
        }
        for key, english in expected.items():
            assert self.translate(english) != english
            assert rule[key] == self.translate(english)
        assert rule["labels"] == [
            self.translate(label) for label in ["Date:", "Place:", "Description:"]
        ]

    def test_select_labels(self):
        """Labels of select options are translated, values are not."""
        types = self._rule("people", "HasNote", "&locale=de")["types"]
        assert types[1]["options"] == [
            {"value": value, "label": self.translate(value)}
            for value in ["less than", "equal to", "greater than"]
        ]
        assert self.translate("less than") != "less than"
        types = self._rule("places", "WithinArea", "&locale=de")["types"]
        assert types[2]["options"][0] == {
            "value": "0",
            "label": self.translate("kilometers"),
        }

    def test_own_rule(self):
        """Our own rules translate the strings Gramps has translations for."""
        rule = self._rule("people", "HasAssociationType", "&locale=de")
        assert rule["labels"] == [self.translate("Type:")]
        assert rule["category"] == self.translate("General filters")
        assert rule["name"] == "People with association of type <type>"

    def test_all_namespaces(self):
        """The endpoint for all namespaces takes a locale, too."""
        rv = check_success(self, f"{TEST_URL}?locale=de")
        rule = next(r for r in rv["people"]["rules"] if r["rule"] == "HasBirth")
        assert rule["category"] == self.translate("Event filters")

    def test_unknown_locale(self):
        """An unknown language code falls back to English."""
        rule = self._rule("people", "HasBirth", "&locale=xx")
        assert rule["category"] == "Event filters"


def write_mo(path, messages):
    """Write a gettext catalog with the given translations to path."""
    messages = {"": "Content-Type: text/plain; charset=UTF-8\n", **messages}
    keys = sorted(messages)
    ids = strs = b""
    offsets = []
    for key in keys:
        key_bytes, value_bytes = key.encode(), messages[key].encode()
        offsets.append((len(ids), len(key_bytes), len(strs), len(value_bytes)))
        ids += key_bytes + b"\0"
        strs += value_bytes + b"\0"
    count = len(keys)
    key_start = 7 * 4 + 16 * count
    value_start = key_start + len(ids)
    key_table = []
    value_table = []
    for id_offset, id_length, str_offset, str_length in offsets:
        key_table += [id_length, key_start + id_offset]
        value_table += [str_length, value_start + str_offset]
    with open(path, "wb") as mo_file:
        mo_file.write(
            struct.pack("Iiiiiii", 0x950412DE, 0, count, 7 * 4, 7 * 4 + 8 * count, 0, 0)
        )
        mo_file.write(struct.pack(f"{4 * count}i", *key_table, *value_table))
        mo_file.write(ids + strs)


ADDON_RULE_SOURCE = """
from gramps.gen.filters.rules import Rule


class MyAddonRule(Rule):
    labels = ["Age:", "Event type:"]
    name = "People with an addon <age>"
    description = "Matches people with an addon age"
    category = "General filters"
"""


class TestAddonRuleTranslation(unittest.TestCase):
    """Addon rules are translated with the addon's own translations."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        cls.translate = GrampsLocale(lang="de").translation.gettext
        cls.tmpdir = tempfile.TemporaryDirectory()
        addon_dir = cls.tmpdir.name
        module_path = os.path.join(addon_dir, "myaddonrule.py")
        with open(module_path, "w", encoding="utf-8") as module_file:
            module_file.write(ADDON_RULE_SOURCE)
        mo_dir = os.path.join(addon_dir, "locale", "de", "LC_MESSAGES")
        os.makedirs(mo_dir)
        write_mo(
            os.path.join(mo_dir, "addon.mo"),
            {
                "People with an addon <age>": "Personen mit einem Addon-<Alter>",
                "Matches people with an addon age": "Passt auf Personen mit Addon-Alter",
                "Age:": "Addon-Alter:",
            },
        )
        spec = importlib.util.spec_from_file_location("myaddonrule", module_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["myaddonrule"] = module
        spec.loader.exec_module(module)
        cls.rule_class = module.MyAddonRule

    @classmethod
    def tearDownClass(cls):
        del sys.modules["myaddonrule"]
        cls.tmpdir.cleanup()

    def _rule(self, query=""):
        rules = {**get_rule_map("Person"), "MyAddonRule": self.rule_class}
        with patch.dict(_RULE_CLASS_CACHE, {"Person": rules}):
            rv = check_success(self, f"{TEST_URL}people?rules=MyAddonRule{query}")
        return rv["rules"][0]

    def test_addon_translation(self):
        """Strings of the addon catalog are translated with it."""
        rule = self._rule("&locale=de")
        assert rule["name"] == "Personen mit einem Addon-<Alter>"
        assert rule["description"] == "Passt auf Personen mit Addon-Alter"
        # the addon catalog wins, the Gramps translations fill the gaps
        assert rule["labels"] == ["Addon-Alter:", self.translate("Event type:")]
        assert self.translate("Event type:") != "Event type:"
        assert rule["category"] == self.translate("General filters")

    def test_addon_without_locale_unchanged(self):
        """Without locale, the addon rule is described by its attributes."""
        rule = self._rule()
        assert rule["name"] == "People with an addon <age>"
        assert rule["labels"] == ["Age:", "Event type:"]

    def test_addon_language_without_catalog(self):
        """A language the addon has no catalog for uses the Gramps translations."""
        rule = self._rule("&locale=fr")
        assert rule["name"] == "People with an addon <age>"
        french = GrampsLocale(lang="fr").translation.gettext
        assert rule["category"] == french("General filters")

    def test_no_addon_translation_for_other_rules(self):
        """Rules of Gramps and of the API have no addon translations."""
        for namespace, rule in [("Person", "HasBirth"), ("Person", "MatchesQuery")]:
            rule_class = get_rule_map(namespace)[rule]
            assert get_addon_translation(rule_class, ["de"]) is None


class MyInteger:
    """Stands in for the filter editor widget of the same name."""


class MyLesserEqualGreater:
    """Stands in for the filter editor widget of the same name."""


class AgeOption(MyInteger):
    """Widget derived from a known editor widget."""


class ComparisonOption(MyLesserEqualGreater):
    """Widget derived from a known editor widget."""


class UnknownOption:
    """Widget with an unknown value format."""


class HasWidgetLabels(Rule):
    """Rule declaring labels as (text, widget_class) pairs."""

    labels = [
        ("", ComparisonOption),
        ("Age:", AgeOption),
        ("Widget value:", UnknownOption),
    ]
    name = "People with widget labels"
    description = "Matches people"
    category = "General filters"


class TestWidgetLabels(unittest.TestCase):
    """Labels declared as (text, widget_class) pairs."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()

    def _rule(self, query=""):
        with patch.dict(get_rule_map("Person"), {"HasWidgetLabels": HasWidgetLabels}):
            rv = check_success(self, f"{TEST_URL}people?rules=HasWidgetLabels{query}")
        return rv["rules"][0]

    def test_labels_are_text(self):
        """Labels are the text of the pair."""
        assert self._rule()["labels"] == ["", "Age:", "Widget value:"]

    def test_types_from_widget(self):
        """Types come from the editor widget the widget derives from."""
        types = self._rule()["types"]
        assert [o["value"] for o in types[0]["options"]] == [
            "less than",
            "equal to",
            "greater than",
        ]
        assert types[1] == {"type": "integer", "min": 0}
        assert types[2] == {"type": "text", "custom": True}

    def test_with_locale(self):
        """Label texts are translated; an empty label stays empty."""
        translate = GrampsLocale(lang="de").translation.gettext
        rule = self._rule("&locale=de")
        assert rule["labels"] == ["", translate("Age:"), "Widget value:"]
