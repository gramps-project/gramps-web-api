#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      Christopher Horn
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

"""Tests for the /api/exporters endpoints using example_gramps."""

import json
import os
import re
import tempfile
import unittest
from mimetypes import types_map
from unittest.mock import patch
from urllib.parse import quote

from gedcom7.validator import Error
from jsonschema import validate
from gramps.cli.user import User
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import import_as_dict, make_database
from gramps.gen.filters import GenericFilterFactory, rules
from gramps.gen.lib import (
    Note,
    Person,
    Place,
    PlaceRef,
    StyledText,
    StyledTextTag,
    StyledTextTagType,
    Tag,
)
from gramps.gen.lib.json_utils import object_to_dict
from gramps_gedcom7 import ExportValidationError, MissingObjectsError, Report
from gramps_gedcom7.export.errors import MissingReference, ValidationProblem
from gramps_gedcom7.report import GrampsObject

from gramps_webapi.api.export_proxy import PlaceSelectionProxyDb
from gramps_webapi.api.resources.filters import GoqlRule

from . import BASE_URL, get_single_tree_test_client, get_test_client
from .checks import (
    check_conforms_to_openapi_schema,
    check_invalid_semantics,
    check_requires_token,
    check_resource_missing,
    check_success,
    get_openapi_schema_validator,
)
from .util import fetch_header

TEST_URL = BASE_URL + "/exporters/"


class TestExporters(unittest.TestCase):
    """Test cases for the /api/exporters endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_exporters_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL)

    def test_get_exporters_conforms_to_schema(self):
        """Test conformity to schema."""
        check_conforms_to_openapi_schema(self, TEST_URL, "Exporter")

    def test_get_exporters_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "?test=1")

    def test_get_exporters_gedcom_versions_adjacent(self):
        """Test GEDCOM 7 is listed once, right after GEDCOM 5.5.1."""
        rv = check_success(self, TEST_URL)
        extensions = [exporter["extension"] for exporter in rv]
        self.assertEqual(extensions.count("ged7"), 1)
        ged_index = extensions.index("ged")
        self.assertEqual(extensions[ged_index + 1], "ged7")
        self.assertEqual(rv[ged_index]["name"], "GEDCOM 5.5.1")
        self.assertEqual(rv[ged_index + 1]["name"], "GEDCOM 7")

    def test_get_exporters_gedcom7_without_gedcom(self):
        """Test GEDCOM 7 is still listed when GEDCOM 5.5.1 is unavailable."""
        with patch("gramps_webapi.api.export.DISABLED_EXPORTERS", ["ged"]):
            rv = check_success(self, TEST_URL)
        extensions = [exporter["extension"] for exporter in rv]
        self.assertNotIn("ged", extensions)
        self.assertEqual(extensions.count("ged7"), 1)


class TestExportersExtension(unittest.TestCase):
    """Test cases for the /api/exporters/{extension} endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_exporters_extension_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL + "gramps")

    def test_get_exporters_extension_conforms_to_schema(self):
        """Test conformity to schema."""
        check_conforms_to_openapi_schema(self, TEST_URL + "gramps", "Exporter")

    def test_get_exporters_extension_missing_content(self):
        """Test response for missing content."""
        check_resource_missing(self, TEST_URL + "missing")

    def test_get_exporters_extension_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "gramps?test=1")

    def test_get_exporters_extension_gedcom_name(self):
        """Test the GEDCOM exporter is named after the version it writes."""
        rv = check_success(self, TEST_URL + "ged")
        self.assertEqual(rv["name"], "GEDCOM 5.5.1")


class TestExportersExtensionFile(unittest.TestCase):
    """Test cases for the /api/exporters/{extension}/file endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()
        cls.single_tree_client = get_single_tree_test_client()

    def test_get_exporters_extension_file_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL + "gramps/file")

    def test_get_exporters_extension_file_expected_result(self):
        """Test response for a fetching a specific export."""
        rv = check_success(self, TEST_URL + "gramps/file", full=True)
        self.assertEqual(rv.mimetype, types_map[".gramps"])

    def test_get_exporters_extension_file_missing_content(self):
        """Test response for missing content."""
        check_resource_missing(self, TEST_URL + "missing/file")

    def test_get_exporters_extension_file_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "gramps/file?test=1")
        check_invalid_semantics(self, TEST_URL + "gramps/file?compress=1&test=1")

    def test_get_exporters_extension_file_parameter_compress_validate_semantics(self):
        """Test compress parameter."""
        check_invalid_semantics(
            self, TEST_URL + "gramps/file?compress", check="boolean"
        )

    def test_get_exporters_extension_file_parameter_compress_expected_result(self):
        """Test compress parameter."""
        rv = check_success(self, TEST_URL + "gramps/file?compress=0", full=True)
        self.assertIn(b'<?xml version="1.0" encoding="UTF-8"?>', rv.data)
        rv = check_success(self, TEST_URL + "gramps/file?compress=1", full=True)
        self.assertNotIn(b'<?xml version="1.0" encoding="UTF-8"?>', rv.data)

    def test_get_exporters_extension_file_parameter_private_validate_semantics(self):
        """Test invalid private parameter and values."""
        check_invalid_semantics(self, TEST_URL + "gramps/file?private", check="boolean")

    def test_get_exporters_extension_file_parameter_private_expected_result(self):
        """Test private parameter."""
        rv = check_success(
            self, TEST_URL + "gramps/file?compress=0&private=0", full=True
        )
        self.assertIn(b"123-456-7890", rv.data)
        rv = check_success(
            self, TEST_URL + "gramps/file?compress=0&private=1", full=True
        )
        self.assertNotIn(b"123-456-7890", rv.data)

    def test_get_exporters_extension_file_parameter_living_validate_semantics(self):
        """Test invalid living parameter with bad filter."""
        check_invalid_semantics(self, TEST_URL + "gramps/file?living=NoOneReal")

    def test_get_exporters_extension_file_parameter_living_include_all(self):
        """Test living parameter with include all filter."""
        check_success(self, TEST_URL + "gramps/file?living=IncludeAll")

    def test_get_exporters_extension_file_parameter_living_exclude_all_use_year(self):
        """Test living parameter with exclude all filter and current year."""
        rv = check_success(
            self,
            TEST_URL + "gramps/file?compress=0&living=ExcludeAll&current_year=1912",
            full=True,
        )
        self.assertIn(b'<person handle="_GNUJQCL9MD64AM56OH"', rv.data)
        rv = check_success(
            self,
            TEST_URL + "gramps/file?compress=0&living=ExcludeAll&current_year=1911",
            full=True,
        )
        self.assertNotIn(b'<person handle="_GNUJQCL9MD64AM56OH"', rv.data)

    def test_get_exporters_extension_file_parameter_living_exclude_all_after_death(
        self,
    ):
        """Test living parameter with exclude all filter and years after death."""
        rv = check_success(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=ExcludeAll"
            + "&current_year=1914&years_after_death=5",
            full=True,
        )
        self.assertNotIn(b'<person handle="_GNUJQCL9MD64AM56OH"', rv.data)

    def test_get_exporters_extension_file_parameter_living_exclude_all_bad_options(
        self,
    ):
        """Test living parameter with exclude all filter with bad options."""
        check_invalid_semantics(
            self,
            TEST_URL + "gramps/file?compress=0&living=ExcludeAll&current_year",
        )
        check_invalid_semantics(
            self,
            TEST_URL + "gramps/file?compress=0&living=ExcludeAll&current_year=abc",
        )
        check_invalid_semantics(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=ExcludeAll"
            + "&current_year=1914&years_after_death",
        )
        check_invalid_semantics(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=ExcludeAll"
            + "&current_year=1914&years_after_death=abc",
        )

    def test_get_exporters_extension_file_parameter_living_last_name_only(self):
        """Test living parameter with last name only filter."""
        rv = check_success(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=LastNameOnly"
            + "&current_year=1914&years_after_death=5",
            full=True,
        )
        self.assertIn(b"<first>[Living]</first>", rv.data)
        self.assertNotIn(b"<surname>[Living]</surname>", rv.data)

    def test_get_exporters_extension_file_parameter_living_replace_complete_name(self):
        """Test living parameter with replace complete name filter."""
        rv = check_success(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=ReplaceCompleteName"
            + "&current_year=1914&years_after_death=5",
            full=True,
        )
        self.assertIn(b"<first>[Living]</first>", rv.data)
        self.assertIn(b"<surname>[Living]</surname>", rv.data)

    def test_get_exporters_extension_file_parameter_person_validate_semantics(self):
        """Test invalid person parameter and values."""
        check_invalid_semantics(self, TEST_URL + "gramps/file?person=Descendants")
        check_invalid_semantics(self, TEST_URL + "gramps/file?gramps_id=I0044")
        check_invalid_semantics(
            self, TEST_URL + "gramps/file?handle=GNUJQCL9MD64AM56OH"
        )

    def test_get_exporters_extension_file_parameter_person_descendant_with_gramps_id(
        self,
    ):
        """Test person parameter descendant filter with gramps id."""
        check_success(
            self,
            TEST_URL + "gramps/file?person=Descendants&gramps_id=I0044",
        )

    def test_get_exporters_extension_file_parameter_person_descendant_with_handle(self):
        """Test person parameter descendant filter with handle."""
        check_success(
            self,
            TEST_URL + "gramps/file?person=Descendants&handle=GNUJQCL9MD64AM56OH",
        )

    def test_get_exporters_extension_file_parameter_person_descendant_families(self):
        """Test person parameter descendant families filter."""
        check_success(
            self,
            TEST_URL + "gramps/file?person=DescendantFamilies&gramps_id=I0044",
        )

    def test_get_exporters_extension_file_parameter_person_ancestor_families(self):
        """Test person parameter ancestors filter."""
        check_success(
            self,
            TEST_URL + "gramps/file?person=Ancestors&gramps_id=I0044",
        )

    def test_get_exporters_extension_file_parameter_person_common_ancestor_families(
        self,
    ):
        """Test person parameter common ancestors filter."""
        check_success(
            self,
            TEST_URL + "gramps/file?person=CommonAncestor&gramps_id=I0044",
        )

    def test_get_exporters_extension_file_parameter_person_custom_filter(self):
        """Test person parameter custom filter."""
        header = fetch_header(self.single_tree_client)
        payload = {
            "comment": "Test person export custom filter",
            "name": "PersonExportCustomFilter",
            "rules": [{"name": "IsMale"}],
        }
        rv = self.single_tree_client.post(
            BASE_URL + "/filters/people", json=payload, headers=header
        )
        self.assertEqual(rv.status_code, 201)
        rv = check_success(self, BASE_URL + "/filters/people/PersonExportCustomFilter")
        rv = check_success(
            self,
            TEST_URL
            + "gramps/file?compress=0&person=PersonExportCustomFilter"
            + "&gramps_id=I0044",
            full=True,
        )
        self.assertNotIn(b"02NKQC5GOZFLSUSMW3", rv.data)
        header = fetch_header(self.single_tree_client)
        rv = self.single_tree_client.delete(
            BASE_URL + "/filters/people/PersonExportCustomFilter", headers=header
        )
        self.assertEqual(rv.status_code, 200)

    def test_get_exporters_extension_file_parameter_person_missing_custom_filter(self):
        """Test person parameter missing custom filter."""
        check_invalid_semantics(
            self,
            TEST_URL + "gramps/file?person=SomeFakeCustomFilter&gramps_id=I0044",
        )

    def test_get_exporters_extension_file_parameter_event_custom_filter(self):
        """Test event parameter custom filter."""
        header = fetch_header(self.single_tree_client)
        payload = {
            "comment": "Test event export custom filter",
            "name": "EventExportCustomFilter",
            "rules": [{"name": "HasType", "values": ["Death"]}],
        }
        rv = self.single_tree_client.post(
            BASE_URL + "/filters/events", json=payload, headers=header
        )
        self.assertEqual(rv.status_code, 201)
        rv = check_success(self, BASE_URL + "/filters/events/EventExportCustomFilter")
        rv = check_success(
            self,
            TEST_URL + "gramps/file?compress=0&event=EventExportCustomFilter",
            full=True,
        )
        self.assertNotIn(b"a5af0eb698f29568502", rv.data)
        header = fetch_header(self.single_tree_client)
        rv = self.single_tree_client.delete(
            BASE_URL + "/filters/events/EventExportCustomFilter", headers=header
        )
        self.assertEqual(rv.status_code, 200)

    def test_get_exporters_extension_file_parameter_event_missing_custom_filter(self):
        """Test event parameter missing custom filter."""
        check_invalid_semantics(
            self, TEST_URL + "gramps/file?event=SomeFakeEventFilter"
        )

    def test_get_exporters_extension_file_parameter_note_custom_filter(self):
        """Test note parameter custom filter."""
        header = fetch_header(self.single_tree_client)
        payload = {
            "comment": "Test note export custom filter",
            "name": "NoteExportCustomFilter",
            "rules": [{"name": "HasType", "values": ["Person Note"]}],
        }
        rv = self.single_tree_client.post(
            BASE_URL + "/filters/notes", json=payload, headers=header
        )
        self.assertEqual(rv.status_code, 201)
        rv = check_success(self, BASE_URL + "/filters/notes/NoteExportCustomFilter")
        rv = check_success(
            self,
            TEST_URL + "gramps/file?compress=0&note=NoteExportCustomFilter",
            full=True,
        )
        self.assertNotIn(b"ac380498bac48eedee8", rv.data)
        header = fetch_header(self.single_tree_client)
        rv = self.single_tree_client.delete(
            BASE_URL + "/filters/notes/NoteExportCustomFilter", headers=header
        )
        self.assertEqual(rv.status_code, 200)

    def test_get_exporters_extension_file_parameter_note_missing_custom_filter(self):
        """Test note parameter missing custom filter."""
        check_invalid_semantics(self, TEST_URL + "gramps/file?note=SomeFakeNoteFilter")

    def test_get_exporters_extension_file_parameter_reference_validate_semantics(self):
        """Test invalid reference parameter and values."""
        check_invalid_semantics(self, TEST_URL + "ged/file?reference", check="boolean")

    def test_get_exporters_extension_file_parameter_reference_expected_result(self):
        """Test reference parameter."""
        rv = check_success(self, TEST_URL + "ged/file?reference=0", full=True)
        self.assertIn(b"1 CONT Test link source: World of the Wierd", rv.data)
        rv = check_success(self, TEST_URL + "ged/file?reference=1", full=True)
        self.assertNotIn(b"1 CONT Test link source: World of the Wierd", rv.data)

    def test_get_exporters_extension_file_parameter_sequence_validate_semantics(self):
        """Test invalid sequence parameters and values."""
        check_invalid_semantics(
            self,
            TEST_URL + "gramps/file?sequence=peron,living,privacy",
        )

    def test_get_exporters_extension_file_parameter_sequence_expected_result(self):
        """Test sequence parameter changing order."""
        check_success(
            self,
            TEST_URL + "gramps/file?sequence=living,privacy",
        )
        check_success(
            self,
            TEST_URL
            + "gramps/file?compress=0&living=ExcludeAll&current_year=1912&private=1",
        )

    def test_get_exporters_extension_file_csv_expected_result(self):
        """Test csv parameter file options defaults all enabled."""
        rv = check_success(self, TEST_URL + "csv/file", full=True)
        self.assertIn(b'[P0000],"OH, USA",OH,State,,,,[P0957],', rv.data)
        self.assertIn(b"[I2005],Allen,Joseph,,,,,,male,1692-05-17,,,,,,,,,,,", rv.data)
        self.assertIn(b"[F0001],[I0005],[I0006],1974-08-10,[P1385],,", rv.data)
        self.assertIn(b"[F0001],[I0004]", rv.data)

    def test_get_exporters_extension_file_csv_parameter_include_places_validate_semantics(
        self,
    ):
        """Test invalid include_places parameter and values."""
        check_invalid_semantics(
            self, TEST_URL + "csv/file?include_places", check="boolean"
        )

    def test_get_exporters_extension_file_csv_parameter_include_places_expected_result(
        self,
    ):
        """Test csv parameter file options with places disabled."""
        rv = check_success(self, TEST_URL + "csv/file?include_places=0", full=True)
        self.assertNotIn(b'[P0000],"OH, USA",OH,State,,,,[P0957],', rv.data)
        self.assertIn(b"[I2005],Allen,Joseph,,,,,,male,1692-05-17,,,,,,,,,,,", rv.data)
        self.assertNotIn(b"[F0001],[I0005],[I0006],1974-08-10,[P1385],,", rv.data)
        self.assertIn(
            b'[F0001],[I0005],[I0006],1974-08-10,"Worthington, MN, USA",,',
            rv.data,
        )
        self.assertIn(b"[F0001],[I0004]", rv.data)

    def test_get_exporters_extension_file_csv_parameter_include_children_validate_semantics(
        self,
    ):
        """Test invalid include_children parameter and values."""
        check_invalid_semantics(
            self, TEST_URL + "csv/file?include_children", check="boolean"
        )

    def test_get_exporters_extension_file_csv_parameter_include_children_expected_result(
        self,
    ):
        """Test csv parameter file options with children disabled."""
        rv = check_success(self, TEST_URL + "csv/file?include_children=0", full=True)
        self.assertIn(b'[P0000],"OH, USA",OH,State,,,,[P0957],', rv.data)
        self.assertIn(b"[I2005],Allen,Joseph,,,,,,male,1692-05-17,,,,,,,,,,,", rv.data)
        self.assertIn(b"[F0001],[I0005],[I0006],1974-08-10,[P1385],,", rv.data)
        self.assertNotIn(b"[F0001],[I0004]", rv.data)

    def test_get_exporters_extension_file_csv_parameter_include_marriages_validate_sematics(
        self,
    ):
        """Test invalid include_marriages parameter and values."""
        check_invalid_semantics(
            self, TEST_URL + "csv/file?include_marriages", check="boolean"
        )

    def test_get_exporters_extension_file_csv_parameter_include_marriages_expected_result(
        self,
    ):
        """Test csv parameter file options with marriages disabled."""
        rv = check_success(self, TEST_URL + "csv/file?include_marriages=0", full=True)
        self.assertIn(b'[P0000],"OH, USA",OH,State,,,,[P0957],', rv.data)
        self.assertIn(b"[I2005],Allen,Joseph,,,,,,male,1692-05-17,,,,,,,,,,,", rv.data)
        self.assertNotIn(b"[F0001],[I0005],[I0006],1974-08-10,[P1385],,", rv.data)
        self.assertIn(b"[F0001],[I0004]", rv.data)

    def test_get_exporters_extension_file_csv_parameter_include_individuals_validate_semantics(
        self,
    ):
        """Test invalid include_individuals parameter and values."""
        check_invalid_semantics(
            self, TEST_URL + "csv/file?include_individuals", check="boolean"
        )

    def test_get_exporters_extension_file_csv_parameter_include_individuals_expected_result(
        self,
    ):
        """Test csv parameter file options with individuals disabled."""
        rv = check_success(self, TEST_URL + "csv/file?include_individuals=0", full=True)
        self.assertIn(b'[P0000],"OH, USA",OH,State,,,,[P0957],', rv.data)
        self.assertNotIn(
            b"[I2005],Allen,Joseph,,,,,,male,1692-05-17,,,,,,,,,,,", rv.data
        )
        self.assertIn(b"[F0001],[I0005],[I0006],1974-08-10,[P1385],,", rv.data)
        self.assertIn(b"[F0001],[I0004]", rv.data)

    def test_get_exporters_extension_file_one_of_each(self):
        """Test one of each available exporter."""
        bad_exporters = []
        rv_set = check_success(self, TEST_URL)
        header = fetch_header(self.client)
        for exporter in rv_set:
            rv = self.client.get(
                TEST_URL + exporter["extension"] + "/file", headers=header
            )
            if rv.status_code != 200:
                bad_exporters.append(exporter)
        self.assertEqual(bad_exporters, [])

    # Note we do not test include_media and include_witness options as they are
    # present to support the third party gedcom2 export plugin

    def test_get_exporters_extension_file_gedcom7(self):
        """Test the GEDCOM 7 export."""
        rv = check_success(self, TEST_URL + "ged7/file", full=True)
        self.assertEqual(rv.mimetype, types_map[".ged"])
        self.assertIn(b"0 HEAD", rv.data)
        self.assertIn(b"2 VERS 7.0", rv.data)
        self.assertIn(b"123-456-7890", rv.data)

    def test_get_exporters_extension_file_gedcom7_private(self):
        """Test the GEDCOM 7 export applies the privacy filter."""
        rv = check_success(self, TEST_URL + "ged7/file?private=1", full=True)
        self.assertNotIn(b"123-456-7890", rv.data)

    def _get_gedcom7_failing_with(self, error):
        header = fetch_header(self.client)
        with patch("gramps_gedcom7.export_gedcom", side_effect=error):
            return self.client.get(TEST_URL + "ged7/file", headers=header)

    def test_get_exporters_extension_file_gedcom7_missing_objects(self):
        """Test a reference to a missing object is reported by name."""
        referrer = GrampsObject(kind="Person", gramps_id="I0042", handle="abc")
        rv = self._get_gedcom7_failing_with(
            MissingObjectsError([MissingReference(referrer, "event", "def")])
        )
        self.assertEqual(rv.status_code, 422)
        self.assertIn("Person I0042 references a missing event", rv.text)

    def test_get_exporters_extension_file_gedcom7_invalid_data(self):
        """Test a validation error caused by the data is a client error."""
        error = Error(category="invalid-date", message="bad date", path="INDI.BIRT")
        referrer = GrampsObject(kind="Event", gramps_id="E0001", handle="abc")
        rv = self._get_gedcom7_failing_with(
            ExportValidationError([error], [ValidationProblem(error, referrer)])
        )
        self.assertEqual(rv.status_code, 422)
        self.assertIn("Event E0001: bad date", rv.text)

    def test_get_exporters_extension_file_gedcom7_exporter_bug(self):
        """Test a validation error not caused by the data is a server error."""
        error = Error(category="cardinality", message="too many", path="INDI.SEX")
        rv = self._get_gedcom7_failing_with(
            ExportValidationError([error], [ValidationProblem(error, None)])
        )
        self.assertEqual(rv.status_code, 500)


class TestExportersExtensionFilePost(unittest.TestCase):
    """Test cases for the /api/exporters/{extension}/file POST endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_export_xml(self):
        """Test the XML export."""
        header = fetch_header(self.client)
        res = self.client.post(f"{TEST_URL}gramps/file", headers=header)
        assert res.status_code == 201

    def test_export_gedcom7(self):
        """Test the GEDCOM 7 export."""
        header = fetch_header(self.client)
        res = self.client.post(f"{TEST_URL}ged7/file", headers=header)
        assert res.status_code == 201
        res = self.client.get(res.json["url"], headers=header)
        assert res.status_code == 200
        assert b"2 VERS 7.0" in res.data

    def test_export_gedcom7_messages(self):
        """Test the GEDCOM 7 export passes on what it left out."""
        header = fetch_header(self.client)
        report = Report()
        report.add("Person I0042", "attribute Caste not written")
        with patch("gramps_gedcom7.export_gedcom", return_value=report):
            res = self.client.post(f"{TEST_URL}ged7/file", headers=header)
        assert res.status_code == 201
        assert res.json["messages"] == ["Person I0042: attribute Caste not written"]
        schema, resolver = get_openapi_schema_validator(self.client, "ExportResult")
        validate(instance=res.json, schema=schema, resolver=resolver)


def _rules(*rules, **filter_parms) -> str:
    """Return a filter with `rules` as the URL-encoded JSON of a query parameter."""
    return quote(json.dumps({**filter_parms, "rules": list(rules)}))


def _goql(expression: str) -> dict:
    """Return a MatchesQuery rule for a GOQL expression."""
    return {"name": "MatchesQuery", "values": [expression]}


def _person_handles(xml: bytes) -> set[bytes]:
    """Return the handles of the people in an uncompressed Gramps XML export."""
    return set(re.findall(rb'<person handle="_(\w+)"', xml))


def _bookmarks(xml: bytes) -> list[tuple[bytes, bytes]]:
    """Return the target and handle of each bookmark in an uncompressed Gramps
    XML export."""
    return re.findall(rb'<bookmark target="(\w+)" hlink="_(\w+)"', xml)


class TestExportersFileRules(unittest.TestCase):
    """Test the person_rules, event_rules, note_rules and place_rules export
    parameters.

    The test client is a multi-tree setup, where custom filters cannot be
    saved, so these filters are only ever sent with the request.
    """

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def _get(self, query: str):
        header = fetch_header(self.client)
        return self.client.get(
            f"{TEST_URL}gramps/file?compress=0&{query}", headers=header
        )

    def _error(self, rv, status: int) -> dict:
        self.assertEqual(rv.status_code, status)
        return rv.json["error"]

    def test_person_rules_goql(self):
        """Only the people a GOQL person filter matches are exported."""
        rv = self._get("person_rules=" + _rules(_goql("gramps_id == 'I0044'")))
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(_person_handles(rv.data), {b"GNUJQCL9MD64AM56OH"})

    def test_person_rules_function_and_invert(self):
        """`function` and `invert` apply as in the list endpoints' `rules`."""
        everyone = _person_handles(self._get("").data)
        rv = self._get(
            "person_rules="
            + _rules(
                _goql("gramps_id == 'I0044'"),
                _goql("gramps_id == 'I0045'"),
                function="or",
                invert=True,
            )
        )
        self.assertEqual(rv.status_code, 200)
        exported = _person_handles(rv.data)
        self.assertEqual(len(exported), len(everyone) - 2)
        self.assertNotIn(b"GNUJQCL9MD64AM56OH", exported)

    def test_person_rules_with_gramps_id(self):
        """A starting person only goes with a built-in person filter, so it
        is refused with a filter in the request, as without `person`."""
        rv = self._get(
            "person_rules=" + _rules(_goql("gramps_id == 'I0044'")) + "&gramps_id=I0044"
        )
        self.assertEqual(rv.status_code, 422)

    def test_event_rules_goql(self):
        """A GOQL event filter leaves out the events it doesn't match."""
        rv = self._get("event_rules=" + _rules(_goql("type == 'Death'")))
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn(b"a5af0eb698f29568502", rv.data)

    def test_note_rules_gramps_rule(self):
        """A filter in the request can use Gramps' own rules too."""
        rv = self._get(
            "note_rules=" + _rules({"name": "HasType", "values": ["Person Note"]})
        )
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn(b"ac380498bac48eedee8", rv.data)

    def test_rules_and_name_together(self):
        """A filter name and a filter in the request can't both be given."""
        rv = self._get(
            "person=Descendants&gramps_id=I0044&person_rules="
            + _rules(_goql("gramps_id == 'I0044'"))
        )
        error = self._error(rv, 422)
        self.assertIn("person_rules", error["messages"]["query"])

    def test_rules_bad_json(self):
        """A filter that isn't JSON is a 400."""
        self._error(self._get("person_rules=" + quote("{not json")), 400)

    def test_rules_bad_schema(self):
        """A filter that doesn't follow the filter schema is a 422."""
        rv = self._get("person_rules=" + quote(json.dumps({"rules": []})))
        error = self._error(rv, 422)
        self.assertIn("person_rules", error["messages"]["query"])

    def test_rules_bad_goql(self):
        """An invalid GOQL expression is a 422 that names the parameter."""
        rv = self._get("person_rules=" + _rules(_goql("not_a_field == 1")))
        error = self._error(rv, 422)
        self.assertEqual(error["message"], "Invalid MatchesQuery expression")
        self.assertIn("person_rules", error["messages"]["query"])

    def test_rules_nested(self):
        """Nested filters are refused."""
        rv = self._get(
            "person_rules=" + _rules({"rules": [_goql("gramps_id == 'I0044'")]})
        )
        error = self._error(rv, 422)
        self.assertEqual(error["message"], "Nested filters are not supported here")

    def test_rules_evaluation_error(self):
        """A filter that fails when it runs is a 422, as on the list endpoints,
        for plugin exporters and GEDCOM 7 alike."""
        # HasNameOf needs more values than this, which only shows when it runs
        query = "person_rules=" + _rules({"name": "HasNameOf", "values": ["x"]})
        header = fetch_header(self.client)
        for extension in ["gramps", "ged7"]:
            rv = self.client.get(f"{TEST_URL}{extension}/file?{query}", headers=header)
            error = self._error(rv, 422)
            self.assertEqual(
                error["message"], "Filter person_rules could not be evaluated"
            )
            self.assertIn("person_rules", error["messages"]["query"])
        rv = self.client.post(f"{TEST_URL}gramps/file?{query}", headers=header)
        error = self._error(rv, 422)
        self.assertEqual(error["message"], "Filter person_rules could not be evaluated")

    def test_rules_goql_expression_missing(self):
        """A MatchesQuery without an expression is refused before queuing."""
        header = fetch_header(self.client)
        with patch("gramps_webapi.api.resources.exporters.run_task") as run_task:
            rv = self.client.post(
                f"{TEST_URL}gramps/file?person_rules="
                + _rules({"name": "MatchesQuery", "values": []}),
                headers=header,
            )
        error = self._error(rv, 422)
        self.assertEqual(error["message"], "Invalid MatchesQuery expression")
        run_task.assert_not_called()

    def test_env(self):
        """`env` supplies the values of Env.NAMEs in a GOQL filter."""
        env = quote(json.dumps({"HOME_PERSON": "GNUJQCL9MD64AM56OH"}))
        rv = self._get(
            "person_rules=" + _rules(_goql("handle == Env.HOME_PERSON")) + "&env=" + env
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(_person_handles(rv.data), {b"GNUJQCL9MD64AM56OH"})

    def test_env_list(self):
        """A list value in `env` works with `in`."""
        env = quote(json.dumps({"IDS": ["I0044", "I0045"]}))
        rv = self._get(
            "person_rules=" + _rules(_goql("gramps_id in Env.IDS")) + "&env=" + env
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(len(_person_handles(rv.data)), 2)
        self.assertIn(b"GNUJQCL9MD64AM56OH", _person_handles(rv.data))

    def test_env_missing(self):
        """An Env.NAME with no value is refused before queuing, naming the
        filter."""
        header = fetch_header(self.client)
        with patch("gramps_webapi.api.resources.exporters.run_task") as run_task:
            rv = self.client.post(
                f"{TEST_URL}gramps/file?person_rules="
                + _rules(_goql("handle == Env.HOME_PERSON")),
                headers=header,
            )
        error = self._error(rv, 422)
        self.assertEqual(error["message"], "Invalid MatchesQuery expression")
        self.assertIn("person_rules", error["messages"]["query"])
        run_task.assert_not_called()

    def test_env_unused(self):
        """An `env` that no filter uses is refused, rather than ignored."""
        env = quote(json.dumps({"HOME_PERSON": "GNUJQCL9MD64AM56OH"}))
        for query in [
            "env=" + env,
            "person_rules=" + _rules(_goql("gramps_id == 'I0044'")) + "&env=" + env,
        ]:
            error = self._error(self._get(query), 422)
            self.assertIn("env", error["messages"]["query"])

    def test_env_invalid(self):
        """`env` must be a JSON object."""
        query = "person_rules=" + _rules(_goql("handle == Env.HOME_PERSON"))
        self._error(self._get(query + "&env=" + quote("{not json")), 400)
        error = self._error(self._get(query + "&env=" + quote('["x"]')), 422)
        self.assertIn("env", error["messages"]["query"])

    def test_post_env(self):
        """The export job gets `env` too."""
        header = fetch_header(self.client)
        env = quote(json.dumps({"HOME_PERSON": "GNUJQCL9MD64AM56OH"}))
        rv = self.client.post(
            f"{TEST_URL}gramps/file?compress=0&person_rules="
            + _rules(_goql("handle == Env.HOME_PERSON"))
            + "&env="
            + env,
            headers=header,
        )
        self.assertEqual(rv.status_code, 201)
        rv = self.client.get(rv.json["url"], headers=header)
        self.assertEqual(_person_handles(rv.data), {b"GNUJQCL9MD64AM56OH"})

    def test_post_rules(self):
        """The export job uses the filter."""
        header = fetch_header(self.client)
        rv = self.client.post(
            f"{TEST_URL}gramps/file?compress=0&person_rules="
            + _rules(_goql("gramps_id == 'I0044'")),
            headers=header,
        )
        self.assertEqual(rv.status_code, 201)
        rv = self.client.get(rv.json["url"], headers=header)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(_person_handles(rv.data), {b"GNUJQCL9MD64AM56OH"})

    def test_post_rules_checked_before_queuing(self):
        """An invalid filter is refused before an export job is queued."""
        header = fetch_header(self.client)
        with patch("gramps_webapi.api.resources.exporters.run_task") as run_task:
            rv = self.client.post(
                f"{TEST_URL}gramps/file?person_rules="
                + _rules(_goql("not_a_field == 1")),
                headers=header,
            )
        self.assertEqual(rv.status_code, 422)
        run_task.assert_not_called()

    def test_goql_sql_path(self):
        """A GOQL person filter is answered by SQL unless it sits behind a
        proxy, such as the privacy filter, and both give the same people."""
        prepared = []
        original = GoqlRule.prepare

        def prepare(rule, db, user):
            original(rule, db, user)
            prepared.append(rule.selected_handles)

        query = "person_rules=" + _rules(_goql("gramps_id == 'I0044'"))
        with patch.object(GoqlRule, "prepare", prepare):
            direct = self._get(query)
            behind_proxy = self._get(query + "&private=true")
        self.assertEqual(prepared[0], {"GNUJQCL9MD64AM56OH"})
        self.assertIsNone(prepared[1])
        self.assertEqual(
            _person_handles(direct.data), _person_handles(behind_proxy.data)
        )

    def _import(self, xml: bytes):
        """Import an uncompressed Gramps XML export into an empty database."""
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "export.gramps")
            with open(path, "wb") as file:
                file.write(xml)
            return import_as_dict(path, User())

    def test_bookmarks_of_excluded_records(self):
        """Bookmarks to records a filter leaves out are left out too; the
        import would otherwise lose the bookmarks after them."""
        bookmarks = _bookmarks(self._get("").data)
        self.assertGreater(len(bookmarks), 1)
        last = [handle for target, handle in bookmarks if target == b"person"][-1]
        rv = self._get("person_rules=" + _rules(_goql(f"handle == '{last.decode()}'")))
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(
            [handle for target, handle in _bookmarks(rv.data) if target == b"person"],
            [last],
        )
        self.assertEqual(len(self._import(rv.data).bookmarks.get()), 1)

    def test_place_rules_all(self):
        """All places, with what they use, but no people, families or events."""
        full = self._import(self._get("").data)
        rv = self._get("place_rules=" + _rules({"name": "AllPlaces", "values": []}))
        self.assertEqual(rv.status_code, 200)
        exported = self._import(rv.data)
        self.assertEqual(exported.get_number_of_places(), full.get_number_of_places())
        self.assertEqual(exported.get_number_of_people(), 0)
        self.assertEqual(exported.get_number_of_families(), 0)
        self.assertEqual(exported.get_number_of_events(), 0)
        self.assertLess(exported.get_number_of_notes(), full.get_number_of_notes())
        self.assertEqual(exported.get_researcher().get_name(), "")
        for place in full.iter_places():
            copy = exported.get_place_from_handle(place.handle)
            self.assertEqual(object_to_dict(copy), object_to_dict(place))

    def test_place_rules_enclosing(self):
        """The places enclosing a matching place come along."""
        full = self._import(self._get("").data)
        place = next(
            p
            for p in full.iter_places()
            if p.placeref_list
            and full.get_place_from_handle(p.placeref_list[0].ref).placeref_list
        )
        expected = set()
        queue = [place.handle]
        while queue:
            handle = queue.pop()
            expected.add(handle)
            parents = full.get_place_from_handle(handle).placeref_list
            queue.extend(ref.ref for ref in parents)
        self.assertGreater(len(expected), 2)
        rv = self._get(
            "place_rules="
            + _rules(_goql("handle in Env.PLACES"))
            + "&env="
            + quote(json.dumps({"PLACES": [place.handle]}))
        )
        self.assertEqual(rv.status_code, 200)
        exported = self._import(rv.data)
        self.assertEqual(set(exported.iter_place_handles()), expected)

    def test_place_rules_none_match(self):
        """A filter that matches no place exports nothing, not everything."""
        rv = self._get("place_rules=" + _rules(_goql("gramps_id == 'none'")))
        self.assertEqual(rv.status_code, 200)
        self.assertNotIn(b"<placeobj", rv.data)
        self.assertNotIn(b"<note ", rv.data)
        self.assertEqual(_bookmarks(rv.data), [])

    def test_place_rules_with_sequence(self):
        """place_rules applies whatever `sequence` says."""
        rv = self._get(
            "sequence=privacy&place_rules="
            + _rules({"name": "AllPlaces", "values": []})
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(_person_handles(rv.data), set())

    def test_place_rules_conflicts(self):
        """place_rules can't be combined with what selects or keeps people."""
        places = "place_rules=" + _rules({"name": "AllPlaces", "values": []})
        for other in [
            "person=Descendants&gramps_id=I0044",
            "person_rules=" + _rules(_goql("gramps_id == 'I0044'")),
            "event_rules=" + _rules(_goql("type == 'Death'")),
            "reference=1",
        ]:
            error = self._error(self._get(f"{places}&{other}"), 422)
            self.assertIn("place_rules", error["messages"]["query"])

    def test_post_place_rules(self):
        """The export job uses place_rules."""
        header = fetch_header(self.client)
        rv = self.client.post(
            f"{TEST_URL}gramps/file?compress=0&place_rules="
            + _rules({"name": "AllPlaces", "values": []}),
            headers=header,
        )
        self.assertEqual(rv.status_code, 201)
        rv = self.client.get(rv.json["url"], headers=header)
        self.assertIn(b"<placeobj", rv.data)
        self.assertEqual(_person_handles(rv.data), set())


class TestPlaceSelectionProxyDb(unittest.TestCase):
    """Test what the proxy behind place_rules collects."""

    def test_collects(self):
        """A place keeps its own tags, and a note's links to records that
        aren't included are dropped, not followed."""
        db = make_database("sqlite")
        db.load(":memory:")
        with DbTxn("Add test data", db) as trans:
            tags = {}
            for name in ["inner", "outer", "unused"]:
                tag = Tag()
                tag.set_name(name)
                tags[name] = db.add_tag(tag, trans)
            person = db.add_person(Person(), trans)
            outer = Place()
            outer.add_tag(tags["outer"])
            db.add_place(outer, trans)
            other = db.add_place(Place(), trans)
            links = [
                f"gramps://Person/handle/{person}",
                f"gramps://Place/handle/{outer.handle}",
                "https://example.com",
            ]
            note = Note()
            note.set_styledtext(
                StyledText(
                    "abc",
                    [
                        StyledTextTag(StyledTextTagType.LINK, link, [(i, i + 1)])
                        for i, link in enumerate(links)
                    ],
                )
            )
            db.add_note(note, trans)
            inner = Place()
            inner.add_tag(tags["inner"])
            inner.add_note(note.handle)
            ref = PlaceRef()
            ref.ref = outer.handle
            inner.add_placeref(ref)
            db.add_place(inner, trans)
        place_filter = GenericFilterFactory("Place")()
        place_filter.add_rule(rules.place.HasIdOf([inner.gramps_id]))
        proxy = PlaceSelectionProxyDb(db, place_filter)
        self.assertEqual(set(proxy.iter_place_handles()), {inner.handle, outer.handle})
        self.assertNotIn(other, set(proxy.iter_place_handles()))
        self.assertEqual(set(proxy.iter_tag_handles()), {tags["inner"], tags["outer"]})
        self.assertEqual(list(proxy.iter_person_handles()), [])
        for exported in [proxy.get_note_from_handle(note.handle), *proxy.iter_notes()]:
            self.assertEqual(exported.get(), "abc")
            self.assertEqual([tag.value for tag in exported.text.get_tags()], links[1:])
        db.close()
