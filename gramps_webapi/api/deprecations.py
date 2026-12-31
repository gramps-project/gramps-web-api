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

"""Detection of deprecated configuration options."""

from __future__ import annotations

import os
from typing import Any, Callable, Iterable, Mapping

from ..config import DefaultConfig

# default removal target; individual deprecations may be scheduled for another release
REMOVED_IN = "4.0.0"

# config options that can also be set via an unprefixed environment variable
DEPRECATED_ENV_OPTIONS = [
    "TREE",
    "SECRET_KEY",
    "USER_DB_URI",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "MEDIA_BASE_DIR",
    "SEARCH_INDEX_DIR",
    "EMAIL_HOST",
    "EMAIL_PORT",
    "EMAIL_HOST_USER",
    "EMAIL_HOST_PASSWORD",
    "DEFAULT_FROM_EMAIL",
    "BASE_URL",
    "STATIC_PATH",
]


def _deprecation(
    option: str, replacement: str, message: str, removed_in: str = REMOVED_IN
) -> dict[str, str]:
    """Build a single deprecation entry."""
    return {
        "option": option,
        "replacement": replacement,
        "message": message,
        "removed_in": removed_in,
    }


def get_overriding_db_options(
    config: Mapping[str, Any], stored: Mapping[str, str | None]
) -> list[str]:
    """Return the options stored in the user database that change the config.

    A stored value equal to the one in the app config is left out, since nothing
    changes once it is no longer read.
    """
    return [
        key
        for key, value in stored.items()
        if value is not None and value != str(config.get(key))
    ]


def check_deprecations(
    config: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
    get_option: Callable[[str], Any] | None = None,
    db_options: Iterable[str] = (),
    tree_backend: str | None = None,
) -> list[dict[str, str]]:
    """Return the deprecated configuration options this deployment relies on.

    `get_option` is used to look up options that can also be stored in the user
    database rather than in the app config; it defaults to the app config.
    `db_options` are the options with a value stored in the user database that
    differs from the app config.
    `tree_backend` is the database backend of the tree in single-tree mode.

    An empty `removed_in` means that no release is scheduled for the removal.
    """
    if environ is None:
        environ = os.environ
    if get_option is None:
        get_option = config.get
    deprecations = []
    for option in DEPRECATED_ENV_OPTIONS:
        if not environ.get(option):
            continue
        prefixed_value = environ.get(f"GRAMPSWEB_{option}")
        if not prefixed_value:
            deprecations.append(
                _deprecation(
                    option,
                    f"GRAMPSWEB_{option}",
                    f"Setting the `{option}` config option via the `{option}`"
                    f" environment variable is deprecated. Please use"
                    f" `GRAMPSWEB_{option}` instead.",
                )
            )
        elif prefixed_value != environ[option]:
            # the prefixed variable may be a default of the Docker image, so the
            # admin may not know that theirs is ignored. Advise removing it, since
            # applying it now could switch to another database or secret key.
            deprecations.append(
                _deprecation(
                    option,
                    "",
                    f"The `{option}` environment variable is ignored because"
                    f" `GRAMPSWEB_{option}` is set to a different value. Please"
                    f" remove `{option}`.",
                    removed_in="",
                )
            )
    if (
        not config["SEARCH_INDEX_DB_URI"]
        # the default value is equivalent to the default SEARCH_INDEX_DB_URI
        and config["SEARCH_INDEX_DIR"] != DefaultConfig.SEARCH_INDEX_DIR
    ):
        deprecations.append(
            _deprecation(
                "SEARCH_INDEX_DIR",
                "SEARCH_INDEX_DB_URI",
                # the configured directory is deliberately not interpolated here:
                # the message is exposed via the API, so it must not disclose a
                # server filesystem path
                "The `SEARCH_INDEX_DIR` config option is deprecated. Please use"
                " `SEARCH_INDEX_DB_URI` instead, e.g. setting it to"
                " `sqlite:///<search index directory>/search_index.db`.",
            )
        )
    if (
        config["EMAIL_USE_SSL"] is None
        and config["EMAIL_USE_STARTTLS"] is None
        # implicit TLS stays the default without `EMAIL_USE_TLS`, so only
        # deployments that turned it off have to change anything
        and not config["EMAIL_USE_TLS"]
        # only relevant if e-mails are sent at all; may be stored in the database,
        # so this is looked up last to avoid the query where possible
        and get_option("DEFAULT_FROM_EMAIL")
    ):
        # without `EMAIL_USE_TLS`, STARTTLS is used unless the SMTP port is 25 -
        # see `gramps_webapi.api.util._resolve_smtp_config`
        deprecations.append(
            _deprecation(
                "EMAIL_USE_TLS",
                "EMAIL_USE_STARTTLS",
                "The `EMAIL_USE_TLS` config option is deprecated. Please set"
                " `EMAIL_USE_STARTTLS` to `True` instead, unless your SMTP server"
                " is on port 25 without encryption, in which case set it to"
                " `False`.",
            )
        )
    # removed early under the optional-feature exception, see ROADMAP.md
    if config["VECTOR_EMBEDDING_MODEL"]:
        deprecations.append(
            _deprecation(
                "VECTOR_EMBEDDING_MODEL",
                "",
                "Semantic search has been removed and the `VECTOR_EMBEDDING_MODEL`"
                " config option is ignored. Full-text search is not affected. Please"
                " remove the option.",
                removed_in="3.25.0",
            )
        )
    # cannot hold multiple trees, so it goes away with single-tree mode (#885)
    if tree_backend == "postgresql":
        deprecations.append(
            _deprecation(
                "PostgreSQL",
                "SharedPostgreSQL",
                "The `PostgreSQL` database backend is deprecated. Please export"
                " the family tree in Gramps XML format and import it into a new"
                " tree using the `SharedPostgreSQL` or `SQLite` backend.",
                removed_in="",
            )
        )
    # without a queue, tasks run inside the web request - see `run_task`
    if not config["CELERY_CONFIG"]:
        deprecations.append(
            _deprecation(
                "CELERY_CONFIG",
                # the option itself stays, only leaving it empty is deprecated
                "",
                "Running without a Celery task queue is not supported in"
                " production: long-running tasks block the server and can be"
                " killed before they finish. Please set `CELERY_CONFIG` and run a"
                " Celery worker.",
            )
        )
    for option in sorted(db_options):
        deprecations.append(
            _deprecation(
                option,
                # the option keeps its name, only where it is set changes
                "",
                f"Storing the `{option}` config option in the database, e.g. via"
                " the first-run wizard, is deprecated, and stored values will no"
                f" longer be read. Please set `{option}` in the server"
                " configuration to the stored value; this warning disappears"
                " once the two match.",
            )
        )
    return deprecations
