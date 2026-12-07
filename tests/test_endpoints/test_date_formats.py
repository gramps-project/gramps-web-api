"""Tests for the /api/date-formats endpoint."""

import unittest

from gramps_webapi.api.util import get_locale_for_language
from gramps_webapi.auth.const import ROLE_GUEST

from . import BASE_URL, get_test_client
from .checks import check_conforms_to_openapi_schema, check_requires_token
from .util import fetch_header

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

    def test_examples_include_known_hard_coded_values(self):
        """Known locale examples detect mistakes in format construction."""
        sv_response = check_conforms_to_openapi_schema(
            self, TEST_URL + "?locale=sv", "DateFormats", role=ROLE_GUEST
        )
        de_response = check_conforms_to_openapi_schema(
            self, TEST_URL + "?locale=de", "DateFormats", role=ROLE_GUEST
        )

        sv_format_zero = next(
            item for item in sv_response["formats"] if item["number"] == 0
        )
        de_format_six = next(
            item for item in de_response["formats"] if item["number"] == 6
        )
        self.assertEqual(sv_format_zero["example"], "1946-04-22")
        self.assertEqual(de_format_six["example"], "22.04.1946")

    def test_cache_control_is_revalidatable(self):
        """Format examples use a short cache lifetime without immutable."""
        header = fetch_header(self.client, role=ROLE_GUEST)
        response = self.client.get(TEST_URL + "?locale=sv", headers=header)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "max-age=86400")

    @staticmethod
    def _format_example(locale, number):
        """Return the sample date rendered with the selected format."""
        from gramps.gen.lib import Date

        sample = Date()
        sample.set_yr_mon_day(1946, 4, 22)
        displayer = type(locale.date_displayer)(number, blocale=locale)
        displayer.dhformat = locale.date_displayer.dhformat
        return displayer.display(sample)
