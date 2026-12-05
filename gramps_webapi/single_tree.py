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

"""The tree of a single-tree deployment.

In a single-tree deployment, a user with an empty tree column belongs to the
configured tree, whichever tree that currently is. The column is deliberately
never filled in automatically: that would pin these users to today's tree and
lock them out when the configuration is pointed at another one.

In a multi-tree deployment, a user without a tree belongs to no tree. That is
a legitimate state for site admins.

This module is the only place that applies that rule. It goes away together
with single-tree mode (#885).
"""

from __future__ import annotations

from flask import Flask, current_app

from .const import TREE_MULTI
from .dbmanager import WebDbManager

_EXTENSION_KEY = "gramps_webapi.single_tree_id"


def init_single_tree(app: Flask) -> WebDbManager | None:
    """Resolve the configured tree's ID once, at startup.

    Returns the tree's database manager in a single-tree deployment and None
    in a multi-tree one.
    """
    if app.config["TREE"] == TREE_MULTI:
        app.extensions[_EXTENSION_KEY] = None
        return None
    if app.config.get("TREE_ID"):
        # TREE_ID takes precedence: identify tree by dirname, never by name
        dbmgr = WebDbManager(
            dirname=app.config["TREE_ID"],
            create_if_missing=False,
            ignore_lock=app.config["IGNORE_DB_LOCK"],
        )
    else:
        # legacy: identify tree by display name
        dbmgr = WebDbManager(
            name=app.config["TREE"],
            create_if_missing=True,
            ignore_lock=app.config["IGNORE_DB_LOCK"],
        )
    app.extensions[_EXTENSION_KEY] = dbmgr.dirname
    return dbmgr


def get_single_tree_id() -> str | None:
    """Return the configured tree's ID in a single-tree deployment, else None.

    Needs an app context.
    """
    return current_app.extensions[_EXTENSION_KEY]


def is_single_tree() -> bool:
    """Return whether this is a single-tree deployment.

    Needs an app context.
    """
    return get_single_tree_id() is not None


def resolve_tree_argument(tree: str) -> str:
    """Return the ID of the tree a client's `tree` argument names.

    In a single-tree deployment, only the configured tree is accepted, by its
    ID or by the TREE config value, which earlier versions required instead.
    The tree's current display name is not accepted: it changes when the tree
    is renamed. Raises ValueError for any other tree. In a multi-tree
    deployment, the argument already is a tree ID and is returned as it is.
    """
    single_tree_id = get_single_tree_id()
    if single_tree_id is None:
        return tree
    if tree in (single_tree_id, current_app.config["TREE"]):
        return single_tree_id
    raise ValueError(f"Tree {tree} is not the configured tree")


def treeless_users_belong_to(tree: str | None) -> bool:
    """Return whether users with an empty tree column are users of `tree`."""
    single_tree_id = get_single_tree_id()
    return bool(tree) and tree == single_tree_id
