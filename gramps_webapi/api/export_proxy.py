#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      Doug Blank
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

"""Database proxies for filtered exports."""

from __future__ import annotations

from gramps.gen.db.base import DbReadBase
from gramps.gen.db.bookmarks import DbBookmarks
from gramps.gen.filters import GenericFilter
from gramps.gen.lib import Note, Place, Researcher
from gramps.gen.proxy import ReferencedBySelectionProxyDb
from gramps.gen.proxy.proxybase import ProxyDbBase
from gramps.gen.user import User

# the bookmark lists of a database, and the object type of each
_BOOKMARKS = {
    "bookmarks": "person",
    "family_bookmarks": "family",
    "event_bookmarks": "event",
    "place_bookmarks": "place",
    "source_bookmarks": "source",
    "citation_bookmarks": "citation",
    "repo_bookmarks": "repository",
    "media_bookmarks": "media",
    "note_bookmarks": "note",
}


class PlaceSelectionProxyDb(ReferencedBySelectionProxyDb):
    """The places a filter matches, and only what they use.

    That is the places enclosing them, whether or not the filter matches
    those, and the notes, tags, citations, sources, repositories and media
    that all of these refer to. There are no people, families or events.

    Links in notes are not followed, since they could lead to people. A link
    to a record that isn't included is dropped; its text stays.
    """

    def __init__(self, db: DbReadBase, place_filter: GenericFilter) -> None:
        """Collect the places and what they use."""
        # not the parent's __init__, which collects from people
        ProxyDbBase.__init__(self, db)
        self.reset_references()
        self.queue: list = []
        for handle in place_filter.apply(db, db.iter_place_handles(), user=User()):
            self.process_place(db.get_place_from_handle(handle))

    def process_place(self, place: Place | None) -> None:
        """Collect the place, the places enclosing it, and what they use."""
        # the parent's version collects the tags of an enclosing place in
        # place of the place's own
        if place is None or place.handle in self.referenced["Place"]:
            return
        self.referenced["Place"].add(place.handle)
        self.process_citation_ref_list(place)
        self.process_notes(place)
        self.process_media_ref_list(place)
        self.process_tags(place)
        for placeref in place.get_placeref_list():
            self.process_place(self.db.get_place_from_handle(placeref.ref))

    def process_note(self, note: Note | None) -> None:
        """Collect the note and its tags, without following its links."""
        if note is None:
            return
        self.referenced["Note"].add(note.handle)
        self.process_tags(note)

    def _without_missing_links(self, note: Note | None) -> Note | None:
        """Drop the note's links to records that aren't included."""
        if note is None:
            return None
        styled_text = note.get_styledtext()
        styled_text.set_tags(
            [tag for tag in styled_text.get_tags() if not self._is_missing_link(tag)]
        )
        return note

    def _is_missing_link(self, tag) -> bool:
        if tag.name != "Link" or not str(tag.value).startswith("gramps://"):
            return False
        parts = tag.value[len("gramps://") :].split("/", 2)
        return (
            len(parts) == 3
            and parts[1] == "handle"
            and parts[2] not in self.referenced.get(parts[0], ())
        )

    def get_note_from_handle(self, handle):
        """Return the note, without links to records that aren't included."""
        return self._without_missing_links(super().get_note_from_handle(handle))

    def get_note_from_gramps_id(self, val):
        """Return the note, without links to records that aren't included."""
        return self._without_missing_links(super().get_note_from_gramps_id(val))

    def iter_notes(self):
        """Iterate over the notes, without links to records not included."""
        return map(self._without_missing_links, super().iter_notes())

    def get_researcher(self) -> Researcher:
        """Return an empty researcher: importing into an empty tree would
        make the owner of this tree the owner of that one."""
        return Researcher()

    def get_default_person(self) -> None:
        """Return no home person, as there are no people."""
        return None

    def get_default_handle(self) -> None:
        """Return no home person, as there are no people."""
        return None

    def get_name_group_keys(self) -> list[str]:
        """Return no surname groups, as there are no people."""
        return []


def limit_bookmarks(db: DbReadBase) -> DbReadBase:
    """Leave out a filtered database's bookmarks to records it leaves out.

    Gramps' proxies pass all bookmarks through. In a Gramps XML file, one whose
    record is missing makes the import skip all the bookmarks after it.
    """
    if not isinstance(db, ProxyDbBase):
        return db
    for name, object_type in _BOOKMARKS.items():
        handles = getattr(db, name).get()
        if handles:
            included = set(getattr(db, f"iter_{object_type}_handles")())
            handles = [handle for handle in handles if handle in included]
        bookmarks = DbBookmarks(handles)
        setattr(db, name, bookmarks)
        # exporters use this too, and it would reach the unfiltered database
        setattr(db, f"get_{name}", lambda bookmarks=bookmarks: bookmarks)
    return db
