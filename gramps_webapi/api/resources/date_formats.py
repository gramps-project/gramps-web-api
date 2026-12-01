"""Locale-specific date display formats."""

from flask import Response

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
        return self.response(
            200,
            {
                "locale": locale.language[0],
                "formats": [
                    {"format": index, "label": label}
                    for index, label in enumerate(locale.date_displayer.formats)
                ],
            },
        )
