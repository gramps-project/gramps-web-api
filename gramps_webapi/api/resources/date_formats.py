"""Locale-specific date display formats."""

from flask import Response
from gramps.gen.lib import Date

from ..blueprint import api_blueprint
from ..util import get_locale_for_language
from . import ProtectedResource
from .emit import GrampsJSONEncoder
from .schemas import DateFormatsQueryArgs, DateFormatsSchema


class DateFormatsResource(ProtectedResource, GrampsJSONEncoder):
    """Date display formats supported by a Gramps locale."""

    @api_blueprint.response(200, DateFormatsSchema())
    @api_blueprint.arguments(DateFormatsQueryArgs, location="query")
    def get(self, args) -> Response:
        """List date display formats for a locale."""
        locale = get_locale_for_language(args["locale"], default=True)
        assert locale is not None
        sample = Date()
        sample.set_yr_mon_day(1946, 4, 22)
        displayer_cls = type(locale.date_displayer)
        formats = []
        for number, label in enumerate(locale.date_displayer.formats):
            displayer = displayer_cls(number, blocale=locale)
            displayer.dhformat = locale.date_displayer.dhformat
            formats.append(
                {
                    "number": number,
                    "name": label.split("\x04", 1)[-1],
                    "example": displayer.display(sample),
                }
            )
        return self.response(
            200,
            {
                "locale": locale.language[0],
                "formats": formats,
            },
            cache_control="max-age=31536000, immutable",
        )
