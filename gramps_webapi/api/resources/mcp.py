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

"""Model Context Protocol (MCP) endpoint for AI agents."""

from flask import current_app
from flask_jwt_extended import get_jwt_identity
from marshmallow import INCLUDE, Schema
from webargs import fields

from ...auth.const import PERM_ADD_OBJ, PERM_DEL_OBJ, PERM_EDIT_OBJ, PERM_VIEW_PRIVATE
from ..auth import has_permissions
from ..blueprint import api_blueprint
from ..util import abort_with_message, get_tree_from_jwt_or_fail
from . import ProtectedResource


class McpMessageSchema(Schema):
    """A JSON-RPC message of the Model Context Protocol."""

    class Meta:
        unknown = INCLUDE

    jsonrpc = fields.Str(
        required=True, metadata={"description": "JSON-RPC version, '2.0'."}
    )
    id = fields.Raw(
        allow_none=True,
        metadata={"description": "ID of a request; missing for notifications."},
    )
    method = fields.Str(
        metadata={
            "description": "Method, e.g. 'initialize', 'tools/list' or 'tools/call'."
        }
    )
    params = fields.Dict(metadata={"description": "Parameters of the method."})


def _context():
    """The MCP context of the user of the access token."""
    try:
        # import here to avoid error if AI dependencies are not installed
        from ..llm.mcp import McpContext
    except ImportError:
        abort_with_message(501, "The AI dependencies are not installed.")
    return McpContext(
        tree=get_tree_from_jwt_or_fail(),
        user_id=get_jwt_identity(),
        include_private=has_permissions({PERM_VIEW_PRIVATE}),
        # proposals are applied as one transaction, which needs all three
        allow_proposals=has_permissions({PERM_ADD_OBJ, PERM_EDIT_OBJ, PERM_DEL_OBJ}),
        max_context_length=current_app.config.get("LLM_MAX_CONTEXT_LENGTH", 50000),
    )


class McpResource(ProtectedResource):
    """MCP endpoint (streamable HTTP transport, JSON responses only)."""

    @api_blueprint.response(200)
    @api_blueprint.arguments(McpMessageSchema, location="json")
    def post(self, message):
        """Answer an MCP message.

        Offers the AI assistant's tools to AI agents: tools that read the tree,
        and tools that propose changes, which the user reviews and applies in
        Gramps Web. No tool writes to the tree. Notifications are accepted
        with HTTP 202 and no body.
        """
        from ..llm.mcp import handle_message

        response = handle_message(_context(), message)
        if response is None:
            return "", 202
        return response


class McpProposalResource(ProtectedResource):
    """A change proposal made by an AI agent through MCP."""

    @api_blueprint.response(200)
    def get(self, proposal_id: str):
        """Get the summaries and dry-run transaction of a proposal.

        Like the proposal of a chat response, the transaction can be applied
        with `POST /transactions/` once the user has approved it.
        """
        context = _context()
        if not context.allow_proposals:
            abort_with_message(403, "Forbidden")
        from ..llm.mcp import get_stored_proposal

        proposal = get_stored_proposal(context, proposal_id)
        if proposal is None:
            abort_with_message(404, "Proposal not found; it may have expired.")
        return proposal
