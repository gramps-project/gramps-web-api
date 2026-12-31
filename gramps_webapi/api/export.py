#
# Gramps - a GTK+/GNOME based genealogy program
#
# Copyright (C) 2020      Christopher Horn
# Copyright (C) 2023      David Straub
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


"""Functions for exporting a database."""

from __future__ import annotations

import json
import mimetypes
import os
import uuid
from typing import Any, Callable, Dict, Mapping, Optional

import gramps_gedcom7
from celery import Task
from flask import abort, current_app
from gramps.gen import filters
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.db.base import DbReadBase
from gramps.gen.errors import HandleError
from gramps.gen.plug import BasePluginManager
from gramps.gen.proxy import (
    FilterProxyDb,
    LivingProxyDb,
    PrivateProxyDb,
    ReferencedBySelectionProxyDb,
)
from gramps.gen.user import User
from werkzeug.exceptions import HTTPException

from ..const import DISABLED_EXPORTERS
from .export_proxy import PlaceSelectionProxyDb, limit_bookmarks
from .resources.filters import abort_on_rule_errors, build_filter, load_filter_parms
from .resources.object_query import RecordingEnv
from .resources.util import truncate_import_report
from .snapshot import consistent_read
from .util import UserTaskProgress, abort_with_message, get_locale_for_language

_ = glocale.translation.gettext

LIVING_FILTERS = {
    "IncludeAll": LivingProxyDb.MODE_INCLUDE_ALL,
    "FullNameOnly": LivingProxyDb.MODE_INCLUDE_FULL_NAME_ONLY,
    "LastNameOnly": LivingProxyDb.MODE_INCLUDE_LAST_NAME_ONLY,
    "ReplaceCompleteName": LivingProxyDb.MODE_REPLACE_COMPLETE_NAME,
    "ExcludeAll": LivingProxyDb.MODE_EXCLUDE_ALL,
}

# GEDCOM 7 is exported by the gramps-gedcom7 library rather than a plugin. Its
# files end in .ged like GEDCOM 5.5.1, so it needs its own key in the API.
GEDCOM7_EXTENSION = "ged7"
GEDCOM7_EXPORTER = {
    "name": "GEDCOM 7",
    "description": "GEDCOM 7 is used to transfer data between genealogy programs.",
    "extension": GEDCOM7_EXTENSION,
    "module": "gramps_gedcom7",
}

# The export's filters that can also be given as a filter in the request,
# `<name>_rules`: the namespace of each, and the ExportOptions attribute
# that holds it
EXPORT_RULES = {
    "person": ("Person", "pfilter"),
    "event": ("Event", "efilter"),
    "note": ("Note", "nfilter"),
    "place": ("Place", "place_filter"),
}

# What selects or keeps people and events, which place_rules leaves out
_NOT_WITH_PLACE_RULES = ("person", "person_rules", "event", "event_rules", "reference")

# mimetypes.init()


# ExportOptions derived from WriterOptionBox, review of the database
# proxy classes and a review of exporter plugin code.


class ExportOptions:
    """Options for customizing various database exports."""

    def __init__(self):
        """Initialize class."""
        self.proxy_dbase = {}
        self.proxy_order = "privacy,living,person,event,note,reference"
        self.private = 0
        self.living = LivingProxyDb.MODE_INCLUDE_ALL
        self.current_year = None
        self.years_after_death = 0
        self.locale = glocale
        self.reference = 0
        self.gramps_id = None
        self.pfilter = None
        self.efilter = None
        self.nfilter = None
        self.place_filter = None
        self.compression = 1
        # Referenced by the csv export plugin
        self.include_individuals = 1
        self.include_marriages = 1
        self.include_children = 1
        self.include_places = 1
        self.translate_headers = 1
        # Referenced by third party ged2 export plugin
        self.include_witnesses = 1
        self.include_media = 1

    def get_custom_filter(self, name: str, namespace: str):
        """Get the named custom filter from a namespace."""
        filters.reload_custom_filters()
        for filter_class in filters.CustomFilters.get_filters(namespace):
            if name == filter_class.get_name():
                return filter_class
        raise ValueError(
            "can not find filter '%s' in namespace '%s'" % (name, namespace)
        )

    def set_person_filter(self, name: str, gramps_id: str):
        """Add the specified person filter."""
        self.gramps_id = gramps_id
        self.pfilter = filters.GenericFilter()
        if name == "Descendants":
            self.pfilter.set_name(_("Descendants of %s") % gramps_id)
            self.pfilter.add_rule(filters.rules.person.IsDescendantOf([gramps_id, 1]))
        elif name == "DescendantFamilies":
            self.pfilter.set_name(_("Descendant Families of %s") % gramps_id)
            self.pfilter.add_rule(
                filters.rules.person.IsDescendantFamilyOf([gramps_id, 1])
            )
        elif name == "Ancestors":
            self.pfilter.set_name(_("Ancestors of %s") % gramps_id)
            self.pfilter.add_rule(filters.rules.person.IsAncestorOf([gramps_id, 1]))
        elif name == "CommonAncestor":
            self.pfilter.set_name(_("People with common ancestor with %s") % gramps_id)
            self.pfilter.add_rule(
                filters.rules.person.HasCommonAncestorWith([gramps_id])
            )
        else:
            self.pfilter = self.get_custom_filter(name, "Person")

    def set_event_filter(self, name: str):
        """Add the specified event filter."""
        self.efilter = self.get_custom_filter(name, "Event")

    def set_note_filter(self, name: str):
        """Add the specified note filter."""
        self.nfilter = self.get_custom_filter(name, "Note")

    # called by export plugins
    def get_use_compression(self):
        """Return compression mode."""
        return self.compression

    def set_proxy_order(self, sequence: str):
        """Set proxy order, used in place of ini."""
        for key in sequence.split(","):
            if key not in ["privacy", "living", "person", "event", "note", "reference"]:
                raise ValueError("invalid proxy order option '%s'" % key)
        self.proxy_order = sequence

    # called by export plugins
    def parse_options(self):
        """For compatibility with WriterOptionBox."""
        return

    # called by export plugins
    def get_filtered_database(self, dbase, progress=None):
        """Apply filters to the database."""
        self.proxy_dbase.clear()
        for proxy_name in self.proxy_order.split(","):
            dbase = self.apply_proxy(proxy_name, dbase)
        # not part of the proxy order: it decides which records there are, so
        # a sequence that doesn't name it must not export everything
        if self.place_filter is not None:
            dbase = PlaceSelectionProxyDb(dbase, self.place_filter)
        return limit_bookmarks(dbase)

    def apply_proxy(self, proxy_name, dbase):
        """Apply the named proxy to the database and return."""
        if proxy_name == "privacy":
            if self.private:
                dbase = PrivateProxyDb(dbase)
        elif proxy_name == "living":
            if self.living != LivingProxyDb.MODE_INCLUDE_ALL:
                dbase = LivingProxyDb(
                    dbase,
                    self.living,
                    current_year=self.current_year,
                    years_after_death=self.years_after_death,
                    llocale=self.locale,
                )
        elif proxy_name == "person":
            if self.pfilter is not None and not self.pfilter.is_empty():
                dbase = FilterProxyDb(dbase, person_filter=self.pfilter, user=User())
        elif proxy_name == "event":
            if self.efilter is not None and not self.efilter.is_empty():
                dbase = FilterProxyDb(dbase, event_filter=self.efilter, user=User())
        elif proxy_name == "note":
            if self.nfilter is not None and not self.nfilter.is_empty():
                dbase = FilterProxyDb(dbase, note_filter=self.nfilter, user=User())
        elif proxy_name == "reference":
            if self.reference:
                dbase = ReferencedBySelectionProxyDb(dbase, all_people=True)
        else:
            raise AttributeError("no such proxy '%s'" % proxy_name)
        return dbase


def get_exporters(extension: str | None = None):
    """Extract and return list of exporters."""
    exporters = []
    plugin_manager = BasePluginManager.get_instance()
    for plugin in plugin_manager.get_export_plugins():
        if extension is not None and extension != plugin.get_extension():
            continue
        if plugin.get_extension() in DISABLED_EXPORTERS:
            continue
        exporter = {
            "name": plugin.get_name(),
            "description": plugin.get_description(),
            "extension": plugin.get_extension(),
            "module": plugin.get_module_name(),
        }
        # Gramps calls this one just "GEDCOM"; next to GEDCOM 7 that would
        # read like the newer format, so name the version it writes
        if exporter["extension"] == "ged":
            exporter["name"] = "GEDCOM 5.5.1"
        exporters.append(exporter)
        # keep the two GEDCOM versions next to each other in the list
        if extension is None and plugin.get_extension() == "ged":
            exporters.append(GEDCOM7_EXPORTER)
    if extension == GEDCOM7_EXTENSION or (
        extension is None and GEDCOM7_EXPORTER not in exporters
    ):
        exporters.append(GEDCOM7_EXPORTER)
    return exporters


def _load_export_env(args: Dict) -> RecordingEnv | None:
    """Return the request's `env`, the values for `Env.NAME`s in the GOQL of
    `<name>_rules`, as a JSON object of names to values; aborts with 400 or
    422 if it isn't one."""
    raw = args.get("env")
    if raw is None:
        return None
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        abort_with_message(
            400,
            "Error decoding JSON",
            extra={"messages": {"query": {"env": ["Not valid JSON."]}}},
        )
    if not isinstance(env, dict):
        abort_with_message(
            422,
            "'env' must be a JSON object",
            extra={"messages": {"query": {"env": ["Not a JSON object."]}}},
        )
    return RecordingEnv(env)


def load_export_rules(
    args: Dict,
) -> tuple[dict[str, dict[str, Any]], Mapping[str, Any] | None]:
    """Return the filters sent as `<name>_rules`, parsed and validated, by
    name, and the `env` their GOQL uses; aborts with 400 or 422 if any is
    invalid, or if `env` is given and no filter uses it.

    Called in the request before an export job is queued, so that errors
    reach the client, and again when the job builds its options.
    """
    env = _load_export_env(args)
    loaded = {}
    for name, (namespace, _attribute) in EXPORT_RULES.items():
        rules = args.get(f"{name}_rules")
        if rules is None:
            continue
        if args.get(name) is not None:
            abort_with_message(
                422,
                f"Use either {name} or {name}_rules, not both",
                extra={
                    "messages": {"query": {f"{name}_rules": [f"Also given: {name}"]}}
                },
            )
        loaded[name] = load_filter_parms(
            rules, namespace, ("query", f"{name}_rules"), flat=True, env=env
        )
    if "place" in loaded:
        for name in _NOT_WITH_PLACE_RULES:
            if args.get(name):
                abort_with_message(
                    422,
                    f"place_rules cannot be combined with {name}",
                    extra={
                        "messages": {"query": {"place_rules": [f"Also given: {name}"]}}
                    },
                )
    if env and not env.used:
        # ignoring it would export more than the client asked for
        abort_with_message(
            422,
            "'env' is only used by Env.NAME references in person_rules, "
            "event_rules, note_rules or place_rules, but none uses it",
            extra={"messages": {"query": {"env": ["Not used by any filter."]}}},
        )
    return loaded, env


def check_export_rules(args: Dict) -> None:
    """Abort with 400 or 422 if any `<name>_rules` in `args`, or `env`, is
    invalid."""
    load_export_rules(args)


def prepare_options(db_handle: DbReadBase, args: Dict):
    """Prepare the export options."""
    options = ExportOptions()
    options.private = args["private"]
    options.living = LIVING_FILTERS[args["living"]]
    options.current_year = args["current_year"]
    options.years_after_death = args["years_after_death"]
    options.reference = args["reference"]
    options.include_individuals = int(args["include_individuals"])
    options.include_marriages = int(args["include_marriages"])
    options.include_children = int(args["include_children"])
    options.include_places = int(args["include_places"])
    options.include_witnesses = int(args["include_witnesses"])
    options.include_media = int(args["include_media"])
    options.translate_headers = int(args["translate_headers"])
    options.compression = int(args["compress"])
    if args["person"] is None:
        if args["gramps_id"] is not None or args["handle"] is not None:
            abort(422)
    else:
        if args["gramps_id"] is not None:
            gramps_id = args["gramps_id"]
            if db_handle.get_person_from_gramps_id(gramps_id) is None:
                abort_with_message(422, "Person with this Gramps ID not found")
        else:
            try:
                person = db_handle.get_person_from_handle(args["handle"])
            except HandleError:
                abort_with_message(422, "Person with this handle not found")
            gramps_id = person.gramps_id
        try:
            options.set_person_filter(args["person"], gramps_id)
        except ValueError as exc:
            abort_with_message(422, str(exc))
    if args["event"] is not None:
        try:
            options.set_event_filter(args["event"])
        except ValueError as exc:
            abort_with_message(422, str(exc))
    if args["note"] is not None:
        try:
            options.set_note_filter(args["note"])
        except ValueError as exc:
            abort_with_message(422, str(exc))
    loaded, env = load_export_rules(args)
    for name, filter_parms in loaded.items():
        namespace, attribute = EXPORT_RULES[name]
        path = ("query", f"{name}_rules")
        export_filter = abort_on_rule_errors(
            build_filter(filter_parms, namespace, path, env=env),
            f"Filter {name}_rules could not be evaluated",
            path,
        )
        setattr(options, attribute, export_filter)
    try:
        options.set_proxy_order(args["sequence"])
    except ValueError as exc:
        abort_with_message(422, str(exc))
    if args["locale"] is not None:
        options.locale = get_locale_for_language(args["locale"])
        if options.locale is None:
            abort_with_message(422, "Locale not found")
    return options


def run_export(
    db_handle: DbReadBase,
    extension: str,
    options,
    task: Optional[Task] = None,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[str, str, list[str]]:
    """Generate the export.

    Plugin exporters report progress through `task`, the GEDCOM 7 exporter
    through `progress`, called with the records done and the total.

    Returns the file name, its extension, and the exporter's messages about
    what it left out, if it reports any. Only the GEDCOM 7 exporter does.
    """
    export_path = current_app.config.get("EXPORT_DIR")
    if not export_path:
        raise abort_with_message(500, "EXPORT_DIR not set in configuration")
    os.makedirs(export_path, exist_ok=True)
    if extension == GEDCOM7_EXTENSION:
        with consistent_read(db_handle) as snapshot_db:
            return run_gedcom7_export(
                snapshot_db, export_path, options, progress=progress
            )
    file_name = f"{uuid.uuid4()}.{extension}"
    file_path = os.path.join(export_path, file_name)
    filters.reload_custom_filters()
    plugin_manager = BasePluginManager.get_instance()
    for plugin in plugin_manager.get_export_plugins():
        if extension == plugin.get_extension():
            export_function = plugin.get_export_function()
            if task:
                user = UserTaskProgress(task=task)
            else:
                user = User()
            try:
                with consistent_read(db_handle) as snapshot_db:
                    result = export_function(snapshot_db, file_path, user, options)
            except HandleError:
                # skipping the reference would silently write an incomplete file
                abort_with_message(
                    422,
                    "The family tree contains a reference to a record that does "
                    "not exist, so it cannot be exported. Running the check & "
                    "repair tool on the tree should fix this.",
                )
            if not result:
                abort_with_message(500, "Export function failed")
            return file_name, "." + extension, []
    abort_with_message(404, "Exporter not found")  # exporter not found


def run_gedcom7_export(
    db_handle: DbReadBase,
    export_path: str,
    options,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[str, str, list[str]]:
    """Export the database as a GEDCOM 7 file."""
    file_name = f"{uuid.uuid4()}.ged"
    file_path = os.path.join(export_path, file_name)
    filters.reload_custom_filters()
    try:
        report = gramps_gedcom7.export_gedcom(
            options.get_filtered_database(db_handle), file_path, progress=progress
        )
    except gramps_gedcom7.MissingObjectsError as e:
        abort_with_message(
            422,
            f"The family tree cannot be exported: {e}. Running the check & "
            "repair tool on the tree should fix this.",
        )
    except gramps_gedcom7.ExportValidationError as e:
        if e.from_data:
            abort_with_message(422, f"The family tree cannot be exported: {e}")
        current_app.logger.exception("GEDCOM 7 export produced an invalid file")
        abort_with_message(500, f"Export failed: {e}")
    except HTTPException:
        # e.g. a filter from the request that can't be evaluated: a 422
        raise
    except Exception as e:
        current_app.logger.exception("GEDCOM 7 export failed")
        abort_with_message(500, f"Export failed: {e}")
    return file_name, ".ged", truncate_import_report(report.messages())
