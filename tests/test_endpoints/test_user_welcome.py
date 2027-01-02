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

"""Tests for welcome e-mails with POST /users/<name>/welcome/."""

import os
import re
import unittest
from unittest.mock import patch

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_ADMIN, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG

from ..test_i18n import german_catalog_only
from . import BASE_URL


class TestUserWelcome(unittest.TestCase):
    """Owners and admins send new users a link to choose their password."""

    def setUp(self):
        self.name = "Test Web API user welcome"
        self.dbman = CLIDbManager(DbState())
        dbpath, _name = self.dbman.create_new_db_cli(self.name, dbid="sqlite")
        self.tree = os.path.basename(dbpath)
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_AUTH_CONFIG}):
            self.app = create_app(
                config={"TESTING": True, "RATELIMIT_ENABLED": False},
                config_from_env=False,
            )
        self.client = self.app.test_client()
        with self.app.app_context():
            user_db.create_all()
            add_user(
                name="admin",
                password="a",
                email="admin@example.com",
                role=ROLE_ADMIN,
                tree=self.tree,
            )
            add_user(
                name="owner",
                password="o",
                fullname="Olga Owner",
                role=ROLE_OWNER,
                tree=self.tree,
            )
            add_user(name="member", password="m", role=ROLE_MEMBER, tree=self.tree)
            # created by an owner, without a password of their own
            add_user(
                name="newbie",
                password="random",
                email="newbie@example.com",
                role=ROLE_MEMBER,
                tree=self.tree,
            )
            add_user(
                name="elsewhere",
                password="e",
                email="elsewhere@example.com",
                role=ROLE_MEMBER,
                tree="other-tree",
            )
        self.ctx = self.app.test_request_context()
        self.ctx.push()
        # e-mails are captured rather than sent
        self.send_email = patch("gramps_webapi.api.tasks.send_email").start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        self.ctx.pop()
        self.dbman.remove_database(self.name)

    def _login(self, name, password):
        return self.client.post(
            BASE_URL + "/token/", json={"username": name, "password": password}
        )

    def _welcome(self, as_user, user_name, locale=None):
        rv = self._login(*as_user)
        self.assertEqual(rv.status_code, 200)
        return self.client.post(
            BASE_URL + f"/users/{user_name}/welcome/",
            headers={"Authorization": f"Bearer {rv.json['access_token']}"},
            query_string={"locale": locale} if locale else None,
        )

    def _link(self):
        """Return the link from the last e-mail sent."""
        body = self.send_email.call_args.kwargs["body"]
        return re.search(r"http\S+jwt=\S+", body).group(0)

    def _page(self, link):
        return self.client.get(link.split("localhost", 1)[1])

    def _set_password(self, link, password="chosen"):
        token = link.split("jwt=", 1)[1]
        return self.client.post(
            BASE_URL + "/users/-/password/reset/",
            headers={"Authorization": f"Bearer {token}"},
            json={"new_password": password},
        )

    def test_welcome_and_choose_password(self):
        rv = self._welcome(("owner", "o"), "newbie")
        self.assertEqual(rv.status_code, 201)
        self.send_email.assert_called_once()
        kwargs = self.send_email.call_args.kwargs
        self.assertEqual(kwargs["to"], ["newbie@example.com"])
        self.assertIn("Olga Owner", kwargs["body"])
        self.assertIn("newbie", kwargs["body"])
        self.assertIn("7 days", kwargs["body"])
        link = self._link()
        # the existing reset password page, worded for a new user
        self.assertIn("/api/users/-/password/reset/?jwt=", link)
        rv = self._page(link)
        self.assertEqual(rv.status_code, 200)
        self.assertIn(b"Set your password", rv.data)
        self.assertNotIn(b"Reset password", rv.data)
        self.assertIn(b'<a href="http://localhost/">Log in</a>', rv.data)
        self.assertEqual(self._set_password(link).status_code, 201)
        self.assertEqual(self._login("newbie", "chosen").status_code, 200)
        # the link works only once
        self.assertEqual(self._set_password(link, "again").status_code, 409)

    def test_sending_again_works(self):
        self._welcome(("owner", "o"), "newbie")
        first = self._link()
        self.assertEqual(self._welcome(("owner", "o"), "newbie").status_code, 201)
        second = self._link()
        self.assertNotEqual(first, second)
        self.assertEqual(self._set_password(second).status_code, 201)

    def test_link_expires(self):
        self.app.config["WELCOME_LINK_EXPIRY_DAYS"] = -1
        self._welcome(("owner", "o"), "newbie")
        self.assertEqual(self._set_password(self._link()).status_code, 401)
        # opening it shows a page rather than a JSON error
        rv = self._page(self._link())
        self.assertEqual(rv.status_code, 401)
        self.assertEqual(rv.mimetype, "text/html")
        self.assertIn(b"This link has expired", rv.data)

    def test_broken_and_used_links_show_a_page(self):
        rv = self.client.get(BASE_URL + "/users/-/password/reset/?jwt=garbage")
        self.assertEqual(rv.status_code, 422)
        self.assertEqual(rv.mimetype, "text/html")
        self.assertIn(b"This link is not valid", rv.data)
        self._welcome(("owner", "o"), "newbie")
        link = self._link()
        self._set_password(link)
        rv = self._page(link)
        self.assertEqual(rv.status_code, 409)
        self.assertIn(b"This link has already been used", rv.data)

    def test_login_link_goes_to_frontend(self):
        self.app.config["FRONTEND_URL"] = "https://family.example.com"
        self._welcome(("owner", "o"), "newbie")
        rv = self._page(self._link())
        self.assertIn(b'<a href="https://family.example.com">Log in</a>', rv.data)

    def test_ordinary_reset_page_is_unchanged_but_links_to_login(self):
        self.client.post(BASE_URL + "/users/newbie/password/reset/trigger/")
        rv = self._page(self._link())
        self.assertIn(b"Reset password", rv.data)
        self.assertNotIn(b"Set your password", rv.data)
        self.assertIn(b"Log in</a>", rv.data)

    def test_app_name(self):
        self.app.config["APP_NAME"] = "Smith & Sons"
        self._welcome(("owner", "o"), "newbie")
        sent = self.send_email.call_args.kwargs
        self.assertEqual(sent["subject"], "Welcome to Smith & Sons")
        self.assertIn("created an account for you on Smith & Sons.", sent["body"])
        self.assertIn("on Smith &amp; Sons.", sent["body_html"])
        for text in sent.values():
            self.assertNotIn("Gramps Web", text)

    def test_locale(self):
        with german_catalog_only():
            self.assertEqual(
                self._welcome(("owner", "o"), "newbie", locale="de").status_code, 201
            )
            self.assertEqual(
                self.send_email.call_args.kwargs["subject"], "Willkommen bei Gramps Web"
            )
            # the page the link opens is in the language of the e-mail
            rv = self._page(self._link())
            self.assertIn("<h1>Lege dein Passwort fest</h1>", rv.get_data(as_text=True))
            # even once the link has expired
            self.app.config["WELCOME_LINK_EXPIRY_DAYS"] = -1
            self._welcome(("owner", "o"), "newbie", locale="de")
            rv = self._page(self._link())
            self.assertEqual(rv.status_code, 401)
            self.assertIn("Dieser Link ist abgelaufen", rv.get_data(as_text=True))

    def test_one_day(self):
        self.app.config["WELCOME_LINK_EXPIRY_DAYS"] = 1
        self._welcome(("owner", "o"), "newbie")
        self.assertIn("valid for 1 day.", self.send_email.call_args.kwargs["body"])

    def test_permissions(self):
        # members can't send welcome e-mails
        self.assertEqual(self._welcome(("member", "m"), "newbie").status_code, 403)
        # owners can't for users of other trees, or for higher roles
        self.assertEqual(self._welcome(("owner", "o"), "elsewhere").status_code, 403)
        self.assertEqual(self._welcome(("owner", "o"), "admin").status_code, 403)
        self.send_email.assert_not_called()
        # admins can
        self.assertEqual(self._welcome(("admin", "a"), "elsewhere").status_code, 201)

    def test_invalid_users(self):
        self.assertEqual(self._welcome(("owner", "o"), "nobody").status_code, 404)
        # no e-mail address to send to
        self.assertEqual(self._welcome(("owner", "o"), "member").status_code, 422)
