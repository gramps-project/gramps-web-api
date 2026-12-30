#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      Gramps Web contributors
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

"""Tests for the MCP endpoint."""

import re
import unittest

from gramps_webapi.auth.const import ROLE_MEMBER, ROLE_OWNER

from . import get_test_client
from .util import fetch_header

URL = "/api/mcp"


class TestMcp(unittest.TestCase):
    """Test the MCP endpoint against the empty tree."""

    @classmethod
    def setUpClass(cls):
        cls.client = get_test_client()
        header = fetch_header(cls.client, empty_db=True)
        rv = cls.client.post(
            "/api/notes/",
            json={
                "_class": "Note",
                "gramps_id": "NMCP1",
                "text": {"_class": "StyledText", "string": "The sea is green."},
            },
            headers=header,
        )
        assert rv.status_code == 201

    def _send(self, method, params=None, role=ROLE_OWNER, message_id=1):
        message = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            message["params"] = params
        header = fetch_header(self.client, role=role, empty_db=True)
        rv = self.client.post(URL, json=message, headers=header)
        assert rv.status_code == 200, rv.json
        assert rv.json["id"] == message_id
        return rv.json

    def _call(self, name, arguments, role=ROLE_OWNER):
        result = self._send(
            "tools/call", {"name": name, "arguments": arguments}, role=role
        )["result"]
        (content,) = result["content"]
        return content["text"], result["isError"]

    def test_requires_token(self):
        rv = self.client.post(URL, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert rv.status_code == 401

    def test_initialize(self):
        result = self._send(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )["result"]
        assert result["protocolVersion"] == "2025-06-18"
        assert "tools" in result["capabilities"]
        assert "propose_change" in result["instructions"]
        # an unknown version gets the newest one
        result = self._send("initialize", {"protocolVersion": "1999-01-01"})["result"]
        assert result["protocolVersion"] == "2025-11-25"

    def test_notification(self):
        header = fetch_header(self.client, empty_db=True)
        rv = self.client.post(
            URL,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=header,
        )
        assert rv.status_code == 202

    def test_errors(self):
        assert self._send("ping")["result"] == {}
        assert self._send("resources/list")["error"]["code"] == -32601
        error = self._send("tools/call", {"name": "apply_changes", "arguments": {}})
        assert error["error"]["code"] == -32602

    def test_tools_by_role(self):
        tools = {
            tool["name"]: tool for tool in self._send("tools/list")["result"]["tools"]
        }
        assert {"get_person", "filter_people", "propose_changes", "get_proposal"} <= (
            set(tools)
        )
        assert "proposal_id" in tools["propose_change"]["inputSchema"]["properties"]
        assert tools["get_person"]["annotations"]["readOnlyHint"] is True
        member_tools = {
            tool["name"]
            for tool in self._send("tools/list", role=ROLE_MEMBER)["result"]["tools"]
        }
        assert "get_person" in member_tools
        assert not {"propose_change", "propose_changes", "get_proposal"} & member_tools
        error = self._send(
            "tools/call",
            {"name": "propose_delete", "arguments": {}},
            role=ROLE_MEMBER,
        )
        assert error["error"]["code"] == -32602

    def test_read_tool(self):
        text, is_error = self._call("get_note", {"gramps_id": "NMCP1"})
        assert not is_error
        assert "The sea is green." in text
        text, is_error = self._call("get_note", {"gramps_ide": "NMCP1"})
        assert is_error
        assert text.startswith("Invalid arguments")

    def test_proposal_across_calls(self):
        """A proposal is kept between calls, and only written once applied."""
        header = fetch_header(self.client, empty_db=True)
        num_people = len(self.client.get("/api/people/", headers=header).json)
        text, is_error = self._call(
            "propose_changes",
            {
                "changes": [
                    {
                        "op": "change",
                        "data": {"object_type": "person", "given_name": "Mona"},
                    },
                    {
                        "op": "change",
                        "data": {"object_type": "family", "children": ["#1"]},
                    },
                ]
            },
        )
        assert not is_error, text
        person_id = re.search(r"1\. add person (\S+)", text).group(1)
        proposal_id = re.search(r"Proposal ID: ([^.\s]+)\.", text).group(1)
        # a later call adds to the proposal, using the new Gramps ID
        text, is_error = self._call(
            "propose_change",
            {
                "gramps_id": person_id,
                "data": {"object_type": "person", "surname": "Lisa"},
                "proposal_id": proposal_id,
            },
        )
        assert not is_error, text
        assert f"Proposal ID: {proposal_id}." in text
        # a change that fails leaves the proposal as it was
        text, is_error = self._call(
            "propose_delete",
            {"object_type": "note", "gramps_id": "N9999", "proposal_id": proposal_id},
        )
        assert is_error
        assert text.startswith("Nothing was proposed")
        text, is_error = self._call("get_proposal", {"proposal_id": proposal_id})
        assert not is_error
        assert "1. Add person" in text
        assert f'"children": ["{person_id}"]' in text
        assert f"3. Change person {person_id}" in text
        assert "4." not in text
        # nothing was written yet
        people = self.client.get("/api/people/", headers=header).json
        assert len(people) == num_people
        # the user applies the proposal, as for a chat proposal
        rv = self.client.get(f"/api/mcp/proposals/{proposal_id}", headers=header)
        assert rv.status_code == 200
        assert len(rv.json["summary"]) == 3
        rv = self.client.post(
            "/api/transactions/", json=rv.json["transaction"], headers=header
        )
        assert rv.status_code == 200, rv.json
        rv = self.client.get(f"/api/people/?gramps_id={person_id}", headers=header)
        (person,) = rv.json
        assert person["primary_name"]["first_name"] == "Mona"
        assert person["primary_name"]["surname_list"][0]["surname"] == "Lisa"
        assert len(person["parent_family_list"]) == 1

    def test_unknown_proposal(self):
        text, is_error = self._call(
            "propose_delete",
            {"object_type": "note", "gramps_id": "NMCP1", "proposal_id": "nope"},
        )
        assert is_error
        assert "There is no proposal 'nope'" in text
        header = fetch_header(self.client, empty_db=True)
        rv = self.client.get("/api/mcp/proposals/nope", headers=header)
        assert rv.status_code == 404
        header = fetch_header(self.client, role=ROLE_MEMBER, empty_db=True)
        rv = self.client.get("/api/mcp/proposals/nope", headers=header)
        assert rv.status_code == 403
