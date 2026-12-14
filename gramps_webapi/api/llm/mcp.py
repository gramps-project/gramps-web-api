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

"""The AI assistant's tools over the Model Context Protocol (MCP).

Agents outside Gramps Web get the assistant's read tools and the tools that
propose changes, but nothing that writes. Each MCP request is answered on its
own, so a proposal is kept between requests: its recipes are stored under a
proposal ID, for the user and tree, and the changes are rebuilt from them.
The user reviews and applies a proposal in Gramps Web.

Only the parts of MCP the tools need are implemented: initialization, ping and
tools, over HTTP POST with JSON responses.
"""

from __future__ import annotations

import copy
import secrets
from dataclasses import dataclass
from functools import cache
from typing import Any

from pydantic import ValidationError
from pydantic_ai import Tool

from ..._version import __version__
from ..cache import persistent_cache
from ..util import get_logger
from .deps import AgentDeps, Proposal
from .propose import (
    WRITE_PROPOSALS_PROMPT,
    build_change,
    propose_change,
    propose_changes,
    propose_delete,
)
from .tools import (
    filter_events,
    filter_families,
    filter_people,
    get_current_date,
    get_event,
    get_family,
    get_note,
    get_person,
    get_place,
    search_genealogy_database,
)

# newest first; a client asking for another version gets the newest
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

# seconds a proposal is kept after its last change
PROPOSAL_TTL = 3600

READ_TOOLS = [
    get_current_date,
    search_genealogy_database,
    get_person,
    get_family,
    get_event,
    get_place,
    get_note,
    filter_people,
    filter_events,
    filter_families,
]
PROPOSE_TOOLS = [propose_change, propose_delete, propose_changes]

PROPOSAL_ID = {
    "type": "string",
    "description": "ID of the proposal of an earlier call, to add to it; "
    "empty to start a new proposal",
}

GET_PROPOSAL = {
    "name": "get_proposal",
    "description": "Get the changes of a proposal, which are not applied "
    "until the user approves them in Gramps Web.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "proposal_id": {**PROPOSAL_ID, "description": "ID of the proposal"}
        },
        "required": ["proposal_id"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True},
}

INSTRUCTIONS = (
    "Tools to read a Gramps family tree and to propose changes to it. "
    "Records are referred to by their Gramps IDs, e.g. I0044 for a person."
)


class UnknownToolError(ValueError):
    """The tool does not exist, or the user may not use it."""


@dataclass
class McpContext:
    """Who calls the tools, from the access token."""

    tree: str
    user_id: str
    include_private: bool
    # whether the user may apply proposals, which needs all write permissions
    allow_proposals: bool
    max_context_length: int = 50000


@dataclass
class _RunContext:
    """What the tools use of pydantic-ai's run context."""

    deps: AgentDeps


@cache
def _tools() -> dict[str, Tool[AgentDeps]]:
    tools: list[Tool[AgentDeps]] = [Tool(func) for func in READ_TOOLS + PROPOSE_TOOLS]
    return {tool.name: tool for tool in tools}


def _is_propose(name: str) -> bool:
    return name in {func.__name__ for func in PROPOSE_TOOLS}


def _key(context: McpContext, proposal_id: str) -> str:
    return f"mcp_proposal:{context.tree}:{context.user_id}:{proposal_id}"


def load_proposal(context: McpContext, proposal_id: str) -> Proposal | None:
    """The stored proposal, rebuilt from its recipes; None if there is none."""
    stored = persistent_cache.get(_key(context, proposal_id))
    if not stored:
        return None
    return Proposal(
        changes=[build_change(recipe) for recipe in stored["recipes"]],
        recipes=stored["recipes"],
        summaries=stored["summaries"],
        transaction=stored["transaction"],
    )


def get_stored_proposal(context: McpContext, proposal_id: str) -> dict | None:
    """The summaries and dry-run transaction of a stored proposal."""
    stored = persistent_cache.get(_key(context, proposal_id))
    if not stored:
        return None
    return {"summary": stored["summaries"], "transaction": stored["transaction"]}


def _save_proposal(context: McpContext, proposal_id: str, proposal: Proposal) -> None:
    persistent_cache.set(
        _key(context, proposal_id),
        {
            "recipes": proposal.recipes,
            "summaries": proposal.summaries,
            "transaction": proposal.transaction,
        },
        timeout=PROPOSAL_TTL,
    )


def list_tools(context: McpContext) -> list[dict[str, Any]]:
    """The tools the user may use, as MCP tool definitions."""
    result = []
    for name, tool in _tools().items():
        is_propose = _is_propose(name)
        if is_propose and not context.allow_proposals:
            continue
        schema = copy.deepcopy(tool.tool_def.parameters_json_schema)
        if is_propose:
            schema["properties"]["proposal_id"] = PROPOSAL_ID
        result.append(
            {
                "name": name,
                "description": tool.tool_def.description or "",
                "inputSchema": schema,
                "annotations": {"readOnlyHint": not is_propose},
            }
        )
    if context.allow_proposals:
        result.append(GET_PROPOSAL)
    return result


def _get_proposal(context: McpContext, proposal_id: str) -> tuple[str, bool]:
    proposal = get_stored_proposal(context, proposal_id)
    if proposal is None:
        return f"There is no proposal '{proposal_id}': it may have expired.", True
    lines = [
        f"{number}. {summary}" for number, summary in enumerate(proposal["summary"], 1)
    ]
    return (
        f"Proposal {proposal_id}, not applied yet:\n"
        + "\n".join(lines)
        + "\n\nThe user reviews and approves it in Gramps Web.",
        False,
    )


def call_tool(
    context: McpContext, name: str, arguments: dict[str, Any] | None
) -> tuple[str, bool]:
    """Call a tool; returns its text and whether it is an error."""
    arguments = dict(arguments or {})
    if name == "get_proposal" and context.allow_proposals:
        return _get_proposal(context, str(arguments.get("proposal_id", "")))
    tool = _tools().get(name)
    is_propose = _is_propose(name)
    if tool is None or (is_propose and not context.allow_proposals):
        raise UnknownToolError(f"Unknown tool: {name}")
    proposal = None
    proposal_id = ""
    if is_propose:
        proposal_id = str(arguments.pop("proposal_id", "") or "")
        proposal = load_proposal(context, proposal_id) if proposal_id else Proposal()
        if proposal is None:
            return (
                f"There is no proposal '{proposal_id}': it may have expired. "
                "Propose the changes again, without a proposal ID.",
                True,
            )
    try:
        args = tool.function_schema.validator.validate_python(arguments)
    except ValidationError as exc:
        return f"Invalid arguments: {exc}", True
    deps = AgentDeps(
        tree=context.tree,
        include_private=context.include_private,
        max_context_length=context.max_context_length,
        user_id=context.user_id,
        proposal=proposal,
    )
    num_recipes = len(proposal.recipes) if proposal else 0
    try:
        text = tool.function_schema.function(_RunContext(deps), **args)
    except Exception:  # pylint: disable=broad-except
        get_logger().exception("Error in MCP tool %s", name)
        return "An unexpected error occurred.", True
    if proposal is None:
        return str(text), False
    if len(proposal.recipes) == num_recipes:
        # nothing was added; a stored proposal stays as it was
        return str(text), True
    proposal_id = proposal_id or secrets.token_urlsafe(9)
    _save_proposal(context, proposal_id, proposal)
    return (
        f"{text}\n\nProposal ID: {proposal_id}. Pass it to later calls to add "
        "to this proposal. Nothing is applied until the user approves the "
        "proposal in Gramps Web.",
        False,
    )


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {"code": code, "message": message},
    }


def _initialize(context: McpContext, params: dict[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    instructions = INSTRUCTIONS
    if context.allow_proposals:
        instructions += WRITE_PROPOSALS_PROMPT
    return {
        "protocolVersion": (
            requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        ),
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "gramps-web-api", "version": __version__},
        "instructions": instructions,
    }


def handle_message(context: McpContext, message: Any) -> dict[str, Any] | None:
    """Answer a JSON-RPC message; None for notifications and responses."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid request")
    if "id" not in message or "method" not in message:
        # a notification, e.g. notifications/initialized, or a response
        return None
    message_id = message["id"]
    method = message["method"]
    params = message.get("params") or {}
    if method == "initialize":
        result = _initialize(context, params)
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list_tools(context)}
    elif method == "tools/call":
        try:
            text, is_error = call_tool(
                context, str(params.get("name", "")), params.get("arguments")
            )
        except UnknownToolError as exc:
            return _error(message_id, -32602, str(exc))
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return _error(message_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": message_id, "result": result}
