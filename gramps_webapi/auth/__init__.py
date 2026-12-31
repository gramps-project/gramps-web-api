#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2022      David Straub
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

"""Define methods of providing authentication for users."""

import secrets
import uuid
from datetime import datetime
from hashlib import sha256
from typing import Any, Dict, List, Optional, Sequence, Set, Union

import sqlalchemy as sa
from flask import current_app
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.functions import coalesce

from ..const import DB_CONFIG_ALLOWED_KEYS
from ..single_tree import get_single_tree_id, treeless_users_belong_to
from .const import (
    ACCESS_TOKEN_LABEL_MAX_LENGTH,
    ACCESS_TOKEN_MAX_PER_SCOPE,
    ACCESS_TOKEN_SCOPES,
    ACCESS_TOKEN_SCOPES_MULTIPLE,
    PERM_USE_CHAT,
    PERMISSIONS,
    ROLE_ADMIN,
    ROLE_OWNER,
    ROLE_UNCONFIRMED,
)
from .passwords import hash_password, verify_password
from .sql_guid import GUID

user_db = SQLAlchemy()

MAX_PUSH_SUBSCRIPTIONS_PER_USER = 20

# default for arguments where None is a valid new value
UNCHANGED: Any = object()


def add_user(
    name: str,
    password: str,
    fullname: Optional[str] = None,
    email: Optional[str] = None,
    role: Optional[int] = None,
    tree: Optional[str] = None,
):
    """Add a user."""
    if name == "":
        raise ValueError("Username must not be empty")
    if password == "":
        raise ValueError("Password must not be empty")
    try:
        user = User(
            id=uuid.uuid4(),
            name=name,
            fullname=fullname,
            email=email,
            pwhash=hash_password(password),
            role=role,
            tree=tree,
        )
        user_db.session.add(user)  # pylint: disable=no-member
        user_db.session.commit()  # pylint: disable=no-member
    except IntegrityError as exc:
        user_db.session.rollback()  # pylint: disable=no-member
        reason = str(exc.orig.args) if exc.orig else ""
        if "name" in reason:
            message = "User already exists"
        else:
            message = "Unexpected database error while trying to add user"
        raise ValueError(message) from exc


def add_users(
    data: List[Dict[str, Union[str, int]]],
    allow_id: bool = False,
    require_password: bool = False,
    allow_admin: bool = False,
):
    """Add multiple users."""
    if not data:
        raise ValueError("No data provided.")
    for user in data:
        if not user.get("name"):
            raise ValueError("Username must not be empty")
        if require_password and not user.get("password"):
            raise ValueError("Password must not be empty")
        if "id" in user and not allow_id:
            raise ValueError("User ID must not be specified")
        if not allow_admin and int(user.get("role", 0)) > ROLE_OWNER:
            raise ValueError("Insufficient permissions to create admin role")
        if "id" not in user:
            user["id"] = str(uuid.uuid4())
        if not user.get("password"):
            # generate random password
            user["password"] = secrets.token_urlsafe(16)
        user["pwhash"] = hash_password(str(user.pop("password")))
    try:
        for user in data:
            user_obj = User(**user)
            user_db.session.add(user_obj)  # pylint: disable=no-member
        user_db.session.commit()  # pylint: disable=no-member
    except IntegrityError as exc:
        user_db.session.rollback()  # pylint: disable=no-member
        raise ValueError("Invalid or existing user") from exc


def get_guid(name: str) -> str:
    """Get the GUID of an existing user by username."""
    query = user_db.session.query(User.id)  # pylint: disable=no-member
    user_id = query.filter_by(name=name).scalar()
    if user_id is None:
        raise ValueError(f"User {name} not found")
    return user_id


def get_name(guid: str) -> str:
    """Get the username of an existing user by GUID."""
    try:
        query = user_db.session.query(User.name)  # pylint: disable=no-member
        user_name = query.filter_by(id=guid).scalar()
    except StatementError as exc:
        raise ValueError(f"User ID {guid} not found") from exc
    if user_name is None:
        raise ValueError(f"User ID {guid} not found")
    return user_name


def get_name_and_token_version(guid: str) -> tuple[str, int]:
    """Get the username and refresh token version of an existing user by GUID."""
    try:
        query = user_db.session.query(  # pylint: disable=no-member
            User.name, User.token_version
        )
        row = query.filter_by(id=guid).one_or_none()
    except StatementError as exc:
        raise ValueError(f"User ID {guid} not found") from exc
    if row is None:
        raise ValueError(f"User ID {guid} not found")
    return row.name, row.token_version or 0


def get_tree(guid: str) -> Optional[str]:
    """Get the tree of an existing user by GUID."""
    try:
        query = user_db.session.query(User.tree)  # pylint: disable=no-member
        tree = query.filter_by(id=guid).scalar()
    except StatementError as exc:
        raise ValueError(f"User ID {guid} not found") from exc
    return tree


def get_person_link(guid: str) -> tuple[Optional[str], Optional[str]]:
    """Get the tree and the handle of the person a user is linked to.

    The tree is the user's tree, as stored, so it is empty for users of a
    single-tree setup. Unknown users have no link.
    """
    try:
        query = user_db.session.query(  # pylint: disable=no-member
            User.tree, User.person_handle
        )
        row = query.filter_by(id=guid).one_or_none()
    except StatementError:
        # not a valid user ID
        return None, None
    if row is None:
        return None, None
    return row.tree, row.person_handle


def move_person_links(tree: str, old_handle: str, new_handle: str) -> None:
    """Link the users of a tree linked to a person to another person instead.

    For person merges, where the person with `old_handle` is removed.
    """
    user_db.session.execute(  # pylint: disable=no-member
        sa.update(User)
        .where(_belongs_to_tree(tree), User.person_handle == old_handle)
        .values(person_handle=new_handle)
    )
    user_db.session.commit()  # pylint: disable=no-member


def get_role(guid: str) -> int:
    """Get the role of an existing user by GUID."""
    try:
        query = user_db.session.query(User.role)  # pylint: disable=no-member
        role = query.filter_by(id=guid).scalar()
    except StatementError as exc:
        raise ValueError(f"User ID {guid} not found") from exc
    if role is None:
        raise ValueError(f"User ID {guid} not found")
    return role


def delete_user(name: str) -> None:
    """Delete a user and their OIDC accounts and push subscriptions."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=name).scalar()
    if user is None:
        raise ValueError(f"User {name} not found")

    # Manually delete associated OIDC accounts first.
    # This is needed because SQLite does not enforce foreign key constraints by default.
    user_db.session.query(OIDCAccount).filter_by(
        user_id=user.id
    ).delete()  # pylint: disable=no-member
    user_db.session.query(PushSubscription).filter_by(
        user_id=user.id
    ).delete()  # pylint: disable=no-member

    user_db.session.delete(user)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def modify_user(
    name: str,
    name_new: Optional[str] = None,
    password: Optional[str] = None,
    fullname: Optional[str] = None,
    email: Optional[str] = None,
    role: Optional[int] = None,
    tree: Optional[str] = None,
    person_handle: Optional[str] = UNCHANGED,
) -> None:
    """Modify an existing user.

    `person_handle` None removes the link to a person. When the user moves to
    another tree, the link is removed unless a new one is given.
    """
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=name).one()
    if name_new is not None:
        user.name = name_new
    if password is not None:
        user.pwhash = hash_password(password)
        # a new password ends every existing session
        user.token_version = (user.token_version or 0) + 1
    if fullname is not None:
        user.fullname = fullname
    if email is not None:
        user.email = email
    if role is not None:
        if role < 0 <= (user.role or 0):
            # disabling an account ends every existing session
            user.token_version = (user.token_version or 0) + 1
        user.role = role
    if tree is not None:
        # in a single-tree setup, an empty tree is the configured tree
        if (tree or get_single_tree_id()) != (user.tree or get_single_tree_id()):
            # the handle means nothing in another tree
            user.person_handle = None
        user.tree = tree
    if person_handle is not UNCHANGED:
        user.person_handle = person_handle
    try:
        user_db.session.commit()  # pylint: disable=no-member
    except IntegrityError as exc:
        user_db.session.rollback()  # pylint: disable=no-member
        reason = str(exc.orig.args) if exc.orig else ""
        # Check for unique constraint violation on the username
        # PostgreSQL: "users_name_key" / SQLite: "users.name"
        if "users_name_key" in reason or "users.name" in reason:
            message = "User already exists"
            raise ValueError(message) from exc
        else:
            # Let unexpected database errors bubble up as IntegrityError
            # This will result in a 500 error, which is appropriate for
            # unexpected database issues
            raise


def authorized(username: str, password: str) -> bool:
    """Return true if the user can be authenticated."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        return False
    if user.role < 0:
        # users with negative roles cannot login!
        return False
    return verify_password(password=password, salt_hash=user.pwhash)


# Auth statuses returned by `get_auth_status`. Only revealed to the caller
# once the password has been verified, so a wrong-password guess never
# discloses whether an account exists or is unconfirmed/disabled.
AUTH_STATUS_OK = "ok"
AUTH_STATUS_INVALID_CREDENTIALS = "invalid_credentials"
AUTH_STATUS_ACCOUNT_UNCONFIRMED = "account_unconfirmed"
AUTH_STATUS_ACCOUNT_DISABLED = "account_disabled"


def get_auth_status(username: str, password: str) -> str:
    """Return the authentication status for a username/password pair."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None or not verify_password(password=password, salt_hash=user.pwhash):
        return AUTH_STATUS_INVALID_CREDENTIALS
    if user.role == ROLE_UNCONFIRMED:
        return AUTH_STATUS_ACCOUNT_UNCONFIRMED
    if user.role < 0:
        return AUTH_STATUS_ACCOUNT_DISABLED
    return AUTH_STATUS_OK


def get_pwhash(username: str) -> str:
    """Return the current hashed password."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).one()
    return user.pwhash


def _get_user_detail(
    user, include_guid: bool = False, include_oidc_accounts: bool = False
):
    details = {
        "name": user.name,
        "email": user.email,
        "full_name": user.fullname,
        "role": user.role,
        "tree": user.tree,
        "person_handle": user.person_handle,
    }
    if include_guid:
        details["user_id"] = user.id
    if include_oidc_accounts:
        oidc_accounts = get_user_oidc_accounts(user.id)
        details["oidc_accounts"] = oidc_accounts
        # Add a simplified account source summary for frontend display
        if oidc_accounts:
            oidc_name = current_app.config.get("OIDC_NAME") or "Custom OIDC"
            details["account_source"] = oidc_name
        else:
            details["account_source"] = "Local"
    return details


def get_user_details(
    username: str, include_guid: bool = False
) -> Optional[Dict[str, Any]]:
    """Return details about a user."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        return None
    return _get_user_detail(user, include_guid=include_guid)


def normalize_access_token_scope(scope: str) -> str:
    """Validate and normalize a persistent access token scope."""
    normalized_scope = (scope or "").strip().casefold()
    if normalized_scope not in ACCESS_TOKEN_SCOPES:
        raise ValueError("Unsupported access token scope")
    return normalized_scope


def _normalize_single_token_scope(scope: str) -> str:
    """Normalize a scope that has a single token per user, or raise."""
    scope = normalize_access_token_scope(scope)
    if scope in ACCESS_TOKEN_SCOPES_MULTIPLE:
        raise ValueError("Access token scope allows several tokens per user")
    return scope


def _normalize_multiple_token_scope(scope: str) -> str:
    """Normalize a scope that allows several tokens per user, or raise."""
    scope = normalize_access_token_scope(scope)
    if scope not in ACCESS_TOKEN_SCOPES_MULTIPLE:
        raise ValueError("Access token scope allows a single token per user")
    return scope


def _hash_string(value: str) -> str:
    """Return the deterministic SHA-256 hash of a UTF-8 string."""
    return sha256(value.encode("utf-8")).hexdigest()


def has_user_access_token(username: str, scope: str) -> bool:
    """Return whether an active persistent access token exists for user+scope."""
    scope = _normalize_single_token_scope(scope)
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        raise ValueError("User does not exist")
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    access_token = query.filter(  # pylint: disable=no-member
        AccessToken.user_id == user.id,
        AccessToken.scope == scope,
        AccessToken.token_hash.isnot(None),
        AccessToken.revoked_at.is_(None),
    ).scalar()
    return access_token is not None


def rotate_user_access_token(username: str, scope: str) -> str:
    """Generate and persist a new token value for user+scope."""
    scope = _normalize_single_token_scope(scope)
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        raise ValueError("User does not exist")
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    access_token = query.filter_by(user_id=user.id, scope=scope).scalar()
    for _ in range(5):
        token = secrets.token_urlsafe(32)
        token_hash = _hash_string(token)
        if access_token is None:
            access_token = AccessToken(user_id=user.id, scope=scope)
            user_db.session.add(access_token)  # pylint: disable=no-member
        access_token.token_hash = token_hash
        access_token.revoked_at = None
        access_token.updated_at = datetime.utcnow()
        try:
            user_db.session.commit()  # pylint: disable=no-member
            return token
        except IntegrityError:
            user_db.session.rollback()  # pylint: disable=no-member
            # Retry if token collided, or if concurrent insert happened.
            access_token = query.filter_by(user_id=user.id, scope=scope).scalar()
    raise ValueError("Could not generate a unique access token")


def revoke_user_access_token(username: str, scope: str) -> None:
    """Revoke token value for user+scope."""
    scope = _normalize_single_token_scope(scope)
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        raise ValueError("User does not exist")
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    access_token = query.filter_by(user_id=user.id, scope=scope).scalar()
    if access_token is None:
        return
    access_token.token_hash = None
    access_token.revoked_at = datetime.utcnow()
    access_token.updated_at = datetime.utcnow()
    user_db.session.commit()  # pylint: disable=no-member


class AccessTokenConflictError(ValueError):
    """Raised when a token can't be created due to the user's existing tokens."""


def list_user_access_tokens(username: str, scope: str) -> list["AccessToken"]:
    """Return a user's tokens for a scope with several tokens, oldest first."""
    scope = _normalize_multiple_token_scope(scope)
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).scalar()
    if user is None:
        raise ValueError("User does not exist")
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    return (
        query.filter(
            AccessToken.user_id == user.id,
            AccessToken.scope == scope,
            AccessToken.token_hash.isnot(None),
        )
        .order_by(AccessToken.id)
        .all()
    )


def create_user_access_token(
    username: str, scope: str, label: str
) -> tuple["AccessToken", str]:
    """Create a labelled token for a scope with several tokens per user.

    Return the new row and the token value, which is not stored and can't be
    retrieved later. Raise ``AccessTokenConflictError`` if the user already
    has a token with that label, or the maximum number of tokens.
    """
    scope = _normalize_multiple_token_scope(scope)
    if not label:
        raise ValueError("Access token label must not be empty")
    existing = list_user_access_tokens(username, scope)
    if any(other.label == label for other in existing):
        raise AccessTokenConflictError("An access token with this label exists")
    # Best effort: concurrent requests can exceed the limit slightly. It only
    # keeps the table from growing without bound, so this isn't worth a lock.
    if len(existing) >= ACCESS_TOKEN_MAX_PER_SCOPE:
        raise AccessTokenConflictError("Maximum number of access tokens reached")
    user_id = get_guid(username)
    for _ in range(5):
        token = secrets.token_urlsafe(32)
        access_token = AccessToken(
            user_id=user_id,
            scope=scope,
            label=label,
            token_hash=_hash_string(token),
        )
        user_db.session.add(access_token)  # pylint: disable=no-member
        try:
            user_db.session.commit()  # pylint: disable=no-member
            return access_token, token
        except IntegrityError:
            user_db.session.rollback()  # pylint: disable=no-member
            # Retry if the token collided, but not if a concurrent request
            # created a token with the same label.
            if any(
                other.label == label
                for other in list_user_access_tokens(username, scope)
            ):
                raise AccessTokenConflictError(
                    "An access token with this label exists"
                ) from None
    raise ValueError("Could not generate a unique access token")


def delete_user_access_token(username: str, scope: str, token_id: int) -> bool:
    """Delete a token of a scope with several tokens per user.

    Return whether the user had a token with that ID in that scope.
    """
    scope = _normalize_multiple_token_scope(scope)
    user_id = get_guid(username)
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    deleted = query.filter_by(id=token_id, user_id=user_id, scope=scope).delete()
    user_db.session.commit()  # pylint: disable=no-member
    return deleted > 0


def mark_access_token_used(token: str, scope: str) -> None:
    """Record that a persistent access token was just used."""
    scope = normalize_access_token_scope(scope)
    query = user_db.session.query(AccessToken)  # pylint: disable=no-member
    query.filter_by(token_hash=_hash_string(token), scope=scope).update(
        {AccessToken.last_used_at: datetime.utcnow()}
    )
    user_db.session.commit()  # pylint: disable=no-member


def get_user_from_access_token(token: str, scope: str) -> Optional["User"]:
    """Return user matching persistent access token value and scope."""
    if not token:
        return None
    scope = normalize_access_token_scope(scope)
    token_hash = _hash_string(token)
    query = user_db.session.query(User)  # pylint: disable=no-member
    return (
        query.join(AccessToken, AccessToken.user_id == User.id)
        .filter(
            AccessToken.scope == scope,
            AccessToken.token_hash == token_hash,
            AccessToken.token_hash.isnot(None),
            AccessToken.revoked_at.is_(None),
        )
        .scalar()
    )


def upsert_user_push_subscription(
    user_id: Union[str, uuid.UUID],
    endpoint: str,
    p256dh: str,
    auth: str,
) -> None:
    """Create or update a Web Push subscription for a user.

    Push endpoints identify browser subscriptions globally. If a browser is
    reused by another account, ownership is transferred to the current user so
    the previous account cannot continue sending notifications to that device.
    """
    user_id = uuid.UUID(str(user_id))
    endpoint_hash = _hash_string(endpoint)
    for attempt in range(2):
        query = user_db.session.query(PushSubscription)  # pylint: disable=no-member
        subscription = query.filter_by(endpoint_hash=endpoint_hash).scalar()
        if subscription is None or subscription.user_id != user_id:
            count = query.filter_by(user_id=user_id).count()
            if count >= MAX_PUSH_SUBSCRIPTIONS_PER_USER:
                oldest = (
                    query.filter_by(user_id=user_id)
                    .order_by(PushSubscription.id.asc())
                    .first()
                )
                if oldest is not None:
                    user_db.session.delete(oldest)  # pylint: disable=no-member
        if subscription is None:
            subscription = PushSubscription(
                user_id=user_id,
                endpoint=endpoint,
                endpoint_hash=endpoint_hash,
            )
            user_db.session.add(subscription)  # pylint: disable=no-member

        subscription.user_id = user_id
        subscription.endpoint = endpoint
        subscription.p256dh = p256dh
        subscription.auth = auth
        try:
            user_db.session.commit()  # pylint: disable=no-member
            return
        except IntegrityError:
            user_db.session.rollback()  # pylint: disable=no-member
            if attempt == 1:
                raise


def delete_user_push_subscription(
    user_id: Union[str, uuid.UUID], endpoint: str
) -> bool:
    """Delete a user's Web Push subscription by endpoint."""
    user_id = uuid.UUID(str(user_id))
    endpoint_hash = _hash_string(endpoint)
    subscription = (
        user_db.session.query(PushSubscription)  # pylint: disable=no-member
        .filter_by(user_id=user_id, endpoint_hash=endpoint_hash)
        .scalar()
    )
    if subscription is None:
        return False
    user_db.session.delete(subscription)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member
    return True


def get_all_user_details(
    tree: str | None,
    all_trees: bool = False,
    include_guid: bool = False,
    include_oidc_accounts: bool = False,
) -> List[Dict[str, Any]]:
    """Return details about all users.

    If all_trees is True, return all users regardless of tree.
    Otherwise, return the users of the given tree - and if tree is None or
    empty, only the users that have no tree.

    Never pass tree=None to mean "all trees": a caller passing a tree ID
    obtained from a JWT can legitimately get None (site admins have no tree),
    and that must not silently widen the query to every tree. Pass
    all_trees=True to say so explicitly.

    In a single-tree setup, the configured tree's users include the users
    without a tree, see gramps_webapi.single_tree.
    If include_oidc_accounts is True, include OIDC provider information.
    """
    users = _get_users_query(tree=tree, all_trees=all_trees).all()
    return [
        _get_user_detail(
            user, include_guid=include_guid, include_oidc_accounts=include_oidc_accounts
        )
        for user in users
    ]


def get_user_details_page(
    tree: str | None,
    all_trees: bool = False,
    user_id: uuid.UUID | None = None,
    roles: Sequence[int] | None = None,
    page: int | None = None,
    pagesize: int = 20,
    include_guid: bool = False,
    include_oidc_accounts: bool = False,
) -> tuple[List[Dict[str, Any]], int]:
    """Return details about the matching users, sorted by name, and their count.

    The tree scope arguments work as in get_all_user_details(). The users can
    additionally be filtered by ID and by role. If page is given, only that
    page of the result is returned; the count is always the total count.
    """
    query = _get_users_query(tree=tree, all_trees=all_trees)
    if user_id is not None:
        query = query.filter(User.id == user_id)
    if roles is not None:
        query = query.filter(User.role.in_(roles))
    total_count = query.count()
    query = query.order_by(User.name)
    if page is not None:
        query = query.offset((page - 1) * pagesize).limit(pagesize)
    details = [
        _get_user_detail(
            user, include_guid=include_guid, include_oidc_accounts=include_oidc_accounts
        )
        for user in query.all()
    ]
    return details, total_count


def _get_users_query(tree: str | None, all_trees: bool):
    """Return a query for the users in scope, see get_all_user_details()."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    if not all_trees:
        if not tree:
            query = query.filter(_is_treeless())
        else:
            query = query.filter(_belongs_to_tree(tree))
    return query


def _is_treeless():
    """Return a filter for users without a tree."""
    # treat "" and NULL equally, like fill_tree()
    return coalesce(User.tree, "") == ""


def _belongs_to_tree(tree: str):
    """Return a filter for the users of a tree, see gramps_webapi.single_tree."""
    if treeless_users_belong_to(tree):
        return sa.or_(User.tree == tree, _is_treeless())
    return User.tree == tree


def get_permissions(username: str, tree: str | None) -> Set[str]:
    """Get the permissions of a given user.

    `tree` can be None for site admins, who are not tied to a tree.
    """
    query = user_db.session.query(User)  # pylint: disable=no-member
    user = query.filter_by(name=username).one()
    permissions = PERMISSIONS[user.role].copy()
    # check & add chat permissions
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj = query.filter_by(id=tree).scalar()
    if tree_obj and tree_obj.min_role_ai is not None:
        if user.role >= tree_obj.min_role_ai:
            permissions.add(PERM_USE_CHAT)
    return permissions


def get_owner_emails(tree: str, include_admins: bool = False) -> List[str]:
    """Get e-mail addresses of all tree owners (and optionally include site admins)."""
    query = user_db.session.query(User)  # pylint: disable=no-member
    query = query.filter(_belongs_to_tree(tree))
    if include_admins:
        query = query.filter(sa.or_(User.role == ROLE_OWNER, User.role == ROLE_ADMIN))
    else:
        query = query.filter_by(role=ROLE_OWNER)
    users = query.all()
    return [user.email for user in users if user.email]


def get_number_users(
    tree: Optional[str] = None, roles: Optional[Sequence[int]] = None
) -> int:
    """Get the number of users in the database.

    Optionally, provide an iterable of numeric roles and/or a tree ID.
    """
    query = user_db.session.query(User)  # pylint: disable=no-member
    if roles is not None:
        query = query.filter(User.role.in_(roles))
    if tree is not None:
        query = query.filter(_belongs_to_tree(tree))
    return query.count()


def fill_tree(tree: str) -> None:
    """Fill the tree column with a tree ID, if empty."""
    (
        user_db.session.query(User)  # pylint: disable=no-member
        .filter(coalesce(User.tree, "") == "")  # treat "" and NULL equally
        .update({User.tree: tree}, synchronize_session=False)
    )
    user_db.session.commit()  # pylint: disable=no-member


def config_get(key: str) -> Optional[str]:
    """Get a single config item."""
    query = user_db.session.query(Config)  # pylint: disable=no-member
    config = query.filter_by(key=key).scalar()
    if config is None:
        return None
    return config.value


def config_get_all() -> Dict[str, str | None]:
    """Get all config items as dictionary."""
    query = user_db.session.query(Config)  # pylint: disable=no-member
    configs = query.all()
    return {c.key: c.value for c in configs}


def config_set(key: str, value: str) -> None:
    """Set a config item."""
    if key not in DB_CONFIG_ALLOWED_KEYS:
        raise ValueError("Config key not allowed.")
    query = user_db.session.query(Config)  # pylint: disable=no-member
    config = query.filter_by(key=key).scalar()
    if config is None:  # does not exist, create
        config = Config(key=str(key), value=str(value))
    else:  # exists, update
        config.value = str(value)
    user_db.session.add(config)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def config_delete(key: str) -> None:
    """Delete a config item."""
    query = user_db.session.query(Config)  # pylint: disable=no-member
    config = query.filter_by(key=key).scalar()
    if config is not None:
        user_db.session.delete(config)  # pylint: disable=no-member
        user_db.session.commit()  # pylint: disable=no-member


def get_tree_usage(tree: str) -> Optional[dict[str, int | None]]:
    """Get tree usage info."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj: Tree = query.filter_by(id=tree).scalar()
    if tree_obj is None:
        return None
    return {
        "quota_media": tree_obj.quota_media,
        "quota_people": tree_obj.quota_people,
        "quota_ai": tree_obj.quota_ai,
        "usage_media": tree_obj.usage_media,
        "usage_people": tree_obj.usage_people,
        "usage_ai": tree_obj.usage_ai,
    }


def get_tree_permissions(tree: str) -> Optional[dict[str, int | None]]:
    """Get tree permissions."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj: Tree = query.filter_by(id=tree).scalar()
    if tree_obj is None:
        return None
    return {"min_role_ai": tree_obj.min_role_ai}


def set_tree_usage(
    tree: str,
    usage_media: Optional[int] = None,
    usage_people: Optional[int] = None,
    usage_ai: Optional[int] = None,
) -> None:
    """Set the tree usage data."""
    if usage_media is None and usage_people is None and usage_ai is None:
        return
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj: Tree = query.filter_by(id=tree).scalar()
    if not tree_obj:
        tree_obj = Tree(id=tree)
    if usage_media is not None:
        tree_obj.usage_media = usage_media
    if usage_people is not None:
        tree_obj.usage_people = usage_people
    if usage_ai is not None:
        tree_obj.usage_ai = usage_ai
    user_db.session.add(tree_obj)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def add_tree_usage_media(tree: str, size: int) -> None:
    """Add `size` bytes to the tree's media usage.

    Done atomically in the database, so concurrent uploads don't lose each
    other's increment. An unknown usage is left alone, as the next quota check
    computes it from scratch.
    """
    statement = (
        sa.update(Tree)
        .where(Tree.id == tree, Tree.usage_media.is_not(None))
        .values(usage_media=Tree.usage_media + size)
    )
    user_db.session.execute(statement)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def set_tree_details(
    tree: str,
    quota_media: Optional[int] = UNCHANGED,
    quota_people: Optional[int] = UNCHANGED,
    quota_ai: Optional[int] = UNCHANGED,
    min_role_ai: Optional[int] = UNCHANGED,
) -> None:
    """Set the tree details like quotas and minimum role for chat.

    A quota of None removes the limit, and a `min_role_ai` of None disables
    chat for everyone. Details that are not given are left alone.
    """
    details = {
        "quota_media": quota_media,
        "quota_people": quota_people,
        "quota_ai": quota_ai,
        "min_role_ai": min_role_ai,
    }
    changes = {key: val for key, val in details.items() if val is not UNCHANGED}
    if not changes:
        return
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj = query.filter_by(id=tree).scalar()
    if not tree_obj:
        tree_obj = Tree(id=tree)
    for key, value in changes.items():
        setattr(tree_obj, key, value)
    user_db.session.add(tree_obj)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def disable_enable_tree(tree: str, disabled: bool) -> None:
    """Disable or enable a tree."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj = query.filter_by(id=tree).scalar()
    if not tree_obj:
        tree_obj = Tree(id=tree)
    tree_obj.enabled = 0 if disabled else 1
    user_db.session.add(tree_obj)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def is_tree_disabled(tree: str) -> bool:
    """Check if tree is disabled."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj = query.filter_by(id=tree).scalar()
    if not tree_obj:
        return False
    return tree_obj.enabled == 0


def get_tree_config(tree: str) -> dict:
    """Get the tree config blob (returns empty dict if not set)."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj: Tree = query.filter_by(id=tree).scalar()
    if tree_obj is None:
        return {}
    return tree_obj.config or {}


def get_tree_config_name_format(tree: str) -> Optional[str]:
    """Get the name format from the tree config, or None if it is not set."""
    # needed by most requests, so don't load the whole config, which can be large
    query = user_db.session.query(  # pylint: disable=no-member
        Tree.config["name_format"]
    )
    name_format = query.filter(Tree.id == tree).scalar()
    # configs stored before this key was validated can hold any JSON type
    return name_format if isinstance(name_format, str) and name_format else None


def set_tree_config(tree: str, config: dict) -> None:
    """Replace the tree config blob."""
    query = user_db.session.query(Tree)  # pylint: disable=no-member
    tree_obj = query.filter_by(id=tree).scalar()
    if not tree_obj:
        tree_obj = Tree(id=tree)
    tree_obj.config = config
    user_db.session.add(tree_obj)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def create_oidc_account(
    user_id: str, provider_id: str, subject_id: str, email: Optional[str] = None
) -> None:
    """Create a new OIDC account association."""
    oidc_account = OIDCAccount(
        user_id=user_id,
        provider_id=provider_id,
        subject_id=subject_id,
        email=email,
    )
    user_db.session.add(oidc_account)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member


def get_oidc_account(provider_id: str, subject_id: str) -> Optional[str]:
    """Get user ID by OIDC provider_id and subject_id."""
    query = user_db.session.query(OIDCAccount.user_id)  # pylint: disable=no-member
    oidc_account = query.filter_by(
        provider_id=provider_id, subject_id=subject_id
    ).scalar()
    return oidc_account


def get_user_oidc_accounts(user_id: str) -> List[Dict[str, Any]]:
    """Get all OIDC accounts associated with a user."""
    query = user_db.session.query(OIDCAccount)  # pylint: disable=no-member
    oidc_accounts = query.filter_by(user_id=user_id).all()
    return [
        {
            "id": account.id,
            "provider_id": account.provider_id,
            "subject_id": account.subject_id,
            "email": account.email,
            "created_at": account.created_at,
        }
        for account in oidc_accounts
    ]


# Results of `unlink_oidc_account`.
UNLINKED = "unlinked"
UNLINK_NOT_FOUND = "not_found"
UNLINK_LAST = "last"


def unlink_oidc_account(user_id: str, account_id: int, allow_last: bool) -> str:
    """Remove one of a user's OIDC accounts.

    The last one is only removed if `allow_last` is true. Two unlinks at once
    must not remove the last two, so the check runs under a write lock.
    """
    # A no-op update takes the write lock before reading: it locks the user's
    # rows in PostgreSQL and the database in SQLite, where SELECT ... FOR UPDATE
    # does nothing. A concurrent unlink waits for it and then reads the result.
    user_db.session.execute(  # pylint: disable=no-member
        sa.update(OIDCAccount)
        .where(OIDCAccount.user_id == user_id)
        .values(provider_id=OIDCAccount.provider_id)
    )
    accounts = (
        user_db.session.query(OIDCAccount)  # pylint: disable=no-member
        .filter_by(user_id=user_id)
        .all()
    )
    account = next((a for a in accounts if a.id == account_id), None)
    if account is None:
        user_db.session.rollback()  # pylint: disable=no-member
        return UNLINK_NOT_FOUND
    if len(accounts) == 1 and not allow_last:
        user_db.session.rollback()  # pylint: disable=no-member
        return UNLINK_LAST
    user_db.session.delete(account)  # pylint: disable=no-member
    user_db.session.commit()  # pylint: disable=no-member
    return UNLINKED


class UserMergeError(ValueError):
    """Raised when two users can't be merged."""


def _free_label(label: str, taken: set[str]) -> str:
    """Return the label, or the label with a number appended, not in `taken`."""
    if label not in taken:
        return label
    number = 2
    while True:
        suffix = f" ({number})"
        candidate = label[: ACCESS_TOKEN_LABEL_MAX_LENGTH - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        number += 1


def merge_users(
    source_id: str,
    target_id: str,
    source_tree: Optional[str],
    target_tree: Optional[str],
) -> None:
    """Merge the source user into the target user and delete the source.

    The target keeps its own name, password, e-mail address, role and tree.
    The source's OIDC accounts, persistent access tokens, push subscriptions
    and tasks move to the target. Raise `ValueError` if a user doesn't exist
    and `UserMergeError` if they can't be merged.

    The caller checks that the users belong to the same tree, which needs the
    app's tree configuration, and passes the trees it checked, as stored for
    the users. The merge is refused if either has changed in the meantime.
    """
    session = user_db.session  # pylint: disable=no-member
    if str(source_id) == str(target_id):
        raise UserMergeError("Cannot merge a user into itself")
    # A no-op update takes the write lock before reading, as in
    # `unlink_oidc_account`. Locking in a fixed order keeps two merges in
    # opposite directions from deadlocking in PostgreSQL.
    for user_id in sorted([str(source_id), str(target_id)]):
        session.execute(
            sa.update(User).where(User.id == user_id).values(name=User.name)
        )
    source = session.query(User).filter_by(id=source_id).scalar()
    target = session.query(User).filter_by(id=target_id).scalar()
    if source is None or target is None:
        session.rollback()
        raise ValueError("User not found")
    if source.tree != source_tree or target.tree != target_tree:
        session.rollback()
        raise UserMergeError("A user's tree has changed")
    if (source.role or 0) > (target.role or 0):
        session.rollback()
        raise UserMergeError("The user to merge has a higher role than the target")

    try:
        # The children are moved explicitly, as SQLite doesn't enforce the foreign
        # keys here (see `delete_user`).
        session.execute(
            sa.update(OIDCAccount)
            .where(OIDCAccount.user_id == source.id)
            .values(user_id=target.id)
        )
        session.execute(
            sa.update(PushSubscription)
            .where(PushSubscription.user_id == source.id)
            .values(user_id=target.id)
        )
        session.execute(
            sa.update(TaskTree)
            .where(TaskTree.user_id == str(source.id))
            .values(user_id=str(target.id))
        )

        target_tokens = session.query(AccessToken).filter_by(user_id=target.id).all()
        source_tokens = session.query(AccessToken).filter_by(user_id=source.id).all()
        for token in source_tokens:
            others = [other for other in target_tokens if other.scope == token.scope]
            if token.scope in ACCESS_TOKEN_SCOPES_MULTIPLE:
                # The maximum number of tokens can be exceeded here, as when
                # creating tokens concurrently; it only limits the table's size.
                # The source's other labels are taken as well: those not
                # clashing with the target's keep their name, and a renamed
                # token never clashes with one of the source's.
                taken = {other.label for other in others} | {
                    other.label
                    for other in source_tokens
                    if other is not token
                    and other.scope == token.scope
                    and other.user_id == source.id
                }
                token.label = _free_label(token.label, taken)
            elif token.token_hash is None or any(
                other.token_hash is not None for other in others
            ):
                # one token per user: keep the target's active one
                session.delete(token)
                continue
            else:
                # the target has none, or only a revoked one, which must be
                # gone before the move, for the unique constraint
                for other in others:
                    session.delete(other)
                session.flush()
            token.user_id = target.id
            target_tokens.append(token)

        # move the tokens before the user is deleted, which would cascade in
        # PostgreSQL
        session.flush()
        session.delete(source)
        session.commit()
    except Exception:
        session.rollback()
        raise


class User(user_db.Model):  # type: ignore
    """User table class for sqlalchemy."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(GUID, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String, unique=True, nullable=False)
    email: Mapped[str | None] = mapped_column(sa.String, index=True)
    fullname: Mapped[str | None] = mapped_column(sa.String)
    pwhash: Mapped[str] = mapped_column(sa.String, nullable=False)
    # nullable in the schema, but always set via the default
    role: Mapped[int] = mapped_column(sa.Integer, nullable=True, default=0)
    tree: Mapped[str | None] = mapped_column(sa.String, index=True)
    # copied into refresh tokens; increasing it makes all existing ones invalid
    token_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    # handle of the person in the user's tree that this user is; set by owners
    person_handle: Mapped[str | None] = mapped_column(sa.String)

    def __repr__(self):
        """Return string representation of instance."""
        return f"<User(name='{self.name}', fullname='{self.fullname}')>"


class AccessToken(user_db.Model):  # type: ignore
    """Persistent user access token table class for sqlalchemy."""

    __tablename__ = "access_tokens"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    token_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, server_default=sa.func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
    # empty for scopes with a single token per user
    label: Mapped[str] = mapped_column(
        sa.String(ACCESS_TOKEN_LABEL_MAX_LENGTH),
        nullable=False,
        default="",
        server_default="",
    )
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)

    __table_args__ = (
        sa.UniqueConstraint(
            "user_id", "scope", "label", name="uq_access_tokens_user_scope_label"
        ),
        sa.Index("ix_access_tokens_token_hash", "token_hash", unique=True),
        # Token IDs are used to revoke tokens, so they must never be reused,
        # which SQLite does for the highest ID without AUTOINCREMENT.
        {"sqlite_autoincrement": True},
    )

    def __repr__(self):
        """Return string representation of instance."""
        return (
            f"<AccessToken(user_id='{self.user_id}', scope='{self.scope}', "
            f"revoked_at='{self.revoked_at}')>"
        )


class PushSubscription(user_db.Model):  # type: ignore
    """Browser Web Push subscription table class for SQLAlchemy."""

    __tablename__ = "push_subscriptions"

    id = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    user_id = mapped_column(
        GUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    endpoint = mapped_column(sa.Text, nullable=False)
    endpoint_hash = mapped_column(
        sa.String(64), nullable=False, unique=True, index=True
    )
    p256dh = mapped_column(sa.Text, nullable=False)
    auth = mapped_column(sa.Text, nullable=False)

    def __repr__(self):
        """Return a representation that does not expose subscription secrets."""
        return f"<PushSubscription(id='{self.id}', user_id='{self.user_id}')>"


class Config(user_db.Model):  # type: ignore
    """Config table class for sqlalchemy."""

    __tablename__ = "configuration"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    key: Mapped[str] = mapped_column(sa.String, unique=True, nullable=False)
    value: Mapped[str | None] = mapped_column(sa.String)

    def __repr__(self):
        """Return string representation of instance."""
        return f"<Config(key='{self.key}', value='{self.value}')>"


class Tree(user_db.Model):  # type: ignore
    """Config table class for sqlalchemy."""

    __tablename__ = "trees"

    id: Mapped[str] = mapped_column(sa.String, primary_key=True)
    quota_media: Mapped[int | None] = mapped_column(sa.BigInteger)
    quota_people: Mapped[int | None] = mapped_column(sa.Integer)
    quota_ai: Mapped[int | None] = mapped_column(sa.Integer)
    usage_media: Mapped[int | None] = mapped_column(sa.BigInteger)
    usage_people: Mapped[int | None] = mapped_column(sa.Integer)
    usage_ai: Mapped[int | None] = mapped_column(sa.Integer)
    min_role_ai: Mapped[int | None] = mapped_column(sa.Integer)
    enabled: Mapped[int | None] = mapped_column(
        sa.Integer, default=1, server_default="1"
    )
    config: Mapped[dict | None] = mapped_column(sa.JSON, nullable=True)

    def __repr__(self):
        """Return string representation of instance."""
        return f"<Tree(id='{self.id}')>"


class OIDCAccount(user_db.Model):  # type: ignore
    """OIDC account association table for secure provider_id and subject_id mapping."""

    __tablename__ = "oidc_accounts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    subject_id: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    email: Mapped[str | None] = mapped_column(sa.String(255), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, server_default=sa.func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint(
            "provider_id", "subject_id", name="uq_oidc_provider_subject"
        ),
    )

    def __repr__(self):
        """Return string representation of instance."""
        return f"<OIDCAccount(provider_id='{self.provider_id}', subject_id='{self.subject_id}', user_id='{self.user_id}')>"


class TaskTree(user_db.Model):  # type: ignore
    """Lifecycle of a background task: the source of truth for its state.

    See gramps_webapi/util/task_state.py. ``lock_key`` is set only while the task is
    active, so the unique constraint on (tree, lock_key) allows one active
    task per tree and key, while finished tasks and unlocked tasks (NULL key)
    never conflict.
    """

    __tablename__ = "task_tree"

    task_id: Mapped[str] = mapped_column(sa.String(155), primary_key=True)
    tree: Mapped[str | None] = mapped_column(sa.String, index=True)
    user_id: Mapped[str | None] = mapped_column(sa.String, index=True)
    name: Mapped[str] = mapped_column(sa.String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, server_default=sa.func.now()
    )
    # queued / running / succeeded / failed / lost; unknown for rows
    # recorded before the lifecycle was tracked here
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, server_default="unknown"
    )
    lock_key: Mapped[str | None] = mapped_column(sa.String(64))
    rerun: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    # JSON: progress while running, return value or error payload when done
    result: Mapped[str | None] = mapped_column(sa.Text)

    __table_args__ = (
        sa.UniqueConstraint("tree", "lock_key", name="uq_task_tree_tree_lock_key"),
    )

    def __repr__(self):
        """Return string representation of instance."""
        return f"<TaskTree(task_id='{self.task_id}', tree='{self.tree}', name='{self.name}')>"
