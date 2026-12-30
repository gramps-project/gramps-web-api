"""Caching functions."""

from __future__ import annotations

import hashlib
import json
import os
from functools import wraps
from typing import Callable, Collection

from flask import Response, g, request
from flask_caching import Cache
from gramps.gen.errors import HandleError

from gramps_webapi.api.auth import has_permissions
from gramps_webapi.api.faces import FACE_DETECTION_VERSION
from gramps_webapi.api.image import PDF_RENDER_VERSION
from gramps_webapi.api.name_format import load_tree_name_format
from gramps_webapi.api.util import (
    get_db_handle,
    get_db_manager,
    get_tree_from_jwt,
    get_tree_from_jwt_or_fail,
)
from gramps_webapi.auth import get_all_user_details
from gramps_webapi.auth.const import PERM_VIEW_PRIVATE
from gramps_webapi.const import MIME_PDF
from gramps_webapi.single_tree import get_single_tree_id

thumbnail_cache = Cache()
request_cache = Cache()
persistent_cache = Cache()

USER_DICT_CACHE_TIMEOUT = 60


def get_db_last_change_timestamp(tree_id: str) -> int | float | None:
    """Get the last change timestamp of the database.

    We do this by looking at the modification time of the meta db file.
    If the file does not exist, returns None.
    """
    if not tree_id:
        raise ValueError("Tree ID must not be empty")
    dbmgr = get_db_manager(tree_id)
    meta_path = os.path.join(dbmgr.dbdir, dbmgr.dirname, "meta_data.db")
    try:
        return os.path.getmtime(meta_path)
    except FileNotFoundError:
        return None


def _hash_request_args() -> str:
    """Hash the request arguments for use in cache keys."""
    # Exclude jwt (auth token) and checksum (frontend cache-busting hint;
    # the authoritative checksum is read from the DB in make_cache_key_thumbnails).
    excluded = {"jwt", "checksum"}
    query_args = list(
        (k, v) for (k, v) in request.args.items(multi=True) if k not in excluded
    )
    args_as_sorted_tuple = tuple(sorted(query_args))
    args_as_bytes = str(args_as_sorted_tuple).encode()
    arg_hash = hashlib.md5(args_as_bytes)
    return str(arg_hash.hexdigest())


def thumbnail_key_suffix(mime: str) -> str:
    """Return the end of a thumbnail cache key for a media object's MIME type.

    Versioned for PDFs, so that thumbnails from an older renderer aren't used.
    """
    if mime == MIME_PDF:
        return f":avif:pdf-v{PDF_RENDER_VERSION}"
    return ":avif"


def make_cache_key_thumbnails(*args, **kwargs):
    """Make a cache key for thumbnails."""
    # Hash query args, excluding jwt and checksum (see _hash_request_args).
    arg_hash = _hash_request_args()

    # Checksum comes from the DB, not the query parameter (which is only a
    # frontend service worker cache-busting hint and is excluded from arg_hash).
    tree = get_tree_from_jwt()
    checksum = g.cached_media.checksum

    dbmgr = get_db_manager(tree)

    cache_key = (
        checksum
        + request.path
        + arg_hash
        + dbmgr.dirname
        + thumbnail_key_suffix(g.cached_media.mime)
    )

    return cache_key


def make_cache_key_request(*args, **kwargs):
    """Make a cache key for a base request."""
    # hash query args except jwt
    arg_hash = _hash_request_args()

    # the request result will depend on whether the user can view private records
    # this will be "1" if the user can view private records, "0" otherwise
    permission_hash = str(int(has_permissions({PERM_VIEW_PRIVATE})))

    tree_id = get_tree_from_jwt_or_fail()
    db_timestamp = get_db_last_change_timestamp(tree_id)
    if db_timestamp is None:
        raise ValueError("Database last change timestamp is None")

    # stored in the user database, so changing it does not change the timestamp
    name_format = load_tree_name_format(tree_id) or ""

    cache_key = (
        tree_id
        + str(db_timestamp)
        + request.path
        + arg_hash
        + permission_hash
        + name_format
    )
    # reused for the ETag by request_cache_decorator
    g.request_cache_key = cache_key

    return cache_key


def skip_cache_condition_request(*args, **kwargs) -> bool:
    """Condition to skip caching for a request."""
    # skip caching if the user is not authorized to view private records
    tree_id = get_tree_from_jwt_or_fail()
    db_timestamp = get_db_last_change_timestamp(tree_id)
    # if the database timestamp is None, we cannot determine if the db
    # was changed, so we skip caching!
    should_skip = db_timestamp is None
    return should_skip


def skip_cache_missing_media(*args, **kwargs) -> bool:
    """Look up the media object, and skip caching when it does not exist.

    Runs before the cache key is made, so the key functions can rely on
    `g.cached_media` and the view is left to raise the 404.
    """
    try:
        g.cached_media = get_db_handle().get_media_from_handle(kwargs["handle"])
    except HandleError:
        return True
    # the private proxy returns None for private objects
    return g.cached_media is None


def is_cacheable_response(rv) -> bool:
    """Only cache successful responses.

    Since Flask-Caching 2.5.0, an exception raised by `abort()` is cached as
    well. An error can depend on the server rather than the tree or the file
    (e.g. an addon or OpenCV that isn't installed yet), so it must not be served
    until the tree changes, or for good from the thumbnail cache.
    The view may return something other than a `Response`, e.g. a string.
    """
    return getattr(rv, "status_code", 200) < 400


_request_cached = request_cache.cached(
    make_cache_key=make_cache_key_request,
    unless=skip_cache_condition_request,
    response_filter=is_cacheable_response,
)


def request_cache_decorator(f: Callable) -> Callable:
    """Cache the view's response and use the cache key as its ETag.

    A cache key determines the response, so its hash is a valid ETag that,
    unlike the hash of the body, is known before the view runs.
    If caching is skipped, the response keeps its body-hash ETag.
    """
    cached_f = _request_cached(f)

    @wraps(f)
    def wrapper(*args, **kwargs):
        g.pop("request_cache_key", None)
        rv = cached_f(*args, **kwargs)
        cache_key = g.pop("request_cache_key", None)
        if (
            cache_key
            and isinstance(rv, Response)
            and rv.status_code == 200
            and not getattr(rv, "_has_custom_etag", False)
        ):
            rv.set_etag(hashlib.sha256(cache_key.encode()).hexdigest())
        return rv

    return wrapper


thumbnail_cache_decorator = thumbnail_cache.cached(
    make_cache_key=make_cache_key_thumbnails,
    unless=skip_cache_missing_media,
    response_filter=is_cacheable_response,
)


def _fetch_user_dict(tree: str | None) -> dict[str, dict]:
    """Get a mapping of user IDs to user names from the auth database."""
    users = get_all_user_details(tree=tree, include_guid=True)
    return {
        str(user["user_id"]): {"name": user["name"], "full_name": user["full_name"]}
        for user in users
    }


def get_user_dict(user_ids: Collection[str] = ()) -> dict[str, dict]:
    """Get a mapping of user IDs to user names, cached for a short time.

    A cached mapping missing one of `user_ids` is refetched, so a user that is
    not in the cache yet is never reported as unknown.
    """
    tree = get_tree_from_jwt()
    # which users belong to the tree depends on the single-tree setup's tree,
    # and the cache survives restarts that change the configuration
    cache_key = f"user_dict:{tree}:{get_single_tree_id()}"
    user_dict = request_cache.get(cache_key)
    if user_dict is None or any(user_id not in user_dict for user_id in user_ids):
        user_dict = _fetch_user_dict(tree)
        request_cache.set(cache_key, user_dict, timeout=USER_DICT_CACHE_TIMEOUT)
    return user_dict


def make_cache_key_tiles(*args, **kwargs):
    """Make a cache key for map tiles."""
    # max_zoom is a query arg that changes the response, so include it in the key.
    # jwt and checksum are excluded by _hash_request_args as usual.
    arg_hash = _hash_request_args()

    tree = get_tree_from_jwt()
    obj = g.cached_media
    checksum = obj.checksum

    # Include a hash of map:bounds so that updating the attribute (without
    # changing the file) correctly invalidates cached tiles.
    bounds_value = ""
    for attr in obj.attribute_list:
        if str(attr.get_type()) == "map:bounds":
            bounds_value = attr.get_value()
            break
    bounds_hash = hashlib.md5(bounds_value.encode()).hexdigest()

    dbmgr = get_db_manager(tree)
    # affects the Cache-Control header, so must be part of the key
    is_versioned = "versioned" if "checksum" in request.args else "unversioned"
    # z/x/y are encoded in request.path
    cache_key = (
        checksum
        + request.path
        + arg_hash
        + bounds_hash
        + dbmgr.dirname
        + is_versioned
        + ":tile"
    )
    return cache_key


tile_cache_decorator = thumbnail_cache.cached(
    make_cache_key=make_cache_key_tiles,
    unless=skip_cache_missing_media,
    response_filter=is_cacheable_response,
)


def make_cache_key_face_detection(*args, **kwargs):
    """Make a cache key for face detection results."""
    # The result only depends on the file, so key on its checksum rather than
    # on the tree's last change, and on the detection version so that cached
    # results are invalidated when the detection changes.
    arg_hash = _hash_request_args()
    tree = get_tree_from_jwt()
    checksum = g.cached_media.checksum
    dbmgr = get_db_manager(tree)
    return (
        checksum
        + request.path
        + arg_hash
        + dbmgr.dirname
        + f":faces-v{FACE_DETECTION_VERSION}"
    )


face_detection_cache_decorator = thumbnail_cache.cached(
    make_cache_key=make_cache_key_face_detection,
    unless=skip_cache_missing_media,
    response_filter=is_cacheable_response,
)


def _native_max_zoom_cache_key(checksum: str, bounds: list) -> str:
    """Make a cache key for the native max zoom of a georeferenced media file."""
    bounds_hash = hashlib.md5(json.dumps(bounds).encode()).hexdigest()
    return f"{checksum}:{bounds_hash}:native_max_zoom"


def get_cached_native_max_zoom(checksum: str, bounds: list) -> int | None:
    """Get the cached native max zoom for a georeferenced media file, if known."""
    return persistent_cache.get(_native_max_zoom_cache_key(checksum, bounds))


def set_cached_native_max_zoom(
    checksum: str, bounds: list, native_max_zoom: int
) -> None:
    """Cache the native max zoom for a georeferenced media file."""
    persistent_cache.set(_native_max_zoom_cache_key(checksum, bounds), native_max_zoom)
