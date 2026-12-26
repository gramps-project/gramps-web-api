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

"""Image utilities."""

import io
import math
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Union

from PIL import Image, ImageCms, ImageMath, ImageOps, UnidentifiedImageError
from PIL.Image import DecompressionBombError
from PIL.Image import Image as ImageType

from gramps_webapi.const import MIME_PDF
from gramps_webapi.types import FilenameOrPath

from .util import abort_with_message


@contextmanager
def abort_on_image_errors() -> Iterator[None]:
    """Translate Pillow errors for unreadable images into HTTP error responses.

    Pillow only reads the header on open, so corrupt or truncated files raise a bare
    `OSError` whenever the pixels are actually decoded, which may be much later.
    """
    try:
        yield
    except DecompressionBombError:
        abort_with_message(413, "Image has too many pixels")
    except UnidentifiedImageError:
        abort_with_message(422, "File is not a valid image file")
    except OSError:
        abort_with_message(422, "Image file is corrupt or truncated")


def _fix_xmp(image: ImageType) -> None:
    """Make sure XMP metadata is bytes, as `Image.getexif` assumes.

    TIFF files can store XMP as text or numbers, which makes Pillow raise a
    `TypeError` when it looks for an orientation in it.
    """
    xmp = image.info.get("xmp")
    # Pillow < 11.3 wraps a single TIFF value in a tuple
    if isinstance(xmp, tuple) and len(xmp) == 1:
        xmp = xmp[0]
        image.info["xmp"] = xmp
    if xmp is None or isinstance(xmp, bytes):
        return
    if isinstance(xmp, str):
        image.info["xmp"] = xmp.encode()
    else:
        del image.info["xmp"]


def exif_transpose(image: ImageType) -> ImageType:
    """Rotate the image in place according to its EXIF orientation and return it.

    Pillow's default returns a full copy even when no rotation is needed.
    """
    _fix_xmp(image)
    ImageOps.exif_transpose(image, in_place=True)
    return image


def prevent_clipping(image: ImageType) -> ImageType:
    """Keep later conversions to 8 bits from clipping the image's samples.

    Pillow clamps instead of scaling when it converts 16-bit grayscale (`I;16`,
    `I;16B`, ...) to `L` or `RGB`, which turns typical scans into a white image,
    and it cannot resize some of them at all. So such images are scaled to `L`,
    or `LA` if they have a transparent color; all others are returned unchanged.

    32-bit `I` images are left alone: their range is unknown, and Pillow opens
    16-bit PNGs and TIFFs as `I;16`.
    """
    if not image.mode.startswith("I;16"):
        return image
    gray = image.convert("I")
    # `point` only supports linear functions for `I`, which is all we need;
    # 257 maps 65535 to 255 exactly. Conversions keep `info`, e.g. the ICC profile.
    scaled = gray.point(lambda p: p / 257).convert("L")
    key = scaled.info.pop("transparency", None)
    if isinstance(key, int):
        # the 16-bit key would match the wrong pixels (or none) after scaling
        alpha = ImageMath.lambda_eval(
            lambda args: args["notequal"](args["gray"], key) * 255, gray=gray
        )
        scaled.putalpha(alpha.convert("L"))
    return scaled


def open_image(fp: Union[BinaryIO, FilenameOrPath]) -> ImageType:
    """Open an image, decoding it eagerly so that corrupt data fails here."""
    with abort_on_image_errors():
        image = Image.open(fp)
        # loading a TIFF reads its orientation, so this has to happen first
        _fix_xmp(image)
        image.load()
        return image


# part of the thumbnail cache key for PDFs; bump whenever their rendering changes
PDF_RENDER_VERSION = 2


def image_thumbnail(image: ImageType, size: int, square: bool = False) -> ImageType:
    """Return a thumbnail of `size` (longest side) for the image.

    If `square` is true, the image is cropped to a centered square.
    """
    # before resizing, which fails for some 16-bit modes
    img = prevent_clipping(exif_transpose(image))
    if square:
        # don't enlarge image: square size is at most shorter (!) side's length
        size_orig = min(img.size)
        size_square = min(size_orig, size)
        return ImageOps.fit(
            img,
            (size_square, size_square),
            bleed=0.0,
            centering=(0.5, 0.5),
            method=Image.Resampling.BICUBIC,
        )
    img.thumbnail((size, size))
    return img


def image_square(image: ImageType) -> ImageType:
    """Crop an image to a centered square."""
    size = min(image.size)
    return ImageOps.fit(
        image,
        (size, size),
        bleed=0.0,
        centering=(0.0, 0.5),
        method=Image.Resampling.BICUBIC,
    )


def crop_image(image: ImageType, x1: int, y1: int, x2: int, y2: int) -> ImageType:
    """Crop an image.

    The arguments `x1`, `y1`, `x2`, `y2` are the coordinates of the cropped region
    in percent.
    """
    # Apply EXIF orientation before cropping so that the percentage coordinates
    # (which are defined in display/viewing space) map to the correct pixels.
    image = prevent_clipping(exif_transpose(image))
    width, height = image.size
    x1_abs = x1 * width / 100
    x2_abs = x2 * width / 100
    y1_abs = y1 * height / 100
    y2_abs = y2 * height / 100
    return image.crop((x1_abs, y1_abs, x2_abs, y2_abs))


def save_image_buffer(image: ImageType, fmt="AVIF") -> BinaryIO:
    """Save an image to a binary buffer."""
    buffer = io.BytesIO()
    image = prevent_clipping(image)
    supports_alpha = fmt.upper() in ("AVIF", "PNG", "WEBP")
    if image.mode == "RGBA" and not supports_alpha:
        image = image.convert("RGB")
    elif image.mode not in ("RGB", "RGBA"):
        if image.mode == "L" and image.info.get("icc_profile"):
            # `convert("RGB")` changes the pixel mode but keeps the source
            # ICC profile as-is, which is invalid for RGB output and gets
            # embedded verbatim on save, producing files some decoders
            # (e.g. Chrome for AVIF) refuse to open.
            try:
                source_profile = ImageCms.ImageCmsProfile(
                    io.BytesIO(image.info["icc_profile"])
                )
                transformed_image = ImageCms.profileToProfile(
                    image,
                    source_profile,
                    ImageCms.createProfile("sRGB"),
                    outputMode="RGB",
                )
                # `profileToProfile()` only returns `None` when called with
                # `inPlace=True`, which we don't do here.
                assert transformed_image is not None
                image = transformed_image
            except ImageCms.PyCMSError:
                # The embedded profile is untrusted (uploaded) data: it can be
                # malformed enough to open but still fail to build a color
                # transform. Fall back to an uncolor-managed conversion rather
                # than crashing.
                image = image.convert("RGB")
                image.info.pop("icc_profile", None)
        else:
            image = image.convert("RGB")
            # the profile (if any) belonged to the previous color space
            image.info.pop("icc_profile", None)
    # Some software saves black-and-white photos as RGB with a grayscale profile.
    # Bytes 16-19 of an ICC header are the color space the profile applies to.
    if (image.info.get("icc_profile") or b"")[16:20] != b"RGB ":
        image.info.pop("icc_profile", None)
    image.save(buffer, format=fmt)
    buffer.seek(0)
    return buffer


class ThumbnailHandler:
    """Generic thumbnail handler."""

    # supported MIME types that are not images
    MIME_NO_IMAGE = [MIME_PDF]

    def __init__(self, stream: BinaryIO, mime_type: str) -> None:
        """Initialize self given a binary stream and MIME type."""
        self.stream = stream
        self.mime_type = mime_type
        if self.mime_type.startswith("image/"):
            self.is_image = True
            self.is_video = False
        elif self.mime_type.startswith("video/"):
            self.is_image = False
            self.is_video = True
        else:
            if self.mime_type not in self.MIME_NO_IMAGE:
                abort_with_message(
                    415, f"No thumbnailer found for MIME type {self.mime_type}."
                )
            self.is_image = False
            self.is_video = False

    def get_image(self) -> ImageType:
        """Get a Pillow Image instance."""
        with abort_on_image_errors():
            if self.mime_type == MIME_PDF:
                return self._get_image_pdf()
            if self.is_video:
                return self._get_image_video()
            return open_image(self.stream)

    def get_cropped(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        square: bool = False,
        fmt: str = "AVIF",
    ) -> BinaryIO:
        """Return a cropped version of the image at `path`.

        The arguments `x1`, `y1`, `x2`, `y2` are the coordinates of the cropped region
        in terms of the original image's coordinate system.

        If `square` is true, the image is additionally cropped to a centered square.
        """
        img = self.get_image()
        img = crop_image(img, x1, y1, x2, y2)
        if square:
            img = image_square(img)
        return save_image_buffer(img, fmt=fmt)

    def _get_image_pdf(self) -> ImageType:
        """Get a Pillow Image instance of the PDF's first page."""
        try:
            from pdf2image import convert_from_path
            from pdf2image.exceptions import (
                PDFPageCountError,
                PDFSyntaxError,
                PopplerNotInstalledError,
            )
        except ImportError:
            abort_with_message(501, "pdf2image is not installed")

        try:
            ims = self._apply_to_path(
                convert_from_path,
                first_page=1,
                last_page=1,
                use_cropbox=True,
                dpi=100,
                # a single number scales the longer side, keeping the page's
                # shape; a (width, height) pair would stretch it to that size
                size=2000,
            )
        except PopplerNotInstalledError:
            abort_with_message(501, "Poppler is not installed")
        except (PDFPageCountError, PDFSyntaxError):
            abort_with_message(422, "File is not a valid PDF file")
        return ims[0]

    def _apply_to_path(self, func: Callable, *args, **kwargs):
        """Apply a function to a file path instead of the buffer.

        The first argument of the callable f must be the file path.
        """
        fh, temp_filename = tempfile.mkstemp()
        try:
            with open(temp_filename, "wb") as f:
                shutil.copyfileobj(self.stream, f, length=131072)
                f.flush()
                output = func(temp_filename, *args, **kwargs)
        finally:
            os.close(fh)
            os.remove(temp_filename)
        return output

    def _get_image_video(self) -> ImageType:
        """Get a Pillow Image instance of the video's first frame."""
        try:
            import ffmpeg
        except ImportError:
            abort_with_message(501, "ffmpeg-python is not installed")

        try:
            out, _ = self._apply_to_path(
                lambda path: (
                    ffmpeg.input(path, ss=0)
                    .output("pipe:", format="image2", pix_fmt="rgb24", vframes=1)
                    .run(capture_stdout=True, capture_stderr=True)
                )
            )
        except FileNotFoundError:
            abort_with_message(501, "The ffmpeg binary is not installed")
        except ffmpeg.Error:
            abort_with_message(422, "Unable to extract a frame from the video file")
        return open_image(io.BytesIO(out))

    def get_thumbnail(
        self, size: int, square: bool = False, fmt: str = "AVIF"
    ) -> BinaryIO:
        """Return a thumbnail of `size` (longest side) for the image.

        If `square` is true, the image is cropped to a centered square.
        """
        img = self.get_image()
        img = image_thumbnail(image=img, size=size, square=square)
        return save_image_buffer(img, fmt=fmt)

    def get_thumbnail_cropped(
        self,
        size: int,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        square: bool = False,
        fmt: str = "AVIF",
    ) -> BinaryIO:
        """Return a cropped thumbnail of `size` (longest side) of the image at `path`.

        The arguments `x1`, `y1`, `x2`, `y2` are the coordinates of the cropped region
        in terms of the original image's coordinate system.

        If `square` is true, the image is cropped to a centered square.
        """
        img = self.get_image()
        img = crop_image(img, x1, y1, x2, y2)
        img = image_thumbnail(image=img, size=size, square=square)
        return save_image_buffer(img, fmt=fmt)


class LocalFileThumbnailHandler(ThumbnailHandler):
    """Thumbnail handler for local files."""

    def __init__(self, path: FilenameOrPath, mime_type: str) -> None:
        """Initialize self given a path and MIME type."""
        self.path = Path(path)
        try:
            with open(self.path, "rb") as f:
                stream = io.BytesIO(f.read())
        except FileNotFoundError:
            abort_with_message(404, "Media file not found")
        super().__init__(stream=stream, mime_type=mime_type)


def _tile_bounds_lonlat(z: int, x: int, y: int) -> tuple:
    """Return (lon_min, lat_min, lon_max, lat_max) for an XYZ slippy map tile."""
    n = 2**z
    lon_min = x / n * 360.0 - 180.0
    lon_max = (x + 1) / n * 360.0 - 180.0
    lat_max = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat_min = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    return lon_min, lat_min, lon_max, lat_max


def _lat_to_tile_pixel_y(
    lat: float, z: int, y_tile: int, tile_size: int = 256
) -> float:
    """Convert latitude to pixel y within a slippy map tile (Web Mercator)."""
    lat_rad = math.radians(lat)
    y_merc = (
        1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi
    ) / 2.0
    return y_merc * (2**z) * tile_size - y_tile * tile_size


def get_native_max_zoom(
    img_width: int, img_height: int, bounds: list, tile_size: int = 256
) -> int:
    """Return the highest zoom level at which the image is at or above native resolution.

    bounds: [[lat_min, lon_min], [lat_max, lon_max]]
    Beyond this zoom, tiles would be showing upscaled (blurry) source pixels rather
    than new detail.
    """
    img_lat_min, img_lon_min = bounds[0]
    img_lat_max, img_lon_max = bounds[1]
    lon_span = img_lon_max - img_lon_min
    lat_span = img_lat_max - img_lat_min
    if lon_span <= 0 or lat_span <= 0:
        return 0

    # Pixel span the image's bounds would occupy at zoom 0, per axis.
    lon_pixel_span_z0 = lon_span / 360.0 * tile_size
    try:
        lat_pixel_span_z0 = _lat_to_tile_pixel_y(
            img_lat_min, 0, 0, tile_size
        ) - _lat_to_tile_pixel_y(img_lat_max, 0, 0, tile_size)
    except ValueError:
        # Latitude outside the valid Mercator range (e.g. malformed map:bounds).
        return 0
    if lon_pixel_span_z0 <= 0 or lat_pixel_span_z0 <= 0:
        return 0

    # Zoom level at which each axis reaches 1 image pixel per tile pixel.
    z_lon = math.log2(img_width / lon_pixel_span_z0)
    z_lat = math.log2(img_height / lat_pixel_span_z0)

    # Whichever axis saturates first determines when upscaling starts.
    return max(0, math.floor(min(z_lon, z_lat)))


def transparent_png_tile(tile_size: int = 256) -> BinaryIO:
    """Return a buffer containing a fully transparent RGBA PNG tile."""
    return save_image_buffer(
        Image.new("RGBA", (tile_size, tile_size), (0, 0, 0, 0)), fmt="PNG"
    )


def get_map_tile(
    image: ImageType,
    bounds: list,
    z: int,
    x: int,
    y: int,
    tile_size: int = 256,
) -> BinaryIO:
    """Return a tile_size × tile_size RGBA PNG map tile for a georeferenced image.

    bounds: [[lat_min, lon_min], [lat_max, lon_max]]
    Source image assumed equirectangular (linear lat/lon → pixel).
    Destination tile uses Web Mercator for correct geographic placement.
    """
    image = prevent_clipping(exif_transpose(image))

    img_lat_min, img_lon_min = bounds[0]
    img_lat_max, img_lon_max = bounds[1]
    img_width, img_height = image.size

    tile_lon_min, tile_lat_min, tile_lon_max, tile_lat_max = _tile_bounds_lonlat(
        z, x, y
    )

    ov_lon_min = max(img_lon_min, tile_lon_min)
    ov_lon_max = min(img_lon_max, tile_lon_max)
    ov_lat_min = max(img_lat_min, tile_lat_min)
    ov_lat_max = min(img_lat_max, tile_lat_max)

    tile_img = Image.new("RGBA", (tile_size, tile_size), (0, 0, 0, 0))

    if ov_lon_min >= ov_lon_max or ov_lat_min >= ov_lat_max:
        return save_image_buffer(tile_img, fmt="PNG")

    # Source pixels: linear equirectangular mapping
    lon_span = img_lon_max - img_lon_min
    lat_span = img_lat_max - img_lat_min
    if lon_span == 0 or lat_span == 0:
        return save_image_buffer(tile_img, fmt="PNG")
    src_x1 = (ov_lon_min - img_lon_min) / lon_span * img_width
    src_x2 = (ov_lon_max - img_lon_min) / lon_span * img_width
    # y=0 is top (lat_max), y=height is bottom (lat_min)
    src_y1 = (img_lat_max - ov_lat_max) / lat_span * img_height
    src_y2 = (img_lat_max - ov_lat_min) / lat_span * img_height

    # Destination pixels: Mercator-correct placement within the tile
    tile_lon_span = tile_lon_max - tile_lon_min
    dst_x1 = round((ov_lon_min - tile_lon_min) / tile_lon_span * tile_size)
    dst_x2 = round((ov_lon_max - tile_lon_min) / tile_lon_span * tile_size)
    dst_y1 = round(_lat_to_tile_pixel_y(ov_lat_max, z, y, tile_size))
    dst_y2 = round(_lat_to_tile_pixel_y(ov_lat_min, z, y, tile_size))

    dst_w = dst_x2 - dst_x1
    dst_h = dst_y2 - dst_y1
    if dst_w <= 0 or dst_h <= 0:
        return save_image_buffer(tile_img, fmt="PNG")

    crop = image.crop((src_x1, src_y1, src_x2, src_y2))
    if crop.mode != "RGBA":
        crop = crop.convert("RGBA")
    crop = crop.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    tile_img.paste(crop, (dst_x1, dst_y1), crop)

    return save_image_buffer(tile_img, fmt="PNG")
