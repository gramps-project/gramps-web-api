"""Regression coverage for reset email rendering."""

from gramps_webapi.api.emails import email_confirm_email, email_reset_pw


def test_reset_email_preserves_link_without_username():
    base_url = "https://example.test"
    token = "reset-token"
    link = f"{base_url}/api/users/-/password/reset/?jwt={token}"
    for body in email_reset_pw(base_url, token):
        assert link in body
        assert "Hi " not in body


def test_confirmation_email_still_greets_user():
    for body in email_confirm_email("https://example.test", "sample-user", "token"):
        assert "sample-user" in body
