#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2021      David Straub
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


"""Texts for e-mails."""

from __future__ import annotations

from html import escape

from ..i18n import get_translation

EMAIL_CSS_STYLES = """
body {
    font-family: Arial, sans-serif;
    background-color: #f4f4f4;
    margin: 0;
    padding: 0;
}
.container {
    max-width: 600px;
    margin: 20px 10px;
    background: #ffffff;
    padding: 20px;
    border-radius: 10px;
    box-shadow: 0px 0px 10px rgba(0, 0, 0, 0.1);
}
.header {
    text-align: left;
    font-size: 24px;
    color: #333;
}
.content {
    text-align: left;
    font-size: 16px;
    color: #555;
}
.button {
    display: inline-block;
    background-color: #6D4C41;
    color: #ffffff;
    padding: 10px 20px;
    font-size: 16px;
    text-decoration: none;
    border-radius: 4px;
}
.greeting {
    font-size: 20px;
}
"""


def email_reset_pw(
    base_url: str, user_name: str, token: str, locale: str | None = None
):
    """Reset password e-mail text."""
    url = f"""{base_url}/api/users/-/password/reset/?jwt={token}"""

    body = email_body_reset_pw(user_name=user_name, url=url, locale=locale)
    body_html = email_htmlbody_reset_pw(user_name=user_name, url=url, locale=locale)
    return (body, body_html)


def email_confirm_email(
    base_url: str,
    user_name: str,
    token: str,
    app_name: str,
    locale: str | None = None,
):
    """Confirm e-mail address e-mail text."""
    url = f"""{base_url}/api/users/-/email/confirm/?jwt={token}"""

    body = email_body_confirm_email(
        user_name=user_name, url=url, app_name=app_name, locale=locale
    )
    body_html = email_htmlbody_confirm_email(
        user_name=user_name, url=url, app_name=app_name, locale=locale
    )
    return (body, body_html)


def email_welcome(
    base_url: str,
    user_name: str,
    inviter: str,
    token: str,
    days: int,
    app_name: str,
    locale: str | None = None,
):
    """Welcome e-mail text for a user created by somebody else."""
    # the same page as for a password reset
    url = f"""{base_url}/api/users/-/password/reset/?jwt={token}"""
    body = email_body_welcome(
        user_name=user_name,
        inviter=inviter,
        url=url,
        days=days,
        app_name=app_name,
        locale=locale,
    )
    body_html = email_htmlbody_welcome(
        user_name=user_name,
        inviter=inviter,
        url=url,
        days=days,
        app_name=app_name,
        locale=locale,
    )
    return (body, body_html)


def email_new_user(
    base_url: str,
    username: str,
    fullname: str,
    email: str,
    locale: str | None = None,
):
    """E-mail notifying owners of a new registered user."""
    _ = get_translation(locale).gettext
    intro = _("A new user registered at %s.") % base_url
    next_step = _(
        "Please review this user registration and assign a role to " "enable access:"
    )
    label_username = _("User name")
    label_fullname = _("Full name")
    label_email = _("E-mail")
    user_details = f"""{label_username}: {username}
{label_fullname}: {fullname}
{label_email}: {email}
"""
    return f"""{intro}

{next_step}

{user_details}
"""


def email_htmltemplate(header: str, containerContent: str) -> str:
    return """
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>%(header)s</title>
            <style>
                %(styles)s
            </style>
        </head>
        <body>
            <div class="container">
                %(containerContent)s
            </div>
        </body>
        </html>
    """ % {
        "header": header,
        "containerContent": containerContent,
        "styles": EMAIL_CSS_STYLES,
    }


def email_body_reset_pw(user_name: str, url: str, locale: str | None = None) -> str:
    _ = get_translation(locale).gettext
    header = _("Reset Your Password")
    greeting = _("Hi %s,") % user_name
    descMail = _(
        "You are receiving this e-mail because you (or someone else) have requested the reset of the password for your account."
    )
    descLink = _(
        "Please click on the following link, or paste this into your browser to complete the process:"
    )
    descIgnore = _(
        "If you did not request a password reset, please ignore this email and your password will remain unchanged."
    )
    return f"""{header}

{greeting}
{descMail}
{descLink}

{url}

{descIgnore}
    """


def email_htmlbody_reset_pw(user_name: str, url: str, locale: str | None = None) -> str:
    _ = get_translation(locale).gettext
    header = _("Reset Your Password")
    greeting = _("Hi %s,") % user_name
    descMail = _(
        "You are receiving this e-mail because you (or someone else) have requested the reset of the password for your account."
    )
    descAction = _("Click the button below to set a new password:")
    buttonLabel = _("Reset Password")
    descIgnore = _(
        "If you did not request a password reset, please ignore this email and your password will remain unchanged."
    )

    containerContent = """
        <div class="header">%(header)s</div>
        <div class="content">
            <p class="greeting">%(greeting)s</p>
            <p>%(descMail)s</p>
            <p>%(descAction)s</p>
            <a href="%(url)s" class="button">%(buttonLabel)s</a>
            <p>%(descIgnore)s</p>
        </div>
    """ % {
        "greeting": greeting,
        "url": url,
        "header": header,
        "descMail": descMail,
        "descAction": descAction,
        "buttonLabel": buttonLabel,
        "descIgnore": descIgnore,
    }

    return email_htmltemplate(header, containerContent)


def email_body_confirm_email(
    user_name: str, url: str, app_name: str, locale: str | None = None
) -> str:
    _ = get_translation(locale).gettext
    header = _("Confirm your e-mail address")
    welcome = _("Welcome to %s") % app_name
    greeting = _("Hi %s,") % user_name
    descLink = _(
        "Please click on the following link, or paste this into your browser "
        "to confirm your email address."
    )
    descFurtherAction = _(
        "You will be able to log on once a tree owner reviews and approves your account."
    )

    return f"""{header}

{welcome}
{greeting}
{descLink}

{url}

{descFurtherAction}
    """


def email_htmlbody_confirm_email(
    user_name: str, url: str, app_name: str, locale: str | None = None
) -> str:
    _ = get_translation(locale).gettext
    header = _("Confirm your e-mail address")
    welcome = _("Welcome to %s") % app_name
    greeting = _("Hi %s,") % user_name
    descAction = _(
        "Thank you for registering! Please confirm your email address by clicking the button below:"
    )
    buttonLabel = _("Confirm Email")
    descFurtherAction = _(
        "You will be able to log on once a tree owner reviews and approves your account."
    )

    containerContent = """
        <div class="header">%(welcome)s</div>
        <div class="content">
            <p class="greeting">%(greeting)s</p>
            <p>%(descAction)s</p>
            <a href="%(url)s" class="button">%(buttonLabel)s</a>
            <p>%(descFurtherAction)s</p>
        </div>
    """ % {
        "url": url,
        "welcome": escape(welcome),
        "greeting": greeting,
        "descAction": descAction,
        "buttonLabel": buttonLabel,
        "descFurtherAction": descFurtherAction,
    }
    return email_htmltemplate(header, containerContent)


def _welcome_texts(
    user_name: str, inviter: str, days: int, app_name: str, locale: str | None
) -> dict[str, str]:
    """Return the texts shared by both versions of the welcome e-mail."""
    translation = get_translation(locale)
    _ = translation.gettext
    return {
        "header": _("Welcome to %s") % app_name,
        "intro": _("%(inviter)s has created an account for you on %(app_name)s.")
        % {"inviter": inviter, "app_name": app_name},
        "username_line": _("Your user name: %s") % user_name,
        # the number of days needs a plural form in many languages
        "desc_expiry": translation.ngettext(
            "The link can be used once and is valid for %s day. If it has "
            'expired, use the "forgot password" link on the login page.',
            "The link can be used once and is valid for %s days. If it has "
            'expired, use the "forgot password" link on the login page.',
            days,
        )
        % days,
    }


def email_body_welcome(
    user_name: str,
    inviter: str,
    url: str,
    days: int,
    app_name: str,
    locale: str | None = None,
) -> str:
    """Plain-text body of the welcome e-mail."""
    _ = get_translation(locale).gettext
    texts = _welcome_texts(
        user_name=user_name,
        inviter=inviter,
        days=days,
        app_name=app_name,
        locale=locale,
    )
    desc_link = _(
        "Please click on the following link, or paste this into your browser, "
        "to choose your password:"
    )
    return f"""{texts["header"]}

{texts["intro"]}
{texts["username_line"]}

{desc_link}

{url}

{texts["desc_expiry"]}
    """


def email_htmlbody_welcome(
    user_name: str,
    inviter: str,
    url: str,
    days: int,
    app_name: str,
    locale: str | None = None,
) -> str:
    """HTML body of the welcome e-mail."""
    _ = get_translation(locale).gettext
    # names are free text, unlike the rest of the e-mail
    texts = _welcome_texts(
        user_name=escape(user_name),
        inviter=escape(inviter),
        days=days,
        app_name=escape(app_name),
        locale=locale,
    )
    container_content = """
        <div class="header">%(header)s</div>
        <div class="content">
            <p>%(intro)s</p>
            <p>%(username_line)s</p>
            <p>%(desc_action)s</p>
            <a href="%(url)s" class="button">%(button_label)s</a>
            <p>%(desc_expiry)s</p>
        </div>
    """ % {
        **texts,
        "desc_action": _("Click the button below to choose your password:"),
        "url": url,
        "button_label": _("Choose password"),
    }
    return email_htmltemplate(texts["header"], container_content)
