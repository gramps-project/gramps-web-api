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

"""Tests for the /api/reports endpoints using example_gramps."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from mimetypes import types_map
from unittest.mock import patch

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.db.utils import open_database
from gramps.gen.dbstate import DbState
from gramps.gen.filters import GenericFilter

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_EDITOR, ROLE_GUEST
from gramps_webapi.const import (
    ENV_CONFIG_FILE,
    REPORT_DEFAULTS,
    TEST_EMPTY_GRAMPS_AUTH_CONFIG,
)

from . import BASE_URL, TEST_USERS, get_test_client
from .checks import (
    check_conforms_to_openapi_schema,
    check_invalid_semantics,
    check_invalid_syntax,
    check_requires_token,
    check_resource_missing,
    check_success,
)
from .util import fetch_header

TEST_URL = BASE_URL + "/reports/"


class TestReports(unittest.TestCase):
    """Test cases for the /api/reports endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_reports_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL)

    def test_get_reports_conforms_to_schema(self):
        """Test conformity to schema."""
        check_conforms_to_openapi_schema(self, TEST_URL, "Report")

    def test_get_reports_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "?test=1")

    def test_get_reports_validate_semantics_without_help(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "?include_help")

    def test_get_reports_without_help(self):
        """Test invalid parameters and values."""
        check_success(self, TEST_URL + "?include_help=0")

    def test_get_reports_keeps_date_format(self):
        """Test building the report options does not change the date format."""
        check_success(self, TEST_URL)
        rv = check_success(self, BASE_URL + "/living/9BXKQC1PVLPYFMD6IX/dates")
        self.assertEqual(rv["birth"], "1999-04-11")

    def test_get_reports_keeps_holiday_countries(self):
        """Test building the report options does not add an empty country."""
        check_success(self, TEST_URL)
        rv = check_success(self, BASE_URL + "/holidays/")
        self.assertNotIn("", rv)
        self.assertEqual(rv, sorted(rv))


class TestReportsReportId(unittest.TestCase):
    """Test cases for the /api/reports/{report_id} endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_reports_report_id_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL + "ancestor_report")

    def test_get_reports_report_id_conforms_to_schema(self):
        """Test conformity to schema."""
        check_conforms_to_openapi_schema(self, TEST_URL + "ancestor_report", "Report")

    def test_get_reports_report_id_missing_content(self):
        """Test response for missing content."""
        check_resource_missing(self, TEST_URL + "no_real_report")

    def test_get_reports_report_id_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "ancestor_report?test=1")

    def test_get_report_id_validate_semantics_without_help(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "ancestor_report?include_help")

    def test_get_report_id_without_help(self):
        """Test invalid parameters and values."""
        check_success(self, TEST_URL + "ancestor_report?include_help=0")

    def _get_filter_names(self, report_id):
        """Return the names of the filters of a report."""
        rv = check_success(self, TEST_URL + report_id)
        names = rv["options_filter_names"]
        assert list(names) == ["filter"]
        # one name per choice, in the same order
        assert len(names["filter"]) == len(rv["options_help"]["filter"][2])
        return names["filter"]

    def test_filter_names_have_placeholder_for_person(self):
        """Test that the names do not contain the default center person."""
        assert self._get_filter_names("rel_graph")[:5] == [
            "Entire Database",
            "Descendants of %s",
            "Descendant Families of %s",
            "Ancestors of %s",
            "People with common ancestor with %s",
        ]

    def test_filter_name_for_single_person(self):
        """Test the filter that is named after the center person."""
        assert self._get_filter_names("indiv_complete")[:3] == [
            "%s",
            "Entire Database",
            "Descendants of %s",
        ]

    def test_filter_names_have_placeholder_for_family(self):
        """Test that the names do not contain the default center family."""
        assert self._get_filter_names("family_group")[:4] == [
            "%s",
            "Every family",
            "Descendant Families of %s",
            "Ancestor Families of %s",
        ]

    def test_filter_names_of_custom_filters(self):
        """Test that custom filters keep their names."""
        custom = GenericFilter()
        custom.set_name("My filter")
        with patch("gramps.gen.filters.CustomFilters") as custom_filters, patch(
            "gramps_webapi.api.report.reload_custom_filters"
        ):
            custom_filters.get_filters.return_value = [custom]
            assert self._get_filter_names("rel_graph")[5:] == ["My filter"]
            assert self._get_filter_names("indiv_complete")[6:] == ["My filter"]

    def test_filter_names_without_filters(self):
        """Test a filter option of a tree without custom place filters."""
        assert self._get_filter_names("place_report") == [""]

    def test_filter_names_without_filter_option(self):
        """Test a report without a filter option."""
        rv = check_success(self, TEST_URL + "ancestor_report")
        assert rv["options_filter_names"] == {}

    def test_filter_names_without_help(self):
        """Test that the filter names are left out together with the help."""
        rv = check_success(self, TEST_URL + "rel_graph?include_help=0")
        assert "options_filter_names" not in rv


class TestReportsReportIdFile(unittest.TestCase):
    """Test cases for the /api/reports/{report_id}/file endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_get_reports_report_id_file_requires_token(self):
        """Test authorization required."""
        check_requires_token(self, TEST_URL + "ancestor_report/file")

    def test_get_reports_report_id_file_expected_result(self):
        """Test response for a fetching a specific report."""
        rv = check_success(self, TEST_URL + "ancestor_report/file", full=True)
        mime_type = "." + REPORT_DEFAULTS[0]
        self.assertEqual(rv.mimetype, types_map[mime_type])

    def test_get_reports_report_id_file_missing_content(self):
        """Test response for missing content."""
        check_resource_missing(self, TEST_URL + "no_real_report/file")

    def test_get_reports_report_id_file_validate_semantics(self):
        """Test invalid parameters and values."""
        check_invalid_semantics(self, TEST_URL + "ancestor_report/file?test=1")

    def test_get_reports_report_id_file_parameter_options_validate_syntax(self):
        """Test invalid options syntax."""
        check_invalid_syntax(self, TEST_URL + "ancestor_report/file?options={1: 2}")

    def test_get_reports_report_id_file_parameter_options_validate_semantics(self):
        """Test invalid options parameters and values."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"one_three": "four_two"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options=["of"]',
        )
        check_invalid_semantics(self, TEST_URL + "ancestor_report/file?options=5")

    def test_get_reports_report_id_file_parameter_options_validate_semantics_booleans(
        self,
    ):
        """Test options parameter boolean validation."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"incl_private": "Baloney"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"incl_private": true}',
        )
        check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"incl_private": "True"}',
        )

    def test_get_reports_report_id_file_parameter_options_validate_semantics_numbers(
        self,
    ):
        """Test options parameter number validation."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"maxgen": "two"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"maxgen": 2}',
        )
        check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"maxgen": "2"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'fan_chart/file?options={"maxgen": "12"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'fan_chart/file?options={"maxgen": "0"}',
        )
        check_success(
            self,
            TEST_URL + 'fan_chart/file?options={"maxgen": "11"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'fan_chart/file?options={"maxgen": "2.5"}',
        )

    def test_get_reports_report_id_file_parameter_options_validate_semantics_ids(
        self,
    ):
        """Test options parameter Gramps ID validation."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"pid": "I9999"}',
        )
        check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"pid": "I0044"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'place_report/file?options={"places": "P0863 P9999"}',
        )

    def test_get_reports_report_id_file_parameter_options_validate_ids_guest(
        self,
    ):
        """Test Gramps ID validation for a user without permission to view private records."""
        check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"pid": "I0044"}',
            role=ROLE_GUEST,
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"pid": "I9999"}',
            role=ROLE_GUEST,
        )

    def test_get_reports_report_id_file_parameter_options_validate_semantics_lists(
        self,
    ):
        """Test options parameter list item validation."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"papero": "5"}',
        )
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"papero": 0}',
        )
        check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"papero": "0"}',
        )

    def test_get_reports_report_id_file_parameter_options_output_file_option(self):
        """Test options parameter output file handling as invalid in this context."""
        check_invalid_semantics(
            self,
            TEST_URL + 'ancestor_report/file?options={"of": "/tmp/junk.dat"}',
        )

    def test_get_reports_report_id_file_parameter_options_output_format_option(self):
        """Test options parameter output format selection working."""
        rv = check_success(
            self, TEST_URL + 'ancestor_report/file?options={"off": "odt"}', full=True
        )
        self.assertEqual(rv.mimetype, types_map[".odt"])
        check_invalid_semantics(
            self, TEST_URL + 'ancestor_report/file?options={"off": "xyz"}'
        )
        check_invalid_semantics(
            self, TEST_URL + 'ancestor_report/file?options={"off": 5}'
        )

    def test_get_reports_report_localized_content(self):
        """Test that localized output works."""
        rv = check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"off": "tex"}&locale=de',
            full=True,
        )
        contents = rv.get_data(as_text=True)
        assert "Ahnentafel Bericht für" in contents

    def test_get_reports_report_localized_content_trans_option(self):
        """Test that the report's own translation option is respected."""
        rv = check_success(
            self,
            TEST_URL + 'ancestor_report/file?options={"off": "tex", "trans": "de"}',
            full=True,
        )
        contents = rv.get_data(as_text=True)
        assert "Ahnentafel Bericht für" in contents

    def test_get_reports_report_id_file_report_error(self):
        """Test that a ReportError raised by a report plugin gives a 422."""
        header = fetch_header(self.client)
        rv = self.client.get(TEST_URL + "place_report/file", headers=header)
        self.assertEqual(rv.status_code, 422)
        # the message is localized, so only check that one is returned
        self.assertTrue(rv.json["error"]["message"])

    def test_post_reports_report_id_file_report_error(self):
        """Test that a ReportError gives a 422 on the POST endpoint as well."""
        header = fetch_header(self.client)
        rv = self.client.post(TEST_URL + "place_report/file", headers=header)
        self.assertEqual(rv.status_code, 422)
        # the error payload must survive the task execution
        self.assertTrue(rv.is_json)
        self.assertEqual(rv.json["error"]["code"], 422)
        # the message is localized, so only check that one is returned
        self.assertTrue(rv.json["error"]["message"])

    def test_get_reports_report_id_file_one_of_each(self):
        """Test one of each available report."""
        # note some reports have unidentified mandatory options with no defaults
        test_options = {
            "familylines_graph": '?options={"gidlist": "I0044"}',
            "place_report": '?options={"places": "P0863"}',
        }
        rv_set = check_success(self, TEST_URL)
        bad_reports = []
        header = fetch_header(self.client)
        for report in rv_set:
            options = test_options.get(report["id"]) or ""
            rv = self.client.get(
                TEST_URL + report["id"] + "/file" + options, headers=header
            )
            if rv.status_code != 200:
                bad_reports.append(report["id"])
        self.assertEqual(bad_reports, [])

    def test_post_reports_report_id_file_one_of_each(self):
        """Test one of each available report using POST."""
        # note some reports have unidentified mandatory options with no defaults
        test_options = {
            "familylines_graph": '?options={"gidlist": "I0044"}',
            "place_report": '?options={"places": "P0863"}',
        }
        rv_set = check_success(self, TEST_URL)
        bad_reports = []
        header = fetch_header(self.client)
        for report in rv_set:
            options = test_options.get(report["id"]) or ""
            rv = self.client.post(
                TEST_URL + report["id"] + "/file" + options, headers=header
            )
            if rv.status_code != 201:
                bad_reports.append(report["id"])
            assert (
                rv.json["url"]
                == TEST_URL + report["id"] + "/file/processed/" + rv.json["file_name"]
            )
            assert rv.json["file_name"].endswith(rv.json["file_type"])
            rv = self.client.get(rv.json["url"], headers=header)
            if rv.status_code != 200:
                bad_reports.append(report["id"])
        self.assertEqual(bad_reports, [])


class TestReportsEmptyDatabase(unittest.TestCase):
    """Test cases for the /api/reports/ endpoint with an empty database."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.name = "empty2"
        cls.dbman = CLIDbManager(DbState())
        cls.dbpath, _name = cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EMPTY_GRAMPS_AUTH_CONFIG}):
            cls.test_app = create_app(config_from_env=False, config={"TREE": cls.name})
        cls.test_app.config["TESTING"] = True
        cls.client = cls.test_app.test_client()
        cls.tree = os.path.basename(cls.dbpath)
        with cls.test_app.app_context():
            user_db.create_all()
            for role in TEST_USERS:
                add_user(
                    name=TEST_USERS[role]["name"],
                    password=TEST_USERS[role]["password"],
                    role=role,
                )

    @classmethod
    def tearDownClass(cls):
        cls.dbman.remove_database(cls.name)

    def test_reports_empty_db(self):
        """Test that importers are loaded also for a fresh db."""
        rv = check_success(self, TEST_URL)
        assert len(rv) > 0


def _png_bytes(color) -> bytes:
    """Return a small PNG image of one color."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, format="PNG")
    return buffer.getvalue()


class TestReportsMediaOutsideMediaDir(unittest.TestCase):
    """Reports must not open media files outside the tree's media folder."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.name = "reportmedia"
        cls.tmp = tempfile.TemporaryDirectory()
        cls.media_dir = os.path.join(cls.tmp.name, "media")
        outside_dir = os.path.join(cls.tmp.name, "outside")
        os.makedirs(cls.media_dir)
        os.makedirs(outside_dir)
        cls.outside_png = os.path.join(outside_dir, "secret.png")
        cls.outside_bytes = _png_bytes((200, 10, 10))
        with open(cls.outside_png, "wb") as file_handle:
            file_handle.write(cls.outside_bytes)
        cls.dbman = CLIDbManager(DbState())
        cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        # Gramps resolves relative media paths against the tree's media path,
        # so `..` would reach the outside folder if not blocked
        db = open_database(cls.name, force_unlock=True)
        db.set_mediapath(cls.media_dir)
        db.close()
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EMPTY_GRAMPS_AUTH_CONFIG}):
            cls.test_app = create_app(
                config_from_env=False,
                config={"TREE": cls.name, "MEDIA_BASE_DIR": cls.media_dir},
            )
        cls.test_app.config["TESTING"] = True
        cls.client = cls.test_app.test_client()
        with cls.test_app.app_context():
            user_db.create_all()
            add_user(name="editor", password="abc", role=ROLE_EDITOR)
        rv = cls.client.post(
            "/api/token/", json={"username": "editor", "password": "abc"}
        )
        cls.headers = {"Authorization": f"Bearer {rv.json['access_token']}"}

    @classmethod
    def tearDownClass(cls):
        cls.dbman.remove_database(cls.name)
        cls.tmp.cleanup()

    def _add_media(self, png_bytes: bytes, path: str | None = None) -> str:
        """Upload an image and optionally change its stored path."""
        rv = self.client.post(
            "/api/media/",
            data=png_bytes,
            content_type="image/png",
            headers=self.headers,
        )
        self.assertEqual(rv.status_code, 201)
        handle = rv.json[0]["new"]["handle"]
        if path is not None:
            rv = self.client.get(f"/api/media/{handle}", headers=self.headers)
            obj = rv.json
            obj["path"] = path
            headers = {**self.headers, "If-Match": rv.headers["ETag"]}
            rv = self.client.put(f"/api/media/{handle}", json=obj, headers=headers)
            self.assertEqual(rv.status_code, 200)
        return handle

    def _add_person(self, gramps_id: str, media_handle: str) -> None:
        """Add a person with the media object as their only image."""
        rv = self.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "gramps_id": gramps_id,
                "primary_name": {"_class": "Name", "first_name": gramps_id},
                "media_list": [{"_class": "MediaRef", "ref": media_handle}],
            },
            headers=self.headers,
        )
        self.assertEqual(rv.status_code, 201)

    def _report(self, report_id: str, options: dict) -> bytes:
        """Return a report file, failing the test unless it was created."""
        rv = self.client.get(
            f"{TEST_URL}{report_id}/file",
            query_string={"options": json.dumps(options)},
            headers=self.headers,
        )
        self.assertEqual(rv.status_code, 200)
        return rv.data

    def _odt_images(self, report_id: str, options: dict) -> list[bytes]:
        """Return the images embedded in a report rendered as ODT.

        Unlike PDF, which can contain glyphs of color fonts as images, ODT
        only contains images of media files.
        """
        output = self._report(report_id, {**options, "off": "odt"})
        archive = zipfile.ZipFile(io.BytesIO(output))
        return [
            archive.read(name)
            for name in archive.namelist()
            if name.startswith("Pictures/")
        ]

    def _pdf_has_image(self, report_id: str, options: dict) -> bool:
        """Return whether a report rendered as PDF contains an image."""
        return b"/Subtype /Image" in self._report(report_id, {**options, "off": "pdf"})

    def _dot_has_image(self, report_id: str, options: dict) -> bool:
        """Return whether a Graphviz report's source contains an image."""
        return b"<IMG" in self._report(report_id, {**options, "off": "dot"})

    def test_absolute_path_outside_media_dir(self):
        """An absolute path outside the media folder is not opened."""
        handle = self._add_media(_png_bytes((1, 2, 3)), path=self.outside_png)
        self._add_person("I_ABS", handle)
        self.assertEqual(
            self._odt_images("indiv_complete", {"pid": "I_ABS", "images": "True"}), []
        )
        self.assertFalse(
            self._pdf_has_image("indiv_complete", {"pid": "I_ABS", "images": "True"})
        )

    def test_parent_path_outside_media_dir(self):
        """A relative path leaving the media folder is not opened."""
        path = os.path.join("..", "outside", "secret.png")
        handle = self._add_media(_png_bytes((4, 5, 6)), path=path)
        self._add_person("I_REL", handle)
        self.assertEqual(
            self._odt_images("indiv_complete", {"pid": "I_REL", "images": "True"}), []
        )

    def test_images_off_inside_media_dir(self):
        """Images are left out also when they are in the media folder."""
        self._add_person("I_IN", self._add_media(_png_bytes((10, 200, 10))))
        self.assertEqual(
            self._odt_images("indiv_complete", {"pid": "I_IN", "images": "True"}), []
        )

    def test_detailed_ancestral_report_images_off(self):
        """The detailed ancestral report's image option is ignored."""
        handle = self._add_media(_png_bytes((7, 8, 9)), path=self.outside_png)
        self._add_person("I_DET", handle)
        self.assertEqual(
            self._odt_images(
                "det_ancestor_report", {"pid": "I_DET", "incphotos": "True"}
            ),
            [],
        )

    @unittest.skipIf(shutil.which("dot") is None, "Graphviz not installed")
    def test_graph_reports_images_off(self):
        """The image options of the Graphviz reports are ignored."""
        handle = self._add_media(_png_bytes((10, 11, 12)), path=self.outside_png)
        self._add_person("I_GV", handle)
        self.assertFalse(
            self._dot_has_image("rel_graph", {"pid": "I_GV", "includeImages": "True"})
        )
        self.assertFalse(
            self._dot_has_image(
                "familylines_graph", {"gidlist": "I_GV", "incimages": "True"}
            )
        )

    def test_default_on_image_option_not_sent(self):
        """Images are off also if the client omits an option that defaults to on."""
        handle = self._add_media(_png_bytes((13, 14, 15)), path=self.outside_png)
        self._add_person("I_DEF", handle)
        # `images` not sent, so Gramps' default (on) would apply
        self.assertEqual(self._odt_images("indiv_complete", {"pid": "I_DEF"}), [])

    @unittest.skipIf(shutil.which("dot") is None, "Graphviz not installed")
    def test_graph_default_on_image_option_not_sent(self):
        """The family lines graph has no images also if `incimages` is omitted."""
        handle = self._add_media(_png_bytes((16, 17, 18)), path=self.outside_png)
        self._add_person("I_GVDEF", handle)
        self.assertFalse(
            self._dot_has_image("familylines_graph", {"gidlist": "I_GVDEF"})
        )

    def test_image_option_advertised_off(self):
        """The report profile shows the image option as off."""
        rv = self.client.get(f"{TEST_URL}indiv_complete", headers=self.headers)
        self.assertEqual(rv.status_code, 200)
        self.assertIs(rv.json["options_dict"]["images"], False)

    def test_css_option_rejected(self):
        """A CSS file path on the server cannot be chosen."""
        options = {"off": "html", "css": self.outside_png}
        rv = self.client.get(
            f"{TEST_URL}summary/file",
            query_string={"options": json.dumps(options)},
            headers=self.headers,
        )
        self.assertEqual(rv.status_code, 422)


class TestReportsGraphvizNoteInjection(unittest.TestCase):
    """A graph report's free-text note must not inject Graphviz statements.

    The note is written into the Graphviz file as a quoted label. Gramps
    escaped `"` but not `\`, so a value ending in a backslash could close
    the label early and have the rest read as graph code, e.g. a node that
    makes `dot` read a server file. A future_gramps patch escapes `\` too.
    """

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.name = "reportdotnote"
        cls.dbman = CLIDbManager(DbState())
        cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EMPTY_GRAMPS_AUTH_CONFIG}):
            cls.test_app = create_app(config_from_env=False, config={"TREE": cls.name})
        cls.test_app.config["TESTING"] = True
        cls.client = cls.test_app.test_client()
        with cls.test_app.app_context():
            user_db.create_all()
            add_user(name="editor", password="abc", role=ROLE_EDITOR)
            add_user(name="guest", password="abc", role=ROLE_GUEST)
        cls.guest = cls._token("guest")
        # an editor adds the center person; the guest only runs the report
        cls.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "gramps_id": "I0001",
                "primary_name": {"_class": "Name", "first_name": "A"},
            },
            headers=cls._token("editor"),
        )

    @classmethod
    def tearDownClass(cls):
        cls.dbman.remove_database(cls.name)

    @classmethod
    def _token(cls, user):
        rv = cls.client.post("/api/token/", json={"username": user, "password": "abc"})
        return {"Authorization": f"Bearer {rv.json['access_token']}"}

    @unittest.skipIf(shutil.which("dot") is None, "Graphviz not installed")
    def test_note_cannot_inject_graph_statements(self):
        """A backslash-quote note stays inside the label, injecting nothing."""
        # the note element ends with backslash+quote; without the fix the
        # naive escaping turns it into \\" which closes the label string
        note = "['x" + chr(92) + '"; ZZNOTE [shape=box]; //' + "']"
        options = {"off": "dot", "note": note, "pid": "I0001"}
        rv = self.client.get(
            f"{TEST_URL}rel_graph/file",
            query_string={"options": json.dumps(options)},
            headers=self.guest,
        )
        self.assertEqual(rv.status_code, 200)
        # let dot itself decide what is a node: an injected statement would
        # appear as a real node, an escaped one stays label text
        plain = subprocess.run(["dot", "-Tplain"], input=rv.data, capture_output=True)
        nodes = [
            line.split()[1]
            for line in plain.stdout.decode("utf-8", "replace").splitlines()
            if line.startswith("node ")
        ]
        self.assertNotIn("ZZNOTE", nodes)
