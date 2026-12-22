#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026       David Straub
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, see <https://www.gnu.org/licenses/>.
#

"""Tests for gramps_webapi.future_gramps.graph_escaping.

The Graphviz writer must escape a backslash in a double-quoted string, so a
value ending in a backslash cannot escape the closing quote and let the rest
be read as graph code.
"""

import unittest

import gramps.gen.plug.docgen.graphdoc as graphdoc

from gramps_webapi.future_gramps.graph_escaping import apply_patch


def setUpModule():
    apply_patch()


class _FakeDoc:
    """Minimal stand-in carrying what the patched `close` reads and writes."""

    def __init__(self, note):
        self.note = note
        self.noteloc = "t"
        self.notesize = 32
        self.written = ""

    def write(self, text):
        self.written += text


class TestGraphEscaping(unittest.TestCase):
    """The patched escaping neutralizes backslash breakouts."""

    def test_esc_escapes_backslash_before_quote(self):
        """A trailing backslash is doubled, so it cannot escape a later quote."""
        # a bare `\"` would be read as an escaped quote; `\\"` is a backslash
        # then a closing quote
        self.assertEqual(graphdoc.esc('a\\'), "a\\\\")
        self.assertEqual(graphdoc.esc('a"b'), 'a\\"b')

    def test_note_label_keeps_payload_inside_the_string(self):
        """A backslash-quote note stays label text, injecting no statement."""
        # the note line ends with backslash + quote
        doc = _FakeDoc(['x\\"; injected [shape=box]; //'])
        graphdoc.GVDocBase.close(doc)
        label_line = next(
            line for line in doc.written.splitlines() if "label=" in line
        )
        # the quote is escaped (\\"...\") so the label string is never closed
        # early: the backslash is doubled before the escaped quote
        self.assertIn('label="x\\\\\\"; injected', label_line)
        # and nothing is emitted as a bare graph statement
        self.assertNotIn("\n  injected", doc.written)


if __name__ == "__main__":
    unittest.main()
