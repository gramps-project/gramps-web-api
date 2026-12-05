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

"""Tests for users without a tree in a single-tree deployment."""

import os
import unittest
from unittest.mock import patch

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState
from werkzeug.exceptions import HTTPException

from gramps_webapi.api.cache import get_user_dict
from gramps_webapi.api.resources.oidc import _validate_tree_id
from gramps_webapi.api.util import get_tree_id_or_none
from gramps_webapi.app import create_app
from gramps_webapi.auth import (
    add_user,
    get_all_user_details,
    get_guid,
    get_number_users,
    get_owner_emails,
    get_user_details,
    user_db,
)
from gramps_webapi.auth.const import ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import (
    ENV_CONFIG_FILE,
    TEST_AUTH_CONFIG,
    TEST_EMPTY_GRAMPS_AUTH_CONFIG,
)
from gramps_webapi.single_tree import (  # pylint: disable=protected-access
    _EXTENSION_KEY,
    get_single_tree_id,
    resolve_tree_argument,
    treeless_users_belong_to,
)

BASE_URL = "/api"
TREE_NAME = "Test Web API Single Tree"


def _create_app(config_file, config=None):
    with patch.dict("os.environ", {ENV_CONFIG_FILE: config_file}):
        return create_app(config_from_env=False, config=config or {})


class TestSingleTree(unittest.TestCase):
    """A single-tree deployment configured by tree name."""

    def setUp(self):
        self.dbman = CLIDbManager(DbState())
        dbpath, _name = self.dbman.create_new_db_cli(TREE_NAME, dbid="sqlite")
        self.tree = os.path.basename(dbpath)
        self.app = _create_app(TEST_EMPTY_GRAMPS_AUTH_CONFIG, {"TREE": TREE_NAME})
        self.ctx = self.app.app_context()
        self.ctx.push()
        user_db.create_all()
        # "" and NULL both mean "no tree"
        add_user(
            name="null_owner",
            password="123",
            email="null@example.com",
            role=ROLE_OWNER,
            tree=None,
        )
        add_user(
            name="empty_owner",
            password="123",
            email="empty@example.com",
            role=ROLE_OWNER,
            tree="",
        )
        add_user(name="member", password="123", role=ROLE_MEMBER, tree=self.tree)
        # stored tree that is not the configured one, e.g. left over from
        # before the configuration was pointed at another tree
        add_user(name="elsewhere", password="123", role=ROLE_OWNER, tree="other")

    def tearDown(self):
        user_db.session.remove()  # pylint: disable=no-member
        self.ctx.pop()
        self.dbman.remove_database(TREE_NAME)

    def test_tree_id_resolved_at_startup(self):
        self.assertEqual(get_single_tree_id(), self.tree)

    def test_treeless_users_belong_to_configured_tree(self):
        self.assertTrue(treeless_users_belong_to(self.tree))
        self.assertFalse(treeless_users_belong_to("other"))
        self.assertFalse(treeless_users_belong_to(None))
        self.assertFalse(treeless_users_belong_to(""))

    def test_treeless_user_gets_configured_tree_id(self):
        for name in ["null_owner", "empty_owner"]:
            self.assertEqual(get_tree_id_or_none(get_guid(name)), self.tree)
        self.assertEqual(get_tree_id_or_none(get_guid("elsewhere")), "other")

    def test_user_list_includes_treeless_users(self):
        names = {user["name"] for user in get_all_user_details(tree=self.tree)}
        self.assertEqual(names, {"null_owner", "empty_owner", "member"})

    def test_other_tree_excludes_treeless_users(self):
        names = {user["name"] for user in get_all_user_details(tree="other")}
        self.assertEqual(names, {"elsewhere"})

    def test_number_users_includes_treeless_users(self):
        self.assertEqual(get_number_users(tree=self.tree), 3)
        self.assertEqual(get_number_users(tree=self.tree, roles=[ROLE_OWNER]), 2)
        self.assertEqual(get_number_users(tree="other"), 1)

    def test_owner_emails_include_treeless_owners(self):
        self.assertEqual(
            set(get_owner_emails(tree=self.tree)),
            {"null@example.com", "empty@example.com"},
        )

    def test_user_dict_cache_depends_on_single_tree(self):
        """A mapping cached before a configuration change is not reused."""
        null_owner = str(get_guid("null_owner"))
        with (
            self.app.test_request_context(),
            patch("gramps_webapi.api.cache.get_tree_from_jwt", return_value=self.tree),
        ):
            # as if cached by the same server in a multi-tree setup
            with patch.dict(self.app.extensions, {_EXTENSION_KEY: None}):
                self.assertNotIn(null_owner, get_user_dict())
            self.assertIn(null_owner, get_user_dict())

    def test_tree_column_is_not_filled(self):
        self.assertIsNone(get_user_details("null_owner")["tree"])
        self.assertEqual(get_user_details("empty_owner")["tree"], "")


class TestSingleTreeById(unittest.TestCase):
    """A single-tree deployment configured by tree ID."""

    def setUp(self):
        self.dbman = CLIDbManager(DbState())
        dbpath, _name = self.dbman.create_new_db_cli(TREE_NAME, dbid="sqlite")
        self.tree = os.path.basename(dbpath)

    def tearDown(self):
        self.dbman.remove_database(TREE_NAME)

    def test_tree_id_resolved_at_startup(self):
        app = _create_app(
            TEST_EMPTY_GRAMPS_AUTH_CONFIG,
            # the name is ignored when TREE_ID is set
            {"TREE": "Some other name", "TREE_ID": self.tree},
        )
        with app.app_context():
            self.assertEqual(get_single_tree_id(), self.tree)


class TestMultiTree(unittest.TestCase):
    """In a multi-tree deployment, users without a tree belong to no tree."""

    def test_no_single_tree(self):
        app = _create_app(TEST_AUTH_CONFIG)
        with app.app_context():
            self.assertIsNone(get_single_tree_id())
            self.assertFalse(treeless_users_belong_to("any"))


class TestSingleTreeTreeArgument(unittest.TestCase):
    """Endpoints taking a `tree` argument in a single-tree deployment.

    Earlier versions compared the argument with TREE, the tree's name, and then
    checked that a tree with that ID exists, so no value could pass both.
    """

    def setUp(self):
        self.dbman = CLIDbManager(DbState())
        dbpath, _name = self.dbman.create_new_db_cli(TREE_NAME, dbid="sqlite")
        self.tree = os.path.basename(dbpath)
        self.app = _create_app(
            TEST_EMPTY_GRAMPS_AUTH_CONFIG,
            {"TREE": TREE_NAME, "TESTING": True, "RATELIMIT_ENABLED": False},
        )
        self.client = self.app.test_client()
        self.ctx = self.app.test_request_context()
        self.ctx.push()
        user_db.create_all()

    def tearDown(self):
        user_db.session.remove()  # pylint: disable=no-member
        self.ctx.pop()
        self.dbman.remove_database(TREE_NAME)

    def _create_owner(self, tree):
        rv = self.client.post(f"{BASE_URL}/token/create_owner/", json={"tree": tree})
        self.assertEqual(rv.status_code, 201)
        return self.client.post(
            f"{BASE_URL}/users/owner/create_owner/",
            headers={"Authorization": f"Bearer {rv.json['access_token']}"},
            json={
                "password": "123",
                "email": "owner@example.com",
                "full_name": "Owner",
                "tree": tree,
            },
        )

    def _register(self, tree):
        with patch("gramps_webapi.api.util.smtplib.SMTP_SSL"):
            return self.client.post(
                f"{BASE_URL}/users/new_user/register/",
                json={
                    "email": "new@example.com",
                    "full_name": "New User",
                    "password": "123",
                    "tree": tree,
                },
            )

    def test_resolve_tree_argument(self):
        self.assertEqual(resolve_tree_argument(self.tree), self.tree)
        self.assertEqual(resolve_tree_argument(TREE_NAME), self.tree)
        with self.assertRaises(ValueError):
            resolve_tree_argument("other")

    def test_create_owner_by_tree_id(self):
        self.assertEqual(self._create_owner(self.tree).status_code, 201)
        details = get_user_details("owner")
        self.assertEqual(details["role"], ROLE_OWNER)
        self.assertEqual(details["tree"], self.tree)

    def test_create_owner_by_tree_name(self):
        self.assertEqual(self._create_owner(TREE_NAME).status_code, 201)
        # the token carries the tree ID, so that is what gets stored
        self.assertEqual(get_user_details("owner")["tree"], self.tree)

    def test_create_owner_token_for_other_tree(self):
        rv = self.client.post(f"{BASE_URL}/token/create_owner/", json={"tree": "other"})
        self.assertEqual(rv.status_code, 403)

    def test_register(self):
        add_user(name="owner", password="123", role=ROLE_OWNER, tree=None)
        for tree in [self.tree, TREE_NAME]:
            rv = self.client.get(
                f"{BASE_URL}/register/config/", query_string={"tree": tree}
            )
            self.assertTrue(rv.json["enabled"])
        self.assertEqual(self._register(self.tree).status_code, 201)
        # like a registration without the argument, the user has no tree
        self.assertIsNone(get_user_details("new_user")["tree"])
        self.assertEqual(get_tree_id_or_none(get_guid("new_user")), self.tree)

    def test_register_by_tree_name(self):
        add_user(name="owner", password="123", role=ROLE_OWNER, tree=None)
        self.assertEqual(self._register(TREE_NAME).status_code, 201)

    def test_register_for_other_tree(self):
        add_user(name="owner", password="123", role=ROLE_OWNER, tree=None)
        rv = self.client.get(
            f"{BASE_URL}/register/config/", query_string={"tree": "other"}
        )
        self.assertFalse(rv.json["enabled"])
        self.assertEqual(self._register("other").status_code, 405)

    def test_oidc_tree(self):
        for tree in [self.tree, TREE_NAME]:
            self.assertIsNone(_validate_tree_id(tree))
        with self.assertRaises(HTTPException):
            _validate_tree_id("other")
