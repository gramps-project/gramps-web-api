#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2023      David Straub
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

"""Background task resources."""

from __future__ import annotations

import os
import re
import uuid
from typing import Dict, List, Optional

from flask import abort, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity
from gramps.gen.config import config
from marshmallow import INCLUDE, Schema, ValidationError, validates_schema
from webargs import fields
from werkzeug.security import safe_join

from ...auth import (
    disable_enable_tree,
    get_tree_config,
    get_tree_permissions,
    get_tree_usage,
    is_tree_disabled,
    set_tree_config,
    set_tree_details,
)
from ...auth.const import (
    PERM_ADD_TREE,
    PERM_DISABLE_TREE,
    PERM_EDIT_OTHER_TREE,
    PERM_EDIT_TREE,
    PERM_EDIT_TREE_MIN_ROLE_AI,
    PERM_EDIT_TREE_QUOTA,
    PERM_REPAIR_TREE,
    PERM_UPGRADE_TREE_SCHEMA,
    PERM_VIEW_OTHER_TREE,
)
from ...const import TREE_CONFIG_MAX_BYTES
from ...dbmanager import WebDbManager
from ...single_tree import is_single_tree
from ..auth import has_permissions, require_permissions
from ..blueprint import api_blueprint
from ..name_format import validate_name_format
from ..tasks import (
    AsyncResult,
    check_repair_database,
    make_task_response,
    run_task,
    upgrade_database_schema,
)
from ..util import (
    abort_with_message,
    get_tree_from_jwt,
    get_tree_from_jwt_or_fail,
    list_trees,
)
from . import ProtectedResource
from .schemas import TreeConfigSchema, TreeSchema

# legal tree dirnames
TREE_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]+$")


def get_tree_details(tree_id: str) -> Dict[str, str | bool | int | None]:
    """Get details about a tree."""
    try:
        dbmgr = WebDbManager(
            dirname=tree_id,
            create_if_missing=False,
            ignore_lock=current_app.config["IGNORE_DB_LOCK"],
        )
    except ValueError:
        abort(404)
    usage = get_tree_usage(tree_id) or {}
    enabled = not is_tree_disabled(tree=tree_id)
    perms = get_tree_permissions(tree_id) or {}
    return {"name": dbmgr.name, "id": tree_id, **usage, "enabled": enabled, **perms}


def get_tree_path(tree_id: str) -> Optional[str]:
    """Get the path to the tree."""
    dbdir = config.get("database.path")
    return safe_join(dbdir, tree_id)


def tree_exists(tree_id: str) -> bool:
    """Check whether a tree exists."""
    tree_path = get_tree_path(tree_id)
    return tree_path is not None and os.path.isdir(tree_path)


def validate_tree_id(tree_id: str) -> None:
    """Raise an error if the tree ID has an illegal format."""
    if not TREE_ID_REGEX.match(tree_id):
        abort_with_message(422, "Invalid tree ID")


def get_tree_ids() -> List[str]:
    """Get a list of all existing tree IDs."""
    tree_details = list_trees()
    return [os.path.basename(details[1]) for details in tree_details]


class TreeCreateBodyArgs(Schema):
    """Body arguments for POST /trees/."""

    name = fields.Str(
        required=True,
        metadata={"description": "The name of the tree."},
    )
    quota_media = fields.Integer(
        required=False,
        metadata={"description": "Maximum total size in bytes for media objects."},
    )
    quota_people = fields.Integer(
        required=False,
        metadata={"description": "Maximum number of people allowed in the tree."},
    )
    min_role_ai = fields.Integer(
        required=False,
        metadata={
            "description": "Minimum user role level required to use the AI chat endpoint."
        },
    )


class TreesResource(ProtectedResource):
    """Resource for getting info about trees."""

    @api_blueprint.response(200, TreeSchema(many=True))
    def get(self):
        """Get info about all trees."""
        if has_permissions([PERM_VIEW_OTHER_TREE]):
            tree_ids = get_tree_ids()
        else:
            # only allowed to see details about our own tree
            user_tree_id = get_tree_from_jwt_or_fail()
            tree_ids = [user_tree_id]
        return [get_tree_details(tree_id) for tree_id in tree_ids]

    @api_blueprint.response(201, TreeSchema())
    @api_blueprint.arguments(TreeCreateBodyArgs, location="json")
    def post(self, args):
        """Create a new tree."""
        if is_single_tree():
            abort_with_message(405, "Not allowed in single-tree setup")
        require_permissions([PERM_ADD_TREE])
        tree_id = str(uuid.uuid4())
        backend = current_app.config["NEW_DB_BACKEND"]
        WebDbManager(
            dirname=tree_id,
            name=args["name"],
            username=current_app.config["POSTGRES_USER"],
            password=current_app.config["POSTGRES_PASSWORD"],
            create_if_missing=True,
            create_backend=backend,
            ignore_lock=current_app.config["IGNORE_DB_LOCK"],
        )
        if args.get("quota_media") or args.get("quota_people"):
            set_tree_details(
                tree=tree_id,
                quota_media=args.get("quota_media"),
                quota_people=args.get("quota_people"),
                min_role_ai=args.get("min_role_ai"),
            )
        return get_tree_details(tree_id), 201


class TreeUpdateBodyArgs(Schema):
    """Body arguments for PUT /trees/<tree_id>/."""

    name = fields.Str(
        required=False,
        load_default=None,
        metadata={"description": "The name of the tree."},
    )
    quota_media = fields.Integer(
        required=False,
        metadata={"description": "Maximum total size in bytes for media objects."},
    )
    quota_people = fields.Integer(
        required=False,
        metadata={"description": "Maximum number of people allowed in the tree."},
    )
    min_role_ai = fields.Integer(
        required=False,
        metadata={
            "description": "Minimum user role level required to use the AI chat endpoint."
        },
    )


class TreeResource(ProtectedResource):
    """Resource for a single tree."""

    @api_blueprint.response(200, TreeSchema())
    def get(self, tree_id: str):
        """Get info about a tree."""
        if tree_id == "-":
            # own tree
            tree_id = get_tree_from_jwt_or_fail()
        else:
            validate_tree_id(tree_id)
            if not has_permissions([PERM_VIEW_OTHER_TREE]):
                user_tree_id = get_tree_from_jwt_or_fail()
                if tree_id != user_tree_id:
                    # only allowed to see details about our own tree
                    abort_with_message(403, "Not authorized to view other trees")
        return get_tree_details(tree_id)

    @api_blueprint.arguments(TreeUpdateBodyArgs, location="json")
    def put(self, args, tree_id: str):
        """Modify a tree."""
        if tree_id == "-":
            # own tree
            tree_id = get_tree_from_jwt_or_fail()
            require_permissions([PERM_EDIT_TREE])
        else:
            user_tree_id = get_tree_from_jwt()
            if user_tree_id is not None and tree_id == user_tree_id:
                require_permissions([PERM_EDIT_TREE])
            else:
                require_permissions([PERM_EDIT_OTHER_TREE])
                validate_tree_id(tree_id)
        try:
            dbmgr = WebDbManager(
                dirname=tree_id,
                create_if_missing=False,
                ignore_lock=current_app.config["IGNORE_DB_LOCK"],
            )
        except ValueError:
            abort(404)
            raise  # unreachable; satisfies type checker
        rv = {}
        if args.get("name") is not None:
            if is_single_tree() and not current_app.config.get("TREE_ID"):
                abort_with_message(
                    405,
                    "Renaming a tree requires the TREE_ID config option to be set "
                    "in single-tree setup. Set TREE_ID to the tree's directory name "
                    "(visible in GET /api/trees/-) and restart the server.",
                )
            try:
                old_name, new_name = dbmgr.rename_database(new_name=args["name"])
            except ValueError as e:
                abort_with_message(422, str(e))
            rv.update({"old_name": old_name, "new_name": new_name})
        if args.get("quota_media") is not None or args.get("quota_people") is not None:
            require_permissions([PERM_EDIT_TREE_QUOTA])
            set_tree_details(
                tree=tree_id,
                quota_media=args.get("quota_media"),
                quota_people=args.get("quota_people"),
            )
            for quota in ["quota_media", "quota_people"]:
                if args.get(quota) is not None:
                    rv.update({quota: args[quota]})
        if args.get("min_role_ai") is not None:
            require_permissions([PERM_EDIT_TREE_MIN_ROLE_AI])
            set_tree_details(
                tree=tree_id,
                min_role_ai=args.get("min_role_ai"),
            )
            rv.update({"min_role_ai": args["min_role_ai"]})
        return rv


class DisableEnableTreeResource(ProtectedResource):
    """Base class for disabling or enabling a tree."""

    def _post_disable_enable_tree(self, tree_id: str, disabled: bool):
        """Disable or enable a tree."""
        if is_single_tree():
            abort_with_message(405, "Not allowed in single-tree setup")
        if tree_id == "-":
            # own tree
            tree_id = get_tree_from_jwt_or_fail()
        if not tree_exists(tree_id):
            abort(404)
        require_permissions([PERM_DISABLE_TREE])
        disable_enable_tree(tree=tree_id, disabled=disabled)
        return "", 201


class DisableTreeResource(DisableEnableTreeResource):
    """Resource for disabling a tree."""

    def post(self, tree_id: str):
        """Disable a tree."""
        return self._post_disable_enable_tree(tree_id=tree_id, disabled=True)


class EnableTreeResource(DisableEnableTreeResource):
    """Resource for enabling a tree."""

    def post(self, tree_id: str):
        """Disable a tree."""
        return self._post_disable_enable_tree(tree_id=tree_id, disabled=False)


class CheckTreeResource(ProtectedResource):
    """Resource for checking & repairing a Gramps database."""

    def post(self, tree_id: str):
        """Check & repair a Gramps database (tree)."""
        require_permissions([PERM_REPAIR_TREE])
        user_tree_id = get_tree_from_jwt_or_fail()
        if tree_id == "-":
            # own tree
            tree_id = user_tree_id
        else:
            validate_tree_id(tree_id)
            if tree_id != user_tree_id:
                abort_with_message(403, "Not allowed to repair other trees")
        user_id = get_jwt_identity()
        task = run_task(
            check_repair_database,
            tree=tree_id,
            user_id=user_id,
        )
        if isinstance(task, AsyncResult):
            return make_task_response(task)
        return jsonify(task), 201


class UpgradeTreeSchemaResource(ProtectedResource):
    """Resource for upgrading the schema of a Gramps Gramps database."""

    def post(self, tree_id: str):
        """Upgrade the schema of a Gramps database (tree)."""
        require_permissions([PERM_UPGRADE_TREE_SCHEMA])
        user_tree_id = get_tree_from_jwt_or_fail()
        if tree_id == "-":
            # own tree
            tree_id = user_tree_id
        else:
            validate_tree_id(tree_id)
            if tree_id != user_tree_id:
                abort_with_message(403, "Not allowed to upgrade other trees")
        user_id = get_jwt_identity()
        task = run_task(
            upgrade_database_schema,
            tree=tree_id,
            user_id=user_id,
        )
        if isinstance(task, AsyncResult):
            return make_task_response(task)
        return jsonify(task), 201


class TreeConfigBodyArgs(Schema):
    """Body arguments for PUT /trees/<tree_id>/config."""

    class Meta:
        """Accept any JSON object keys."""

        unknown = INCLUDE

    name_format = fields.Str(
        allow_none=True,
        validate=validate_name_format,
        metadata={
            "description": "Gramps name format string (e.g. '%m %f %y') used as the tree's default format for display names. If empty or null, the server's default is used."
        },
    )

    @validates_schema
    def validate_size(self, data, **kwargs):
        if len(request.get_data()) > TREE_CONFIG_MAX_BYTES:
            raise ValidationError(
                f"Config payload exceeds {TREE_CONFIG_MAX_BYTES // 1024} KB limit"
            )


class TreeConfigResource(ProtectedResource):
    """Resource for reading and writing the per-tree configuration blob."""

    @api_blueprint.response(200, TreeConfigSchema())
    def get(self, tree_id: str):
        """Get the per-tree configuration blob."""
        if tree_id == "-":
            tree_id = get_tree_from_jwt_or_fail()
        else:
            validate_tree_id(tree_id)
            if not has_permissions([PERM_VIEW_OTHER_TREE]):
                user_tree_id = get_tree_from_jwt_or_fail()
                if tree_id != user_tree_id:
                    abort_with_message(403, "Not authorized to view other trees")
        if not tree_exists(tree_id):
            abort(404)
        return jsonify(get_tree_config(tree_id))

    @api_blueprint.response(200, TreeConfigSchema())
    @api_blueprint.arguments(TreeConfigBodyArgs, location="json")
    def put(self, args, tree_id: str):
        """Replace the per-tree configuration blob."""
        if tree_id == "-":
            tree_id = get_tree_from_jwt_or_fail()
            require_permissions([PERM_EDIT_TREE])
        else:
            user_tree_id = get_tree_from_jwt()
            if user_tree_id is not None and tree_id == user_tree_id:
                require_permissions([PERM_EDIT_TREE])
            else:
                require_permissions([PERM_EDIT_OTHER_TREE])
                validate_tree_id(tree_id)
        if not tree_exists(tree_id):
            abort(404)
        set_tree_config(tree=tree_id, config=args)
        return jsonify(args)
