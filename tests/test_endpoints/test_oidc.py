#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2025           Alexander Bocken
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

"""Tests for the OIDC API endpoints."""

import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from authlib.integrations.flask_client import OAuth
from flask import Flask, redirect
from joserfc import jwt
from joserfc.jwk import RSAKey

from gramps_webapi.api.cache import persistent_cache

from . import BASE_URL, get_single_tree_test_client, get_test_client


def _parse_id_token(iss, metadata_issuer, claims_options):
    """Have Authlib validate a signed ID token with these claims options."""
    key = RSAKey.generate_key(2048, {"kid": "key1"})
    now = int(time.time())
    claims = {"iss": iss, "sub": "user123", "aud": "ms-id", "nonce": "n"}
    id_token = jwt.encode(
        {"alg": "RS256", "kid": "key1"}, {**claims, "iat": now, "exp": now + 60}, key
    )
    client = OAuth(Flask(__name__)).register(
        "microsoft",
        client_id="ms-id",
        issuer=metadata_issuer,
        jwks={"keys": [key.as_dict(private=False)]},
    )
    return client.parse_id_token(
        {"id_token": id_token}, nonce="n", claims_options=claims_options
    )


class TestOIDCEndpoints(unittest.TestCase):
    """Test cases for OIDC API endpoints."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_oidc_config_disabled(self):
        """Test OIDC config endpoint when OIDC is disabled."""
        rv = self.client.get(BASE_URL + "/oidc/config/")
        self.assertEqual(rv.status_code, 200)
        data = rv.get_json()
        self.assertFalse(data.get("enabled", True))

    @patch.dict("os.environ", {"GRAMPSWEB_OIDC_ENABLED": "true"})
    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.get_provider_config")
    def test_oidc_config_enabled(
        self, mock_get_provider_config, mock_get_providers, mock_oidc_enabled
    ):
        """Test OIDC config endpoint when OIDC is enabled."""
        mock_get_provider_config.return_value = {"name": "Custom Provider"}
        rv = self.client.get(BASE_URL + "/oidc/config/")
        self.assertEqual(rv.status_code, 200)
        data = rv.get_json()
        self.assertTrue(data.get("enabled"))
        self.assertIn("providers", data)
        self.assertEqual(len(data["providers"]), 1)
        self.assertEqual(data["providers"][0]["id"], "custom")
        self.assertEqual(data["providers"][0]["name"], "Custom Provider")
        self.assertFalse(data.get("disable_local_auth", False))
        # auto_redirect follows the OIDC_AUTO_REDIRECT config option
        self.assertIn("auto_redirect", data)

    @patch.dict("os.environ", {"GRAMPSWEB_OIDC_ENABLED": "true"})
    @patch("gramps_webapi.auth.oidc_helpers.is_oidc_enabled", return_value=True)
    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.get_provider_config")
    def test_oidc_config_with_disabled_local_auth(
        self,
        mock_get_provider_config,
        mock_get_providers,
        mock_oidc_enabled,
        mock_helper_oidc_enabled,
    ):
        """Test OIDC config endpoint with local auth disabled."""
        mock_get_provider_config.return_value = {"name": "Custom Provider"}

        self.client.application.config["BASE_URL"] = "http://localhost:5000"
        self.client.application.config["OIDC_DISABLE_LOCAL_AUTH"] = True
        self.client.application.config["OIDC_AUTO_REDIRECT"] = False

        rv = self.client.get(BASE_URL + "/oidc/config/")
        self.assertEqual(rv.status_code, 200)
        data = rv.get_json()
        self.assertTrue(data.get("enabled"))
        self.assertTrue(data.get("disable_local_auth"))
        self.assertFalse(data.get("auto_redirect"))

    def test_oidc_login_disabled(self):
        """Test OIDC login endpoint when OIDC is disabled."""
        rv = self.client.get(BASE_URL + "/oidc/login/?provider=custom")
        self.assertEqual(rv.status_code, 404)
        data = rv.get_json()
        self.assertIn("not enabled", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_oidc_login_no_client(self, mock_providers, mock_oidc_enabled):
        """Test OIDC login when OAuth client is not initialized."""
        # Patch the extensions dict on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": None},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/login/?provider=custom")
            self.assertEqual(rv.status_code, 500)
            data = rv.get_json()
            self.assertIn("not properly initialized", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_oidc_login_success(self, mock_providers, mock_oidc_enabled):
        """Test successful OIDC login redirect."""
        # Mock OAuth client
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client

        # Mock the authorize_redirect to return a redirect response
        mock_response = MagicMock()
        mock_response.status_code = 302
        mock_oidc_client.authorize_redirect.return_value = mock_response

        # Patch the extensions dict on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch(
                "gramps_webapi.api.resources.oidc.tree_exists", return_value=True
            ):
                rv = self.client.get(
                    BASE_URL + "/oidc/login/?provider=custom&tree=some_tree"
                )
            # The actual redirect handling depends on the OAuth library
            # We just verify the client method was called
            mock_oidc_client.authorize_redirect.assert_called_once()

    def test_oidc_callback_disabled(self):
        """Test OIDC callback endpoint when OIDC is disabled."""
        rv = self.client.get(BASE_URL + "/oidc/callback/?code=test123&provider=custom")
        self.assertEqual(rv.status_code, 404)
        data = rv.get_json()
        self.assertIn("not enabled", data["error"]["message"])

    def test_oidc_callback_iss_param_not_rejected(self):
        """Test that the iss parameter (sent by Keycloak per RFC 9207) is not rejected.

        Regression test: the flask-smorest migration dropped unknown=EXCLUDE from the
        callback endpoint, causing providers that include iss in the redirect URL to
        receive a 422 instead of being processed normally.
        """
        rv = self.client.get(
            BASE_URL
            + "/oidc/callback/?code=test123&provider=custom&iss=https%3A%2F%2Fkeycloak.example.com%2Frealms%2Fmyrealm"
        )
        # OIDC is disabled in the test environment, so we expect 404.
        # Before the fix, the unknown `iss` query param was rejected first, giving 422.
        self.assertNotEqual(rv.status_code, 422)
        self.assertEqual(rv.status_code, 404)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_oidc_callback_no_client(self, mock_providers, mock_oidc_enabled):
        """Test OIDC callback when OAuth client is not initialized."""
        # Patch the extensions dict on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": None},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/callback/?code=test123&provider=custom"
            )
            self.assertEqual(rv.status_code, 500)
            data = rv.get_json()
            self.assertIn("not properly initialized", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    @patch("gramps_webapi.api.resources.oidc.get_tree_id_and_permissions")
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_oidc_callback_merges_id_token_claims(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """ID-token claims (e.g. roles) missing from userinfo are merged in.

        Providers such as Microsoft Entra return app roles / group memberships
        only in the ID token, not from the userinfo endpoint. They must still
        reach role mapping.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client

        # userinfo endpoint response lacks the roles claim...
        mock_userinfo = {
            "sub": "user123",
            "preferred_username": "testuser",
            "email": "test@example.com",
            "name": "Test User",
        }
        # ...but the ID token (parsed by Authlib into token["userinfo"]) has it.
        # It also carries a conflicting email to prove the userinfo endpoint
        # value takes precedence over the ID-token claim.
        mock_token = {
            "access_token": "test_token",
            "userinfo": {
                "sub": "user123",
                "roles": ["admin"],
                "email": "idtoken@example.com",
            },
        }
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo

        mock_create_user.return_value = "user-guid-123"
        mock_get_name.return_value = "testuser"
        mock_tree_and_perms.return_value = ("test_tree", {"ViewPrivate"})
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL
                    + "/oidc/callback/?code=auth_code&state=abc123&provider=custom"
                )
                self.assertEqual(rv.status_code, 302)

                # The merged userinfo passed to user creation must include the
                # roles claim that only existed in the ID token.
                passed_userinfo = mock_create_user.call_args.args[0]
                self.assertEqual(passed_userinfo.get("roles"), ["admin"])
                # userinfo endpoint values take precedence over a conflicting
                # ID-token claim (endpoint email wins, not idtoken@example.com).
                self.assertEqual(passed_userinfo.get("email"), "test@example.com")

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    @patch("gramps_webapi.api.resources.oidc.get_tree_id_and_permissions")
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_oidc_callback_success(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """Test successful OIDC callback."""
        # Mock OAuth client and token exchange
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client

        # Mock token and userinfo
        mock_token = {"access_token": "test_token"}
        mock_userinfo = {
            "sub": "user123",
            "preferred_username": "testuser",
            "email": "test@example.com",
            "name": "Test User",
            "groups": ["gramps-editors"],
        }
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo

        # Mock user creation and token generation
        mock_create_user.return_value = "user-guid-123"
        mock_get_name.return_value = "testuser"
        mock_tree_and_perms.return_value = ("test_tree", {"EditObject", "ViewPrivate"})
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        # Patch the extensions dict and config on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL
                    + "/oidc/callback/?code=auth_code&state=abc123&provider=custom"
                )
                self.assertEqual(rv.status_code, 302)  # Redirect response

                # Verify the flow
                mock_oidc_client.authorize_access_token.assert_called_once()
                mock_oidc_client.userinfo.assert_called_once_with(token=mock_token)
                mock_create_user.assert_called_once_with(mock_userinfo, None, "custom")
                mock_get_tokens.assert_called_once()

                # Verify redirect location carries an exchange code
                self.assertIn("/oidc/complete", rv.location)
                self.assertIn("#code=", rv.location)

                # The tokens themselves must not travel back to the browser.
                # The session cookie may well be set, it carries no tokens.
                cookies = rv.headers.getlist("Set-Cookie")
                self.assertFalse([c for c in cookies if c.startswith("oidc_")])
                self.assertNotIn(
                    mock_get_tokens.return_value["refresh_token"], rv.location
                )

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_oidc_callback_auth_failure(self, mock_providers, mock_oidc_enabled):
        """Test OIDC callback with authentication failure."""
        # Mock OAuth client that raises an exception
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client

        # Mock authorization failure
        mock_oidc_client.authorize_access_token.side_effect = Exception(
            "Invalid authorization code"
        )

        # Patch the extensions dict on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/callback/?code=invalid_code&provider=custom"
            )
            self.assertEqual(rv.status_code, 401)
            data = rv.get_json()
            self.assertIn("authentication failed", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    def test_oidc_callback_user_creation_failure(
        self, mock_create_user, mock_providers, mock_oidc_enabled
    ):
        """Test OIDC callback with user creation failure."""
        # Mock OAuth client
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client

        # Mock successful token exchange but user creation failure
        mock_token = {"access_token": "test_token"}
        mock_userinfo = {"sub": "user123", "groups": []}
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo
        mock_create_user.side_effect = ValueError("Invalid user data")

        # Patch the extensions dict and config on the test client's app
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL + "/oidc/callback/?code=auth_code&provider=custom"
                )
                self.assertEqual(rv.status_code, 400)
                data = rv.get_json()
                self.assertIn("Error processing user", data["error"]["message"])

    def test_oidc_callback_missing_code(self):
        """Test OIDC callback without authorization code."""
        with patch(
            "gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True
        ):
            rv = self.client.get(BASE_URL + "/oidc/callback/?provider=custom")
            # The endpoint should handle missing code parameter gracefully
            # Implementation will determine exact behavior

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["microsoft"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    @patch("gramps_webapi.api.resources.oidc.get_tree_id_and_permissions")
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_oidc_callback_path_param_microsoft(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """Test OIDC callback with path parameter (Microsoft-compatible URL)."""
        # Mock OAuth client and token exchange
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_microsoft = mock_oidc_client

        # Mock token and userinfo
        mock_token = {"access_token": "test_token"}
        mock_userinfo = {
            "sub": "user123",
            "preferred_username": "testuser",
            "email": "test@example.com",
        }
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo

        # Mock user creation and token generation
        mock_create_user.return_value = "user-guid-123"
        mock_get_name.return_value = "testuser"
        mock_tree_and_perms.return_value = ("test_tree", {"EditObject"})
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        # Test path-based URL (no query param for provider)
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL + "/oidc/callback/microsoft?code=auth_code&state=abc123"
                )
                self.assertEqual(rv.status_code, 302)  # Redirect response

                # Verify the flow worked with provider from path
                mock_create_user.assert_called_once_with(
                    mock_userinfo, None, "microsoft"
                )

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["microsoft"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    @patch("gramps_webapi.api.resources.oidc.get_tree_id_and_permissions")
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_oidc_callback_microsoft_claims_options(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """A provider marked relax_issuer must skip ID token issuer validation."""
        # Mock OAuth client and token exchange
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_microsoft = mock_oidc_client

        # Mock token and userinfo
        mock_token = {"access_token": "test_token"}
        mock_userinfo = {
            "sub": "user123",
            "preferred_username": "testuser",
            "email": "test@example.com",
        }
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo

        # Mock user creation and token generation
        mock_create_user.return_value = "user-guid-123"
        mock_get_name.return_value = "testuser"
        mock_tree_and_perms.return_value = ("test_tree", {"EditObject"})
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        # relax_issuer comes from the provider metadata, not from a hardcoded
        # provider ID check in the request handler
        with (
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_provider_config",
                return_value={"name": "Microsoft", "relax_issuer": True},
            ),
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL + "/oidc/callback/microsoft?code=auth_code&state=abc123"
                )
                self.assertEqual(rv.status_code, 302)  # Redirect response

                # Verify authorize_access_token was called with claims_options
                # to skip issuer validation
                mock_oidc_client.authorize_access_token.assert_called_once()
                kwargs = mock_oidc_client.authorize_access_token.call_args.kwargs
                issuer = "https://login.microsoftonline.com/1234/v2.0"
                userinfo = _parse_id_token(
                    issuer,
                    "https://login.microsoftonline.com/{tenantid}/v2.0",
                    kwargs["claims_options"],
                )
                self.assertEqual(userinfo["iss"], issuer)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["google"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    @patch("gramps_webapi.api.resources.oidc.get_tree_id_and_permissions")
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_oidc_callback_backwards_compatible_query_param(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """Test OIDC callback still works with legacy query parameter."""
        # Mock OAuth client and token exchange
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_google = mock_oidc_client

        # Mock token and userinfo
        mock_token = {"access_token": "test_token"}
        mock_userinfo = {
            "sub": "user123",
            "email": "test@gmail.com",
        }
        mock_oidc_client.authorize_access_token.return_value = mock_token
        mock_oidc_client.userinfo.return_value = mock_userinfo

        # Mock user creation and token generation
        mock_create_user.return_value = "user-guid-456"
        mock_get_name.return_value = "testuser"
        mock_tree_and_perms.return_value = ("test_tree", {"ViewPrivate"})
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        # Test legacy query-param based URL (backwards compatibility)
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            with patch.dict(self.client.application.config, {"TREE": "test_tree"}):
                rv = self.client.get(
                    BASE_URL
                    + "/oidc/callback/?provider=google&code=auth_code&state=abc123"
                )
                self.assertEqual(rv.status_code, 302)  # Redirect response

                # Verify the flow worked with provider from query param
                mock_create_user.assert_called_once_with(mock_userinfo, None, "google")

                # Verify authorize_access_token was called without claims_options
                # (standard OIDC flow for non-Microsoft providers)
                mock_oidc_client.authorize_access_token.assert_called_once_with()

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_oidc_callback_tree_disabled(self, mock_providers, mock_oidc_enabled):
        """A disabled tree gives 503, via the same helper the token endpoint uses.

        The patches deliberately target token.py rather than the OIDC module, so
        that the real get_tree_id_and_permissions() runs and the two login paths
        are proven to share one implementation.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_access_token.return_value = {
            "access_token": "test_token"
        }
        mock_oidc_client.userinfo.return_value = {"sub": "user123", "groups": []}

        T = "gramps_webapi.api.resources.token."
        with (
            patch(
                "gramps_webapi.api.resources.oidc.create_or_update_oidc_user",
                return_value="user123",
            ),
            patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser"),
            patch("gramps_webapi.api.resources.oidc.tree_exists", return_value=True),
            patch(T + "get_tree_id_or_none", return_value="disabled_tree"),
            patch(T + "get_permissions", return_value=set()),
            patch(T + "is_tree_disabled", return_value=True),
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
        ):
            # Need to provide tree parameter since TREE_MULTI is enabled in test config
            rv = self.client.get(
                BASE_URL
                + "/oidc/callback/?code=auth_code&provider=custom&tree=disabled_tree"
            )

        self.assertEqual(rv.status_code, 503)
        self.assertIn("temporarily disabled", rv.get_json()["error"]["message"])


class TestOIDCMultiTree(unittest.TestCase):
    """Test cases for OIDC in a multi-tree installation.

    The tree cannot ride along on the redirect URI, because providers require
    the redirect URI to match the registered one exactly. It is carried in the
    session from /oidc/login/ to the callback instead.
    """

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser")
    @patch(
        "gramps_webapi.api.resources.oidc.get_tree_id_and_permissions",
        return_value=("users_tree", {"EditObject"}),
    )
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_login_without_tree(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """A login without a tree reaches the provider and the callback.

        The login page does not know the tree in a multi-tree setup, so this is
        how a user with a linked identity logs in: the account's own tree is
        used. Regression test for gramps-project/gramps-web#1661.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_redirect.return_value = redirect(
            "https://idp.example.com/authorize"
        )
        mock_oidc_client.authorize_access_token.return_value = {
            "access_token": "test_token"
        }
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}
        mock_create_user.return_value = "user-guid-123"
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/login/?provider=custom")
            self.assertEqual(rv.status_code, 302)
            rv = self.client.get(BASE_URL + "/oidc/callback/custom?code=auth_code")

        self.assertEqual(rv.status_code, 302)
        self.assertIn("/oidc/complete", rv.location)
        # no tree is handed on, so the account's stored tree applies
        self.assertIsNone(mock_create_user.call_args[0][1])
        self.assertEqual(mock_get_tokens.call_args[1]["tree_id"], "users_tree")

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_login_rejects_unknown_tree(self, mock_providers, mock_oidc_enabled):
        """A login must not be able to create an account in a tree that does not exist."""
        mock_oauth = MagicMock()
        mock_oauth.gramps_custom = MagicMock()
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/login/?provider=custom&tree=no_such_tree"
            )
        self.assertEqual(rv.status_code, 422)
        self.assertIn("does not exist", rv.get_json()["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser")
    @patch(
        "gramps_webapi.api.resources.oidc.get_tree_id_and_permissions",
        return_value=("the_tree", {"EditObject"}),
    )
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_tree_survives_the_round_trip(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """The tree given at login reaches the callback with no query parameter.

        This is the regression test for multi-tree OIDC: the callback used to
        abort with "Tree is required" because nothing carried the tree across
        the redirect to the provider.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        # a real response, so that Flask can attach the session cookie to it
        mock_oidc_client.authorize_redirect.return_value = redirect(
            "https://idp.example.com/authorize"
        )
        mock_oidc_client.authorize_access_token.return_value = {
            "access_token": "test_token"
        }
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}
        mock_create_user.return_value = "user-guid-123"
        mock_get_tokens.return_value = {
            "access_token": "jwt_access_token",
            "refresh_token": "jwt_refresh_token",
        }

        with (
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
            patch("gramps_webapi.api.resources.oidc.tree_exists", return_value=True),
        ):
            # the test client keeps cookies between requests, like a browser
            rv = self.client.get(
                BASE_URL + "/oidc/login/?provider=custom&tree=the_tree"
            )
            self.assertEqual(rv.status_code, 302)

            # note: no tree query parameter, exactly as a provider would call it
            rv = self.client.get(BASE_URL + "/oidc/callback/custom?code=auth_code")

        self.assertEqual(rv.status_code, 302)
        self.assertIn("/oidc/complete", rv.location)
        # the tree from the login request was handed to user creation
        self.assertEqual(mock_create_user.call_args[0][1], "the_tree")
        # popping the tree dirties the session, so a session cookie is set here
        # - but still never a token cookie
        cookies = rv.headers.getlist("Set-Cookie")
        self.assertFalse([c for c in cookies if c.startswith("oidc_")])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch(
        "gramps_webapi.auth.oidc.get_provider_config",
        return_value={"username_claim": "preferred_username"},
    )
    @patch("gramps_webapi.auth.oidc.get_oidc_account", return_value=None)
    @patch("gramps_webapi.auth.oidc.add_user")
    def test_new_identity_without_tree_is_refused(
        self,
        mock_add_user,
        mock_get_oidc_account,
        mock_get_provider_config,
        mock_providers,
        mock_oidc_enabled,
    ):
        """An unknown identity without a tree must not get a treeless account."""
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_access_token.return_value = {"access_token": "t"}
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}

        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/callback/custom?code=auth_code")
        self.assertEqual(rv.status_code, 400)
        self.assertIn("registration link", rv.get_json()["error"]["message"])
        mock_add_user.assert_not_called()


class TestOIDCSingleTree(unittest.TestCase):
    """Test cases for OIDC in a single-tree installation."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_single_tree_test_client()

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_login_without_tree(self, mock_providers, mock_oidc_enabled):
        """No tree is needed, and none may be demanded."""
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_redirect.return_value = redirect("https://idp/auth")

        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/login/?provider=custom")
        self.assertEqual(rv.status_code, 302)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_login_with_the_configured_tree(self, mock_providers, mock_oidc_enabled):
        """Passing the configured tree is allowed.

        TREE holds the tree name in a single-tree setup, not the tree ID, so it
        must not be run through the tree ID existence check.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_redirect.return_value = redirect("https://idp/auth")

        tree = self.client.application.config["TREE"]
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + f"/oidc/login/?provider=custom&tree={tree}"
            )
        self.assertEqual(rv.status_code, 302)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser")
    @patch(
        "gramps_webapi.api.resources.oidc.get_tree_id_and_permissions",
        return_value=("the_tree_id", set()),
    )
    @patch("gramps_webapi.api.resources.oidc.get_tokens")
    def test_configured_tree_name_is_not_stored_on_the_user(
        self,
        mock_get_tokens,
        mock_tree_and_perms,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """The tree *name* must never reach the user record.

        In a single-tree setup TREE is a name, while `users.tree` holds tree
        IDs. Storing the name there would make get_tree_id_or_none() hand back
        a name as if it were an ID - it only resolves the configured tree when
        the column is empty - so every later lookup would try to open a tree
        that does not exist, and a repeat login would be rejected as belonging
        to a different tree.
        """
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_redirect.return_value = redirect("https://idp/auth")
        mock_oidc_client.authorize_access_token.return_value = {"access_token": "t"}
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}
        mock_create_user.return_value = "user-guid"
        mock_get_tokens.return_value = {"access_token": "a", "refresh_token": "r"}

        tree_name = self.client.application.config["TREE"]
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + f"/oidc/login/?provider=custom&tree={tree_name}"
            )
            self.assertEqual(rv.status_code, 302)
            rv = self.client.get(BASE_URL + "/oidc/callback/custom?code=auth_code")

        self.assertEqual(rv.status_code, 302)
        # second positional argument of create_or_update_oidc_user is the tree
        stored_tree = mock_create_user.call_args[0][1]
        self.assertIsNone(stored_tree)
        self.assertNotEqual(stored_tree, tree_name)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    def test_login_with_another_tree_is_refused(
        self, mock_providers, mock_oidc_enabled
    ):
        """A single-tree setup must not accept some other tree."""
        mock_oauth = MagicMock()
        mock_oauth.gramps_custom = MagicMock()
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/login/?provider=custom&tree=some_other_tree"
            )
        self.assertEqual(rv.status_code, 422)

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch(
        "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
        return_value=["custom"],
    )
    @patch("gramps_webapi.api.resources.oidc.create_or_update_oidc_user")
    @patch("gramps_webapi.api.resources.oidc.get_name")
    def test_callback_negative_role_renders_review_page(
        self,
        mock_get_name,
        mock_create_user,
        mock_providers,
        mock_oidc_enabled,
    ):
        """A disabled or unconfirmed account sees the review page, not a 500.

        New OIDC sign-ups default to ROLE_DISABLED when no group->role
        mapping is configured, and an account may also be ROLE_UNCONFIRMED.
        Resolving permissions for either negative role must not raise, so
        that the callback reaches its "Account Under Review" branch and
        renders it instead of returning 500.
        """
        from gramps_webapi.auth import add_user, delete_user, get_guid, get_tree
        from gramps_webapi.auth.const import ROLE_DISABLED, ROLE_UNCONFIRMED

        for role in (ROLE_DISABLED, ROLE_UNCONFIRMED):
            with self.subTest(role=role):
                username = f"oidc_negative_{role}"
                with self.client.application.app_context():
                    # Belong to the same tree as the seeded users, so tree
                    # resolution succeeds and the login is not refused for
                    # want of a tree; the account is simply not active.
                    tree = get_tree(get_guid("owner"))
                    add_user(
                        name=username,
                        password="disabled-pw",
                        role=role,
                        tree=tree,
                    )
                    account_guid = get_guid(username)

                try:
                    mock_create_user.return_value = account_guid
                    mock_get_name.return_value = username

                    mock_oauth = MagicMock()
                    mock_oidc_client = MagicMock()
                    mock_oauth.gramps_custom = mock_oidc_client
                    mock_oidc_client.authorize_access_token.return_value = {
                        "access_token": "t"
                    }
                    mock_oidc_client.userinfo.return_value = {
                        "sub": f"negative-subject-{role}",
                        "email": "inactive@example.com",
                    }

                    # get_tree_id_and_permissions() -> get_permissions()
                    # runs for real here: that lookup is what used to raise
                    # KeyError for a negative role.
                    with patch.dict(
                        self.client.application.extensions,
                        {"authlib.integrations.flask_client": mock_oauth},
                        clear=False,
                    ):
                        rv = self.client.get(
                            BASE_URL + "/oidc/callback/custom?code=auth_code"
                        )

                    self.assertEqual(rv.status_code, 200)
                    self.assertIn(b"Account Under Review", rv.data)
                finally:
                    with self.client.application.app_context():
                        delete_user(username)


class TestOIDCCodeExchange(unittest.TestCase):
    """Test cases for the single-use exchange code and its redemption."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def _run_callback(self, frontend_url, id_token=None):
        """Run a successful callback and return the exchange code."""
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        provider_token = {"access_token": "t"}
        if id_token:
            provider_token["id_token"] = id_token
        mock_oidc_client.authorize_access_token.return_value = provider_token
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}

        with (
            patch(
                "gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
                return_value=["custom"],
            ),
            patch(
                "gramps_webapi.api.resources.oidc.create_or_update_oidc_user",
                return_value="user-guid",
            ),
            patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser"),
            patch(
                "gramps_webapi.api.resources.oidc.get_tree_id_and_permissions",
                return_value=("t", set()),
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_tokens",
                return_value={"access_token": "a", "refresh_token": "r"},
            ),
            patch("gramps_webapi.api.resources.oidc.tree_exists", return_value=True),
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
            patch.dict(
                self.client.application.config,
                {"TREE": "t", "FRONTEND_URL": frontend_url, "BASE_URL": frontend_url},
            ),
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/callback/custom?code=auth_code&tree=t"
            )
        self.assertEqual(rv.status_code, 302)
        return rv.location.partition("#code=")[2]

    def test_code_is_redeemed_exactly_once(self):
        """A replayed code must not yield a second set of tokens."""
        code = self._run_callback("https://app.example.com")

        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 200)
        data = rv.get_json()
        self.assertEqual(data["access_token"], "a")
        self.assertEqual(data["refresh_token"], "r")
        self.assertEqual(data["token_type"], "Bearer")

        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 400)
        self.assertIn("already been used", rv.get_json()["error"]["message"])

    def test_id_token_survives_the_exchange(self):
        """The id_token is needed later as id_token_hint on logout."""
        code = self._run_callback("https://app.example.com", id_token="id-1")
        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.get_json()["id_token"], "id-1")

    def test_unsigned_code_is_rejected(self):
        """A guessed code carries no signature and cannot name a cache entry."""
        rv = self.client.post(
            BASE_URL + "/oidc/tokens/", json={"code": "not-a-real-code"}
        )
        self.assertEqual(rv.status_code, 400)
        self.assertIn("Invalid", rv.get_json()["error"]["message"])

    def test_expired_code_is_reported_as_expired(self):
        """Age is read from the signature, not from whether the entry survived."""
        code = self._run_callback("https://app.example.com")
        with patch(
            "gramps_webapi.api.resources.oidc.OIDC_CODE_TIMEOUT", -1
        ):
            rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 400)
        self.assertIn("expired", rv.get_json()["error"]["message"])

    def test_lost_entry_names_the_unshared_cache(self):
        """A valid, unexpired code with no entry means the cache is not shared.

        This is what a per-worker cache looks like from the worker that did not
        handle the callback, and it must not be reported as an expired code.
        """
        code = self._run_callback("https://app.example.com")
        with self.client.application.app_context():
            persistent_cache.clear()

        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 500)
        self.assertIn("not shared", rv.get_json()["error"]["message"])


class TestOIDCAppRedirect(unittest.TestCase):
    """Native apps get the login result at an allowed https redirect URI."""

    APP_URI = "https://app.example.org/oidc/complete"
    # Example from RFC 7636, appendix B
    VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def setUp(self):
        """Start every test with an empty session."""
        with self.client.session_transaction() as sess:
            sess.clear()

    def _login(self, allowed, **params):
        """Start a login with extra query parameters; return response, client."""
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_redirect.return_value = redirect(
            "https://idp.example.com/auth"
        )
        query = urlencode(params)
        with (
            patch(
                "gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
                return_value=["custom"],
            ),
            patch("gramps_webapi.api.resources.oidc.tree_exists", return_value=True),
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
            patch.dict(
                self.client.application.config,
                {"OIDC_ALLOWED_REDIRECT_URIS": allowed},
            ),
        ):
            rv = self.client.get(
                BASE_URL + f"/oidc/login/?provider=custom&tree=t&{query}"
            )
        return rv, mock_oidc_client

    def _app_session(self):
        """Put a pending app login into the session."""
        with self.client.session_transaction() as sess:
            sess["oidc_app_redirect"] = {
                "uri": self.APP_URI,
                "challenge": self.CHALLENGE,
            }

    def _callback(self, provider_fails=False, role=0):
        """Run a callback; return the redirect location."""
        mock_oauth = MagicMock()
        mock_oidc_client = MagicMock()
        mock_oauth.gramps_custom = mock_oidc_client
        mock_oidc_client.authorize_access_token.return_value = {"access_token": "t"}
        mock_oidc_client.userinfo.return_value = {"sub": "user123"}
        if provider_fails:
            mock_oidc_client.authorize_access_token.side_effect = Exception("denied")
        with (
            patch(
                "gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_available_oidc_providers",
                return_value=["custom"],
            ),
            patch(
                "gramps_webapi.api.resources.oidc.create_or_update_oidc_user",
                return_value="user-guid",
            ),
            patch("gramps_webapi.api.resources.oidc.get_name", return_value="testuser"),
            patch(
                "gramps_webapi.api.resources.oidc.get_user_details",
                return_value={"role": role},
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_tree_id_and_permissions",
                return_value=("t", set()),
            ),
            patch(
                "gramps_webapi.api.resources.oidc.get_tokens",
                return_value={"access_token": "a", "refresh_token": "r"},
            ),
            patch("gramps_webapi.api.resources.oidc.tree_exists", return_value=True),
            patch.dict(
                self.client.application.extensions,
                {"authlib.integrations.flask_client": mock_oauth},
                clear=False,
            ),
            patch.dict(
                self.client.application.config,
                {"TREE": "t", "FRONTEND_URL": "https://web.example.com"},
            ),
        ):
            rv = self.client.get(
                BASE_URL + "/oidc/callback/custom?code=auth_code&tree=t"
            )
        self.assertEqual(rv.status_code, 302)
        return rv.location

    def test_redirect_uri_not_on_allow_list_is_rejected(self):
        """Without an admin's allow list entry, no app may ask for the result."""
        rv, mock_client = self._login(
            [], redirect_uri=self.APP_URI, code_challenge=self.CHALLENGE
        )
        self.assertEqual(rv.status_code, 400)
        mock_client.authorize_redirect.assert_not_called()

        rv, mock_client = self._login(
            ["https://other.example.org/oidc/complete"],
            redirect_uri=self.APP_URI,
            code_challenge=self.CHALLENGE,
        )
        self.assertEqual(rv.status_code, 400)
        mock_client.authorize_redirect.assert_not_called()

    def test_non_https_allow_list_entry_is_rejected(self):
        """Custom schemes can be claimed by any app, so the list only takes https."""
        for allowed in (
            ["org.example.app:/oidc/complete"],
            [self.APP_URI, "http://app.example.org/oidc/complete"],
            self.APP_URI,
        ):
            rv, mock_client = self._login(
                allowed, redirect_uri=self.APP_URI, code_challenge=self.CHALLENGE
            )
            self.assertEqual(rv.status_code, 500, allowed)
            mock_client.authorize_redirect.assert_not_called()

    def test_redirect_uri_requires_a_code_challenge(self):
        """An app redirect without PKCE is refused."""
        rv, mock_client = self._login([self.APP_URI], redirect_uri=self.APP_URI)
        self.assertEqual(rv.status_code, 400)
        mock_client.authorize_redirect.assert_not_called()

    def test_only_s256_is_accepted(self):
        """The plain method would hand the verifier to anyone who sees the URL."""
        rv, _ = self._login(
            [self.APP_URI],
            redirect_uri=self.APP_URI,
            code_challenge=self.CHALLENGE,
            code_challenge_method="plain",
        )
        self.assertEqual(rv.status_code, 400)

    def test_allowed_redirect_is_kept_for_the_callback(self):
        """An allowed URI and its challenge are kept in the session."""
        rv, mock_client = self._login(
            ["https://other.example.org/oidc/complete", self.APP_URI],
            redirect_uri=self.APP_URI,
            code_challenge=self.CHALLENGE,
        )
        self.assertEqual(rv.status_code, 302)
        mock_client.authorize_redirect.assert_called_once()
        with self.client.session_transaction() as sess:
            self.assertEqual(
                sess["oidc_app_redirect"],
                {"uri": self.APP_URI, "challenge": self.CHALLENGE},
            )

    def test_callback_sends_code_to_app_and_exchange_needs_verifier(self):
        """The code goes to the app; only the matching verifier redeems it."""
        self._app_session()
        location = self._callback()
        self.assertTrue(location.startswith(self.APP_URI + "#code="))
        code = location.partition("#code=")[2]

        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 400)
        self.assertIn("code verifier", rv.get_json()["error"]["message"])

        rv = self.client.post(
            BASE_URL + "/oidc/tokens/",
            json={"code": code, "code_verifier": "x" * 43},
        )
        self.assertEqual(rv.status_code, 400)

        # Failed attempts must not use up the code
        rv = self.client.post(
            BASE_URL + "/oidc/tokens/",
            json={"code": code, "code_verifier": self.VERIFIER},
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.get_json()["access_token"], "a")

    def test_malformed_verifier_is_rejected(self):
        """A verifier outside RFC 7636 (43-128 unreserved characters) is invalid."""
        self._app_session()
        code = self._callback().partition("#code=")[2]
        for verifier in ("short", "x" * 129, "ä" * 43):
            rv = self.client.post(
                BASE_URL + "/oidc/tokens/",
                json={"code": code, "code_verifier": verifier},
            )
            self.assertEqual(rv.status_code, 422, verifier)

    def test_failed_provider_login_is_reported_to_the_app(self):
        """The app must not keep waiting when the provider login fails."""
        self._app_session()
        location = self._callback(provider_fails=True)
        self.assertEqual(location, self.APP_URI + "#error=login_failed")

    def test_inactive_account_is_reported_to_the_app(self):
        """A new account awaiting approval gets no code, and the app is told."""
        self._app_session()
        location = self._callback(role=-1)
        self.assertEqual(location, self.APP_URI + "#error=account_not_active")

    def test_frontend_login_ignores_the_verifier(self):
        """Codes for the web frontend carry no challenge and behave as before."""
        location = self._callback()
        self.assertTrue(
            location.startswith("https://web.example.com/oidc/complete#code=")
        )
        code = location.partition("#code=")[2]
        rv = self.client.post(BASE_URL + "/oidc/tokens/", json={"code": code})
        self.assertEqual(rv.status_code, 200)


class TestOIDCLogoutEndpoint(unittest.TestCase):
    """Test cases for OIDC logout endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_oidc_logout_disabled(self):
        """Test OIDC logout endpoint when OIDC is disabled."""
        rv = self.client.get(BASE_URL + "/oidc/logout/?provider=google")
        self.assertEqual(rv.status_code, 404)
        data = rv.get_json()
        self.assertIn("not enabled", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled", return_value=True)
    @patch("gramps_webapi.api.resources.oidc.get_available_oidc_providers")
    def test_oidc_logout_invalid_provider(self, mock_providers, mock_oidc_enabled):
        """Test OIDC logout with invalid provider."""
        mock_providers.return_value = ["google", "microsoft"]

        rv = self.client.get(BASE_URL + "/oidc/logout/?provider=invalid")
        self.assertEqual(rv.status_code, 400)
        data = rv.get_json()
        self.assertIn("not available", data["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.get_available_oidc_providers")
    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled")
    def test_oidc_logout_incompletely_configured_provider(
        self, mock_oidc_enabled, mock_providers
    ):
        """A provider with no usable configuration is a client error, not a 500.

        get_available_oidc_providers() lists a built-in provider as soon as a
        client ID is set, but init_oidc() only registers a client once the
        secret is there too. /oidc/config/ does not advertise such a provider,
        so asking for it must be answered the same way as an unknown one.
        """
        mock_oidc_enabled.return_value = True
        mock_providers.return_value = ["google"]

        # init_oidc() registers the authlib extension whenever OIDC is enabled,
        # even when it then skips every provider, so the extension has to be
        # present for this to reproduce the real misconfiguration.
        mock_oauth = MagicMock()
        mock_oauth.gramps_google = None
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/logout/?provider=google")
        self.assertEqual(rv.status_code, 400)
        self.assertIn("not available", rv.get_json()["error"]["message"])

    @patch("gramps_webapi.api.resources.oidc.get_available_oidc_providers")
    @patch("gramps_webapi.api.resources.oidc.is_oidc_enabled")
    @patch("gramps_webapi.api.resources.oidc.get_provider_config")
    def test_oidc_logout_configured_but_unregistered_client(
        self, mock_provider_config, mock_oidc_enabled, mock_providers
    ):
        """A fully configured provider with no client really is a 500."""
        mock_oidc_enabled.return_value = True
        mock_providers.return_value = ["google"]
        mock_provider_config.return_value = {"name": "Google"}

        mock_oauth = MagicMock()
        mock_oauth.gramps_google = None
        with patch.dict(
            self.client.application.extensions,
            {"authlib.integrations.flask_client": mock_oauth},
            clear=False,
        ):
            rv = self.client.get(BASE_URL + "/oidc/logout/?provider=google")
        self.assertEqual(rv.status_code, 500)


class TestOIDCTokenClaims(unittest.TestCase):
    """Test cases for OIDC-specific JWT claims."""

    def test_oidc_provider_in_token_claims(self):
        """Test that OIDC provider is included in token claims."""
        from gramps_webapi.api.resources.token import get_tokens

        with patch(
            "gramps_webapi.api.resources.token.get_name_and_token_version",
            return_value=("test-user", 0),
        ), patch(
            "gramps_webapi.api.resources.token.create_access_token"
        ) as mock_access:
            with patch(
                "gramps_webapi.api.resources.token.create_refresh_token"
            ) as mock_refresh:
                get_tokens(
                    user_id="test-user",
                    permissions=["ViewPrivate"],
                    tree_id="test-tree",
                    include_refresh=True,
                    fresh=True,
                    oidc_provider="google",
                )

                # Check that create_access_token was called with oidc_provider in claims
                call_args = mock_access.call_args
                additional_claims = call_args.kwargs.get("additional_claims", {})

                self.assertIn("oidc_provider", additional_claims)
                self.assertEqual(additional_claims["oidc_provider"], "google")
