#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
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

"""Pydantic AI tool that reads the Gramps Web documentation.

The documentation site publishes an index of its pages at llms.txt, with a
link to a Markdown version of each page. Only the pages listed in the index
can be read, so the model cannot make the server fetch arbitrary URLs.
"""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests
from pydantic_ai import RunContext

from ...const import VERSION
from ..util import get_logger
from .deps import AgentDeps
from .tools import _page, log_tool_call

DOCS_PROMPT = """


QUESTIONS ABOUT GRAMPS WEB

For questions about using, setting up or administering Gramps Web itself, rather than about the family tree (e.g. "How do I merge two people?"), use get_documentation instead of searching the database: first without a page, for the list of pages, then with the page that answers the question. Base the answer on the documentation and link the page you used, with the URL from its "URL:" line. If the page says the feature needs a role the user may not have, or needs to be enabled on the server, say so. If it says the feature needs a newer version than the installed one (see the versions at the top of the result), tell the user it needs an update."""

# how long fetched pages are reused
CACHE_SECONDS = 24 * 60 * 60
TIMEOUT_SECONDS = 10
# sections of the index that don't help to answer questions about using
# Gramps Web; their pages can still be read if another page links to them
OMITTED_SECTIONS = {"Developers", "Contribute", "Optional"}
# the maximum length of the client description passed to the model
MAX_CLIENT_LENGTH = 100

_MD_LINK = re.compile(r"\]\((https?://[^)\s]+\.md)\)")

_cache: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()


def clean_client(client: str | None) -> str | None:
    """Return the client description sent by the app, made safe for the model."""
    if not client:
        return None
    client = "".join(char for char in client if char.isprintable()).strip()
    return client[:MAX_CLIENT_LENGTH] or None


def _fetch(url: str) -> str:
    """Return the text at the URL, cached.

    If the URL cannot be fetched, an expired copy is returned if there is one.
    """
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(url)
    if cached and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        response = requests.get(url, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
    except requests.RequestException:
        if cached:
            get_logger().warning("Using expired copy of %s", url)
            return cached[1]
        raise
    response.encoding = "utf-8"
    text = response.text
    with _cache_lock:
        _cache[url] = (now, text)
    return text


def _omit_sections(index: str) -> str:
    """Remove the sections of the index that are not for users."""
    lines: list[str] = []
    omit = False
    for line in index.splitlines():
        if line.startswith("## "):
            omit = line[3:].strip() in OMITTED_SECTIONS
        if not omit:
            lines.append(line)
    return "\n".join(lines).strip()


def _page_urls(index: str) -> dict[str, str]:
    """Return the URLs of the pages in the index, by their path."""
    return {urlsplit(url).path: url for url in _MD_LINK.findall(index)}


def _page_path(page: str, index_url: str) -> str:
    """Return the path of the Markdown version of a page.

    The page can be its URL, with or without the .md suffix (the pages link
    each other without it), or its path.
    """
    try:
        path = urlsplit(urljoin(index_url, page.strip())).path
    except ValueError:
        # e.g. "https://[invalid/page", not a page of the index either
        return ""
    if not path.endswith(".md"):
        path = path.rstrip("/") + ".md"
    return path


def _versions(client: str | None) -> str:
    """Return the line describing the installed versions."""
    return (
        f"[Installed versions: Gramps Web API {VERSION}; "
        f"client app: {client or 'unknown'}.]"
    )


@log_tool_call
def get_documentation(
    ctx: RunContext[AgentDeps], page: str = "", offset: int = 0
) -> str:
    """Read the documentation of Gramps Web.

    Use this for questions about using, setting up or administering Gramps
    Web itself, not for questions about the family tree. Call it without a
    page for the list of pages with a description of each, then with the URL
    of the page that answers the question. Long pages are returned in
    sections; the end of each section says which offset to use for the next
    one.

    Args:
        page: The URL of a page from the list, e.g.
            "https://www.grampsweb.org/user-guide/lists.md". Leave it empty
            for the list of pages.
        offset: Character position to start reading the page from (default: 0)

    Returns:
        The list of pages or the page as Markdown, or an error message.
    """
    if ctx.deps.progress_callback:
        ctx.deps.progress_callback("get_documentation", "Reading the documentation...")
    logger = get_logger()
    index_url = ctx.deps.docs_url
    if not index_url:
        return "The documentation is not available."
    if offset and not page.strip():
        return (
            "An offset needs a page. Call get_documentation with both the "
            "page and the offset."
        )
    versions = _versions(ctx.deps.client)
    try:
        index = _fetch(index_url)
        if not page.strip():
            return f"{versions}\n\n{_omit_sections(index)}"
        url = _page_urls(index).get(_page_path(page, index_url))
        if url is None:
            return (
                f"'{page}' is not a page of the documentation. Call "
                "get_documentation without a page for the list of pages."
            )
        limit = min(ctx.deps.max_context_length // 2, 10000)
        # the page is optional, so the instruction to read on must name it
        tool = f'get_documentation(page="{url}")'
        content = _page(_fetch(url), offset, limit, tool)
        return f"{versions}\n\n{content}"
    except requests.RequestException as e:
        logger.warning("Could not fetch the documentation: %s", e)
        site = "{0.scheme}://{0.netloc}".format(urlsplit(index_url))
        return (
            "The documentation could not be loaded. Tell the user, and that "
            f"it is available at {site}."
        )
