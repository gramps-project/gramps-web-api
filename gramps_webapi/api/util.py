#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2024      David Straub
# Copyright (C) 2026           Douglas Blank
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

"""Utility functions."""

from __future__ import annotations

import copy
import io
import json
import logging
import os
import smtplib
import socket
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http import HTTPStatus
from typing import Any, BinaryIO, Iterator, NoReturn, Optional, Sequence

import gramps.gen.lib
from celery import Task
from flask import (
    Response,
    abort,
    current_app,
    g,
    has_app_context,
    jsonify,
    make_response,
)
from flask_jwt_extended import get_jwt, get_jwt_identity
from flask_jwt_extended.exceptions import WrongTokenError
from gramps.cli.clidbman import NAME_FILE, CLIDbManager
from gramps.gen.config import config
from gramps.gen.const import GRAMPS_LOCALE
from gramps.gen.datehandler import get_date_formats
from gramps.gen.db.base import DbReadBase
from gramps.gen.db.dbconst import DBBACKEND
from gramps.gen.db.exceptions import DbUpgradeRequiredError
from gramps.gen.dbstate import DbState
from gramps.gen.lib.json_utils import data_to_object, object_to_dict
from gramps.gen.proxy.proxybase import ProxyDbBase
from gramps.gen.user import User, UserBase
from gramps.gen.utils.grampslocale import GrampsLocale
from marshmallow import RAISE
from webargs.flaskparser import FlaskParser
from werkzeug.exceptions import HTTPException
from werkzeug.security import safe_join

from ..auth import config_get, get_tree, get_tree_usage, set_tree_usage
from ..auth.const import PERM_VIEW_PRIVATE
from ..const import (
    DB_CONFIG_ALLOWED_KEYS,
    LOCALE_MAP,
    PRIMARY_GRAMPS_OBJECTS,
    TREE_MULTI,
)
from ..dbmanager import WebDbManager
from ..util.task_state import progress_reporter
from .access import AccessPolicy, RestrictedDb
from .auth import has_permissions


class Parser(FlaskParser):
    # raise in case of unknown query arguments
    DEFAULT_UNKNOWN_BY_LOCATION = {"query": RAISE}

    def handle_error(self, error, req, schema, *, error_status_code, error_headers):
        status_code = error_status_code or self.DEFAULT_VALIDATION_STATUS
        pretty_message = "".join([c for c in str(error.messages) if c not in "{}[]()'"])
        payload = {
            "error": {
                "code": status_code,
                "message": pretty_message,
                "messages": error.messages,
            }
        }
        abort(
            make_response(jsonify(payload), status_code),
            exc=error,
            messages=error.messages,
            schema=schema,
            headers=error_headers,
        )


parser = Parser()
use_args = parser.use_args


class InfoCollectorMixin:
    """Mixin collecting `info` and `warn` messages instead of discarding them.

    Gramps delivers end-of-run reports - most notably the GEDCOM import report
    listing every line that could not be parsed - by calling `User.info()`,
    whose default implementation does nothing. Importers also call
    `User.warn()` for problems they work around, like an outdated Gramps XML
    version or a GEDCOM file exported by Legacy. Classes using this mixin keep
    both kinds of message, in the order they were emitted, in `info_messages`
    so they can be returned to the client.
    """

    info_messages: list[str]

    def info(self, msg1, infotext, parent=None, monospaced=False) -> None:
        """Collect information intended for the user."""
        self._collect(msg1, infotext)

    def warn(self, title, warning="") -> None:
        """Collect a warning intended for the user."""
        self._collect(title, warning)

    def _collect(self, *parts) -> None:
        """Join the non-empty parts into one message and keep it."""
        message = "\n".join(str(part) for part in parts if part)
        if message:
            self.info_messages.append(message)


class ErrorRaisingMixin:
    """Mixin turning error notifications into an aborted request.

    Gramps importers report a fatal problem by calling `User.notify_error()`
    and then returning `None`. The default implementation discards the
    message, which would leave only a generic failure without the reason.

    Some importers also report a problem they recovered from this way, like
    the CSV importer's unresolved references after committing its data. If
    `error_messages` is a list, the messages are collected there instead, and
    the caller decides from the importer's return value whether it failed.

    The messages usually embed the path of the file being processed. If
    `hidden_dir` is set, it is stripped from them, so the server's directory
    layout ends up neither in the response nor in the logs.
    """

    hidden_dir: str | None = None
    error_messages: list[str] | None = None

    def notify_error(self, title: str, error: str = "") -> None:
        """Notify the user of an error."""
        message = f"{title}\n\n{error}"
        if self.hidden_dir:
            message = message.replace(self.hidden_dir + os.sep, "")
        if self.error_messages is not None:
            self.error_messages.append(message.strip())
            return
        abort_with_message(HTTPStatus.INTERNAL_SERVER_ERROR, message)

    def notify_db_error(self, error: str) -> None:
        """Notify the user of a DB error."""
        self.notify_error(title="Low level database corruption detected", error=error)

    def notify_db_repair(self, error: str) -> None:
        """Notify the user their DB might need repair."""
        self.notify_error(title="Error detected in database.", error=error)


class ImportUser(ErrorRaisingMixin, InfoCollectorMixin, User):
    """Silent user collecting info messages, for imports without a task."""

    def __init__(self, *args, **kwargs):
        """Init."""
        User.__init__(self, *args, **kwargs)
        self.info_messages = []


class UserTaskProgress(ErrorRaisingMixin, InfoCollectorMixin, UserBase):
    """Web API specific implementation of `gramps.gen.user.UserBase`.

    Needed for implementing progress displays. This has nothing
    to do with Gramps Web API user management."""

    def __init__(self, task: Task):
        """Init."""
        UserBase.__init__(
            self, callback=self._callback, error=None, uistate=None, dbstate=None
        )
        self.task = task
        self._report = progress_reporter()
        self.steps = 0
        self.current_step = 0
        self.progress_title = ""
        self.progress_message = ""
        self.info_messages = []

    def _update_state(self, meta: dict) -> None:
        """Report progress, unless running outside a tracked task."""
        self._report(meta)

    def _callback(self, percentage, text=None):
        """Report only the percentage."""
        if percentage >= 0 and percentage < 100:
            self._update_state({"progress": percentage / 100})

    def _report_progress(self) -> None:
        """Report the progress in the task result."""
        if self.steps == 0:
            progress = -1.0
        else:
            progress = self.current_step / self.steps
            if progress < 0 or progress >= 1:
                progress = -1
        self._update_state(
            {
                "current": self.current_step,
                "total": self.steps,
                "progress": progress,
                "title": self.progress_title,
                "message": self.progress_message,
            }
        )

    def begin_progress(self, title: str, message: str, steps: int) -> None:
        """Start showing a progress indicator to the user."""
        self.steps = steps
        self.current_step = 0
        self.progress_title = title or ""
        self.progress_message = message or ""
        self._report_progress()

    def step_progress(self) -> None:
        """Advance the progress meter."""
        self.current_step += 1
        self._report_progress()

    def end_progress(self) -> None:
        """Stop showing the progress indicator to the user."""
        # do nothing - celery will handle task completion status itself

    def prompt(self, *args, **kwargs):
        """Prompt the user with a message to select an alternative."""
        # Not needed for Web API
        return True


def get_db_manager(tree: str | None) -> WebDbManager:
    """Get an appropriate WebDbManager instance."""
    return WebDbManager(
        dirname=tree,
        username=current_app.config["POSTGRES_USER"],
        password=current_app.config["POSTGRES_PASSWORD"],
        create_if_missing=False,
        ignore_lock=current_app.config["IGNORE_DB_LOCK"],
    )


def get_tree_from_jwt() -> str | None:
    """Get the tree ID from the token.

    Needs request context. Can return None if no tree ID is present,
    e.g. for e-mail confirmation or password reset tokens.
    """
    try:
        claims = get_jwt()
    except WrongTokenError:
        # wrong token type, so no tree ID
        return None
    return claims.get("tree")


def get_tree_from_jwt_or_fail() -> str:
    """Get the tree ID from the token.

    Needs request context. Will fail if no tree ID is present.
    """
    tree = get_tree_from_jwt()
    if not tree:
        abort_with_message(403, "No tree ID in JWT")
        raise  # mypy; unreachable
    return tree


def get_db_outside_request(
    tree: str, view_private: bool, readonly: bool, user_id: str
) -> DbReadBase:
    """Open the database and get the current instance.

    Called before every request.

    If a user is not authorized to view private records,
    returns a `RestrictedDb` instance.

    If `readonly` is false, locks the database during the request.
    """
    dbmgr = get_db_manager(tree)
    try:
        dbstate = dbmgr.get_db(user_id=user_id, readonly=readonly)
    except DbUpgradeRequiredError:
        abort_with_message(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "The Gramps database needs a schema upgrade",
        )
    if not view_private:
        if not readonly:
            # write access to a restricted DB is impossible & forbidden!
            abort_with_message(
                HTTPStatus.FORBIDDEN, "Cannot write to a restricted database"
            )
        # if we're not authorized to view private records,
        # return a restricted DB instead of the real one
        return RestrictedDb(dbstate.db, AccessPolicy(view_private=False))
    return dbstate.db


def close_db(db_handle: DbReadBase, update: bool = True) -> None:
    """Close the connection to the database including the undo log.

    If `update` is false, state that Gramps keeps in memory and writes on
    closing, e.g. custom types, is discarded.
    """
    if isinstance(db_handle, RestrictedDb):
        # read-only, so there is nothing to discard; closes the undo log, too
        db_handle.close()
        return
    basedb = db_handle.basedb if isinstance(db_handle, ProxyDbBase) else db_handle
    try:
        basedb.close(update=update)
    except Exception:
        # DbGeneric.close() saves the metadata before it closes the connection.
        # If saving fails, e.g. with "database is locked", the connection would
        # stay open and keep its lock, and every later write would fail.
        dbapi = getattr(basedb, "dbapi", None)
        if dbapi is not None:
            # End the failed transaction first: on Python 3.11, close() alone
            # leaves its lock held while the failed statement is pending.
            try:
                dbapi.rollback()
            except Exception:  # pylint: disable=broad-except
                pass
            dbapi.close()
        raise
    finally:
        basedb.undodb.close()


def get_db_handle(readonly: bool = True) -> DbReadBase:
    """Open the database and get the current instance.

    Called before every request.

    If a user is not authorized to view private records,
    returns a `RestrictedDb` instance.

    If `readonly` is false, locks the database during the request.
    """
    view_private = has_permissions({PERM_VIEW_PRIVATE})
    tree = get_tree_from_jwt_or_fail()
    user_id = get_jwt_identity()

    if readonly and "db" not in g:
        # cache the db instance for the duration of
        # the request
        db = get_db_outside_request(
            tree=tree,
            view_private=view_private,
            readonly=True,
            user_id=user_id,
        )
        g.db = db

    if not view_private:
        if not readonly:
            # write access to a restricted DB is impossible & forbidden!
            abort_with_message(
                HTTPStatus.FORBIDDEN, "Cannot write to a restricted database"
            )
        # g.db was opened with view_private=False, so it is a restricted
        # database already and must not be wrapped again
        return g.db

    if not readonly and "db_write" not in g:
        # cache the DbState instance for the duration of
        # the request
        # cache the db instance for the duration of
        # the request
        db_write = get_db_outside_request(
            tree=tree,
            view_private=view_private,
            readonly=False,
            user_id=user_id,
        )
        g.db_write = db_write
    if not readonly:
        return g.db_write
    return g.db


class _DateFormatLocale:
    """Delegate a locale with a request-specific date displayer.

    GrampsLocale instances are cached, so changing their displayer would leak
    the requested format into other requests.
    """

    def __init__(self, base: GrampsLocale, date_format: int) -> None:
        self._base = base
        base_date_displayer = base.date_displayer
        self.date_displayer = type(base_date_displayer)(date_format, blocale=base)
        # Preserve the locale pattern if Gramps normalized its locale code.
        self.date_displayer.dhformat = base_date_displayer.dhformat

    def get_date(self, date: Any) -> str:
        return self.date_displayer.display(date)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


def get_locale_for_language(
    language: Optional[str],
    default: bool = False,
    date_format: Optional[int] = None,
) -> Optional[GrampsLocale]:
    """Get a GrampsLocale for a language, optionally with a date format.

    Args:
        language: Language code recognized by Gramps (for example, ``"de"``).
            If it is None or unavailable, no locale is created from it.
        default: If True and no locale was found for ``language``, use the
            server's default locale (``GRAMPS_LOCALE``); otherwise return None.
        date_format: Index of the date format in the selected locale's
            ``date_displayer.formats``. If None, leave date formatting unchanged.
            Ignored if no locale is available.

    Returns:
        The selected locale, or None if no locale was found and ``default`` is
        False.

    Aborts with HTTP 422 if ``date_format`` is outside the selected locale's
    available formats.
    """
    locale = None
    if language is not None:
        catalog = GRAMPS_LOCALE.get_language_dict()
        for entry in catalog:
            if catalog[entry] == language:
                # translate language code (e.g. "da") to locale code (e.g. "da_DK")
                locale_code = LOCALE_MAP.get(language, language)
                if "UTF" not in locale_code.upper():
                    locale_code = f"{locale_code}.UTF-8"
                locale = GrampsLocale(lang=locale_code)
                break
    if locale is None and default:
        locale = GRAMPS_LOCALE
    if locale is not None and date_format is not None:
        if date_format < 0 or date_format >= len(locale.date_displayer.formats):
            abort_with_message(422, f"Invalid date_format for locale: {date_format}")
        locale = _DateFormatLocale(locale, date_format)
    return locale


def get_buffer_for_file(filename: str, delete=True, not_found=False) -> BinaryIO:
    """Return binary buffer with file contents."""
    try:
        with open(filename, "rb") as file_handle:
            buffer = io.BytesIO(file_handle.read())
    except FileNotFoundError:
        if not_found:
            raise FileNotFoundError
        abort_with_message(500, "File not found")
    if delete:
        os.remove(filename)
    return buffer


def _resolve_smtp_config(
    use_ssl: bool | None, use_starttls: bool | None, use_tls: bool | None, port: int
) -> tuple[bool, bool]:
    """Helper to resolve SMTP encryption settings.

    Return tuple[bool, bool]: (use_ssl, use_starttls)"""
    if use_ssl is True:
        return True, False
    if use_starttls is True:
        return False, True

    if use_ssl is False or use_starttls is False:
        return False, False

    if use_tls:
        return True, False
    else:
        return False, (port != 25)


def send_email(
    subject: str,
    body: str,
    to: Sequence[str],
    from_email: str | None = None,
    body_html: str | None = None,
) -> None:
    """Send an e-mail message."""
    msg = EmailMessage()
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    msg["Subject"] = subject
    if not from_email:
        from_email = get_config("DEFAULT_FROM_EMAIL")
    msg["From"] = from_email
    msg["To"] = ", ".join(to)
    msg["Message-ID"] = make_msgid()
    msg["Date"] = formatdate(localtime=True)

    host = get_config("EMAIL_HOST")
    port = int(get_config("EMAIL_PORT"))
    user = get_config("EMAIL_HOST_USER")
    password = get_config("EMAIL_HOST_PASSWORD")
    use_ssl = get_config("EMAIL_USE_SSL")
    use_starttls = get_config("EMAIL_USE_STARTTLS")
    use_tls = get_config("EMAIL_USE_TLS")

    # Resolve config
    use_ssl, use_starttls = _resolve_smtp_config(use_ssl, use_starttls, use_tls, port)

    try:
        smtp: smtplib.SMTP | smtplib.SMTP_SSL
        if use_ssl:
            smtp = smtplib.SMTP_SSL(host=host, port=port, timeout=10)
            smtp.ehlo()
        elif use_starttls:
            smtp = smtplib.SMTP(host=host, port=port, timeout=10)
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
        else:
            smtp = smtplib.SMTP(host=host, port=port, timeout=10)
            smtp.ehlo()

        if user:
            smtp.login(user, password)
        smtp.send_message(msg)
        smtp.quit()
    except ConnectionRefusedError:
        current_app.logger.error("Connection to SMTP server refused.")
        raise ValueError("Connection was refused.")
    except socket.timeout:
        current_app.logger.error("SMTP connection attempt timed out.")
        raise ValueError("Connection attempt timed out.")
    except OSError:
        current_app.logger.error("Error while trying to send e-mail.")
        raise ValueError("Error while trying to send e-mail.")


def get_config(key: str) -> Any:
    """Get a config item.

    If exists, returns the config item from the database.
    Else, uses the app.config dictionary.
    """
    if key in DB_CONFIG_ALLOWED_KEYS:
        val = config_get(key)
        if val is not None:
            return val
    return current_app.config.get(key)


def list_trees() -> list[tuple[str, str]]:
    """Get a list of tree dirnames and names."""
    dbstate = DbState()
    dbman = CLIDbManager(dbstate)
    return dbman.current_names


def get_tree_id_or_none(guid: str) -> str | None:
    """Get the appropriate tree ID for a user, if any.

    Returns None if multi-tree support is enabled and the user has no tree ID.
    This is a legitimate state for site admins, who are not tied to a tree.
    """
    tree_id = get_tree(guid)
    if not tree_id:
        if current_app.config["TREE"] == TREE_MULTI:
            # multi-tree support enabled but user has no tree ID
            return None
        # needed for backwards compatibility: single-tree mode but user without tree ID
        if current_app.config.get("TREE_ID"):
            # TREE_ID is set: use dirname directly, never look up by name
            tree_id = current_app.config["TREE_ID"]
        else:
            dbmgr = WebDbManager(
                name=current_app.config["TREE"],
                create_if_missing=False,
                ignore_lock=current_app.config["IGNORE_DB_LOCK"],
            )
            tree_id = dbmgr.dirname
    return tree_id


def get_tree_id(guid: str) -> str:
    """Get the appropriate tree ID for a user, failing if there is none."""
    tree_id = get_tree_id_or_none(guid)
    if tree_id is None:
        abort_with_message(403, "Forbidden")
        raise  # mypy; unreachable
    return tree_id


def tree_exists(tree_id: str) -> bool:
    """Check if a tree exists."""
    dbdir = config.get("database.path")
    dir_path = safe_join(dbdir, tree_id)
    if not dir_path:
        return False
    if not os.path.isdir(dir_path):
        return False
    name_path = os.path.join(dir_path, NAME_FILE)
    if not os.path.isfile(name_path):
        return False
    dbid_path = os.path.join(dir_path, DBBACKEND)
    if not os.path.isfile(dbid_path):
        return False
    return True


def update_usage_people(tree: str | None = None, user_id: str | None = None) -> int:
    """Update the usage of people."""
    if not tree:
        tree = get_tree_from_jwt_or_fail()
    if not user_id:
        user_id = get_jwt_identity()
    assert user_id is not None, "Unexpected error while looking up user ID."
    db_handle = get_db_outside_request(
        tree=tree,
        view_private=True,
        readonly=True,
        user_id=user_id,
    )
    try:
        usage_people = db_handle.get_number_of_people()
    finally:
        close_db(db_handle)
    set_tree_usage(tree, usage_people=usage_people)
    return usage_people


def check_quota_people(
    to_add: int, tree: str | None = None, user_id: str | None = None
) -> None:
    """Check whether the quota allows adding `to_add` people and abort if not."""
    if not tree:
        tree = get_tree_from_jwt_or_fail()
    if not user_id:
        user_id = get_jwt_identity()
    usage_dict = get_tree_usage(tree)
    if not usage_dict or usage_dict.get("usage_people") is None:
        update_usage_people(tree=tree, user_id=user_id)
        usage_dict = get_tree_usage(tree)
    assert usage_dict is not None, "Unexpected error while looking up usage data."
    usage = usage_dict["usage_people"]
    assert usage is not None, "Unexpected error while looking up usage data."
    quota = usage_dict.get("quota_people")
    if quota is None:
        return
    if usage + to_add > quota:
        abort_with_message(405, "Not allowed by people quota")


def update_usage_ai(new: int, tree: str | None = None) -> int:
    """Update the usage of AI by adding `new` units to the usage."""
    if not tree:
        tree = get_tree_from_jwt_or_fail()
    usage_dict = get_tree_usage(tree)
    if not usage_dict:
        old_usage = 0
    else:
        old_usage = usage_dict.get("usage_ai") or 0
    new_usage = old_usage + new
    set_tree_usage(tree, usage_ai=new_usage)
    return new_usage


def check_quota_ai(requested: int, tree: str | None = None) -> None:
    """Check whether the AI quota allows consuming another `requested` units."""
    if not tree:
        tree = get_tree_from_jwt_or_fail()
    usage_dict = get_tree_usage(tree)
    if not usage_dict:
        return
    usage = usage_dict.get("usage_ai") or 0
    quota = usage_dict.get("quota_ai")
    if quota is None:
        return
    if usage + requested > quota:
        abort_with_message(405, "Not allowed by AI quota")


@contextmanager
def remove_file_on_error(file_path: str) -> Iterator[None]:
    """Remove an uploaded file if handing it to a task fails.

    A task that is rejected (e.g. because the tree is locked) or fails to be
    dispatched never runs, so the cleanup it would do never happens.
    """
    try:
        yield
    except BaseException:
        if os.path.isfile(file_path):
            os.remove(file_path)
        raise


def abort_with_message(
    status: int,
    message: str,
    error_type: str | None = None,
    extra: dict[str, Any] | None = None,
) -> NoReturn:
    """Abort with a JSON response, adding ``extra`` to the error body."""
    error_body: dict[str, Any] = {"code": status, "message": message}
    if error_type is not None:
        error_body["type"] = error_type
    error_body.update(extra or {})
    payload = {"error": error_body}
    response = Response(
        response=json.dumps(payload),
        status=status,
        mimetype="application/json",
    )
    exc = HTTPException(response=response, description=message)
    exc.code = status
    raise exc


def upgrade_gramps_database(tree: str, user_id: str, task: Task | None = None) -> None:
    """Upgrade the Gramps database for a tree."""
    dbmgr = get_db_manager(tree=tree)
    dbmgr.upgrade_if_needed(user_id=user_id, user=UserTaskProgress(task=task))
    dbstate = dbmgr.get_db(user_id=user_id, readonly=True)
    dbstate.db.close()


def get_total_number_of_objects(db_handle: DbReadBase):
    """Get the total number of searchable objects in the database."""
    return (
        db_handle.get_number_of_people()
        + db_handle.get_number_of_families()
        + db_handle.get_number_of_sources()
        + db_handle.get_number_of_citations()
        + db_handle.get_number_of_events()
        + db_handle.get_number_of_media()
        + db_handle.get_number_of_places()
        + db_handle.get_number_of_repositories()
        + db_handle.get_number_of_notes()
        + db_handle.get_number_of_tags()
    )


def get_object_timestamps(
    db_handle: DbReadBase,
) -> dict[str, set[tuple[str, float | int]]]:
    """Get change timestamps of all objects in the DB.

    Returns a dictionary keyed by class name with sets of (handle, change
    timestamp) tuples.
    """
    d: dict[str, set[tuple[str, float | int]]] = {}
    for class_name in PRIMARY_GRAMPS_OBJECTS:
        d[class_name] = set()
        iter_method = db_handle.method("iter_%s_handles", class_name)
        assert iter_method is not None, f"Method iter_{class_name}_handles not found"
        query_method = db_handle.method("get_%s_from_handle", class_name)
        for handle in iter_method():
            obj = query_method(handle)
            d[class_name].add((handle, obj.change))
    return d


def get_logger() -> logging.Logger:
    """Get an appropriate logger instance."""
    if has_app_context() and current_app.logger:
        return current_app.logger
    else:
        # Fallback to a standard logger
        logger = logging.getLogger(__name__)
        if not logger.hasHandlers():
            # If the logger is not configured yet, set up basic configuration
            logging.basicConfig(level=logging.INFO)
        return logger


def complete_gramps_object_dict(data: dict[str, Any]):
    """Restore a JSON dictionary to its full form, adding placeholders
    for missing attributes."""
    for key, value in data.items():
        if isinstance(value, list):
            for i in range(len(value)):
                if isinstance(value[i], dict):
                    value[i] = complete_gramps_object_dict(value[i])
        elif isinstance(value, dict):
            data[key] = complete_gramps_object_dict(value)
    _class = data.get("_class")
    if _class is None:
        return data
    cls = gramps.gen.lib.__dict__[_class]
    empty_obj = cls()
    empty_obj_dict = object_to_dict(empty_obj)
    for key, value in empty_obj_dict.items():
        if key not in data:
            data[key] = value
    return data


def recalc_date_sortvals(data: Any) -> Any:
    """Recompute the ``sortval`` of every embedded ``Date`` in an object dict.

    Gramps Web stores whatever a client sends, and ``Date`` deserialization does not
    recalculate ``sortval`` from ``dateval`` — so a stale, zero, or missing ``sortval``
    is persisted verbatim and silently breaks date sorting (gramps-project/gramps-web-api#869).
    This walks the dict and, for every serialized ``Date``, lets Gramps recompute
    ``sortval`` from ``dateval`` (correct across calendars, modifiers, and BCE dates).
    Modifies ``data`` in place and returns it.
    """
    if isinstance(data, dict):
        if data.get("_class") == "Date" and "dateval" in data:
            try:
                date = data_to_object(data)
                date.recalc_sort_value()
                data["sortval"] = date.sortval
            except Exception:  # pragma: no cover - never block a write on one bad date
                pass
        else:
            for value in data.values():
                recalc_date_sortvals(value)
    elif isinstance(data, list):
        for value in data:
            recalc_date_sortvals(value)
    return data


def gramps_object_from_dict(data: dict[str, Any]):
    """Instantiate a Gramps object from a dictionary.

    The dictionary can be incomplete, i.e. not contain all properties of
    the object class."""
    completed = complete_gramps_object_dict(data)
    # Keep Date sortval authoritative on write (gramps-web-api#869): the client's
    # value is not to be trusted, since sorting depends on it.
    recalc_date_sortvals(completed)
    return data_to_object(completed)
