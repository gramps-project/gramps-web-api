#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2026      David Straub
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

"""Flask web app providing a REST API to a Gramps family tree."""

import logging
import os
import warnings
from typing import Any, Dict, Optional

import flask_smorest
from flask import Flask, abort, g, send_from_directory
from flask_compress import Compress
from flask_cors import CORS
from flask_jwt_extended import JWTManager, verify_jwt_in_request
from flask_jwt_extended.exceptions import JWTExtendedException
from gramps.gen.config import config as gramps_config
from gramps.gen.config import set as setconfig
from gramps.gen.db.utils import get_dbid_from_path
from gramps.gen.errors import HandleError
from jwt.exceptions import PyJWTError
from PIL import Image
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.middleware.proxy_fix import ProxyFix

from .api import api_blueprint
from .api.cache import persistent_cache, request_cache, thumbnail_cache
from .api.deprecations import (
    DEPRECATED_ENV_OPTIONS,
    check_deprecations,
    get_overriding_db_options,
)
from .api.ratelimiter import limiter, limiter_per_tree, limiter_per_user
from .api.resources.schemas import (
    CitationSchema,
    EventSchema,
    FamilySchema,
    MediaSchema,
    NoteSchema,
    PersonSchema,
    PlaceSchema,
    RepositorySchema,
    SourceSchema,
    TagSchema,
)
from .api.tasks import run_task, send_telemetry_task
from .api.telemetry import (
    get_server_uuid,
    get_telemetry_payload,
    should_send_telemetry,
    update_telemetry_timestamp,
)
from .api.util import close_db, get_tree_from_jwt
from .auth import config_get_all, user_db
from .auth.oidc import init_oidc
from .config import DefaultConfig, JWTConfig
from .const import API_PREFIX, ENV_CONFIG_FILE, VERSION
from .future_gramps import apply_patches as apply_future_gramps_patches
from .sentry import init_sentry
from .single_tree import init_single_tree
from .util import pin_postgres_driver, set_gramps_resources_env
from .util.celery import create_celery

_LOG = logging.getLogger(__name__)


def deprecated_config_from_env(app):
    """Add deprecated config from environment variables.

    This function will be removed eventually!
    """
    for option in DEPRECATED_ENV_OPTIONS:
        value = os.getenv(option)
        if value:
            app.config[option] = value
    return app


def _get_stored_config(app: Flask) -> dict[str, str | None]:
    """Return the config options stored in the user database, if it is readable."""
    with app.app_context():
        try:
            return config_get_all()
        except SQLAlchemyError:
            # e.g. a new database: `user migrate` creates the app before the tables
            app.logger.debug("Could not read stored config options", exc_info=True)
            return {}
        finally:
            # gunicorn's --preload forks the workers after this, and they must not
            # share a pooled connection
            user_db.session.remove()  # pylint: disable=no-member
            user_db.engine.dispose()


def log_deprecations(app: Flask, tree_backend: str | None) -> None:
    """Log a warning for each deprecated option this deployment relies on."""
    stored = _get_stored_config(app)
    # stored values take precedence, as in `gramps_webapi.api.util.get_config`
    effective = {**app.config, **{k: v for k, v in stored.items() if v is not None}}
    for deprecation in check_deprecations(
        app.config,
        get_option=effective.get,
        db_options=get_overriding_db_options(app.config, stored),
        tree_backend=tree_backend,
    ):
        message = deprecation["message"]
        if removed_in := deprecation["removed_in"]:
            message += f" Support will be removed in Gramps Web API {removed_in}."
        app.logger.warning("%s", message)


def create_app(config: Optional[Dict[str, Any]] = None, config_from_env: bool = True):
    """Flask application factory."""
    apply_future_gramps_patches()
    set_gramps_resources_env()

    app = Flask(__name__)

    app.logger.setLevel(logging.INFO)

    # load default config
    app.config.from_object(DefaultConfig)

    # overwrite with user config file
    if os.getenv(ENV_CONFIG_FILE):
        app.config.from_envvar(ENV_CONFIG_FILE)

    # use unprefixed environment variables if exist - deprecated!
    deprecated_config_from_env(app)

    # use prefixed environment variables if exist
    if config_from_env:
        app.config.from_prefixed_env(prefix="GRAMPSWEB")

    # update config from dictionary if present
    if config:
        app.config.update(**config)

    # fail if required config option is missing
    required_options = ["TREE", "SECRET_KEY", "USER_DB_URI"]
    for option in required_options:
        if not app.config.get(option):
            raise ValueError(f"{option} must be specified")

    # together they would leave no way for a new user to sign in
    if (
        app.config.get("OIDC_ENABLED")
        and app.config.get("OIDC_DISABLE_LOCAL_AUTH")
        and app.config.get("OIDC_DISABLE_REGISTRATION")
    ):
        raise ValueError(
            "OIDC_DISABLE_LOCAL_AUTH and OIDC_DISABLE_REGISTRATION"
            " cannot be used together"
        )

    # trust X-Forwarded-For from this many reverse proxies, so that
    # request.remote_addr (used e.g. as rate limiting key) is the client's IP;
    # x_proto defaults to 1 in ProxyFix, so disable it explicitly
    if proxy_fix_x_for := int(app.config.get("PROXY_FIX_X_FOR") or 0):
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app, x_for=proxy_fix_x_for, x_proto=0
        )

    # pin the driver once, so every user of the config gets psycopg2
    app.config["USER_DB_URI"] = pin_postgres_driver(app.config["USER_DB_URI"])

    # environment variable to set the Gramps database path.
    # Needed for backwards compatibility from Gramps 6.0 onwards
    if db_path := os.getenv("GRAMPS_DATABASE_PATH"):
        setconfig("database.path", db_path)

    if app.config.get("LOG_LEVEL"):
        app.logger.setLevel(app.config["LOG_LEVEL"])

    if app.config.get("LOG_FORMAT") == "json":
        from flask.logging import default_handler

        from .logging_utils import configure_json_logging

        configure_json_logging(level=app.logger.level)
        # Flask's plain-text handler would duplicate every record on stderr.
        app.logger.removeHandler(default_handler)

    if init_sentry(app):
        app.logger.info("Sentry error reporting enabled.")

    tree_backend = None
    # resolve the single-tree setup's tree ID once; None in multi-tree setups
    dbmgr = init_single_tree(app)
    is_multi_tree = dbmgr is None
    if dbmgr is not None:
        tree_backend = get_dbid_from_path(dbmgr.path)

    if is_multi_tree and not app.config["MEDIA_PREFIX_TREE"]:
        warnings.warn(
            "You have enabled multi-tree support, but `MEDIA_PREFIX_TREE` is "
            "set to `False`. This is strongly discouraged as it exposes media "
            "files to users belonging to different trees!"
        )

    if is_multi_tree and app.config["NEW_DB_BACKEND"] != "sqlite":
        # needed in case a new postgres tree is to be created
        gramps_config.set("database.host", app.config["POSTGRES_HOST"])
        gramps_config.set("database.port", str(app.config["POSTGRES_PORT"]))

    # JWT settings
    app.config.from_object(JWTConfig)

    # instantiate JWT manager
    JWTManager(app)

    app.config["SQLALCHEMY_DATABASE_URI"] = app.config["USER_DB_URI"]
    user_db.init_app(app)

    log_deprecations(app, tree_backend)

    # initialize OIDC if enabled
    init_oidc(app)

    if os.getenv("DISABLE_CACHES") != "1":
        request_cache.init_app(app, config=app.config["REQUEST_CACHE_CONFIG"])
        thumbnail_cache.init_app(app, config=app.config["THUMBNAIL_CACHE_CONFIG"])
        persistent_cache.init_app(app, config=app.config["PERSISTENT_CACHE_CONFIG"])
        # Eagerly assign a server UUID before gunicorn forks workers, so all
        # workers share the same stored value rather than racing to generate one.
        with app.app_context():
            try:
                get_server_uuid()
            except Exception as exc:
                _LOG.warning("Could not initialize telemetry server UUID: %s", exc)
    else:
        app.logger.info(
            "Caches are disabled (DISABLE_CACHES is set). Caches should be enabled in production environment.",
        )
        null_cache_config = {"CACHE_TYPE": "NullCache"}
        request_cache.init_app(app, config=null_cache_config)
        thumbnail_cache.init_app(app, config=null_cache_config)
        persistent_cache.init_app(app, config=null_cache_config)

    # enable CORS for /api/... resources
    if app.config.get("CORS_ORIGINS"):
        CORS(
            app,
            resources={
                f"{API_PREFIX}/*": {
                    "origins": app.config["CORS_ORIGINS"],
                    "supports_credentials": False,
                }
            },
        )

    if max_pixels_param := app.config.get("PILLOW_MAX_IMAGE_PIXELS"):
        try:
            max_pixels = int(max_pixels_param)
            if max_pixels <= 0:
                raise ValueError("PILLOW_MAX_IMAGE_PIXELS must be positive")
            Image.MAX_IMAGE_PIXELS = max_pixels
        except ValueError as e:
            app.logger.warning(
                "Error parsing PILLOW_MAX_IMAGE_PIXELS value %r; using Pillow default.",
                max_pixels_param,
            )

    # Flask-Compress evaluates conditional requests (If-None-Match) for streamed
    # responses only for the endpoints listed here; the frontend files are
    # served by send_static below, not by Flask's static endpoint
    app.config.setdefault(
        "COMPRESS_STREAMING_ENDPOINT_CONDITIONAL", ["static", "send_static"]
    )
    # enable gzip compression
    compress = Compress(app)
    compress.compress_mimetypes_set.add("text/calendar")
    app.config["COMPRESS_MIMETYPES"] = sorted(compress.compress_mimetypes_set)

    static_path = app.config.get("STATIC_PATH")

    # Files that must never be served from a browser/CDN cache so that
    # app updates (including service-worker updates) are picked up immediately.
    _NO_STORE_FILES = {"index.html", "sw.js"}

    def _add_no_store(response):
        """Set Cache-Control: no-store on the response."""
        response.cache_control.no_store = True
        return response

    # routes for static hosting (e.g. SPA frontend)
    @app.route("/", methods=["GET", "POST"])
    def send_index():
        return _add_no_store(send_from_directory(static_path, "index.html"))

    @app.route("/<path:path>", methods=["GET", "POST"])
    def send_static(path):
        if path.startswith(API_PREFIX[1:]):
            # we don't want any erroneous API calls to end up here!
            abort(404)
        if path and os.path.exists(os.path.join(static_path, path)):
            response = send_from_directory(static_path, path)
            if os.path.basename(path) in _NO_STORE_FILES:
                _add_no_store(response)
            return response
        # Static assets (paths with an extension) get a real 404 if missing,
        # so Workbox doesn't silently cache HTML as JS. Extension-free paths
        # are SPA routes and still receive the index.html shell.
        if os.path.splitext(path)[1]:
            abort(404)
        return _add_no_store(send_from_directory(static_path, "index.html"))

    # register the API blueprint
    api = flask_smorest.Api(
        app,
        spec_kwargs={
            "info": {
                "title": "Gramps Web API",
                "version": VERSION,
                "description": (
                    "The Gramps Web API is a REST API that provides access to "
                    "family tree databases generated and maintained with Gramps, "
                    "a popular Open Source genealogical research software package."
                ),
                "license": {
                    "name": "GNU Affero General Public License v3.0",
                    "url": "http://www.gnu.org/licenses/agpl-3.0.html",
                },
            },
            "components": {
                "securitySchemes": {
                    "BearerAuth": {
                        "type": "http",
                        "scheme": "bearer",
                        "bearerFormat": "JWT",
                    }
                }
            },
            "security": [{"BearerAuth": []}],
        },
    )
    api.register_blueprint(api_blueprint)

    # Explicitly register core Gramps object schemas so they appear in the
    # generated OpenAPI spec even though the base-class GET methods use the
    # generic Schema() response decorator. Verified against the real app:
    # only Person ends up in components.schemas without this (pulled in
    # transitively via LivingDates); the other 9 need it registered here.
    for _schema_name, _schema_cls in [
        ("Citation", CitationSchema),
        ("Event", EventSchema),
        ("Family", FamilySchema),
        ("Media", MediaSchema),
        ("Note", NoteSchema),
        ("Person", PersonSchema),
        ("Place", PlaceSchema),
        ("Repository", RepositorySchema),
        ("Source", SourceSchema),
        ("Tag", TagSchema),
    ]:
        if _schema_name not in api.spec.components.schemas:
            api.spec.components.schema(_schema_name, schema=_schema_cls())

    limiter.init_app(app)
    limiter_per_user.init_app(app)
    limiter_per_tree.init_app(app)

    # Flask 3.x removed the exc.response early-return from handle_http_exception,
    # so flask-smorest's handler now intercepts every HTTPException and reformats
    # it, breaking the {"error": {...}} format produced by abort_with_message.
    # Re-introduce the exc.response check here, delegating to smorest only when
    # there is no pre-built custom response.
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def handle_http_exception(e):
        if e.response is not None:
            return e.response
        return api.handle_http_exception(e)

    @app.errorhandler(HandleError)
    def handle_gramps_handle_error(e):
        # warning, not error: tree damage, not a server defect
        _LOG.warning("Broken handle reference: %s", e, exc_info=True)
        payload = {
            "error": {
                "code": 500,
                "message": "A referenced record could not be found. The family tree may contain a broken reference.",
            }
        }
        return payload, 500

    # instantiate celery
    create_celery(app)

    @app.before_request
    def maybe_send_telemetry() -> None:
        """Send telemetry if needed."""
        try:
            if verify_jwt_in_request(optional=True) is None:
                # for requests without JWT, do nothing
                return None
        except (JWTExtendedException, PyJWTError):
            # e.g. a refresh token, or an expired or broken one: no telemetry.
            # Endpoints check tokens themselves, and some (like the reset
            # password page) answer bad ones in their own way
            return None
        tree_id = get_tree_from_jwt()
        if not tree_id:
            # for endpoints that don't require a JWT, we do nothing
            return None
        try:
            if should_send_telemetry():
                # Update the timestamp before queueing, so that the next
                # request doesn't queue another task (and a failed send does
                # not trigger an immediate retry). Build the payload here, so
                # the server UUID comes from the web process's cache.
                update_telemetry_timestamp()
                payload = get_telemetry_payload(tree_id)
                run_task(send_telemetry_task, tree=tree_id, payload=payload)
        except Exception as exc:
            _LOG.warning("Telemetry error: %s", exc)

    @app.teardown_appcontext
    def close_db_connection(exception) -> None:
        """Close the Gramps database after every request."""
        db = g.pop("db", None)
        db_write = g.pop("db_write", None)
        try:
            if db:
                close_db(db)
        finally:
            if db_write:
                close_db(db_write)

    @app.teardown_request
    def close_user_db_connection(exception) -> None:
        """Close the user database after every request."""
        if exception:
            user_db.session.rollback()  # pylint: disable=no-member
        user_db.session.close()  # pylint: disable=no-member
        user_db.session.remove()  # pylint: disable=no-member

    @app.route("/ready", methods=["GET"])
    def ready():
        return {"status": "ready"}, 200

    return app
