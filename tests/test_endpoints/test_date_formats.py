"""Tests for the /api/date-formats endpoint."""

import unittest

from gramps_webapi.api.util import get_locale_for_language
from gramps_webapi.auth.const import ROLE_GUEST

from . import BASE_URL, get_test_client
from .checks import check_conforms_to_openapi_schema, check_requires_token

TEST_URL = BASE_URL + "/date-formats/"


class TestDateFormats(unittest.TestCase):
    """Test cases for the /api/date-formats endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_requires_token(self):
        """Authorization is required."""
        check_requires_token(self, TEST_URL)

    def test_returns_formats_for_the_requested_locale(self):
        """Formats, labels, and examples match the selected Gramps locale."""
        response = check_conforms_to_openapi_schema(
            self, TEST_URL + "?locale=sv", "DateFormats", role=ROLE_GUEST
        )

        locale = get_locale_for_language("sv", default=True)
        self.assertEqual(response["locale"], locale.language[0])
        self.assertEqual(
            response["formats"],
            [
                {
                    "number": number,
                    "name": label.split("\x04", 1)[-1],
                    "example": self._format_example(locale, number),
                }
                for number, label in enumerate(locale.date_displayer.formats)
            ],
        )

    def test_english_labels_do_not_include_translation_context(self):
        """English format names exclude gettext translation contexts."""
        response = check_conforms_to_openapi_schema(
            self, TEST_URL + "?locale=en", "DateFormats", role=ROLE_GUEST
        )

        for date_format in response["formats"]:
            self.assertNotIn("\x04", date_format["name"])

    @staticmethod
    def _format_example(locale, number):
        """Return the sample date rendered with the selected format."""
        from gramps.gen.lib import Date

        sample = Date()
        sample.set_yr_mon_day(1946, 4, 22)
        displayer = type(locale.date_displayer)(number, blocale=locale)
        displayer.dhformat = locale.date_displayer.dhformat
        return displayer.display(sample)
