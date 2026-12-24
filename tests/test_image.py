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

"""Tests for PILLOW_MAX_IMAGE_PIXELS configuration and image handling"""

import base64
import io
import os
import shutil
import struct
import subprocess
import warnings
import pytest
from gramps_webapi.app import create_app
from gramps_webapi.api.image import (
    ThumbnailHandler,
    get_map_tile,
    save_image_buffer,
)
from gramps_webapi.const import MIME_PDF
from PIL import Image, ImageCms, TiffImagePlugin, TiffTags
from werkzeug.exceptions import HTTPException

from .test_endpoints.test_upload import get_image

# A real-world D65 grayscale ICC profile (GIMP's "GIMP built-in D65
# Grayscale with sRGB TRC"), used to reproduce https://github.com/gramps-project/gramps-web-api/issues/983
GRAYSCALE_ICC_PROFILE = base64.b64decode(
    "AAACIGxjbXMEMAAAbW50ckdSQVlYWVogB+gABAACAAsABQAkYWNzcEFQUEwAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAGZGVzYwAAAMwAAABuY3BydAAAATwAAAA2d3RwdAAAAXQAAAAUa1RS"
    "QwAAAYgAAAAgZG1uZAAAAagAAAAkZG1kZAAAAcwAAABSbWx1YwAAAAAAAAABAAAADGVuVVMAAABS"
    "AAAAHABHAEkATQBQACAAYgB1AGkAbAB0AC0AaQBuACAARAA2ADUAIABHAHIAYQB5AHMAYwBhAGwA"
    "ZQAgAHcAaQB0AGgAIABzAFIARwBCACAAVABSAEMAAG1sdWMAAAAAAAAAAQAAAAxlblVTAAAAGgAA"
    "ABwAUAB1AGIAbABpAGMAIABEAG8AbQBhAGkAbgAAWFlaIAAAAAAAAPNRAAEAAAABFsxwYXJhAAAA"
    "AAADAAAAAmZmAADypwAADVkAABPQAAAKW21sdWMAAAAAAAAAAQAAAAxlblVTAAAACAAAABwARwBJ"
    "AE0AUG1sdWMAAAAAAAAAAQAAAAxlblVTAAAANgAAABwARAA2ADUAIABHAHIAYQB5AHMAYwBhAGwA"
    "ZQAgAHcAaQB0AGgAIABzAFIARwBCACAAVABSAEMAAA=="
)


def test_avif_grayscale_icc_profile_is_color_managed():
    """save_image_buffer must not embed a stale grayscale ICC profile in RGB output.

    Regression test for https://github.com/gramps-project/gramps-web-api/issues/983:
    a plain convert("RGB") keeps the source grayscale ICC profile in
    image.info, which then gets embedded as-is in the AVIF output, producing
    a file some decoders (e.g. Chrome) refuse to open.
    """
    image = Image.new("L", (10, 10), color=128)
    image.info["icc_profile"] = GRAYSCALE_ICC_PROFILE

    buffer = save_image_buffer(image, fmt="AVIF")
    result = Image.open(buffer)
    result.load()

    assert result.mode == "RGB"
    icc = result.info.get("icc_profile")
    assert icc is not None
    color_space = ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space
    assert color_space.strip() == "RGB"


@pytest.mark.parametrize(
    "mode,color", [("RGB", (128, 128, 128)), ("RGBA", (128, 128, 128, 100))]
)
def test_grayscale_icc_profile_is_dropped_from_rgb_image(mode, color):
    """An RGB image that arrives with a grayscale ICC profile must not keep it.

    Some scanning and photo software saves black-and-white photos as RGB JPEGs
    with a grayscale profile. Embedded in an AVIF, that mismatch makes Chrome
    refuse to open the thumbnail.
    """
    image = Image.new(mode, (10, 10), color=color)
    image.info["icc_profile"] = GRAYSCALE_ICC_PROFILE

    result = Image.open(save_image_buffer(image, fmt="AVIF"))
    result.load()

    assert result.mode == mode
    assert result.info.get("icc_profile") is None


def test_rgb_icc_profile_is_kept():
    """A profile that matches the image's color space is passed through."""
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    image = Image.new("RGB", (10, 10), color=(128, 128, 128))
    image.info["icc_profile"] = profile

    result = Image.open(save_image_buffer(image, fmt="AVIF"))

    assert result.info.get("icc_profile") == profile


def make_malformed_icc_profile() -> bytes:
    """Corrupt the grayscale TRC tag's function type in an otherwise valid profile.

    The result still opens fine via `ImageCms.ImageCmsProfile()` (header and
    tag table are intact), but fails with `ImageCms.PyCMSError` ("cannot
    build transform") when actually used in `ImageCms.profileToProfile()`,
    since littlecms can't build a curve for the unknown function type. This
    reproduces the shape of malformed-but-openable ICC data that can arrive
    in an uploaded image.
    """
    data = bytearray(GRAYSCALE_ICC_PROFILE)
    # The 'kTRC' tag is a parametric curve ('para') at offset 392; its
    # function type (a uint16 right after the 4-byte signature and 4-byte
    # reserved field) is normally 3. Setting it to an unsupported value
    # keeps the tag structurally valid but unusable for a color transform.
    struct.pack_into(">H", data, 392 + 8, 99)
    return bytes(data)


def test_malformed_icc_profile_falls_back_without_raising():
    """save_image_buffer must not crash on a malformed-but-openable ICC profile.

    Regression test for a bug found in review of the fix for
    https://github.com/gramps-project/gramps-web-api/issues/983: an uploaded
    grayscale image can carry ICC profile bytes that open successfully via
    `ImageCms.ImageCmsProfile()` but still raise `ImageCms.PyCMSError` when
    used to build a color transform in `ImageCms.profileToProfile()`. That
    error must be caught and treated like "no usable profile" (plain RGB
    conversion), not left to propagate as an uncaught 500.
    """
    malformed_profile = make_malformed_icc_profile()

    # Confirm this fixture actually reproduces the failure mode we're
    # guarding against: openable, but not usable for a transform.
    ImageCms.ImageCmsProfile(io.BytesIO(malformed_profile))
    with pytest.raises(ImageCms.PyCMSError):
        ImageCms.profileToProfile(
            Image.new("L", (10, 10), color=128),
            ImageCms.ImageCmsProfile(io.BytesIO(malformed_profile)),
            ImageCms.createProfile("sRGB"),
            outputMode="RGB",
        )

    image = Image.new("L", (10, 10), color=128)
    image.info["icc_profile"] = malformed_profile

    buffer = save_image_buffer(image, fmt="AVIF")
    result = Image.open(buffer)
    result.load()

    assert result.mode == "RGB"
    assert result.info.get("icc_profile") is None


def make_gray16_png(width: int = 256, height: int = 16) -> io.BytesIO:
    """A 16-bit grayscale PNG with a horizontal gradient from 2030 to 65535.

    All samples are above 255, so clamping to 8 bits makes it entirely white.
    """
    pixels = b"".join(
        struct.pack("<H", 2030 + (65535 - 2030) * x // (width - 1))
        for _ in range(height)
        for x in range(width)
    )
    buffer = io.BytesIO()
    Image.frombytes("I;16", (width, height), pixels).save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def assert_gray_gradient(image: Image.Image) -> None:
    """The gradient must survive: dark on the left, white on the right."""
    gray = image.convert("L")
    assert gray.getpixel((0, 0)) < 20
    assert gray.getpixel((gray.width - 1, 0)) > 240


@pytest.mark.parametrize("fmt", ["AVIF", "PNG"])
def test_gray16_thumbnail_keeps_gradient(fmt):
    """16-bit grayscale must be scaled to 8 bits, not clamped to white.

    Regression test for https://github.com/gramps-project/gramps-web-api/issues/1209.
    The image is large enough that Pillow reduces it, which fails for `I;16`.
    """
    handler = ThumbnailHandler(make_gray16_png(2560, 160), "image/png")
    thumb = Image.open(handler.get_thumbnail(256, fmt=fmt))
    assert thumb.size == (256, 16)
    assert_gray_gradient(thumb)


def test_gray16_crops_keep_gradient():
    """Cropped images and thumbnails of 16-bit grayscale are not white either."""
    handler = ThumbnailHandler(make_gray16_png(), "image/png")
    assert_gray_gradient(Image.open(handler.get_cropped(0, 0, 100, 100, fmt="PNG")))
    handler = ThumbnailHandler(make_gray16_png(), "image/png")
    cropped = handler.get_thumbnail_cropped(64, 0, 0, 100, 100, fmt="PNG")
    assert_gray_gradient(Image.open(cropped))


@pytest.mark.parametrize("mode", ["I;16", "I;16B"])
def test_save_image_buffer_scales_16bit_modes(mode):
    """All of Pillow's 16-bit grayscale modes are scaled down to 8 bits."""
    image = Image.open(make_gray16_png()).convert("I").convert(mode)
    assert_gray_gradient(Image.open(save_image_buffer(image, fmt="PNG")))


def test_32bit_gray_is_not_scaled():
    """A 32-bit `I` image's range is unknown, so small values stay visible."""
    image = Image.frombytes("I", (4, 1), struct.pack("<4i", 0, 64, 128, 255))
    result = Image.open(save_image_buffer(image, fmt="PNG")).convert("L")
    assert [result.getpixel((x, 0)) for x in range(4)] == [0, 64, 128, 255]


def test_gray16_map_tile_keeps_transparency():
    """Scaling must not move the 16-bit transparent color onto other pixels.

    With the key left as is, 51400 / 257 = 200 would become transparent instead.
    """
    pixels = struct.pack("<2H", 200, 51400) * 2
    image = Image.frombytes("I;16", (2, 2), pixels)
    image.info["transparency"] = 200
    tile = Image.open(get_map_tile(image, [[-10, -180], [10, 180]], 0, 0, 0))
    row = tile.height // 2
    assert tile.getpixel((0, row))[3] == 0
    assert tile.getpixel((tile.width - 1, row))[3] == 255


def test_gray16_icc_profile_is_color_managed():
    """A 16-bit grayscale image's ICC profile is converted like an 8-bit one's."""
    image = Image.open(make_gray16_png())
    image.info["icc_profile"] = GRAYSCALE_ICC_PROFILE
    result = Image.open(save_image_buffer(image, fmt="AVIF"))
    result.load()
    assert_gray_gradient(result)
    icc = result.info.get("icc_profile")
    assert icc is not None
    color_space = ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space
    assert color_space.strip() == "RGB"


def test_gray16_map_tile_keeps_gradient():
    """Map tiles of 16-bit grayscale images are not white either."""
    image = Image.open(make_gray16_png())
    # the image covers the tile's whole width at zoom 0
    tile = Image.open(get_map_tile(image, [[-10, -180], [10, 180]], 0, 0, 0))
    row = tile.height // 2
    assert tile.getpixel((0, row))[0] < 20
    assert tile.getpixel((tile.width - 1, row))[0] > 240


def make_two_page_pdf(
    color1=(255, 0, 0), color2=(0, 0, 255), size=(200, 200)
) -> io.BytesIO:
    """Create a minimal 2-page PDF with distinct solid colors."""
    page1 = Image.new("RGB", size, color=color1)
    page2 = Image.new("RGB", size, color=color2)
    buf = io.BytesIO()
    page1.save(buf, format="PDF", save_all=True, append_images=[page2])
    buf.seek(0)
    return buf


def test_pdf_thumbnail_returns_first_page_only():
    """_get_image_pdf must return exactly the first page of a multi-page PDF."""
    RED = (255, 0, 0)
    BLUE = (0, 0, 255)
    buf = make_two_page_pdf(color1=RED, color2=BLUE)
    handler = ThumbnailHandler(buf, MIME_PDF)
    img = handler.get_image()

    # Should be a single PIL Image, not a list
    assert isinstance(img, Image.Image)

    # Center pixel should match the first page's color, not the second's.
    # Allow ±2 tolerance for PDF/rasterization rounding.
    center = img.getpixel((img.width // 2, img.height // 2))[:3]
    assert all(
        abs(a - b) <= 2 for a, b in zip(center, RED)
    ), f"Expected first-page color {RED}, got {center}"
    assert not all(
        abs(a - b) <= 2 for a, b in zip(center, BLUE)
    ), "Got second-page color — first_page/last_page limit not working"


def test_pdf_render_size_capped():
    """Rendered PDF image must not exceed the 2000×2000 cap."""
    buf = make_two_page_pdf(size=(3000, 3000))
    handler = ThumbnailHandler(buf, MIME_PDF)
    img = handler.get_image()
    assert img.width <= 2000 and img.height <= 2000


def test_pdf_render_keeps_the_page_shape():
    """A portrait page must not be stretched to a square, see gramps-web#1450."""
    buf = make_two_page_pdf(size=(595, 842))
    handler = ThumbnailHandler(buf, MIME_PDF)
    img = handler.get_image()
    assert img.height == 2000
    assert abs(img.width / img.height - 595 / 842) < 0.01


def test_square_pdf_thumbnail_is_cropped_like_an_image():
    """Square thumbnails of a portrait page are cropped, not squeezed."""
    page = Image.new("RGB", (595, 842), color=(255, 255, 255))
    # a black band across the top and bottom fifth of the page
    page.paste((0, 0, 0), (0, 0, 595, 168))
    page.paste((0, 0, 0), (0, 674, 595, 842))
    buf = io.BytesIO()
    page.save(buf, format="PDF")
    buf.seek(0)
    thumb = Image.open(ThumbnailHandler(buf, MIME_PDF).get_thumbnail(200, square=True))
    assert thumb.size == (200, 200)
    # cropped, about 15 px of each band remain; squeezed, it would be 40 px
    assert thumb.convert("L").getpixel((100, 25)) > 200
    assert thumb.convert("L").getpixel((100, 5)) < 50


def test_pdf_thumbnail_cache_key_is_versioned():
    """Cached PDF thumbnails from an older renderer must not be served."""
    from gramps_webapi.api.cache import thumbnail_key_suffix
    from gramps_webapi.api.image import PDF_RENDER_VERSION

    assert thumbnail_key_suffix(MIME_PDF) == f":avif:pdf-v{PDF_RENDER_VERSION}"
    # other thumbnails keep their keys, so they aren't all regenerated
    assert thumbnail_key_suffix("image/jpeg") == ":avif"


def test_unsupported_mime_type_aborts_415():
    """A MIME type with no thumbnailer must abort, not raise ValueError."""
    with pytest.raises(HTTPException) as exc_info:
        ThumbnailHandler(io.BytesIO(b""), "application/x-zip-compressed")
    assert exc_info.value.code == 415


def test_corrupt_pdf_aborts_422():
    """A file whose MIME says PDF but whose content is not must abort."""
    handler = ThumbnailHandler(io.BytesIO(b"PK\x03\x04not a pdf"), MIME_PDF)
    with pytest.raises(HTTPException) as exc_info:
        handler.get_image()
    assert exc_info.value.code == 422


def test_corrupt_image_aborts_422():
    """A file whose MIME says image but whose content is not must abort."""
    handler = ThumbnailHandler(io.BytesIO(b"PK\x03\x04not an image"), "image/png")
    with pytest.raises(HTTPException) as exc_info:
        handler.get_image()
    assert exc_info.value.code == 422


def test_truncated_image_aborts_422():
    """A truncated image decodes only on load() and must abort there too."""
    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(255, 0, 0)).save(buf, format="PNG")
    truncated = io.BytesIO(buf.getvalue()[: len(buf.getvalue()) // 2])
    handler = ThumbnailHandler(truncated, "image/png")
    with pytest.raises(HTTPException) as exc_info:
        handler.get_image()
    assert exc_info.value.code == 422


def make_tiff_with_xmp(xmp, tag_type: int, orientation=None) -> io.BytesIO:
    """Return a 40×20 TIFF whose XMP tag is stored with the given TIFF type."""
    ifd = TiffImagePlugin.ImageFileDirectory_v2()
    ifd[700] = xmp
    ifd.tagtype[700] = tag_type
    if orientation is not None:
        ifd[274] = orientation
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), color=(255, 0, 0)).save(buf, format="TIFF", tiffinfo=ifd)
    buf.seek(0)
    return buf


@pytest.mark.parametrize(
    "xmp,tag_type",
    [("<x:xmpmeta/>", TiffTags.ASCII), ((1, 2, 3), TiffTags.SHORT)],
)
@pytest.mark.parametrize("orientation", [None, 6])
def test_tiff_with_non_bytes_xmp_thumbnails(xmp, tag_type, orientation):
    """Pillow assumes TIFF XMP is bytes and raised a TypeError otherwise."""
    with warnings.catch_warnings():
        # Pillow warns about the multi-value XMP tag when writing it
        warnings.simplefilter("ignore", UserWarning)
        buf = make_tiff_with_xmp(xmp, tag_type, orientation)
    expected_size = (20, 40) if orientation == 6 else (40, 20)
    handler = ThumbnailHandler(buf, "image/tiff")
    thumb = Image.open(handler.get_thumbnail(100, fmt="PNG"))
    assert thumb.size == expected_size
    cropped = Image.open(handler.get_thumbnail_cropped(100, 0, 0, 50, 50, fmt="PNG"))
    assert cropped.size == (expected_size[0] // 2, expected_size[1] // 2)


def test_tiff_with_text_xmp_keeps_its_orientation():
    """An orientation stored only in text XMP must still be applied."""
    xmp = (
        '<x:xmpmeta xmlns:tiff="http://ns.adobe.com/tiff/1.0/">'
        "<tiff:Orientation>6</tiff:Orientation></x:xmpmeta>"
    )
    handler = ThumbnailHandler(make_tiff_with_xmp(xmp, TiffTags.ASCII), "image/tiff")
    thumb = Image.open(handler.get_thumbnail(100, fmt="PNG"))
    assert thumb.size == (20, 40)
    cropped = Image.open(handler.get_thumbnail_cropped(100, 0, 0, 50, 50, fmt="PNG"))
    assert cropped.size == (10, 20)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_video_thumbnail_is_first_frame(tmp_path):
    """A video is thumbnailed by its first frame where ffmpeg is installed,
    e.g. in the Docker base image."""
    path = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-f", "lavfi", "-i", "color=c=red:s=64x48:d=1"]
        + ["-pix_fmt", "yuv420p", str(path)],
        check=True,
        capture_output=True,
    )
    with open(path, "rb") as f:
        image = ThumbnailHandler(f, "video/mp4").get_image()
    assert image.size == (64, 48)
    red, green, blue = image.convert("RGB").getpixel((32, 24))
    assert red > 200 and green < 50 and blue < 50


def test_abort_if_too_large_returns_413():
    """_abort_if_too_large must raise HTTPException with code 413 when over the limit."""
    from gramps_webapi.api.file import FileHandler
    from gramps_webapi.config import DefaultConfig

    class _BigFileHandler(FileHandler):
        def get_file_size(self):
            return DefaultConfig.MAX_THUMBNAIL_FILE_BYTES + 1

    opts = {
        "TREE": "test",
        "SECRET_KEY": "test",
        "USER_DB_URI": "sqlite:///:memory:",
        "MAX_THUMBNAIL_FILE_BYTES": DefaultConfig.MAX_THUMBNAIL_FILE_BYTES,
    }
    app = (
        create_app(  # create app for test setup of parameter PIL.Image.MAX_IMAGE_PIXELS
            config=opts,
            config_from_env=False,
        )
    )

    handler = object.__new__(_BigFileHandler)
    with app.app_context():
        with pytest.raises(HTTPException) as exc_info:
            handler._abort_if_too_large()
    assert exc_info.value.code == 413


# fixture for restoring Pillow library default config values
@pytest.fixture(scope="module", autouse=True)
def setup_and_teardown():
    # save PIL.Image.MAX_IMAGE_PIXELS and ENV_CONFIG_FILE before tests
    saved_max_image_pixels = Image.MAX_IMAGE_PIXELS
    from gramps_webapi.const import ENV_CONFIG_FILE

    # set it to None to prevent the config from loading
    old = os.environ.pop(ENV_CONFIG_FILE, None)

    yield

    # restore
    if old:
        os.environ[ENV_CONFIG_FILE] = old
    Image.MAX_IMAGE_PIXELS = saved_max_image_pixels


def test_file_max_pillow_image_pixels_greater_or_equal():
    img, _, _ = get_image(0, 500, 500)
    fh = ThumbnailHandler(img, "image/png")

    # max image pixels greate or equal than pic -> no error
    opts = {
        "TREE": "test",
        "SECRET_KEY": "test",
        "USER_DB_URI": "sqlite:///:memory:",
        "PILLOW_MAX_IMAGE_PIXELS": 500 * 500,
    }
    create_app(  # create app for test setup of parameter PIL.Image.MAX_IMAGE_PIXELS
        config=opts,
        config_from_env=False,
    )
    fh.get_image()


def test_file_max_pillow_image_pixels_lower():
    width, height = 10, 10
    img, _, _ = get_image(0, width, height)
    fh = ThumbnailHandler(img, "image/png")

    # max image pixels lower than pic -> error
    opts = {
        "TREE": "test",
        "SECRET_KEY": "test",
        "USER_DB_URI": "sqlite:///:memory:",
        "PILLOW_MAX_IMAGE_PIXELS": width * height // 2 - 1,
        # set width*height-1=10*10-1=49 cause PIL throw warning if
        # width*height < PILLOW_MAX_IMAGE_PIXELS and
        # width*height/2 > PILLOW_MAX_IMAGE_PIXELS;
        # throw panic if width*height > PILLOW_MAX_IMAGE_PIXELS
    }
    create_app(
        config=opts,
        config_from_env=False,
    )
    with pytest.raises(HTTPException) as exc_info:
        fh.get_image()
    assert exc_info.value.code == 413


# Tests negative and None values of PILLOW_MAX_IMAGE_PIXELS
def test_file_max_pillow_image_pixels_incorrect():
    width, height = 500, 500
    img, _, _ = get_image(0, width, height)
    fh = ThumbnailHandler(img, "image/png")

    # invalid values must leave the limit in place, so set it here rather than
    # relying on an earlier test having lowered it
    Image.MAX_IMAGE_PIXELS = width * height // 2 - 1

    opts = {
        "TREE": "test",
        "SECRET_KEY": "test",
        "USER_DB_URI": "sqlite:///:memory:",
        "PILLOW_MAX_IMAGE_PIXELS": -100,
    }
    create_app(
        config=opts,
        config_from_env=False,
    )
    with pytest.raises(HTTPException) as exc_info:
        fh.get_image()
    assert exc_info.value.code == 413

    opts["PILLOW_MAX_IMAGE_PIXELS"] = None
    create_app(
        config=opts,
        config_from_env=False,
    )
    with pytest.raises(HTTPException) as exc_info:
        fh.get_image()
    assert exc_info.value.code == 413
