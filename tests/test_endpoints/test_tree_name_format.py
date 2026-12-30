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

"""Tests for the name format in the tree config."""

import os
import unittest
from unittest.mock import patch
from urllib.parse import quote

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState
from gramps.gen.display.name import NameDisplay
from gramps.gen.lib import EventRoleType, EventType, Name, NameOriginType

from gramps_webapi.api import name_format as name_format_module
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, set_tree_config, user_db
from gramps_webapi.auth.const import ROLE_EDITOR, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG

CONFIG_URL = "/api/trees/-/config"
PEOPLE_URL = "/api/people/?profile=self&sort=gramps_id"
# %m is the primary surname; %l would include the patronymic
TREE_FORMAT = "%m %f %y"


def _name(given: str, surname: str, patronymic: str, display_as: int = Name.DEF):
    surnames = [
        {"_class": "Surname", "surname": surname, "primary": True},
        {
            "_class": "Surname",
            "surname": patronymic,
            "primary": False,
            "origintype": {
                "_class": "NameOriginType",
                "value": NameOriginType.PATRONYMIC,
                "string": "",
            },
        },
    ]
    return {
        "_class": "Name",
        "first_name": given,
        "surname_list": surnames,
        "display_as": display_as,
    }


class TestTreeNameFormat(unittest.TestCase):
    """Test the tree's default name format."""

    @classmethod
    def setUpClass(cls):
        cls.dbman = CLIDbManager(DbState())
        cls.names = ["Test Name Format A", "Test Name Format B"]
        cls.trees = [
            os.path.basename(cls.dbman.create_new_db_cli(name, dbid="sqlite")[0])
            for name in cls.names
        ]
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_AUTH_CONFIG}):
            cls.app = create_app(
                config={"TESTING": True, "RATELIMIT_ENABLED": False},
                config_from_env=False,
            )
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            user_db.create_all()
            for i, tree in enumerate(cls.trees):
                add_user(name=f"owner{i}", password="123", role=ROLE_OWNER, tree=tree)
            add_user(name="editor", password="123", role=ROLE_EDITOR, tree=cls.trees[0])
        cls.owner, cls.other_owner, cls.editor = (
            cls._headers(name) for name in ("owner0", "owner1", "editor")
        )
        for headers in (cls.owner, cls.other_owner):
            cls._add_objects(headers)

    @classmethod
    def tearDownClass(cls):
        for name in cls.names:
            cls.dbman.remove_database(name)

    def setUp(self):
        with self.app.app_context():
            for tree in self.trees:
                set_tree_config(tree, {})

    @classmethod
    def _headers(cls, user: str) -> dict[str, str]:
        rv = cls.client.post("/api/token/", json={"username": user, "password": "123"})
        return {"Authorization": f"Bearer {rv.json['access_token']}"}

    @classmethod
    def _add_objects(cls, headers):
        """Add a couple with a marriage, and a person with an own name format."""
        objects = [
            {
                "_class": "Event",
                "handle": "marriage",
                "gramps_id": "E1",
                "type": {
                    "_class": "EventType",
                    "value": EventType.MARRIAGE,
                    "string": "",
                },
                "date": {
                    "_class": "Date",
                    "dateval": [5, 6, 1900, False],
                },
            },
            {
                "_class": "Person",
                "handle": "husband",
                "gramps_id": "I1",
                "gender": 1,
                "primary_name": _name("Ivan", "Petrov", "Sergeevich"),
                "family_list": ["family"],
            },
            {
                "_class": "Person",
                "handle": "wife",
                "gramps_id": "I2",
                "gender": 0,
                "primary_name": _name("Anna", "Orlova", "Pavlovna"),
                "family_list": ["family"],
            },
            {
                "_class": "Person",
                "handle": "own_format",
                "gramps_id": "I3",
                "gender": 1,
                "primary_name": _name("Oleg", "Popov", "Ilyich", Name.FN),
            },
            {
                "_class": "Family",
                "handle": "family",
                "gramps_id": "F1",
                "father_handle": "husband",
                "mother_handle": "wife",
                "event_ref_list": [
                    {
                        "_class": "EventRef",
                        "ref": "marriage",
                        "role": {
                            "_class": "EventRoleType",
                            "value": EventRoleType.FAMILY,
                            "string": "",
                        },
                    }
                ],
            },
        ]
        rv = cls.client.post("/api/objects/", json=objects, headers=headers)
        assert rv.status_code == 201, rv.json

    def _set_format(self, name_format, headers=None):
        rv = self.client.put(
            CONFIG_URL,
            json={"name_format": name_format},
            headers=headers or self.owner,
        )
        self.assertEqual(rv.status_code, 200)

    def _get(self, url, headers=None):
        rv = self.client.get(url, headers=headers or self.owner)
        self.assertEqual(rv.status_code, 200, rv.data)
        return rv

    def _display_names(self, url=PEOPLE_URL, headers=None):
        rv = self._get(url, headers)
        return [person["profile"]["name_display"] for person in rv.json]

    def test_config_validation(self):
        """Invalid formats are rejected and leave the config unchanged."""
        self._set_format(TREE_FORMAT)
        for value in ["%l '%f'", "%z", 1, ["%f"]]:
            rv = self.client.put(
                CONFIG_URL, json={"name_format": value}, headers=self.owner
            )
            self.assertEqual(rv.status_code, 422, value)
        self.assertEqual(self._get(CONFIG_URL).json, {"name_format": TREE_FORMAT})

    def test_config_permission(self):
        """Editors can read the format, but not change it."""
        self._set_format(TREE_FORMAT)
        rv = self.client.put(
            CONFIG_URL, json={"name_format": "%f"}, headers=self.editor
        )
        self.assertEqual(rv.status_code, 403)
        rv = self._get(CONFIG_URL, self.editor)
        self.assertEqual(rv.json["name_format"], TREE_FORMAT)

    def test_precedence(self):
        """The parameter wins over display_as, which wins over the tree format."""
        self._set_format(TREE_FORMAT)
        self.assertEqual(
            self._display_names(),
            ["Petrov Ivan Sergeevich", "Orlova Anna Pavlovna", "Oleg"],
        )
        self.assertEqual(
            self._display_names(f"{PEOPLE_URL}&name_format={quote('%f/%m')}"),
            ["Ivan/Petrov", "Anna/Orlova", "Oleg/Popov"],
        )

    def test_unset(self):
        """An empty or null format gives the same names as no format."""
        default = self._display_names()
        self._set_format(TREE_FORMAT)
        self.assertNotEqual(self._display_names(), default)
        for value in ["", None]:
            self._set_format(value)
            self.assertEqual(self._display_names(), default)

    def test_invalid_stored_format_is_ignored(self):
        """A stored format that bypassed the validation is never compiled."""
        default = self._display_names()
        for value in ["%f' + '%l", 1, True, ["%f"], {"a": "%f"}]:
            with self.subTest(value=value):
                with self.app.app_context():
                    set_tree_config(self.trees[0], {"name_format": value})
                self.assertEqual(self._display_names(), default)

    def test_trees_are_independent(self):
        """Each tree uses its own format."""
        self._set_format(TREE_FORMAT)
        self._set_format("%f %y %m", self.other_owner)
        self.assertEqual(self._display_names()[0], "Petrov Ivan Sergeevich")
        self.assertEqual(
            self._display_names(headers=self.other_owner)[0],
            "Ivan Sergeevich Petrov",
        )

    def test_family_event_and_timeline(self):
        """Profiles, family titles and event participants use the format."""
        self._set_format(TREE_FORMAT)
        couple = "Petrov Ivan Sergeevich and Orlova Anna Pavlovna"
        family = self._get("/api/families/family?profile=all").json["profile"]
        self.assertEqual(family["father"]["name_display"], "Petrov Ivan Sergeevich")
        event = self._get("/api/events/marriage?profile=all").json["profile"]
        self.assertIn(couple, event["summary"])
        timeline = self._get("/api/families/family/timeline").json
        names = [item.get("person", {}).get("name_display") for item in timeline]
        self.assertIn("Petrov Ivan Sergeevich", names)

    def test_etag(self):
        """Changing the format changes the ETag, so clients get new names."""
        etag = self._get(PEOPLE_URL).headers["ETag"]
        self.assertEqual(self._get(PEOPLE_URL).headers["ETag"], etag)
        self._set_format(TREE_FORMAT)
        self.assertNotEqual(self._get(PEOPLE_URL).headers["ETag"], etag)

    def test_calendar_feed(self):
        """The calendar uses the format of the tree its token belongs to."""
        rv = self.client.post(
            "/api/users/-/access-tokens/anniversaries_ics/", headers=self.owner
        )
        url = (
            f"/api/anniversaries.ics?token={rv.json['token']}"
            "&event_types=Marriage&living_only=false"
        )
        etag = self._get(url).headers["ETag"]
        self._set_format(TREE_FORMAT)
        rv = self.client.get(url, headers={"If-None-Match": etag})
        self.assertEqual(rv.status_code, 200)
        text = rv.data.decode().replace("\r\n ", "")
        self.assertIn("Petrov Ivan Sergeevich and Orlova Anna Pavlovna", text)

    def test_displayer_and_setting_are_reused(self):
        """A request reads the setting once, and a warm one builds no displayer."""
        self._set_format(TREE_FORMAT)
        self._get(PEOPLE_URL)
        with (
            patch.object(
                name_format_module, "NameDisplay", wraps=NameDisplay
            ) as displayer,
            patch.object(
                name_format_module,
                "get_tree_config_name_format",
                wraps=name_format_module.get_tree_config_name_format,
            ) as read_setting,
        ):
            # a different query, so the response is not cached
            names = self._display_names("/api/people/?profile=all&sort=gramps_id")
        self.assertEqual(names[0], "Petrov Ivan Sergeevich")
        displayer.assert_not_called()
        read_setting.assert_called_once()
