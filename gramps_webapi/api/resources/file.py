#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020        Christopher Horn
# Copyright (C) 2020, 2021  David Straub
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

"""Endpoint for up- and downloading media files."""

import json
import os
from http import HTTPStatus
from typing import Dict

from flask import Response, abort, request
from flask_jwt_extended import get_jwt_identity
from gramps.gen.db import DbTxn
from gramps.gen.errors import HandleError
from gramps.gen.lib import Media
from marshmallow import Schema
from webargs import fields

from ...auth import add_tree_usage_media
from ...auth.const import PERM_EDIT_OBJ
from ...util import get_extension
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..file import is_inline_safe_mime, normalize_media_path, process_file
from ..media import check_quota_media, get_media_handler
from ..tasks import run_task, update_media_usage_task
from ..util import (
    abort_with_message,
    get_db_handle,
    get_tree_from_jwt,
    get_tree_from_jwt_or_fail,
)
from . import ProtectedResource
from .util import transaction_to_json, update_object


class MediaFileGetQueryArgs(Schema):
    """Query arguments for GET /media/<handle>/file."""

    download = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, return the file as an attachment (forces download)."
        },
    )
    jwt = fields.String(
        required=False,
        metadata={
            "description": "JWT token for download authentication (used when the browser fetches the file directly)."
        },
    )


class MediaFilePutQueryArgs(Schema):
    """Query arguments for PUT /media/<handle>/file."""

    uploadmissing = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, upload a missing file for an existing media object without modifying the object record."
        },
    )


class MediaFileResource(ProtectedResource):
    """Resource for media files."""

    @api_blueprint.arguments(MediaFileGetQueryArgs, location="query")
    def get(self, args: Dict, handle) -> Response:
        """Download a file."""
        db_handle = get_db_handle()
        try:
            obj = db_handle.get_media_from_handle(handle)
        except HandleError:
            abort(HTTPStatus.NOT_FOUND)
        if obj is None:
            # the private proxy returns None for private objects
            abort(HTTPStatus.NOT_FOUND)
        tree = get_tree_from_jwt()
        handler = get_media_handler(db_handle, tree).get_file_handler(
            handle, db_handle=db_handle
        )
        # only passive types are shown in the browser; anything a browser
        # would render as a page (HTML, SVG, ...) is sent as an attachment
        download = bool(args.get("download")) or not is_inline_safe_mime(obj.mime)
        filename = os.path.basename(normalize_media_path(obj.path))
        res = handler.send_file(etag=obj.checksum, download=download, filename=filename)
        res.headers["X-Content-Type-Options"] = "nosniff"
        # defence in depth if a file is opened as a document anyway; not for
        # PDFs, because Chromium's PDF viewer refuses to run in a sandbox
        if (obj.mime or "").split(";")[0].strip().lower() != "application/pdf":
            res.headers["Content-Security-Policy"] = "sandbox"
        return res

    @api_blueprint.arguments(MediaFilePutQueryArgs, location="query")
    def put(self, args: Dict, handle: str) -> Response:
        """Upload a file and update the media object."""
        require_permissions([PERM_EDIT_OBJ])
        db_handle = get_db_handle()
        try:
            obj: Media = db_handle.get_media_from_handle(handle)
        except HandleError:
            abort(HTTPStatus.NOT_FOUND)
        checksum_old = obj.checksum
        for etag in request.if_match:
            if etag != checksum_old:
                abort_with_message(412, "ETag mismatch. Resource has been modified.")
        mime = request.mimetype
        if not mime:
            abort_with_message(HTTPStatus.NOT_ACCEPTABLE, "Media type not recognized")
        checksum, size, f = process_file(request.stream)
        tree = get_tree_from_jwt_or_fail()
        media_handler = get_media_handler(db_handle, tree)
        file_handler = media_handler.get_file_handler(handle, db_handle=db_handle)
        if checksum == obj.checksum:
            if not args.get("uploadmissing") or file_handler.file_exists():
                # don't allow PUTting if the file didn't change
                abort_with_message(
                    HTTPStatus.CONFLICT,
                    "Uploaded file has the same checksum as the existing media object",
                )
            # we're uploading a missing file!
            # new size will add to the quota
            check_quota_media(to_add=size, tree=tree)
            # use existing path
            path = obj.get_path()
            try:
                media_handler.upload_file(f, checksum, mime, path=path)
            except ValueError:
                abort_with_message(HTTPStatus.FORBIDDEN, "File access not allowed")
            add_tree_usage_media(tree, size)
            run_task(update_media_usage_task, tree=tree, user_id=get_jwt_identity())
            return Response(status=200)
        if args.get("uploadmissing"):
            abort_with_message(
                HTTPStatus.CONFLICT, "Uploaded file has the wrong checksum"
            )
        # we're updating an existing file
        if not get_extension(mime):
            abort_with_message(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Media type not supported"
            )
        try:
            size_old = file_handler.get_file_size()
        except FileNotFoundError:
            size_old = 0
        size_delta = size - size_old
        if size_delta > 0:
            check_quota_media(to_add=size_delta, tree=tree)
        media_handler.upload_file(f, checksum, mime)
        obj.set_checksum(checksum)
        path = media_handler.get_default_filename(checksum, mime)
        obj.set_path(path)
        obj.set_mime_type(mime)
        db_handle_writable = get_db_handle(readonly=False)
        with DbTxn("Edit Media Object", db_handle_writable) as trans:
            try:
                update_object(db_handle_writable, obj, trans)
            except (AttributeError, ValueError) as exc:
                abort_with_message(400, "Error while updating object")
            trans_dict = transaction_to_json(trans)
        if size_delta > 0:
            add_tree_usage_media(tree, size_delta)
        run_task(update_media_usage_task, tree=tree, user_id=get_jwt_identity())
        return Response(
            response=json.dumps(trans_dict), status=200, mimetype="application/json"
        )
