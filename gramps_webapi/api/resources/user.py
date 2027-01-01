#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2023      David Straub
# Copyright (C) 2025           Alexander Bocken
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

"""User administration resources."""

import datetime
import logging
from gettext import NullTranslations
from typing import Callable, Optional, Tuple

from flask import abort, current_app, jsonify, render_template, request
from flask_jwt_extended import (
    create_access_token,
    decode_token,
    get_jwt,
    get_jwt_identity,
    verify_jwt_in_request,
)
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import ExpiredSignatureError, PyJWTError
from marshmallow import Schema, validate
from webargs import fields

from ...auth import (
    UNCHANGED,
    add_user,
    add_users,
    authorized,
    delete_user,
    get_guid,
    get_name,
    get_number_users,
    get_pwhash,
    get_role,
    get_user_details,
    get_user_details_page,
    get_user_oidc_accounts,
    modify_user,
)
from ...auth.oidc_helpers import is_local_auth_disabled, is_oidc_enabled
from ...auth.const import (
    CLAIM_LIMITED_SCOPE,
    CLAIM_WELCOME,
    PERM_ADD_OTHER_TREE_USER,
    PERM_ADD_USER,
    PERM_DEL_OTHER_TREE_USER,
    PERM_DEL_USER,
    PERM_EDIT_OTHER_TREE_USER,
    PERM_EDIT_OTHER_TREE_USER_ROLE,
    PERM_EDIT_OTHER_USER,
    PERM_EDIT_OWN_USER,
    PERM_EDIT_USER_ROLE,
    PERM_EDIT_USER_TREE,
    PERM_MAKE_ADMIN,
    PERM_VIEW_OTHER_TREE_USER,
    PERM_VIEW_OTHER_USER,
    PERM_VIEW_PRIVATE,
    ROLE_ADMIN,
    ROLE_DISABLED,
    ROLE_OWNER,
    ROLE_UNCONFIRMED,
    SCOPE_CONF_EMAIL,
    SCOPE_CREATE_ADMIN,
    SCOPE_CREATE_OWNER,
    SCOPE_RESET_PW,
)
from ...i18n import get_translation, html_lang
from ...single_tree import get_single_tree_id, is_single_tree, resolve_tree_argument
from ..auth import (
    has_permissions,
    jwt_limited_scope_required,
    require_permissions,
)
from ..blueprint import api_blueprint
from ..ratelimiter import limiter
from ..tasks import (
    run_task,
    send_email_confirm_email,
    send_email_new_user,
    send_email_reset_password,
    send_email_welcome,
)
from ..util import (
    abort_with_message,
    close_db,
    get_config,
    get_db_handle,
    get_db_outside_request,
    get_tree_from_jwt,
    get_tree_id,
    get_tree_id_or_none,
    tree_exists,
)
from . import LimitedScopeProtectedResource, ProtectedResource, Resource
from .schemas import RegistrationConfigSchema, UserSchema
from .token import get_tokens, get_tree_id_and_permissions

_LOG = logging.getLogger(__name__)


def is_own_user(user_id) -> bool:
    """Check whether a user GUID is the one the request's token was issued for."""
    # get_guid returns a UUID, while the JWT identity is its string form
    return str(user_id) == get_jwt_identity()


def abort_if_last_owner(user_name: str, message: str) -> None:
    """Abort if the user is the last owner (or higher) of their tree.

    Demoting or deleting them would leave the tree without anyone able to
    administer it, locking everyone out.

    Only meant for users acting on themselves: somebody else removing the
    last owner of a tree is allowed, since they can appoint a new one.

    Note: this check is not atomic with the modification that follows, so a
    race between two concurrent requests could in theory still leave a tree
    without an owner; considered low risk in practice.
    """
    details = get_user_details(user_name)
    if not details or details.get("role", 0) < ROLE_OWNER:
        # not an owner (or higher), so removing them changes nothing
        return
    if get_number_users(tree=details.get("tree"), roles=[ROLE_OWNER, ROLE_ADMIN]) > 1:
        # somebody else can still administer the tree
        return
    abort_with_message(405, message)


def abort_if_higher_role(user_id: str) -> None:
    """Abort if the user has a higher role than the user making the request.

    Otherwise an owner could, for instance, change a site admin's e-mail
    address and take over the account with a password reset.

    Both users are looked up by GUID, since a name can change concurrently,
    and a user that cannot be found is refused.
    """
    try:
        role = get_role(str(user_id))
        own_role = get_role(get_jwt_identity())
    except ValueError:
        abort_with_message(403, "Not allowed to modify a user with a higher role")
    if role > own_role:
        abort_with_message(403, "Not allowed to modify a user with a higher role")


def abort_unless_lower_role(user_id: str) -> None:
    """Abort unless the user has a strictly lower role than the requester.

    Stricter than `abort_if_higher_role`, for setting another user's password
    without their old one, which lets the requester sign in as that user.
    """
    message = "Not allowed to set the password of a user with an equal or higher role"
    try:
        role = get_role(str(user_id))
        own_role = get_role(get_jwt_identity())
    except ValueError:
        abort_with_message(403, message)
    if role >= own_role:
        abort_with_message(403, message)


def abort_if_local_auth_disabled() -> None:
    """Abort if local authentication is disabled.

    For endpoints that set a password: it could never be used to log in.
    """
    if is_local_auth_disabled():
        abort_with_message(405, "Local authentication is disabled")


def _existing_handles(tree: str | None, handles: set[str]) -> set[str]:
    """Return those of the person handles that exist in a tree.

    People the caller can't see count as missing, and so do all people of a
    tree that can't be read.
    """
    try:
        return _find_handles(tree, handles)
    except Exception as exc:  # pylint: disable=broad-except
        # User details don't depend on the tree, so one tree that e.g. needs a
        # schema upgrade must not make the users of all trees unavailable.
        _LOG.warning("Could not check person links in tree %s: %r", tree, exc)
        return set()


def _find_handles(tree: str | None, handles: set[str]) -> set[str]:
    """Look up person handles in a tree, failing if it can't be read."""
    if not handles or not tree or not tree_exists(tree):
        return set()
    if tree == get_tree_from_jwt():
        # the request's database, which hides private people if it must
        db_handle = get_db_handle()
        return {handle for handle in handles if db_handle.has_person_handle(handle)}
    db_handle = get_db_outside_request(
        tree=tree,
        view_private=has_permissions([PERM_VIEW_PRIVATE]),
        readonly=True,
        user_id=get_jwt_identity(),
    )
    try:
        return {handle for handle in handles if db_handle.has_person_handle(handle)}
    finally:
        close_db(db_handle)


def check_person_links(user_details: list[dict]) -> None:
    """Set links to people who no longer exist, or are hidden, to None.

    The link is only checked when read: people can be deleted or merged away
    outside of this API, e.g. in Gramps Desktop. Links into a tree that can't
    be read are None as well, as they can't be checked.
    """

    def tree_of(details: dict) -> str | None:
        # in a single-tree setup, an empty tree is the configured tree
        return details.get("tree") or get_single_tree_id()

    handles_by_tree: dict[str | None, set[str]] = {}
    for details in user_details:
        if details.get("person_handle"):
            handles_by_tree.setdefault(tree_of(details), set()).add(
                details["person_handle"]
            )
    # keyed by tree, as copied trees share handles
    existing = {
        (tree, handle)
        for tree, handles in handles_by_tree.items()
        for handle in _existing_handles(tree, handles)
    }
    for details in user_details:
        if (tree_of(details), details.get("person_handle")) not in existing:
            details["person_handle"] = None


class UserChangeBase(ProtectedResource):
    """Base class for user change endpoints."""

    def prepare_edit(self, user_name: str) -> Tuple[str, bool]:
        """Cheks to do before processing the request."""
        if user_name == "-":
            require_permissions([PERM_EDIT_OWN_USER])
            user_id = get_jwt_identity()
            try:
                user_name = get_name(user_id)
            except ValueError:
                abort_with_message(401, "User not found for token ID")
            other_tree = False
        else:
            try:
                user_id = get_guid(user_name)
            except ValueError:
                abort_with_message(404, "User with this name does not exist")
            source_tree = get_tree_from_jwt()
            destination_tree = get_tree_id_or_none(user_id)
            if source_tree is not None and source_tree == destination_tree:
                require_permissions([PERM_EDIT_OTHER_USER])
                other_tree = False
            else:
                require_permissions([PERM_EDIT_OTHER_TREE_USER])
                other_tree = True
            abort_if_higher_role(user_id)
        return user_name, other_tree


class UsersListArgsSchema(Schema):
    """Query args for GET /users/."""

    user_id = fields.UUID(
        load_default=None,
        metadata={"description": "Filter to a single user by their UUID."},
    )
    tree = fields.Str(
        load_default=None,
        metadata={
            "description": "Filter to the users of a single tree by its tree ID."
            " Filtering by a tree other than one's own requires site admin"
            " permissions."
        },
    )
    role = fields.DelimitedList(
        fields.Int(),
        metadata={
            "description": "Filter to users having any of these integer role IDs,"
            " e.g. `-2,-1` for unconfirmed and disabled accounts."
        },
    )
    page = fields.Integer(
        validate=validate.Range(min=1),
        metadata={
            "description": "Page number of the result subset to return."
            " If omitted, all results are returned."
        },
    )
    pagesize = fields.Integer(
        load_default=20,
        validate=validate.Range(min=1),
        metadata={"description": "Number of users per page when pagination is active."},
    )
    check_person_links = fields.Boolean(
        load_default=True,
        metadata={
            "description": "Whether to check that the people linked to users"
            " exist, which opens the database of every tree with a linked user"
            " in the result. If false, `person_handle` is left out of the"
            " response."
        },
    )


class UsersResource(ProtectedResource):
    """Resource for all users."""

    @api_blueprint.response(200, UserSchema(many=True))
    @api_blueprint.arguments(UsersListArgsSchema, location="query")
    def get(self, args):
        """Get users' details."""
        # Always include OIDC account information if OIDC is enabled
        include_oidc = is_oidc_enabled()

        if has_permissions([PERM_VIEW_OTHER_TREE_USER]):
            if args["tree"] is not None:
                # checked only here, so that users without access to other
                # trees cannot probe which tree IDs exist
                if not tree_exists(args["tree"]):
                    abort_with_message(422, "Tree does not exist")
                # return only the requested tree's users; treeless site admins
                # belong to no tree, so they are not part of the result
                scope = {"tree": args["tree"]}
            else:
                # return all users from all trees
                scope = {"tree": None, "all_trees": True}
        else:
            require_permissions([PERM_VIEW_OTHER_USER])
            tree = get_tree_from_jwt()
            if args["tree"] is not None and args["tree"] != tree:
                abort_with_message(403, "Not authorized to view other trees' users")
            # return only this tree's users
            scope = {"tree": tree}

        # the filters are applied on top of the permission-scoped query, so
        # tree/permission boundaries are always respected
        details, total_count = get_user_details_page(
            **scope,
            user_id=args["user_id"],
            roles=args.get("role"),
            page=args.get("page"),
            pagesize=args["pagesize"],
            include_guid=True,
            include_oidc_accounts=include_oidc,
        )
        if args["check_person_links"]:
            check_person_links(details)
        else:
            # never return an unchecked link: the person may be gone or hidden
            for user in details:
                del user["person_handle"]

        res = jsonify(details)
        res.headers.add("X-Total-Count", str(total_count))
        return res, 200

    def post(self):
        """Add one or more users."""
        users = request.json
        if not users:
            abort_with_message(422, "Empty payload")
        require_permissions([PERM_ADD_USER])
        tree = get_tree_from_jwt()
        for user_dict in users:
            if user_dict.get("tree"):
                if not tree_exists(user_dict["tree"]):
                    abort_with_message(422, "Tree does not exist")
                if user_dict["tree"] != tree:
                    require_permissions([PERM_ADD_OTHER_TREE_USER])
            else:
                if (
                    not tree
                    and not is_single_tree()
                    and user_dict.get("role", 0) < ROLE_ADMIN
                ):
                    # only admins may be treeless, since a non-admin without
                    # a tree could never obtain a token
                    abort_with_message(422, "Tree is required")
                user_dict["tree"] = tree
        users = [
            {
                "name": user_dict.get("name"),
                "email": user_dict.get("email"),
                # user correct argument name for full name
                "fullname": user_dict.get("full_name"),
                "role": user_dict.get("role", 0),
                "tree": user_dict.get("tree"),
            }
            for user_dict in users
        ]
        try:
            add_users(
                users,
                allow_id=False,
                require_password=False,
                allow_admin=has_permissions([PERM_MAKE_ADMIN]),
            )
        except ValueError as exc:
            abort_with_message(409, str(exc))
        return "", 201


class UserPutBodyArgs(Schema):
    """Body arguments for PUT /users/<user_name>/."""

    email = fields.Str(
        required=False,
        metadata={"description": "The user's e-mail address."},
    )
    full_name = fields.Str(
        required=False,
        metadata={"description": "The user's full name."},
    )
    name_new = fields.Str(
        required=False,
        metadata={"description": "New username when renaming the user."},
    )
    role = fields.Int(
        required=False,
        metadata={"description": "Integer user role ID."},
    )
    tree = fields.Str(
        required=False,
        metadata={"description": "Tree ID the user belongs to."},
    )
    password = fields.Str(
        required=False,
        metadata={
            "description": "A new password for another user, set without their old"
            " one. Only for a user with a strictly lower role than yours, and not"
            " for your own user (use the password change endpoint). Ends all of"
            " the user's sessions."
        },
    )

    person_handle = fields.Str(
        required=False,
        allow_none=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "Handle of the person in the user's tree that the"
            " user is, or null to remove the link. Requires the permission to"
            " edit other users, also for one's own user."
        },
    )


class UserPostBodyArgs(Schema):
    """Body arguments for POST /users/<user_name>/."""

    email = fields.Str(
        required=True,
        metadata={"description": "The user's e-mail address."},
    )
    full_name = fields.Str(
        required=True,
        metadata={"description": "The user's full name."},
    )
    password = fields.Str(
        required=True,
        metadata={"description": "The user's password."},
    )
    role = fields.Int(
        required=True,
        metadata={"description": "Integer user role ID."},
    )
    tree = fields.Str(
        required=False,
        metadata={"description": "Tree ID the user belongs to."},
    )


class UserResource(UserChangeBase):
    """Resource for a single user."""

    @api_blueprint.response(200, UserSchema())
    def get(self, user_name: str):
        """Get a user's details."""
        own_user = user_name == "-"
        if own_user:
            user_id = get_jwt_identity()
            try:
                user_name = get_name(user_id)
            except ValueError:
                abort_with_message(401, "User not found for token ID")
        else:
            require_permissions([PERM_VIEW_OTHER_USER])
        # viewing one's own details never crosses a tree boundary
        if not own_user and not has_permissions([PERM_VIEW_OTHER_TREE_USER]):
            # check if this is our tree
            try:
                user_id = get_guid(user_name)
            except ValueError:
                abort_with_message(404, "User with this name does not exist")
            source_tree = get_tree_from_jwt()
            destination_tree = get_tree_id_or_none(user_id)
            if source_tree is None or source_tree != destination_tree:
                # user lives in other tree, not allowed to view
                abort_with_message(403, "Not authorized to view other users' details")
        details = get_user_details(user_name, include_guid=True)
        if details is None:
            # user does not exist
            abort_with_message(404, "User does not exist")
        check_person_links([details])

        # Always include OIDC account information if OIDC is enabled and user has permissions
        if is_oidc_enabled() and has_permissions([PERM_VIEW_OTHER_USER]):
            try:
                user_id = get_guid(user_name)
                details["oidc_accounts"] = get_user_oidc_accounts(user_id)
            except ValueError:
                pass  # User not found, skip OIDC info

        return jsonify(details), 200

    @api_blueprint.arguments(UserPutBodyArgs, location="json")
    def put(self, args, user_name: str):
        """Update a user's details.

        With `password`, sets another user's password without their old one,
        for example a service account's, and ends all of their sessions. The
        response never carries the password.
        """
        if "person_handle" in args and user_name == "-":
            # users may not choose who they are; editing other users is what
            # owners may do, so they can still link themselves
            require_permissions([PERM_EDIT_OTHER_USER])
        user_name, other_tree = self.prepare_edit(user_name)

        if "password" in args:
            user_id = get_guid(user_name)
            if is_own_user(user_id):
                abort_with_message(
                    400, "Use the password change endpoint for your own password"
                )
            abort_if_local_auth_disabled()
            if not args["password"]:
                abort_with_message(400, "Empty password provided")
            abort_unless_lower_role(user_id)

        if "name_new" in args:
            new_name = args["name_new"].strip()
            if not new_name:
                abort_with_message(400, "Username cannot be empty")
            if new_name in ["-", "_"]:
                abort_with_message(400, "Username cannot be a reserved name")
            try:
                existing_id = get_guid(new_name)
                current_id = get_guid(user_name)
                if existing_id != current_id:
                    abort_with_message(409, "Username already exists")
            except ValueError:
                pass
            # Update args with the stripped username for later use
            args["name_new"] = new_name

        if "role" in args:
            if args["role"] >= ROLE_ADMIN:
                # only admins can elevate users to admins
                require_permissions([PERM_MAKE_ADMIN])
            if other_tree:
                require_permissions([PERM_EDIT_OTHER_TREE_USER_ROLE])
            else:
                require_permissions([PERM_EDIT_USER_ROLE])
        if "tree" in args:
            require_permissions([PERM_EDIT_USER_TREE])
            if not tree_exists(args["tree"]):
                abort_with_message(422, "Tree does not exist")
        if "role" in args and args["role"] < ROLE_ADMIN and not is_single_tree():
            # demoting a site admin: only admins may be treeless, since a
            # non-admin without a tree could never obtain a token
            try:
                current_tree = get_tree_id_or_none(get_guid(user_name))
            except ValueError:
                current_tree = None
            if not args.get("tree") and not current_tree:
                abort_with_message(422, "Tree is required")
        if (
            "role" in args
            and args["role"] < ROLE_OWNER
            and is_own_user(get_guid(user_name))
        ):
            # demoting oneself below owner: refuse if this would leave the
            # tree without anyone able to administer it
            abort_if_last_owner(
                user_name,
                "Cannot downgrade the only owner or higher user of a tree",
            )
        if args.get("person_handle"):
            self.abort_unless_person_exists(user_name, args)
        try:
            modify_user(
                name=user_name,
                name_new=args.get("name_new"),
                password=args.get("password"),
                email=args.get("email"),
                fullname=args.get("full_name"),
                role=args.get("role"),
                tree=args.get("tree"),
                person_handle=args.get("person_handle", UNCHANGED),
            )
        except ValueError as exc:
            abort_with_message(409, str(exc))
        return "", 200

    @staticmethod
    def abort_unless_person_exists(user_name: str, args: dict) -> None:
        """Abort unless the person to link exists in the user's tree."""
        # with a new tree, the person must be in that one
        tree = args.get("tree") or get_tree_id_or_none(get_guid(user_name))
        if not tree:
            abort_with_message(422, "User has no tree")
        if tree == get_tree_from_jwt():
            db_handle = get_db_handle()
            exists = db_handle.has_person_handle(args["person_handle"])
        else:
            # site admins, who may see everything
            db_handle = get_db_outside_request(
                tree=tree, view_private=True, readonly=True, user_id=get_jwt_identity()
            )
            try:
                exists = db_handle.has_person_handle(args["person_handle"])
            finally:
                close_db(db_handle)
        if not exists:
            abort_with_message(422, "Person does not exist in the user's tree")

    @api_blueprint.arguments(UserPostBodyArgs, location="json")
    def post(self, args, user_name: str):
        if user_name == "-":
            # Adding a new user does not make sense for "own" user
            abort(404)
        abort_if_local_auth_disabled()
        if args["role"] >= ROLE_ADMIN:
            # only admins can create new admin users
            require_permissions([PERM_MAKE_ADMIN])
        tree = get_tree_from_jwt()
        if not args.get("tree") or tree == args.get("tree"):
            require_permissions([PERM_ADD_USER])
        else:
            require_permissions([PERM_ADD_OTHER_TREE_USER])
            if not tree_exists(args["tree"]):
                abort_with_message(422, "Tree does not exist")
        new_tree = args.get("tree") or tree
        if not new_tree and not is_single_tree() and args["role"] < ROLE_ADMIN:
            # only admins may be treeless, since a non-admin without a tree
            # could never obtain a token
            abort_with_message(422, "Tree is required")
        try:
            add_user(
                name=user_name,
                password=args["password"],
                email=args["email"],
                fullname=args["full_name"],
                role=args["role"],
                # use posting user's tree unless explicitly specified
                tree=new_tree,
            )
        except ValueError as exc:
            abort_with_message(409, str(exc))
        return "", 201

    def delete(self, user_name: str):
        """Delete a user."""
        if user_name == "-":
            # Deleting the own user is currently not allowed
            abort(404)
        try:
            user_id = get_guid(name=user_name)
        except ValueError:
            abort(404)  # user not found
        source_tree = get_tree_from_jwt()
        destination_tree = get_tree_id_or_none(user_id)
        if source_tree is not None and source_tree == destination_tree:
            require_permissions([PERM_DEL_USER])
        else:
            require_permissions([PERM_DEL_OTHER_TREE_USER])
        abort_if_higher_role(user_id)
        if is_own_user(user_id):
            # deleting oneself by name (deleting "-" is refused above): refuse
            # if this would leave the tree without an owner
            abort_if_last_owner(
                user_name,
                "Cannot delete the only owner or higher user of a tree",
            )
        delete_user(name=user_name)
        return "", 200


# JWT claim with the language chosen when an e-mail link was sent, so that
# the page the link opens is shown in that language as well
CLAIM_LOCALE = "locale"


def email_locale_field() -> fields.Str:
    """Return the field for the language of an e-mail sent by an endpoint."""
    return fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=5),
        metadata={
            "description": (
                "Language code for the e-mail and for the page its link opens. "
                "Without one, or for a language without translations, they "
                "are in English."
            )
        },
    )


def locale_claims(locale: Optional[str]) -> dict:
    """Return the JWT claims that carry the language of an e-mail link."""
    return {CLAIM_LOCALE: locale} if locale else {}


class EmailLocaleQueryArgs(Schema):
    """Query arguments of endpoints that send an e-mail."""

    locale = email_locale_field()


class UserRegisterBodyArgs(Schema):
    """Body arguments for POST /users/<user_name>/register/."""

    email = fields.Str(
        required=True,
        metadata={"description": "The user's e-mail address."},
    )
    full_name = fields.Str(
        required=True,
        metadata={"description": "The user's full name."},
    )
    password = fields.Str(
        required=True,
        metadata={"description": "The user's password."},
    )
    tree = fields.Str(
        required=False,
        metadata={"description": "Tree ID the user belongs to."},
    )
    locale = email_locale_field()


def is_registration_disabled(tree: Optional[str]) -> bool:
    """Check if the registration is disabled.

    Without a tree, owners of any tree count.
    """
    if current_app.config["REGISTRATION_DISABLED"]:
        return True
    # without local authentication, a registered user could never log in
    if is_local_auth_disabled():
        return True
    if tree:
        try:
            tree = resolve_tree_argument(tree)
        except ValueError:
            # a tree nobody can register for, reported like a disabled one
            return True
    # check if there are tree owners or, in a single-tree setup,
    # tree admins
    if not is_single_tree():
        roles = [ROLE_OWNER]
    else:
        roles = [ROLE_OWNER, ROLE_ADMIN]
    if get_number_users(tree=tree, roles=roles) == 0:
        # no users authorized to enable new accounts:
        # registration disabled
        return True
    return False


class RegistrationConfigQueryArgs(Schema):
    """Query arguments for GET /register/config/."""

    tree = fields.Str(
        required=False,
        metadata={"description": "Tree ID the user would register for."},
    )


class RegistrationConfigResource(Resource):
    """Resource telling clients whether registration is possible."""

    @limiter.limit("60/minute")
    @api_blueprint.response(200, RegistrationConfigSchema())
    @api_blueprint.arguments(RegistrationConfigQueryArgs, location="query")
    def get(self, args):
        """Get whether new users can register.

        Gives the same answer as a registration attempt would: an unknown
        tree is reported as disabled rather than as an error, so that the
        endpoint does not reveal which trees exist.
        """
        return {"enabled": not is_registration_disabled(tree=args.get("tree"))}


class UserRegisterResource(Resource):
    """Resource for registering a new user."""

    @limiter.limit("1/second")
    @api_blueprint.arguments(UserRegisterBodyArgs, location="json")
    def post(self, args, user_name: str):
        """Register a new user."""
        if user_name == "-":
            # Registering a new user does not make sense for "own" user
            abort(404)
        # do not allow registration if no tree owner account exists!
        # Checked before the tree argument, so that a disabled registration
        # returns 405 in every setup. Without a tree, owners of any tree count.
        if is_registration_disabled(tree=args.get("tree")):
            abort_with_message(405, "Registration is disabled")
        if not args.get("tree") and not is_single_tree():
            # if multi-tree is enabled, tree is required
            abort_with_message(422, "tree is required")
        tree = args.get("tree")
        if "tree" in args:
            try:
                tree = resolve_tree_argument(args["tree"])
            except ValueError:
                abort_with_message(422, "Not allowed in single-tree setup")
            if not tree_exists(tree):
                abort_with_message(422, "Tree does not exist")
        if is_single_tree():
            # registered users of the configured tree are stored without a
            # tree, as without the argument, see gramps_webapi.single_tree
            tree = None
        try:
            add_user(
                name=user_name,
                password=args["password"],
                email=args["email"],
                fullname=args["full_name"],
                tree=tree,
                role=ROLE_UNCONFIRMED,
            )
        except ValueError as exc:
            abort_with_message(409, str(exc))
        user_id = get_guid(name=user_name)
        token = create_access_token(
            identity=str(user_id),
            additional_claims={
                "email": args["email"],
                CLAIM_LIMITED_SCOPE: SCOPE_CONF_EMAIL,
                **locale_claims(args["locale"]),
            },
            # link does not expire
            expires_delta=False,
        )
        run_task(
            send_email_confirm_email,
            email=args["email"],
            user_name=user_name,
            token=token,
            locale=args["locale"],
        )
        return "", 201


class UserCreateOwnerBodyArgs(Schema):
    """Body arguments for POST /users/<user_name>/create_owner/."""

    email = fields.Str(
        required=True,
        metadata={"description": "The user's e-mail address."},
    )
    full_name = fields.Str(
        required=True,
        metadata={"description": "The user's full name."},
    )
    password = fields.Str(
        required=True,
        metadata={"description": "The user's password."},
    )
    tree = fields.Str(
        required=False,
        metadata={"description": "Tree ID the user belongs to."},
    )


class UserCreateOwnerResource(LimitedScopeProtectedResource):
    """Resource for creating a site admin when the user database is empty."""

    @limiter.limit("1/second")
    @api_blueprint.arguments(UserCreateOwnerBodyArgs, location="json")
    def post(self, args, user_name: str):
        """Create a user with admin permissions."""
        if user_name == "-":
            # User name - is not allowed
            abort(404)
        abort_if_local_auth_disabled()
        claims = get_jwt()
        tree_arg = args.get("tree")
        if "tree" in args:
            try:
                tree_arg = resolve_tree_argument(args["tree"])
            except ValueError:
                abort_with_message(422, "Not allowed in single-tree setup")
            if not tree_exists(tree_arg):
                abort_with_message(422, "Tree does not exist")
        if claims[CLAIM_LIMITED_SCOPE] == SCOPE_CREATE_ADMIN:
            if get_number_users() > 0:
                # there is already a user in the user DB
                abort_with_message(405, "Users already exist")
            add_user(
                name=user_name,
                password=args["password"],
                email=args["email"],
                fullname=args["full_name"],
                tree=tree_arg,
                role=ROLE_ADMIN,
            )
        elif claims[CLAIM_LIMITED_SCOPE] == SCOPE_CREATE_OWNER:
            tree = claims["tree"]
            if "tree" in args and tree_arg != tree:
                abort_with_message(422, "Not allowed for this tree")
            if not tree_exists(tree_id=tree):
                abort_with_message(422, "Tree does not exist")
            if get_number_users(tree=tree) > 0:
                abort_with_message(405, "Users already exist")
            try:
                add_user(
                    name=user_name,
                    password=args["password"],
                    email=args["email"],
                    fullname=args["full_name"],
                    tree=tree,
                    role=ROLE_OWNER,
                )
            except ValueError as exc:
                abort_with_message(409, str(exc))

        else:
            abort_with_message(403, "Wrong token")
        return "", 201


class UserChangePasswordBodyArgs(Schema):
    """Body arguments for POST /users/<user_name>/password/."""

    old_password = fields.Str(
        required=True,
        metadata={"description": "The current (old) password."},
    )
    new_password = fields.Str(
        required=True,
        metadata={"description": "The new password."},
    )


class UserChangePasswordResponseSchema(Schema):
    """Response schema for POST /users/<user_name>/password/change."""

    access_token = fields.Str(
        metadata={
            "description": "A new JWT access token. Only present when users "
            "change their own password."
        },
    )
    refresh_token = fields.Str(
        metadata={
            "description": "A new JWT refresh token. Only present when users "
            "change their own password."
        },
    )


class UserChangePasswordResource(UserChangeBase):
    """Resource for changing a user password."""

    @api_blueprint.response(201, UserChangePasswordResponseSchema)
    @api_blueprint.arguments(UserChangePasswordBodyArgs, location="json")
    def post(self, args, user_name: str):
        """Post new password.

        A new password ends every existing session of the user. When users
        change their own password, the response carries a new access and
        refresh token so that this session continues; otherwise it is empty.
        """
        abort_if_local_auth_disabled()
        user_name, _ = self.prepare_edit(user_name)
        if not args["new_password"]:
            abort_with_message(400, "Empty password provided")
        if not authorized(user_name, args["old_password"]):
            abort_with_message(403, "Old password incorrect")
        modify_user(name=user_name, password=args["new_password"])
        user_id = get_guid(user_name)
        if not is_own_user(user_id):
            return {}, 201
        tree_id, permissions = get_tree_id_and_permissions(
            user_id=str(user_id), username=user_name
        )
        tokens = get_tokens(
            user_id=str(user_id),
            permissions=permissions,
            tree_id=tree_id,
            include_refresh=True,
        )
        return tokens, 201


class UserTriggerResetPasswordResource(Resource):
    """Resource for obtaining a one-time JWT for password reset."""

    @limiter.limit("1/second")
    @api_blueprint.arguments(EmailLocaleQueryArgs, location="query")
    def post(self, args, user_name):
        """Post username to initiate the password reset."""
        abort_if_local_auth_disabled()
        if user_name == "-":
            return "", 201
        details = get_user_details(user_name)
        if details is None:
            return "", 201
        email = details.get("email")
        if not email:
            return "", 201
        # password reset has to be triggered within 1h
        token = create_reset_password_token(
            user_name,
            expires_delta=datetime.timedelta(hours=1),
            locale=args["locale"],
        )
        try:
            run_task(
                send_email_reset_password,
                email=email,
                user_name=user_name,
                token=token,
                locale=args["locale"],
            )
        except ValueError:
            abort_with_message(500, "Error while trying to send e-mail")
        return "", 201


def create_reset_password_token(
    user_name: str,
    expires_delta: datetime.timedelta,
    welcome: bool = False,
    locale: Optional[str] = None,
) -> str:
    """Create a one-time token for the reset password page.

    With `welcome`, the page greets a new user instead of offering a reset.
    With `locale`, the page is shown in that language.
    """
    claims: dict[str, str | bool] = {
        # the hash of the existing password is stored in the token in order
        # to make sure the reset token can only be used once
        "old_hash": get_pwhash(user_name),
        CLAIM_LIMITED_SCOPE: SCOPE_RESET_PW,
    }
    if welcome:
        claims[CLAIM_WELCOME] = True
    claims.update(locale_claims(locale))
    return create_access_token(
        identity=str(get_guid(name=user_name)),
        additional_claims=claims,
        expires_delta=expires_delta,
    )


class UserWelcomeResource(ProtectedResource):
    """Resource for sending a welcome e-mail to a new user."""

    @api_blueprint.arguments(EmailLocaleQueryArgs, location="query")
    def post(self, args, user_name: str):
        """Send a user an e-mail with a link to choose their password.

        Meant for users an owner or admin has just created. The link opens the
        reset password page and can be used once, within the number of days
        configured as `WELCOME_LINK_EXPIRY_DAYS`. Call again to send a new
        link, e.g. after the first one expired.
        """
        abort_if_local_auth_disabled()
        # checked before looking the user up, so that the endpoint does not
        # reveal user names to everybody
        require_permissions([PERM_ADD_USER])
        try:
            user_id = get_guid(name=user_name)
        except ValueError:
            abort_with_message(404, "User does not exist")
        # the same permissions as for adding the user in the first place
        source_tree = get_tree_from_jwt()
        destination_tree = get_tree_id_or_none(user_id)
        if source_tree is None or source_tree != destination_tree:
            require_permissions([PERM_ADD_OTHER_TREE_USER])
        abort_if_higher_role(user_id)
        details = get_user_details(user_name)
        assert details is not None  # for type checker
        email = details.get("email")
        if not email:
            abort_with_message(422, "User has no e-mail address")
        days = int(current_app.config["WELCOME_LINK_EXPIRY_DAYS"])
        token = create_reset_password_token(
            user_name,
            expires_delta=datetime.timedelta(days=days),
            welcome=True,
            locale=args["locale"],
        )
        own_details = get_user_details(get_name(get_jwt_identity())) or {}
        run_task(
            send_email_welcome,
            email=email,
            user_name=user_name,
            inviter=own_details.get("full_name") or own_details.get("name") or "",
            token=token,
            days=days,
            locale=args["locale"],
        )
        return "", 201


class UserResetPasswordBodyArgs(Schema):
    """Body arguments for POST /users/<user_name>/reset_password/."""

    new_password = fields.Str(
        required=True,
        metadata={"description": "The new password."},
    )


def _login_url() -> str:
    """Return where to log in: the frontend, by default served at the base URL."""
    return get_config("FRONTEND_URL") or get_config("BASE_URL")


def _link_error_page(
    title: str, message: str, status: int, translation: NullTranslations
):
    """Return an error page for a link from an e-mail that can't be used."""
    _ = translation.gettext
    page = render_template(
        "reset_password_error.html",
        title=title,
        message=message,
        login_url=_login_url(),
        login_label=_("Go to login"),
        lang=html_lang(translation),
    )
    return page, status


def _new_link_hint(_: Callable[[str], str]) -> str:
    """Return how to get a new link, for the error pages."""
    return _('Use "Forgot password" on the login page to get a new link.')


def _expired_link_locale() -> Optional[str]:
    """Return the language stored in the expired token of the request."""
    token = request.args.get(current_app.config["JWT_QUERY_STRING_NAME"])
    if not token:
        return None
    # only the expiry failed, so the signature is still checked here
    try:
        return decode_token(token, allow_expired=True).get(CLAIM_LOCALE)
    except (JWTExtendedException, PyJWTError):
        return None


class UserResetPasswordResource(Resource):
    """Resource for resetting a user password."""

    @jwt_limited_scope_required
    @api_blueprint.arguments(UserResetPasswordBodyArgs, location="json")
    def post(self, args):
        """Post new password."""
        abort_if_local_auth_disabled()
        if not args["new_password"]:
            abort_with_message(400, "Empty password provided")
        claims = get_jwt()
        if claims[CLAIM_LIMITED_SCOPE] != SCOPE_RESET_PW:
            # This is a wrong token!
            abort_with_message(403, "Wrong token")
        user_id = get_jwt_identity()
        try:
            username = get_name(user_id)
        except ValueError:
            abort_with_message(401, "User not found for token ID")
        # the old PW hash is stored in the reset JWT to check if the token has
        # been used already
        if claims["old_hash"] != get_pwhash(username):
            # the one-time token has been used before!
            abort_with_message(409, "This token can only be used once")
        modify_user(name=username, password=args["new_password"])
        return "", 201

    def get(self):
        """Reset password form.

        Opened from a link in an e-mail, so problems with the link are shown
        as a page rather than as a JSON error.
        """
        abort_if_local_auth_disabled()
        try:
            verify_jwt_in_request()
        except ExpiredSignatureError:
            translation = get_translation(_expired_link_locale())
            _ = translation.gettext
            return _link_error_page(
                _("This link has expired"), _new_link_hint(_), 401, translation
            )
        except (JWTExtendedException, PyJWTError):
            # a broken token has no language to read
            translation = get_translation(None)
            _ = translation.gettext
            return _link_error_page(
                _("This link is not valid"),
                _("Check that you opened the whole link from the e-mail.")
                + " "
                + _new_link_hint(_),
                422,
                translation,
            )
        claims = get_jwt()
        translation = get_translation(claims.get(CLAIM_LOCALE))
        _ = translation.gettext
        if claims.get(CLAIM_LIMITED_SCOPE) != SCOPE_RESET_PW:
            # This is a wrong token!
            abort_with_message(403, "Wrong token")
        try:
            username = get_name(get_jwt_identity())
        except ValueError:
            abort_with_message(401, "User not found for token ID")
        # the old PW hash is stored in the reset JWT to check if the token has
        # been used already
        if claims["old_hash"] != get_pwhash(username):
            return _link_error_page(
                _("This link has already been used"),
                _new_link_hint(_),
                409,
                translation,
            )
        welcome = claims.get(CLAIM_WELCOME, False)
        texts = {
            "title": _("Set your password") if welcome else _("Reset password"),
            "new_password": _("New password"),
            "repeat_password": _("Repeat password"),
            "save": _("Save password"),
            "success": (
                _("Your password has been set")
                if welcome
                else _("Your password has been changed")
            ),
            "log_in": _("Log in"),
            "error_mismatch": _("The passwords do not match."),
            "error_not_accepted": _("This password is not accepted."),
            "error_expired": _("This link has expired."),
            "error_used": _("This link has already been used."),
            "error_unexpected": _("Something went wrong. Please try again."),
        }
        return render_template(
            "reset_password.html",
            username=username,
            login_url=_login_url(),
            texts=texts,
            lang=html_lang(translation),
        )


class UserConfirmEmailResource(LimitedScopeProtectedResource):
    """Resource for confirming an email address."""

    def get(self):
        """Show email confirmation dialog."""
        user_id = get_jwt_identity()
        try:
            username = get_name(user_id)
        except ValueError:
            abort_with_message(401, "User not found for token ID")
        claims = get_jwt()
        if claims[CLAIM_LIMITED_SCOPE] != SCOPE_CONF_EMAIL:
            # This is a wrong token!
            abort_with_message(403, "Wrong token")
        current_details = get_user_details(username)
        assert current_details is not None  # for type checker
        # the email is stored in the JWT
        if claims["email"] != current_details.get("email"):
            # This is a wrong token!
            abort_with_message(403, "Wrong token")
        if current_details["role"] == ROLE_UNCONFIRMED:
            # otherwise it has been confirmed already
            modify_user(name=username, role=ROLE_DISABLED)
            # we cannot use get_tree_from_jwt here since the JWT does not
            # contain the tree ID
            tree = get_tree_id(user_id)
            run_task(
                send_email_new_user,
                username=username,
                fullname=current_details.get("full_name", ""),
                email=claims["email"],
                tree=tree,
                # for single-tree setups, send e-mail also to admins
                include_admins=is_single_tree(),
            )
        translation = get_translation(claims.get(CLAIM_LOCALE))
        _ = translation.gettext
        title = _("E-mail address confirmation")
        message = _(
            "Thank you for confirming your e-mail address. "
            "An administrator will review your account request."
        )
        return render_template(
            "confirmation.html",
            title=title,
            message=message,
            lang=html_lang(translation),
        )
