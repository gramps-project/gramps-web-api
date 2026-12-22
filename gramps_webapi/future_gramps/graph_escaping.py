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

"""Escape backslashes when writing Graphviz double-quoted strings.

Backport of a fix to the Gramps version currently pinned by Gramps Web API.
The Graphviz writer escapes `"` but not `\\` when building double-quoted
string values. A value ending in a backslash therefore escapes the closing
quote, so text after it is read as Graphviz code rather than as string
content. The graph reports' free-text `note` option flows through this
writer unescaped, which lets a caller inject arbitrary graph statements,
including an `image=<path>` node that makes `dot` read a server file.

The functions below are copied verbatim from the pinned Gramps version with
the escaping corrected to replace `\\` before `"`, and `apply_patch`
reinstalls them. The report labels themselves are not affected: the graph
reports pass names and places through `html.escape`, which already removes
the `"` a breakout needs.

Remove this module once the pinned Gramps version contains the fix.
"""

import gramps.gen.plug.docgen.graphdoc as graphdoc


def esc(id_txt):
    """Escape a value for a Graphviz double-quoted string (backslash first)."""
    return id_txt.replace("\\", "\\\\").replace('"', '\\"')


def close(self):
    """`GVDocBase.close` with the note label escaping `\\` before `"`."""
    if self.note:
        # build up the label
        label = ""
        for line in self.note:  # for every line in the note...
            line = line.strip()  # ...strip whitespace from this line...
            if line != "":  # ...and if we still have a line...
                if label != "":  # ...see if we need to insert a newline...
                    label += "\\n"
                label += line.replace("\\", "\\\\").replace('"', '\\"')

        # after all that, see if we have a label to display
        if label != "":
            self.write(
                "\n"
                + '  label="%s";\n' % label
                + '  labelloc="%s";\n' % self.noteloc
                + '  fontsize="%d";\n' % self.notesize
            )

    self.write("}\n\n")


def apply_patch() -> None:
    """Patch the Graphviz writer, unless it already escapes backslashes."""
    if getattr(graphdoc, "_webapi_graph_escaping_patched", False):
        return
    graphdoc.esc = esc
    # concrete backends call `GVDocBase.close(self)`, so this covers them all
    graphdoc.GVDocBase.close = close
    graphdoc._webapi_graph_escaping_patched = True
