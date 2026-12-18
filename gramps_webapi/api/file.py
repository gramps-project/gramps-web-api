#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      David Straub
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

"""File handling utilities."""

import hashlib
import json
import os
import shutil
import tempfile
from io import BytesIO
from pathlib import Path
from typing import IO, Any, BinaryIO, Optional, Tuple, Union

from flask import current_app, jsonify, make_response, send_file, send_from_directory
from gramps.gen.db.base import DbReadBase
from gramps.gen.errors import HandleError
from gramps.gen.lib import Media
from PIL import Image

from gramps_webapi.const import MIME_AVIF, MIME_PNG

from ..types import FilenameOrPath
from .cache import get_cached_native_max_zoom, set_cached_native_max_zoom
from .faces import detect_faces, head_shot_region
from .image import (
    LocalFileThumbnailHandler,
    abort_on_image_errors,
    get_map_tile,
    get_native_max_zoom,
    open_image,
    transparent_png_tile,
)
from .util import abort_with_message


def is_inline_safe_mime(mime: Optional[str]) -> bool:
    """Return whether a media file of this MIME type may be shown inline.

    Types a browser would render as a page (HTML, SVG, XML, ...) are not.
    """
    mime = (mime or "").split(";")[0].strip().lower()
    if mime == "image/svg+xml":
        return False
    if mime.split("/")[0] in {"image", "audio", "video"}:
        return True
    return mime in {"application/pdf", "text/plain"}


def _get_map_bounds(media) -> list | None:
    """Return [[lat_min, lon_min], [lat_max, lon_max]] from the map:bounds attribute, or None."""
    for attr in media.attribute_list:
        if str(attr.get_type()) == "map:bounds":
            try:
                bounds = json.loads(attr.get_value())
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
            try:
                (lat_min, lon_min), (lat_max, lon_max) = bounds
                if lat_min >= lat_max or lon_min >= lon_max:
                    return None
                return [
                    [float(lat_min), float(lon_min)],
                    [float(lat_max), float(lon_max)],
                ]
            except (TypeError, ValueError):
                return None
    return None


class FileHandler:
    """Generic handler for a single media file."""

    def __init__(self, handle, db_handle: DbReadBase):
        """Initialize self."""
        self.db_handle = db_handle
        self.handle = handle
        self.media = self._get_media_object()
        self.mime = self.media.mime
        self.path = self.media.path
        self.checksum = self.media.checksum

    def _get_media_object(self) -> Media:
        """Get the media object from the database."""
        try:
            media = self.db_handle.get_media_from_handle(self.handle)
        except HandleError:
            abort_with_message(404, "Media object not found")
            raise  # unreachable - for type checker
        if media is None:
            # the private proxy returns None for private objects
            abort_with_message(404, "Media object not found")
        return media

    def get_file_object(self) -> BinaryIO:
        """Return a binary file object."""
        raise NotImplementedError

    def get_file_size(self) -> int:
        """Return the file size in bytes."""
        raise NotImplementedError

    def file_exists(self) -> bool:
        """Check if the file exists."""
        raise NotImplementedError

    def send_file(self, etag=Optional[str], download: bool = False, filename: str = ""):
        """Send media file to client."""
        raise NotImplementedError

    def send_cropped(self, x1: int, y1: int, x2: int, y2: int, square: bool = False):
        """Send cropped media file to client."""
        raise NotImplementedError

    def send_thumbnail(self, size: int, square: bool = False):
        """Send thumbnail of image."""
        raise NotImplementedError

    def send_thumbnail_cropped(
        self, size: int, x1: int, y1: int, x2: int, y2: int, square: bool = False
    ):
        """Send thumbnail of cropped image."""
        raise NotImplementedError

    def send_map_tile(self, z: int, x: int, y: int, max_zoom: int | None = None):
        """Send a map tile for a georeferenced image."""
        raise NotImplementedError

    def _abort_if_too_large(self) -> None:
        """Abort with 404 if the file is missing, or 413 if it is too large."""
        max_bytes = current_app.config.get("MAX_THUMBNAIL_FILE_BYTES")
        assert max_bytes is not None  # for type checker
        try:
            size = self.get_file_size()
        except FileNotFoundError:
            abort_with_message(404, "Media file not found")
        if size > max_bytes:
            abort_with_message(413, "File too large for thumbnailing")

    def get_face_regions(self, etag: Optional[str] = None):
        """Return head shot regions around detected faces."""
        if self.mime.startswith("image"):
            self._abort_if_too_large()
            fobj = self.get_file_object()
            try:
                regions = [head_shot_region(face) for face in detect_faces(fobj)]
            except ImportError:
                # numpy or opencv missing
                abort_with_message(501, "OpenCV is not installed")
        else:
            regions = []
        res = make_response(jsonify(regions))
        if etag:
            res.headers["ETag"] = etag
        return res

    def get_ocr(self, lang: str, output_format: str = "string"):
        """Return regions containing faces."""
        if not self.mime.startswith("image"):
            return {}
        try:
            import pytesseract
        except ImportError:
            abort_with_message(501, "pytesseract is not installed")

        try:
            pytesseract.get_tesseract_version()
        except pytesseract.TesseractNotFoundError:
            abort_with_message(501, "Tesseract is not installed")
        fobj = self.get_file_object()
        image = open_image(fobj)
        if output_format == "string":
            data = pytesseract.image_to_string(image, lang=lang)
        elif output_format == "boxes":
            data = pytesseract.image_to_boxes(image, lang=lang, output_type="dict")
        elif output_format == "data":
            data = pytesseract.image_to_data(image, lang=lang, output_type="dict")
        elif output_format == "hocr":
            data = pytesseract.image_to_pdf_or_hocr(
                image, lang=lang, extension="hocr"
            ).decode("utf-8")
        else:
            raise ValueError(f"Unknown output format: {output_format}")
        return data


def normalize_media_path(path: str) -> str:
    """Return a media object's path with `/` as the only separator.

    Gramps stores media paths as written on the computer that added them,
    so paths added on Windows use backslashes. The database keeps them that
    way, so that syncing with that computer sees no change; code that turns
    a media path into a name (a ZIP member, a download, a comparison with
    one) uses this function, and code looking for the file on disk uses
    `media_path_to_fs`.
    """
    return path.replace("\\", "/")


def media_path_to_fs(base_dir: FilenameOrPath, path: str) -> str:
    """Return the file system path of a media file, relative to the base dir.

    Backslashes are read as separators, so `a\\b.jpg` is the file `b.jpg` in
    the folder `a`. A backslash is a valid character in POSIX file names,
    though, and earlier versions stored such files under their literal name.
    If there is no file at the converted path but one at the literal path,
    the literal path is returned.
    """
    converted = normalize_media_path(path)
    if converted == path:
        return path
    if not os.path.lexists(os.path.join(base_dir, converted)) and os.path.lexists(
        os.path.join(base_dir, path)
    ):
        return path
    return converted


class LocalFileHandler(FileHandler):
    """Handler for local files."""

    def __init__(self, handle, base_dir, db_handle: DbReadBase):
        """Initialize self given a handle and media base directory."""
        super().__init__(handle, db_handle=db_handle)
        self.base_dir = base_dir
        fs_path = media_path_to_fs(self.base_dir, self.path)
        if os.path.isabs(fs_path):
            self.path_abs = fs_path
            self.path_rel = os.path.relpath(fs_path, self.base_dir)
        else:
            self.path_abs = os.path.join(self.base_dir, fs_path)
            self.path_rel = fs_path

    def _check_path(self) -> None:
        """Check whether the file path is contained within the base dir.

        If not, a `ValueError` is raised.
        """
        base_dir = Path(self.base_dir).resolve()
        file_path = Path(self.path_abs).resolve()
        if base_dir not in file_path.parents:
            raise ValueError(f"File {file_path} is not within the base directory.")

    def file_exists(self) -> bool:
        """Check if the file exists."""
        try:
            self._check_path()
        except ValueError:
            return False
        return Path(self.path_abs).is_file()

    def get_file_object(self) -> BinaryIO:
        """Return a binary file object."""
        try:
            self._check_path()
        except ValueError:
            abort_with_message(403, "File access not allowed")
        try:
            with open(self.path_abs, "rb") as f:
                stream = BytesIO(f.read())
        except FileNotFoundError:
            abort_with_message(404, "Media file not found")
        return stream

    def get_file_size(self) -> int:
        """Return the file size in bytes.

        Assumes the file exists!
        """
        try:
            self._check_path()
        except ValueError as exc:
            raise FileNotFoundError from exc
        return os.path.getsize(self.path_abs)

    def send_file(
        self, etag: Optional[str] = None, download: bool = False, filename: str = ""
    ):
        """Send media file to client."""
        res = make_response(
            send_from_directory(
                self.base_dir,
                self.path_rel,
                mimetype=self.mime,
                as_attachment=download,
                download_name=filename,
            )
        )
        if etag:
            res.headers["ETag"] = etag
        return res

    def send_cropped(self, x1: int, y1: int, x2: int, y2: int, square: bool = False):
        """Send cropped image."""
        try:
            self._check_path()
        except ValueError:
            abort_with_message(403, "File access not allowed")
        self._abort_if_too_large()
        thumb = LocalFileThumbnailHandler(self.path_abs, self.mime)
        buffer = thumb.get_cropped(x1=x1, y1=y1, x2=x2, y2=y2, square=square)
        return send_file(buffer, mimetype=MIME_AVIF)

    def send_thumbnail(self, size: int, square: bool = False):
        """Send thumbnail of image."""
        try:
            self._check_path()
        except ValueError:
            abort_with_message(403, "File access not allowed")
        self._abort_if_too_large()
        thumb = LocalFileThumbnailHandler(self.path_abs, self.mime)
        buffer = thumb.get_thumbnail(size=size, square=square)
        return send_file(buffer, mimetype=MIME_AVIF)

    def send_thumbnail_cropped(
        self, size: int, x1: int, y1: int, x2: int, y2: int, square: bool = False
    ):
        """Send thumbnail of cropped image."""
        try:
            self._check_path()
        except ValueError:
            abort_with_message(403, "File access not allowed")
        self._abort_if_too_large()
        thumb = LocalFileThumbnailHandler(self.path_abs, self.mime)
        buffer = thumb.get_thumbnail_cropped(
            size=size, x1=x1, y1=y1, x2=x2, y2=y2, square=square
        )
        return send_file(buffer, mimetype=MIME_AVIF)

    def send_map_tile(self, z: int, x: int, y: int, max_zoom: int | None = None):
        """Send a map tile for a georeferenced image."""
        if max_zoom is not None and z > max_zoom:
            return send_file(transparent_png_tile(), mimetype=MIME_PNG)
        try:
            self._check_path()
        except ValueError:
            abort_with_message(403, "File access not allowed")
        self._abort_if_too_large()
        bounds = _get_map_bounds(self.media)
        if bounds is None:
            abort_with_message(404, "No map bounds for media object")
        native_max_zoom = get_cached_native_max_zoom(self.checksum, bounds)
        if native_max_zoom is not None and z > native_max_zoom:
            abort_with_message(
                404, "Zoom level exceeds native resolution of source image"
            )
        with abort_on_image_errors(), Image.open(self.path_abs) as img:
            if native_max_zoom is None:
                native_max_zoom = get_native_max_zoom(img.width, img.height, bounds)
                set_cached_native_max_zoom(self.checksum, bounds, native_max_zoom)
            if z > native_max_zoom:
                abort_with_message(
                    404, "Zoom level exceeds native resolution of source image"
                )
            buffer = get_map_tile(img, bounds, z, x, y)
        return send_file(buffer, mimetype=MIME_PNG)


def upload_file_local(
    base_dir: FilenameOrPath, rel_path: FilenameOrPath, stream: IO[bytes]
) -> None:
    """Upload a file from a stream to a path inside the base directory.

    Raises a `ValueError` if the path is outside the base directory.
    """
    base_path = Path(base_dir).resolve()
    path = Path(base_path, rel_path).resolve()
    if base_path not in path.parents:
        # don't allow writing outside of the base directory!
        raise ValueError(f"File {path} is not within the base directory.")
    # create folders if necessary
    os.makedirs(path.parent, exist_ok=True)
    with open(path, "wb") as out:
        shutil.copyfileobj(stream, out)


def get_checksum(fp) -> str:
    """Get the checksum of a file-like object."""
    md5 = hashlib.md5()
    try:
        while True:
            buf = fp.read(65536)
            if not buf:
                break
            md5.update(buf)
        md5sum = md5.hexdigest()
    except (IOError, UnicodeEncodeError):
        return ""
    return md5sum


def process_file(stream: Union[Any, BinaryIO]) -> Tuple[str, int, IO[bytes]]:
    """Process a file from a stream that has a read method."""
    # copy in chunks, spilling to disk, instead of holding the body in memory twice
    fp = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)
    shutil.copyfileobj(stream, fp)
    fp.seek(0)
    checksum = get_checksum(fp)
    size = fp.tell()
    if not checksum:
        raise IOError("Unable to process file.")
    fp.seek(0)
    return checksum, size, fp
