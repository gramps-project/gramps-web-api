#
# Gramps Web API - A RESTful API for the Gramps genealogy program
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

"""Functions for running Gramps reports."""

from __future__ import annotations

import os
import sys
import uuid
from contextlib import contextmanager
from typing import Dict, Optional

from flask import abort, current_app
from gramps.cli.plug import CommandLineReport
from gramps.cli.user import User
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.db.base import DbReadBase
from gramps.gen.display.name import displayer as name_displayer
from gramps.gen.errors import HandleError, ReportError
from gramps.gen.filters import (
    DeferredFamilyFilter,
    DeferredFilter,
    reload_custom_filters,
)
from gramps.gen.plug import BasePluginManager
from gramps.gen.plug.docgen import PaperStyle
from gramps.gen.plug.menu import (
    BooleanOption,
    DestinationOption,
    EnumeratedListOption,
    FamilyOption,
    FilterOption,
    MediaOption,
    NoteOption,
    NumberOption,
    Option,
    PersonListOption,
    PersonOption,
    PlaceListOption,
    StringOption,
    TextOption,
)
from gramps.gen.plug.report import (
    CATEGORY_BOOK,
    CATEGORY_DRAW,
    CATEGORY_GRAPHVIZ,
    CATEGORY_TEXT,
    CATEGORY_TREE,
)

from ..const import MIME_TYPES, REPORT_DEFAULTS, REPORT_FILTERS, REPORT_IMAGE_OPTIONS
from .util import abort_with_message

_ = glocale.translation.gettext

_EXTENSION_MAP = {".gvpdf": ".pdf", ".gspdf": ".pdf"}


@contextmanager
def _preserve_date_format():
    """Restore the date format of the default locale afterwards.

    Gramps changes the format of the report locale's date displayer when
    building the date format option and when running a report. For the
    default language, this is shared with API code using the global locale.
    """
    date_displayer = glocale.date_displayer
    date_format = date_displayer.format
    try:
        yield
    finally:
        date_displayer.set_format(date_format)


def get_filter_names(option: FilterOption) -> list[str]:
    """Return the names of the filters of an option, in the order of its choices.

    The choices contain the name of the default center person or family. Here,
    it is replaced by the placeholder %s, since the filters are applied to the
    person or family selected by the user.
    """
    # Gramps only has a getter for the currently selected filter
    filters = getattr(option, "_FilterOption__filters")
    if not filters:
        return [description for _value, description in option.get_items()]
    deferred_types = (DeferredFilter, DeferredFamilyFilter)
    names = [
        _(filt.name_pair[0]) if isinstance(filt, deferred_types) else filt.get_name()
        for filt in filters
    ]
    center_names = {
        filt.name_pair[1] for filt in filters if isinstance(filt, deferred_types)
    }
    if names[0] in center_names:
        # the filter for only the center person or family
        names[0] = "%s"
    return names


def get_report_profile(
    db_handle: DbReadBase,
    plugin_manager: BasePluginManager,
    report_data,
    include_options_help: bool = True,
):
    """Extract and return report attributes and options."""
    module = plugin_manager.load_plugin(report_data)
    option_class = getattr(module, report_data.optionclass)
    try:
        report = ModifiedCommandLineReport(
            db_handle,
            report_data.name,
            report_data.category,
            option_class,
            {},
            include_options_help=include_options_help,
        )
        options_dict = report.options_dict
    except HandleError:
        # HandleError can happen in particular on an empty database
        # when there is no person yet
        report = None
        options_dict = {}
    image_option = REPORT_IMAGE_OPTIONS.get(report_data.id)
    if image_option in options_dict:
        # always off when running the report, so advertise that
        options_dict[image_option] = False
    result = {
        "authors": report_data.authors,
        "authors_email": report_data.authors_email,
        "category": report_data.category,
        "description": report_data.description,
        "id": report_data.id,
        "name": report_data.name,
        "options_dict": options_dict,
        "report_modes": report_data.report_modes,
        "version": report_data.version,
    }
    if include_options_help and report is not None:
        options_help = report.options_help
        if REPORT_FILTERS:
            for report_type in REPORT_FILTERS:
                for item in options_help["off"][2]:
                    if item[: len(report_type)] == report_type:
                        del options_help["off"][2][options_help["off"][2].index(item)]
                        break
        result["options_help"] = options_help
        result["options_filter_names"] = report.options_filter_names
    return result


def get_reports(
    db_handle: DbReadBase,
    report_id: str | None = None,
    include_options_help: bool = True,
):
    """Extract and return report attributes and options."""
    reload_custom_filters()
    plugin_manager = BasePluginManager.get_instance()
    reports = []
    for report_data in plugin_manager.get_reg_reports(gui=False):
        if report_id is not None and report_data.id != report_id:
            continue
        if report_data.category not in REPORT_DEFAULTS:
            continue
        report = get_report_profile(
            db_handle,
            plugin_manager,
            report_data,
            include_options_help=include_options_help,
        )
        reports.append(report)
    return reports


def check_report_id_exists(report_id: str) -> bool:
    """Check if a report ID exists."""
    reload_custom_filters()
    plugin_manager = BasePluginManager.get_instance()
    for report_data in plugin_manager.get_reg_reports(gui=False):
        if report_data.id == report_id:
            return True
    return False


class ModifiedCommandLineReport(CommandLineReport):
    """Patched version of gramps.cli.plug.CommandLineReport.

    Avoids calling get_person_from_handle (individual database
    calls) on every person in the database."""

    @_preserve_date_format()
    def __init__(self, *args, **kwargs):
        """Initialize report."""
        self._name_dict = {}
        self.options_filter_names = {}
        self.include_options_help = kwargs.pop("include_options_help", True)
        super().__init__(*args, **kwargs)

    def _get_name_dict(self):
        """Get a dictionary with all names in the database and cache it."""
        if not self._name_dict:
            self._name_dict = {
                person.handle: {
                    "gramps_id": person.gramps_id,
                    "name": name_displayer.display(person),
                }
                for person in self.database.iter_people()
            }
        return self._name_dict

    def init_report_options_help(self):
        """
        Initialize help for the options that are defined by each report.
        (And also any docgen options, if defined by the docgen.)
        """
        if not self.include_options_help:
            return
        if not hasattr(self.option_class, "menu"):
            return
        menu = self.option_class.menu

        for name in menu.get_all_option_names():
            option = menu.get_option_by_name(name)
            self.options_help[name] = ["", option.get_help()]
            if isinstance(option, FilterOption):
                self.options_filter_names[name] = get_filter_names(option)

            if isinstance(option, PersonOption):
                name_dict = self._get_name_dict()
                id_list = [
                    f"{person['gramps_id']}\t{person['name']}"
                    for person in sorted(
                        name_dict.values(), key=lambda person: person["name"]
                    )
                ]
                self.options_help[name].append(id_list)
            elif isinstance(option, FamilyOption):
                id_list = []
                name_dict = self._get_name_dict()
                for family in self.database.iter_families():
                    mname = ""
                    fname = ""
                    mhandle = family.get_mother_handle()
                    if mhandle:
                        mname = name_dict.get(mhandle, {}).get("name", "")
                    fhandle = family.get_father_handle()
                    if fhandle:
                        fname = name_dict.get(fhandle, {}).get("name", "")
                    # Translators: needed for French, Hebrew and Arabic
                    text = _(f"{family.gramps_id}:\t{fname}, {mname}")
                    id_list.append(text)
                self.options_help[name].append(id_list)
            elif isinstance(option, NoteOption):
                id_list = []
                for note in self.database.iter_notes():
                    id_list.append(note.get_gramps_id())
                self.options_help[name].append(id_list)
            elif isinstance(option, MediaOption):
                id_list = []
                for mobject in self.database.iter_media():
                    id_list.append(mobject.get_gramps_id())
                self.options_help[name].append(id_list)
            elif isinstance(option, PersonListOption):
                self.options_help[name].append("")
            elif isinstance(option, NumberOption):
                self.options_help[name].append("A number")
            elif isinstance(option, BooleanOption):
                self.options_help[name].append(["False", "True"])
            elif isinstance(option, DestinationOption):
                self.options_help[name].append("A file system path")
            elif isinstance(option, StringOption):
                self.options_help[name].append("Any text")
            elif isinstance(option, TextOption):
                self.options_help[name].append(
                    "A list of text values. Each entry in the list "
                    "represents one line of text."
                )
            elif isinstance(option, EnumeratedListOption):
                ilist = []
                for value, description in option.get_items():
                    tabs = "\t"
                    try:
                        tabs = "\t\t" if len(value) < 10 else "\t"
                    except TypeError:  # Value is a number, use just one tab.
                        pass
                    val = "%s%s%s" % (value, tabs, description)
                    ilist.append(val)
                self.options_help[name].append(ilist)
            elif isinstance(option, Option):
                self.options_help[name].append(option.get_help())
            else:
                print(_("Unknown option: %s") % option, file=sys.stderr)
                print(
                    _("   Valid options are:")
                    + _(", ").join(list(self.options_dict.keys())),  # Arabic OK
                    file=sys.stderr,
                )
                print(
                    _(
                        "   Use '%(donottranslate)s' to see description "
                        "and acceptable values"
                    )
                    % {"donottranslate": "show=option"},
                    file=sys.stderr,
                )


@_preserve_date_format()
def cl_report_new(
    database,
    name,
    category,
    report_class,
    options_class,
    options_str_dict,
    language: Optional[str] = None,
):
    """Run the selected report.

    Derived from gramps.cli.plug.cl_report.
    """
    clr = ModifiedCommandLineReport(
        database, name, category, options_class, options_str_dict
    )
    if category in [CATEGORY_TEXT, CATEGORY_DRAW, CATEGORY_BOOK]:
        if clr.doc_options:
            clr.option_class.handler.doc = clr.format(
                clr.selected_style,
                PaperStyle(
                    clr.paper,
                    clr.orien,
                    clr.marginl,
                    clr.marginr,
                    clr.margint,
                    clr.marginb,
                ),
                clr.doc_options,
            )
        else:
            clr.option_class.handler.doc = clr.format(
                clr.selected_style,
                PaperStyle(
                    clr.paper,
                    clr.orien,
                    clr.marginl,
                    clr.marginr,
                    clr.margint,
                    clr.marginb,
                ),
            )
    elif category in [CATEGORY_GRAPHVIZ, CATEGORY_TREE]:
        clr.option_class.handler.doc = clr.format(
            clr.option_class,
            PaperStyle(
                clr.paper,
                clr.orien,
                clr.marginl,
                clr.marginr,
                clr.margint,
                clr.marginb,
            ),
        )
    if clr.css_filename is not None and hasattr(
        clr.option_class.handler.doc, "set_css_filename"
    ):
        clr.option_class.handler.doc.set_css_filename(clr.css_filename)
    my_report = report_class(database, clr.option_class, User())
    if language:
        # Only reached for reports that have no "trans" option. Reports that do
        # have one have already applied the language in their constructor, and
        # setting it here would discard the option value chosen by the user.
        my_report.set_locale(language)
    my_report.doc.init()
    my_report.begin_report()
    my_report.write_report()
    my_report.end_report()
    return clr


def run_report(
    db_handle: DbReadBase,
    report_id: str,
    report_options: Dict,
    allow_file: bool = False,
    language: Optional[str] = None,
):
    """Generate the report."""
    if "off" in report_options and report_options["off"] in REPORT_FILTERS:
        abort(422)
    reload_custom_filters()
    plugin_manager = BasePluginManager.get_instance()
    for report_data in plugin_manager.get_reg_reports(gui=False):
        if report_data.id == report_id:
            if report_data.category not in REPORT_DEFAULTS:
                abort(404)
            if "off" not in report_options:
                report_options["off"] = REPORT_DEFAULTS[report_data.category]
            module = plugin_manager.load_plugin(report_data)
            option_class = getattr(module, report_data.optionclass)
            report_class = getattr(module, report_data.reportclass)
            try:
                default_report = ModifiedCommandLineReport(
                    db_handle,
                    report_data.name,
                    report_data.category,
                    option_class,
                    {},
                    include_options_help=False,
                )
            except HandleError:
                # HandleError can happen in particular on an empty database
                # when there is no person yet
                abort_with_message(422, "Report cannot be run on this tree")
            validate_options(
                db_handle,
                report_id,
                default_report,
                report_options,
                allow_file=allow_file,
            )
            image_option = REPORT_IMAGE_OPTIONS.get(report_id)
            if image_option:
                # set even if not sent, since some reports default to on
                report_options[image_option] = "False"
            # only after validation, so an invalid output format is a 422
            file_type = "." + report_options["off"]
            file_type = _EXTENSION_MAP.get(file_type) or file_type
            if file_type not in MIME_TYPES:
                current_app.logger.error(f"Cannot find {file_type} in MIME_TYPES")
                abort_with_message(500, f"MIME type {file_type} not found")
            report_path = current_app.config.get("REPORT_DIR")
            assert report_path is not None, "REPORT_DIR not set in config"
            os.makedirs(report_path, exist_ok=True)
            file_name = f"{uuid.uuid4()}{file_type}"
            report_options["of"] = os.path.join(report_path, file_name)
            if (
                language
                and "trans" in default_report.options_dict
                and language in glocale.get_language_dict().values()
            ):
                # Apply the language via the report's own localization option,
                # which is evaluated in the report's constructor. Reports build
                # locale-dependent objects there, so setting the locale
                # afterwards is not enough. Languages the option does not accept
                # are left to set_locale, which handles e.g. regional variants.
                report_options["trans"] = language
                language = None
            try:
                cl_report_new(
                    db_handle,
                    report_data.name,
                    report_data.category,
                    report_class,
                    option_class,
                    report_options,
                    language=language,
                )
            except ReportError as exc:
                # raised by report plugins when the options don't allow
                # producing a report, e.g. no place selected for the place
                # report - the client's problem, not a server fault
                title, detail = exc.messages()
                abort_with_message(422, detail or title)
            except HandleError:
                # skipping the reference would silently produce an incomplete
                # report
                abort_with_message(
                    422,
                    "The family tree contains a broken reference. "
                    "Run check & repair.",
                )
            if (
                file_type == ".dot"
                and not os.path.isfile(report_options["of"])
                and os.path.isfile(report_options["of"] + ".gv")
            ):
                file_type = ".gv"
                file_name = f"{file_name}.gv"
            return file_name, file_type
    abort(404)


_MARGIN_OPTIONS = {"paperml", "papermr", "papermt", "papermb"}


def validate_options(
    db_handle: DbReadBase,
    report_id: str,
    report: ModifiedCommandLineReport,
    report_options: Dict,
    allow_file: bool = False,
):
    """Check validity of provided report options.

    `report` must have been initialized with default options: the Gramps CLI
    silently replaces values it cannot parse, so the raw strings have to be
    checked before they are passed to it.
    """
    if report_id == "familylines_graph":
        if "gidlist" not in report_options or not report_options["gidlist"]:
            abort_with_message(422, "Option gidlist is required")
    menu = getattr(report.option_class, "menu", None)
    menu_options = (
        {name: menu.get_option_by_name(name) for name in menu.get_all_option_names()}
        if menu
        else {}
    )
    for name, value in report_options.items():
        if name not in report.options_dict:
            abort_with_message(422, f"Unknown report option {name}")
        if not isinstance(value, str):
            abort_with_message(422, "Report options must be provided as strings")
        if name in menu_options:
            _validate_menu_option(db_handle, name, menu_options[name], value)
        else:
            _validate_standard_option(name, report.options_help[name], value)


def _has_gramps_id(db_handle: DbReadBase, obj_type: str, gramps_id: str) -> bool:
    """Check that an object with this Gramps ID exists and is visible to the user.

    Restricted databases (for users without permission to view private
    records) don't implement the has_*_gramps_id methods, so use the getters.
    """
    return getattr(db_handle, f"get_{obj_type}_from_gramps_id")(gramps_id) is not None


def _validate_menu_option(db_handle: DbReadBase, name: str, option, value: str):
    """Check a value against the menu option of a report or docgen."""
    if isinstance(option, NumberOption):
        # the CLI converts to the type of the default value
        number_type = int if isinstance(option.get_value(), int) else float
        try:
            number = number_type(value)
        except ValueError:
            abort_with_message(422, f"Option {name} must be a number")
        if not option.get_min() <= number <= option.get_max():
            abort_with_message(
                422,
                f"Option {name} must be between "
                f"{option.get_min()} and {option.get_max()}",
            )
        return
    if isinstance(option, BooleanOption):
        valid = value in ("True", "False")
    elif isinstance(option, EnumeratedListOption):
        valid = value in [str(item) for item, _descr in option.get_items()]
    elif isinstance(option, PersonOption):
        valid = _has_gramps_id(db_handle, "person", value)
    elif isinstance(option, FamilyOption):
        valid = _has_gramps_id(db_handle, "family", value)
    elif isinstance(option, NoteOption):
        valid = _has_gramps_id(db_handle, "note", value)
    elif isinstance(option, MediaOption):
        valid = _has_gramps_id(db_handle, "media", value)
    elif isinstance(option, PersonListOption):
        valid = all(_has_gramps_id(db_handle, "person", gid) for gid in value.split())
    elif isinstance(option, PlaceListOption):
        valid = all(_has_gramps_id(db_handle, "place", gid) for gid in value.split())
    elif isinstance(option, DestinationOption):
        # a path on the server, which API users must not choose
        valid = False
    else:
        # free text
        valid = True
    if not valid:
        abort_with_message(422, f"Invalid value for option {name}")


def _validate_standard_option(name: str, option_help: list, value: str):
    """Check a value for one of the options hard-coded into the Gramps CLI.

    These have no menu option, so their help is the only spec available.
    """
    if name == "css":
        # a CSS file path on the server, copied next to HTML output
        if value:
            abort_with_message(422, "Option css is not supported")
    elif name in _MARGIN_OPTIONS:
        try:
            float(value)
        except ValueError:
            abort_with_message(422, f"Option {name} must be a number")
    elif isinstance(option_help[2], list):
        # entries can have a description after a tab, e.g. "0\tPortrait"
        if value not in [item.split("\t")[0] for item in option_help[2]]:
            abort_with_message(422, f"Invalid value for option {name}")
