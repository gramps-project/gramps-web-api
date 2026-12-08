#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      David Straub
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

"""Test the command line interface."""

import os
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.__main__ import cli
from gramps_webapi.app import create_app
from gramps_webapi.auth import User, authorized, get_user_details, user_db
from gramps_webapi.const import ENV_CONFIG_FILE
from gramps_webapi.dbmanager import WebDbManager


class TestCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # the CLI sets the config file environment variable, so restore the
        # environment afterwards for the tests that follow in this process
        cls.environ = patch.dict("os.environ")
        cls.environ.start()
        cls.name = "Test Web API CLI"
        cls.dbman = CLIDbManager(DbState())
        _, _name = cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        cls.config_file = tempfile.NamedTemporaryFile(delete=False)
        cls.user_db = tempfile.NamedTemporaryFile(delete=False)
        config = f"""TREE="Test Web API CLI"
SECRET_KEY="C2eAhXGrXVe-iljXTjnp4paeRT-m68pq"
USER_DB_URI="sqlite:///{cls.user_db.name}"
"""
        with open(cls.config_file.name, "w") as f:
            f.write(config)
        with patch.dict("os.environ", {ENV_CONFIG_FILE: cls.config_file.name}):
            cls.app = create_app(config_from_env=False)
        cls.app.config["TESTING"] = True
        cls.client = cls.app.test_client()
        cls.runner = CliRunner()

    @classmethod
    def tearDownClass(cls):
        cls.dbman.remove_database(cls.name)
        os.remove(cls.config_file.name)
        os.remove(cls.user_db.name)
        cls.environ.stop()

    def test_add_user_no_pw(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "userName0"]
        )
        assert result.exception

    def test_add_user_minimal(self):
        result = self.runner.invoke(
            cli,
            ["--config", self.config_file.name, "user", "add", "userName1", "pw1"],
        )
        assert result.exit_code == 0
        with self.app.app_context():
            details = get_user_details("userName1")
        assert details == {
            "name": "userName1",
            "role": 0,
            "email": None,
            "full_name": "",
            "tree": None,
            "person_handle": None,
        }
        assert details.get("fullname") is None

    def test_add_user_details(self):
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "user",
                "add",
                "userName2",
                "pw2",
                "--fullname",
                "FullName2",
                "--email",
                "Email2",
                "--tree",
                "Tree2",
                "--role",
                "1",
            ],
        )
        assert result.exit_code == 0
        with self.app.app_context():
            details = get_user_details("userName2")
        assert details == {
            "name": "userName2",
            "full_name": "FullName2",
            "email": "Email2",
            "tree": "Tree2",
            "role": 1,
            "person_handle": None,
        }

    def test_add_delete_user(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "user", "123"]
        )
        assert result.exit_code == 0
        with self.app.app_context():
            assert get_user_details("user")
        # try adding again
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "user", "123"]
        )
        assert result.exception
        result = self.runner.invoke(
            cli,
            ["--config", self.config_file.name, "user", "delete", "user"],
        )
        assert result.exit_code == 0
        with self.app.app_context():
            assert not get_user_details("user")
        # try deleting again
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "delete", "user"]
        )
        assert result.exception

    def _token_version(self, name):
        with self.app.app_context():
            user = user_db.session.query(User).filter_by(name=name).one()
            return user.token_version or 0

    def test_set_password_prompted(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "pwUser1", "old"]
        )
        assert result.exit_code == 0
        version = self._token_version("pwUser1")
        # prompted twice with hidden input, so the password stays out of history
        result = self.runner.invoke(
            cli,
            ["--config", self.config_file.name, "user", "set-password", "pwUser1"],
            input="new\nnew\n",
        )
        assert result.exit_code == 0, result.output
        assert "new" not in result.output
        with self.app.app_context():
            assert authorized("pwUser1", "new")
            assert not authorized("pwUser1", "old")
        # existing sessions end, as with any other password change
        assert self._token_version("pwUser1") == version + 1

    def test_set_password_prompt_mismatch(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "pwUser2", "old"]
        )
        assert result.exit_code == 0
        result = self.runner.invoke(
            cli,
            ["--config", self.config_file.name, "user", "set-password", "pwUser2"],
            input="new\nother\n",
        )
        # click asks again after a mismatch; with no more input it aborts
        assert result.exit_code != 0
        with self.app.app_context():
            assert authorized("pwUser2", "old")

    def test_set_password_option(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "pwUser3", "old"]
        )
        assert result.exit_code == 0
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "user",
                "set-password",
                "pwUser3",
                "--password",
                "new",
            ],
        )
        assert result.exit_code == 0, result.output
        with self.app.app_context():
            assert authorized("pwUser3", "new")

    def test_set_password_empty(self):
        result = self.runner.invoke(
            cli, ["--config", self.config_file.name, "user", "add", "pwUser4", "old"]
        )
        assert result.exit_code == 0
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "user",
                "set-password",
                "pwUser4",
                "--password",
                "",
            ],
        )
        assert result.exit_code != 0
        with self.app.app_context():
            assert authorized("pwUser4", "old")

    def test_set_password_unknown_user(self):
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "user",
                "set-password",
                "noSuchUser",
                "--password",
                "new",
            ],
        )
        assert result.exit_code != 0
        assert "does not exist" in result.output

    def test_search_reindex_incremental(self):
        tree = WebDbManager(name=self.name).dirname
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "search",
                "--tree",
                tree,
                "index-incremental",
            ],
        )
        assert result.exit_code == 0
        # The log messages go to the logger, not stdout, so we can't check for them in result.output
        # But we can ensure there's no error output and the command succeeded
        assert "Error" not in result.output
        assert "Exception" not in result.output

    def test_search_reindex_full(self):
        tree = WebDbManager(name=self.name).dirname
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "search",
                "--tree",
                tree,
                "index-full",
            ],
        )
        assert result.exit_code == 0
        # The log messages go to the logger, not stdout, so we can't check for them in result.output
        # But we can ensure there's no error output and the command succeeded
        assert "Error" not in result.output
        assert "Exception" not in result.output

    def test_search_reindex_incremental_notree(self):
        tree = WebDbManager(name=self.name).dirname
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "search",
                "index-incremental",
            ],
        )
        assert result.exit_code == 0
        # The log messages go to the logger, not stdout, so we can't check for them in result.output
        # But we can ensure there's no error output and the command succeeded
        assert "Error" not in result.output
        assert "Exception" not in result.output

    def test_search_reindex_full_notree(self):
        tree = WebDbManager(name=self.name).dirname
        result = self.runner.invoke(
            cli,
            [
                "--config",
                self.config_file.name,
                "search",
                "index-full",
            ],
        )
        assert result.exit_code == 0
        # The log messages go to the logger, not stdout, so we can't check for them in result.output
        # But we can ensure there's no error output and the command succeeded
        assert "Error" not in result.output
        assert "Exception" not in result.output

    def test_search_reindex_with_broken_progress_callback(self):
        """Test that would catch the original bug where progress_callback_count was undefined."""
        tree = WebDbManager(name=self.name).dirname

        # Temporarily break the progress callback by patching it to raise an error
        with patch(
            "gramps_webapi.__main__.progress_callback_count_factory"
        ) as mock_factory:
            mock_factory.side_effect = NameError(
                "name 'progress_callback_count' is not defined"
            )

            result = self.runner.invoke(
                cli,
                [
                    "--config",
                    self.config_file.name,
                    "search",
                    "--tree",
                    tree,
                    "index-full",
                ],
            )
            # With the improved error handling, this should now fail with a non-zero exit code
            assert result.exit_code != 0
            assert "Indexing failed" in result.output
