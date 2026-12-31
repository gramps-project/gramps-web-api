#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      Christopher Horn
# Copyright (C) 2025-2026 David Straub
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

"""Gramps filter interface."""

import gettext
import inspect
import json
import os
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Any, NoReturn, Sequence

import gramps.gen.filters as filters
from flask import Response, abort
from gramps.gen.db import Database
from gramps.gen.db.base import DbReadBase
from gramps.gen.errors import FilterError
from gramps.gen.filters import GenericFilter
from gramps.gen.filters.rules import Rule
from gramps.gen.lib.primaryobj import PrimaryObject
from gramps.gen.proxy.proxybase import ProxyDbBase
from gramps_object_query_language.evaluator import evaluate_where
from gramps_object_query_language.functions import QueryFunction
from gramps_object_query_language.query import (
    CITATION,
    EVENT,
    FAMILY,
    MEDIA,
    NOTE,
    PERSON,
    PLACE,
    REPOSITORY,
    SOURCE,
    ObjectTypeSpec,
    Query,
    QueryError,
    compile_query,
)
from gramps_object_query_language.query_lang import (
    QueryLangError,
    compile_expr_for_spec,
    where_list_to_ast,
)
from marshmallow import Schema
from webargs import ValidationError, fields, validate

from ...auth.const import PERM_EDIT_CUSTOM_FILTER
from ...const import GRAMPS_NAMESPACES
from ...dbloader import register_plugins
from ...future_gramps.relationship_path import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_RESULTS,
    MAX_DEPTH,
    FamilyLinkGraph,
    LinkType,
    find_connections,
)
from ...single_tree import is_single_tree
from ...types import Handle
from ..access import RestrictedDb
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..util import abort_with_message, get_locale_for_language
from . import ProtectedResource
from .emit import GrampsJSONEncoder
from .filter_param_types import (
    get_label_text,
    get_param_types,
    translate_param_type,
)
from .object_query import UnknownBackendError, detect_dialect, detect_treeid
from .query_functions import query_functions
from .schemas import CustomFilterSchema as CustomFilterResponseSchema
from .schemas import (
    NamespaceFiltersSchema,
)


class GoqlRule(Rule):
    """Base class for rules evaluated as a GOQL condition.

    On an unrestricted DB-API database, the matching handles are computed with
    a single SQL query in `prepare` and exposed as `selected_handles`, which
    Gramps' filter optimizer uses to skip loading non-matching objects. On a
    restricted database (which has no `dbapi`), a Gramps proxy, or a backend
    we can't compile SQL for, each object is evaluated in Python against what
    the database returns.
    """

    category = "General filters"
    spec: ObjectTypeSpec

    def get_where(self) -> Any:
        """Return the GOQL condition of this rule."""
        raise NotImplementedError

    def prepare(self, db: Database, user) -> None:
        self.where = self.get_where()
        self.selected_handles: set[Handle] | None = None
        dbapi = getattr(db, "dbapi", None)
        # SQL would match private data of a restricted database
        if isinstance(db, (ProxyDbBase, RestrictedDb)) or dbapi is None:
            return
        try:
            dialect = detect_dialect(db)
            treeid = detect_treeid(db)
        except UnknownBackendError:
            return
        sql, params = compile_query(
            self.spec,
            # limit=None means "no LIMIT" and is supported at runtime, but the
            # library annotates `limit: int` (as of 0.5.2)
            Query(
                select=["handle"], where=self.where, limit=None  # type: ignore[arg-type]
            ),
            dialect=dialect,
            treeid=treeid,
        )
        dbapi.execute(sql, params)
        self.selected_handles = {row[0] for row in dbapi.fetchall()}

    def apply_to_one(self, db: DbReadBase, obj: PrimaryObject) -> bool:
        if self.selected_handles is not None:
            return obj.handle in self.selected_handles
        return evaluate_where(db, obj, self.where, self.spec)


class HasAssociationType(GoqlRule):
    """Rule that checks for a person with an association of a given type."""

    labels = ["Type:"]
    name = "People with association of type <type>"
    description = "Matches people with a certain association type"
    spec = PERSON

    def get_where(self) -> Any:
        return where_list_to_ast(
            [
                {
                    "any": {
                        "path": ["person_ref_list"],
                        "where": [
                            {
                                "column": {"json_path": ["rel"]},
                                "op": "eq",
                                "value": self.list[0],
                            }
                        ],
                    }
                }
            ],
            self.spec,
        )


class IsReferencedByObjectType(GoqlRule):
    """Rule that checks if a media object is referenced by a given object type."""

    labels = ["Type:"]
    name = "Media referenced by <type>"
    description = "Matches media objects referenced by a specific object type"
    spec = MEDIA

    def get_where(self) -> Any:
        return where_list_to_ast(
            [
                {
                    "exists": {
                        "relationship": "backlinks",
                        "where": [
                            {"column": "_class", "op": "eq", "value": self.list[0]}
                        ],
                    }
                }
            ],
            self.spec,
        )


class ConnectionPathBetween(Rule):
    """Rule that matches the people on the shortest chains of family links
    between two people.

    Unlike Gramps' `RelationshipPathBetween`, which only goes through common
    ancestors, the chains may also follow partner and sibling links, unless
    the optional third value restricts them to blood relatives. The parents
    two siblings on a chain share, for blood relatives only their shared
    birth parents, are matched too, so that a chart of the matches shows how
    the siblings are related.
    """

    labels = ["ID:", "ID:", "Blood relatives only:"]
    name = "Connection path between <persons>"
    category = "Relationship filters"
    description = (
        f"Matches the people on the shortest chains of family links between "
        f"two persons, and the parents of siblings on them. At most "
        f"{DEFAULT_MAX_RESULTS} chains are used, of at most {DEFAULT_MAX_DEPTH} "
        f"links, or {MAX_DEPTH} for blood relatives only"
    )

    def prepare(self, db: DbReadBase, user) -> None:
        self.selected_handles: set[Handle] = set()
        person1 = db.get_person_from_gramps_id(self.list[0])
        person2 = db.get_person_from_gramps_id(self.list[1])
        if person1 is None or person2 is None:
            return
        # the value is optional, and Gramps stores booleans as "0"/"1"
        blood_only = len(self.list) > 2 and self.list[2] == "1"
        # from_db reads through db, so a proxy or RestrictedDb decides who
        # the chains can go through
        graph = FamilyLinkGraph.from_db(db)
        # find_connections goes on to longer paths until it has max_results,
        # so first find the shortest length, then search only up to it
        shortest = find_connections(
            graph,
            person1.handle,
            person2.handle,
            # blood chains branch much less, so they can go as far as
            # 6th cousins (13 links)
            max_depth=MAX_DEPTH if blood_only else DEFAULT_MAX_DEPTH,
            max_results=1,
            blood_only=blood_only,
        )
        if not shortest:
            return
        paths = find_connections(
            graph,
            person1.handle,
            person2.handle,
            max_depth=len(shortest[0]) - 1,
            max_results=DEFAULT_MAX_RESULTS,
            blood_only=blood_only,
        )

        def parents(child: Handle) -> set[Handle]:
            # adoptive and step parents are no blood relatives
            return set(graph.parents(child, birth_only=blood_only))

        for path in paths:
            self.selected_handles.update(handle for handle, _ in path)
            # a sibling link skips the common parents, e.g. the grandparents
            # of two cousins
            for (previous, _), (handle, link) in zip(path, path[1:]):
                if link == LinkType.SIBLING:
                    self.selected_handles.update(parents(previous) & parents(handle))

    def reset(self) -> None:
        self.selected_handles.clear()

    def apply_to_one(self, db: DbReadBase, person: PrimaryObject) -> bool:
        return person.handle in self.selected_handles


class MatchesQuery(GoqlRule):
    """Rule that matches objects against a GOQL expression."""

    labels = ["Expression:"]
    description = (
        "Matches objects for which the given Gramps Object Query Language "
        "(GOQL) expression is true"
    )
    # set per filter run in prepare()
    _functions: Sequence[QueryFunction] = ()
    # values for the expression's `Env.NAME`s, set by `build_filter` for a
    # filter sent with them (an export's `env`)
    env: Mapping[str, Any] | None = None

    def prepare(self, db: Database, user) -> None:
        # `ancestors(...)` and the like read through the same `db`, so a
        # proxy decides who they can reach
        self._functions = query_functions(db)
        super().prepare(db, user)

    def get_where(self) -> Any:
        # raises QueryLangError (a ValueError) for invalid expressions
        return compile_expr_for_spec(
            self.spec, self.list[0], env=self.env, functions=self._functions
        )


def _matches_query_rule(spec: ObjectTypeSpec, objects: str) -> type[Rule]:
    """Return a MatchesQuery subclass for one namespace.

    All subclasses share the class name, so clients use the rule name
    `MatchesQuery` in every namespace, as with Gramps' own `HasTag` etc.
    """
    return type(
        "MatchesQuery",
        (MatchesQuery,),
        {"spec": spec, "name": f"{objects} matching the <GOQL expression>"},
    )


MAX_FILTER_DEPTH = 5

_NAMESPACE_MODULES = {
    "Person": filters.rules.person,
    "Family": filters.rules.family,
    "Event": filters.rules.event,
    "Place": filters.rules.place,
    "Citation": filters.rules.citation,
    "Source": filters.rules.source,
    "Repository": filters.rules.repository,
    "Media": filters.rules.media,
    "Note": filters.rules.note,
}

_ADDITIONAL_RULES: dict[str, list[type[Rule]]] = {
    "Person": [
        HasAssociationType,
        ConnectionPathBetween,
        _matches_query_rule(PERSON, "People"),
    ],
    "Family": [_matches_query_rule(FAMILY, "Families")],
    "Event": [_matches_query_rule(EVENT, "Events")],
    "Place": [_matches_query_rule(PLACE, "Places")],
    "Citation": [_matches_query_rule(CITATION, "Citations")],
    "Source": [_matches_query_rule(SOURCE, "Sources")],
    "Repository": [_matches_query_rule(REPOSITORY, "Repositories")],
    "Media": [IsReferencedByObjectType, _matches_query_rule(MEDIA, "Media")],
    "Note": [_matches_query_rule(NOTE, "Notes")],
}

# Make our rules findable when reloading saved custom filters
for _namespace, _rule_classes in _ADDITIONAL_RULES.items():
    for _rule_class in _rule_classes:
        setattr(_NAMESPACE_MODULES[_namespace], _rule_class.__name__, _rule_class)

# Rules shipped by Gramps that fail on every object of their namespace
_EXCLUDED_RULES: dict[str, set[str]] = {
    "Repository": {"HasAttribute"},  # Repository has no attribute_list
}

# Errors raised by Gramps rules when evaluated with invalid values
# (e.g. unparsable dates or integers, invalid regular expressions)
_RULE_VALUE_ERRORS = (
    FilterError,
    ValueError,
    TypeError,
    AttributeError,
    IndexError,
    KeyError,
    re.error,
)

# Errors GOQL raises for an expression it can't compile or evaluate
_GOQL_ERRORS = (QueryLangError, QueryError)

# A location in a request, as marshmallow reports it: where the value came
# from ("query", "json"), then the field, then the keys and list indexes
# down to the value at fault
RequestPath = tuple[str | int, ...]


def _nest_messages(path: RequestPath, messages: Any) -> Any:
    """Return `messages` nested under `path`, the shape marshmallow uses for
    a schema error's `messages`: `{"query": {"rules": {"0": [detail]}}}`.
    """
    for key in reversed(path):
        messages = {str(key): messages}
    return messages


def _abort_rule_error(message: str, path: RequestPath, error: Exception) -> NoReturn:
    """Abort with a 422 whose `message` is short and whose `messages` holds
    the error's own text at `path`. GOQL's messages can be long (an unknown
    field lists every field that exists), so a client can show `message`
    and offer `messages` as details. A GOQL error has `type`
    "invalid_query", as on the `/query/` endpoints.
    """
    abort_with_message(
        422,
        message,
        error_type="invalid_query" if isinstance(error, _GOQL_ERRORS) else None,
        extra={"messages": _nest_messages(path, [str(error)])},
    )


_RULE_CLASS_CACHE: dict[str, dict[str, type[Rule]]] = {}

# Maps (parent_namespace, sub_namespace) to a function (db, obj) -> [sub_handle, ...]
_NAMESPACE_BRIDGES: dict[tuple[str, str], Callable] = {
    ("Event", "Place"): lambda db, obj: [obj.place] if obj.place else [],
    ("Person", "Event"): lambda db, obj: [ref.ref for ref in obj.get_event_ref_list()],
    ("Person", "Family"): lambda db, obj: (
        obj.get_family_handle_list() + obj.get_parent_family_handle_list()
    ),
    ("Family", "Event"): lambda db, obj: [ref.ref for ref in obj.get_event_ref_list()],
    ("Family", "Person"): lambda db, obj: (
        ([obj.get_father_handle()] if obj.get_father_handle() else [])
        + ([obj.get_mother_handle()] if obj.get_mother_handle() else [])
        + [ref.ref for ref in obj.get_child_ref_list()]
    ),
    ("Citation", "Source"): lambda db, obj: (
        [obj.get_reference_handle()] if obj.get_reference_handle() else []
    ),
    ("Source", "Repository"): lambda db, obj: [
        ref.ref for ref in obj.get_reporef_list()
    ],
}


def get_rule_map(namespace: str) -> dict[str, type[Rule]]:
    """Return a class-name → class mapping for all available rules in a namespace."""
    if namespace not in _RULE_CLASS_CACHE:
        # addon rules are only in the rule modules once the plugins are
        # registered, which may not have happened yet in this process
        register_plugins()
        mod = _NAMESPACE_MODULES.get(namespace)
        if mod is None:
            _RULE_CLASS_CACHE[namespace] = {}
        else:
            seen: set[str] = set(_EXCLUDED_RULES.get(namespace, set()))
            result: dict[str, type[Rule]] = {}
            for _, cls in inspect.getmembers(mod, inspect.isclass):
                if (
                    cls is not Rule
                    and issubclass(cls, Rule)
                    and hasattr(cls, "name")
                    and cls.name  # type: ignore[union-attr]
                    and cls.__name__ not in seen
                ):
                    result[cls.__name__] = cls
                    seen.add(cls.__name__)
            for additional_cls in _ADDITIONAL_RULES.get(namespace, []):
                if additional_cls.__name__ not in seen:
                    result[additional_cls.__name__] = additional_cls
                    seen.add(additional_cls.__name__)
            _RULE_CLASS_CACHE[namespace] = result
    return _RULE_CLASS_CACHE[namespace]


def get_rule_list(namespace: str) -> list[type[Rule]]:
    """Return all available rule classes for a namespace."""
    return list(get_rule_map(namespace).values())


@lru_cache(maxsize=None)
def _addon_translation(
    localedir: str, languages: tuple[str, ...]
) -> gettext.NullTranslations:
    """Return the translations of an addon, or no-op translations."""
    return gettext.translation(
        "addon", localedir, languages=list(languages), fallback=True
    )


def get_addon_translation(
    rule_class: type[Rule], languages: list[str]
) -> gettext.NullTranslations | None:
    """Return the translations of the addon defining a rule.

    Addons keep their translations next to their code, in
    locale/LANG/LC_MESSAGES/addon.mo (as GrampsLocale.get_addon_translator
    assumes). Returns None for rules not defined by such an addon.
    """
    try:
        filename = inspect.getfile(rule_class)
    except TypeError:
        return None
    localedir = os.path.join(os.path.dirname(os.path.abspath(filename)), "locale")
    if not os.path.isdir(localedir):
        return None
    return _addon_translation(localedir, tuple(languages))


def get_filter_rules(args: dict[str, Any], namespace: str) -> list[dict[str, Any]]:
    """Return a list of available filter rules for a namespace.

    Rule strings are English, since the server locale is. They are translated
    into the requested locale with the translations of the addon defining the
    rule, if any, and the Gramps translations. Strings neither translates
    (those of our own rules) stay as they are.
    """
    locale = get_locale_for_language(args.get("locale"), default=True)
    assert locale is not None

    def translator(rule_class: type[Rule]) -> Callable[[str], str]:
        addon_translation = get_addon_translation(rule_class, locale.language)

        def translate(text: str) -> str:
            # gettext("") returns the catalog header
            if not text:
                return text
            if addon_translation is not None:
                translated = addon_translation.gettext(text)
                if translated != text:
                    return translated
            return locale.translation.gettext(text)

        return translate

    rule_list = []
    for rule_class in get_rule_list(namespace):
        if (
            "rules" in args
            and args["rules"]
            and rule_class.__name__ not in args["rules"]
        ):
            continue
        translate = translator(rule_class)
        rule_list.append(
            {
                "category": translate(rule_class.category),
                "description": translate(rule_class.description),
                "labels": [
                    translate(get_label_text(label)) for label in rule_class.labels
                ],
                "name": translate(rule_class.name),
                "rule": rule_class.__name__,
                "types": [
                    translate_param_type(param_type, translate)
                    for param_type in get_param_types(namespace, rule_class)
                ],
            }
        )
    if "rules" in args and len(args["rules"]) != len(rule_list):
        abort(404)
    return rule_list


def get_custom_filters(
    args: dict[str, Any], namespace: str, *, reload: bool = True
) -> list[dict[str, Any]]:
    """Return a list of custom filters for a namespace."""
    filter_list = []
    if reload:
        filters.reload_custom_filters()
    for filter_class in filters.CustomFilters.get_filters(namespace):
        if (
            "filters" in args
            and args["filters"]
            and filter_class.get_name() not in args["filters"]
        ):
            continue
        filter_list.append(
            {
                "comment": filter_class.get_comment(),
                "function": filter_class.get_logical_op(),
                "invert": filter_class.invert,
                "name": filter_class.get_name(),
                "rules": [
                    {
                        "name": filter_rule.__class__.__name__,
                        "regex": filter_rule.use_regex,
                        "values": filter_rule.values(),
                    }
                    for filter_rule in filter_class.get_rules()
                ],
            }
        )
    if "filters" in args and len(args["filters"]) != len(filter_list):
        abort(404)
    return filter_list


def _validate_rule_parms(
    rule_parms: dict[str, Any],
    namespace: str,
    path: RequestPath = (),
    env: Mapping[str, Any] | None = None,
) -> tuple[type[Rule], list[str]]:
    """Return the rule class and its values as strings, aborting on invalid input.

    Gramps rules expect string values, one per label. The number of values is not
    enforced, as existing clients rely on both directions. Like Gramps when loading
    saved filters, extra values are ignored. Missing values are passed through:
    some rules supply defaults (e.g. HasNote), the others fail during evaluation,
    which returns 422.

    A `MatchesQuery` expression is compiled here, so a bad one is a 422
    before anything is evaluated or saved, with GOQL's text in `messages`
    at `path` (the rule's location in the request).
    """
    name = rule_parms["name"]
    rule_class = get_rule_map(namespace).get(name)
    if rule_class is None:
        abort(404)
    assert rule_class is not None
    values = rule_parms.get("values", [])
    str_values = []
    for value in values:
        if isinstance(value, bool):
            str_values.append("1" if value else "0")
        elif isinstance(value, (str, int, float)):
            str_values.append(str(value))
        else:
            abort_with_message(
                422, f"Rule {name} values must be strings, numbers or booleans"
            )
    str_values = str_values[: len(rule_class.labels)]
    if issubclass(rule_class, MatchesQuery):
        if not str_values:
            abort_with_message(
                422,
                f"Invalid {name} expression",
                error_type="invalid_query",
                extra={
                    "messages": _nest_messages(
                        path + ("values",), ["A GOQL expression is required."]
                    )
                },
            )
        try:
            # functions are only checked here, not run: they answer []
            compile_expr_for_spec(
                rule_class.spec,
                str_values[0],
                env=env,
                functions=query_functions(None),
            )
        except _GOQL_ERRORS as error:
            _abort_rule_error(f"Invalid {name} expression", path + ("values", 0), error)
    return rule_class, str_values


def _validate_filter_parms(
    filter_parms: dict[str, Any],
    namespace: str,
    path: RequestPath,
    depth: int = 0,
    env: Mapping[str, Any] | None = None,
) -> None:
    """Validate a (possibly nested) filter spec, found at `path` in the
    request, before evaluating it, with `env` supplying the `Env.NAME`
    values of its GOQL expressions.
    """
    if depth >= MAX_FILTER_DEPTH:
        abort_with_message(400, "Filter nesting depth exceeded")
    for index, item in enumerate(filter_parms["rules"]):
        item_path = path + ("rules", index)
        if "name" in item:
            _validate_rule_parms(item, namespace, item_path, env)
            continue
        sub_namespace = item.get("namespace", namespace)
        if (
            sub_namespace != namespace
            and (namespace, sub_namespace) not in _NAMESPACE_BRIDGES
        ):
            abort_with_message(
                400, f"Unsupported namespace bridge: {namespace} → {sub_namespace}"
            )
        _validate_filter_parms(item, sub_namespace, item_path, depth + 1, env)


def _build_rule_instance(
    rule_parms: dict[str, Any],
    namespace: str,
    path: RequestPath = (),
    env: Mapping[str, Any] | None = None,
) -> Rule:
    """Instantiate a single rule from its parameter dict, found at `path`,
    giving a GOQL rule the `Env.NAME` values in `env`."""
    rule_class, values = _validate_rule_parms(rule_parms, namespace, path, env)
    rule = rule_class(values, use_regex=rule_parms.get("regex", False))
    if env is not None and isinstance(rule, MatchesQuery):
        rule.env = env
    return rule


def _apply_filter_parms(
    filter_parms: dict[str, Any],
    db_handle: DbReadBase,
    namespace: str,
    handles: list[Handle],
    path: RequestPath,
    depth: int = 0,
) -> list[Handle]:
    """Recursively evaluate a filter spec, found at `path` in the request,
    and return matching handles.
    """
    if depth >= MAX_FILTER_DEPTH:
        abort_with_message(400, "Filter nesting depth exceeded")

    function = filter_parms.get("function", "and")
    invert = filter_parms.get("invert", False)
    handle_set = set(handles)
    result_sets = []

    for index, item in enumerate(filter_parms["rules"]):
        item_path = path + ("rules", index)
        if "name" in item:
            single = filters.GenericFilterFactory(namespace)()
            single.add_rule(_build_rule_instance(item, namespace, item_path))
            try:
                result_sets.append(set(single.apply(db_handle, id_list=handles)))
            except _RULE_VALUE_ERRORS as exc:
                _abort_rule_error(
                    f"Rule {item['name']} could not be evaluated", item_path, exc
                )
        elif item.get("namespace", namespace) != namespace:
            sub_namespace = item["namespace"]
            bridge = _NAMESPACE_BRIDGES.get((namespace, sub_namespace))
            if bridge is None:
                abort_with_message(
                    400,
                    f"Unsupported namespace bridge: {namespace} → {sub_namespace}",
                )
            getter = getattr(db_handle, f"get_{namespace.lower()}_from_handle")
            sub_to_parents: dict[Handle, list[Handle]] = defaultdict(list)
            for handle in handles:
                obj = getter(handle)
                if obj is None:
                    continue
                for sub_handle in bridge(db_handle, obj):
                    sub_to_parents[sub_handle].append(handle)
            matching_sub = set(
                _apply_filter_parms(
                    item,
                    db_handle,
                    sub_namespace,
                    list(sub_to_parents),
                    item_path,
                    depth + 1,
                )
            )
            matched: set[Handle] = set()
            for sub_handle in matching_sub:
                matched.update(sub_to_parents[sub_handle])
            result_sets.append(matched)
        else:
            result_sets.append(
                set(
                    _apply_filter_parms(
                        item, db_handle, namespace, handles, item_path, depth + 1
                    )
                )
            )

    if not result_sets:
        combined = handle_set
    elif function == "and":
        combined = handle_set.intersection(*result_sets)
    elif function == "or":
        combined = set().union(*result_sets) & handle_set
    else:  # "one"
        combined = {h for h in handles if sum(1 for s in result_sets if h in s) == 1}

    if invert:
        combined = handle_set - combined

    return [h for h in handles if h in combined]


def load_filter_parms(
    rules: str,
    namespace: str,
    path: RequestPath,
    flat: bool = False,
    env: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse and validate a filter sent as JSON, found at `path` in the
    request, aborting with 400 or 422 if it is invalid. `env` supplies the
    `Env.NAME` values of its GOQL expressions.

    With `flat`, nested filters are refused, for callers that turn the
    filter into a Gramps `GenericFilter` with `build_filter`.
    """
    try:
        filter_parms = FilterSchema().load(json.loads(rules))
    except json.JSONDecodeError:
        abort_with_message(400, "Error decoding JSON")
    except ValidationError as error:
        abort_with_message(
            422,
            "Filter does not adhere to schema",
            extra={"messages": _nest_messages(path, error.messages)},
        )
    if flat:
        for index, item in enumerate(filter_parms["rules"]):
            if "name" not in item:
                abort_with_message(
                    422,
                    "Nested filters are not supported here",
                    extra={
                        "messages": _nest_messages(
                            path + ("rules", index),
                            ["Use a list of rules, without nested filters."],
                        )
                    },
                )
    _validate_filter_parms(filter_parms, namespace, path, env=env)
    return filter_parms


def build_filter(
    filter_parms: dict[str, Any],
    namespace: str,
    path: RequestPath = ("json",),
    env: Mapping[str, Any] | None = None,
) -> GenericFilter:
    """Build a flat GenericFilter from a filter spec found at `path` in the
    request: a named custom filter to save, or a filter for an export, whose
    GOQL rules get the `Env.NAME` values in `env`.
    """
    filter_object = filters.GenericFilterFactory(namespace)()
    if "name" in filter_parms:
        filter_object.set_name(filter_parms["name"])
    if "comment" in filter_parms:
        filter_object.set_comment(filter_parms["comment"])
    if "function" in filter_parms:
        filter_object.set_logical_op(filter_parms["function"])
    if "invert" in filter_parms:
        filter_object.set_invert(filter_parms["invert"])
    for index, rule_parms in enumerate(filter_parms["rules"]):
        filter_object.add_rule(
            _build_rule_instance(rule_parms, namespace, path + ("rules", index), env)
        )
    return filter_object


def abort_on_rule_errors(
    generic_filter: GenericFilter, message: str, path: RequestPath
) -> GenericFilter:
    """Return `generic_filter`, changed to abort with the same 422 as the list
    endpoints when one of its rules can't be evaluated, for a filter that runs
    outside `apply_filter`, such as an export's. Some mistakes, like a rule
    given fewer values than it needs, only show when the filter runs.
    """
    apply = generic_filter.apply

    def checked_apply(*args: Any, **kwargs: Any) -> Any:
        try:
            return apply(*args, **kwargs)
        except _RULE_VALUE_ERRORS as exc:
            _abort_rule_error(message, path, exc)

    generic_filter.apply = checked_apply
    return generic_filter


def apply_filter(
    db_handle: DbReadBase,
    args: dict[str, Any],
    namespace: str,
    handles: list[Handle] | None = None,
    param_prefix: str = "",
) -> list[Handle]:
    """Apply an existing or dynamically defined filter.

    `args` holds `filter` (a saved filter's name) or `rules` (a filter as
    JSON), as the query parameters `<param_prefix>filter` and
    `<param_prefix>rules`; an error's `messages` names the parameter the
    client sent.
    """
    filters.reload_custom_filters()
    if args.get("filter"):
        for filter_class in filters.CustomFilters.get_filters(namespace):
            if args["filter"] == filter_class.get_name():
                try:
                    return filter_class.apply(db_handle, id_list=handles)
                except _RULE_VALUE_ERRORS as exc:
                    _abort_rule_error(
                        f"Filter {args['filter']} could not be evaluated",
                        ("query", f"{param_prefix}filter"),
                        exc,
                    )
        abort(404)

    rules_path: RequestPath = ("query", f"{param_prefix}rules")
    filter_parms = load_filter_parms(args["rules"], namespace, rules_path)

    if handles is None:
        query_method = db_handle.method("get_%s_handles", namespace)
        assert query_method is not None, f"No handle query for namespace '{namespace}'"
        handles = list(query_method())
    return _apply_filter_parms(filter_parms, db_handle, namespace, handles, rules_path)


class RuleSchema(Schema):
    """Structure for a filter rule."""

    name = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={"description": "Rule class name (e.g. 'HasTag', 'MatchIdOf')."},
    )
    values = fields.List(
        fields.Raw,
        metadata={"description": "Parameter values for the rule."},
    )
    regex = fields.Boolean(
        load_default=False,
        metadata={"description": "If true, treat text values as regular expressions."},
    )


class RuleOrFilterField(fields.Field):
    """Polymorphic field: deserializes as RuleSchema (has 'name') or nested FilterSchema (has 'rules')."""

    def _deserialize(self, value, attr, data, **kwargs):
        if not isinstance(value, dict):
            raise ValidationError("Expected a dict")
        if "name" in value:
            return RuleSchema().load(value)
        if "rules" in value:
            return FilterSchema().load(value)
        raise ValidationError("Must have 'name' (rule) or 'rules' (sub-filter)")

    def _serialize(self, value, attr, obj, **kwargs):
        return value


class FilterSchema(Schema):
    """Structure for a filter."""

    function = fields.Str(
        load_default="and",
        validate=validate.OneOf(["and", "or", "one"]),
        metadata={
            "description": "Logical operation applied across rules: 'and', 'or', or 'one'."
        },
    )
    invert = fields.Boolean(
        load_default=False,
        metadata={"description": "If true, invert the filter result set."},
    )
    namespace = fields.Str(
        validate=validate.OneOf(list(GRAMPS_NAMESPACES.values())),
        metadata={
            "description": (
                "If set on a nested sub-filter, evaluate it in this namespace and "
                "bridge results back to the parent namespace. Supported bridges: "
                "Event→Place, Person→Event, Person→Family, Family→Event, "
                "Family→Person, Citation→Source, Source→Repository."
            )
        },
    )
    rules = fields.List(
        RuleOrFilterField(),
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "List of rule specs or nested filter specs to compose."
        },
    )


class CustomFilterCreateSchema(FilterSchema):
    """Structure for a custom filter (request body for create/update)."""

    name = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={"description": "Unique name for this custom filter."},
    )
    comment = fields.Str(
        metadata={
            "description": "Optional comment describing the purpose of the filter."
        },
    )
    rules = fields.List(
        fields.Nested(RuleSchema),
        required=True,
        validate=validate.Length(min=1),
        metadata={"description": "List of rule specs."},
    )


_LOCALE_DESCRIPTION = (
    "Language code of the locale to use for the names, descriptions, "
    "categories, labels and option labels of rules. Unknown or omitted codes "
    "fall back to English."
)


class FiltersAllQueryArgs(Schema):
    """Query arguments for GET /filters/."""

    locale = fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=5),
        metadata={"description": _LOCALE_DESCRIPTION},
    )


class FiltersResources(ProtectedResource, GrampsJSONEncoder):
    """Filters resources."""

    @api_blueprint.response(200, NamespaceFiltersSchema())
    @api_blueprint.arguments(FiltersAllQueryArgs, location="query")
    def get(self, args: dict[str, Any]) -> Response:
        """Get available custom filters and rules."""
        results = {}
        for namespace in GRAMPS_NAMESPACES:
            rule_list = get_filter_rules(args, GRAMPS_NAMESPACES[namespace])
            filter_list = get_custom_filters(args, GRAMPS_NAMESPACES[namespace])
            results[namespace] = {"filters": filter_list, "rules": rule_list}
        return self.response(200, results)


class FiltersQueryArgs(Schema):
    """Query arguments for GET /filters/<namespace>/."""

    filters = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of custom filter names to return."
        },
    )
    rules = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={"description": "Comma-delimited list of rule class names to return."},
    )
    locale = fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=5),
        metadata={"description": _LOCALE_DESCRIPTION},
    )


class FiltersResource(ProtectedResource, GrampsJSONEncoder):
    """Filters resource."""

    @api_blueprint.response(200, NamespaceFiltersSchema())
    @api_blueprint.arguments(FiltersQueryArgs, location="query")
    def get(self, args: dict[str, Any], namespace: str) -> Response:
        """Get available custom filters and rules."""
        try:
            namespace = GRAMPS_NAMESPACES[namespace]
        except KeyError:
            abort(404)

        rule_list = get_filter_rules(args, namespace)
        if "rules" in args and "filters" not in args:
            return self.response(200, {"rules": rule_list})
        filter_list = get_custom_filters(args, namespace)
        if "filters" in args and "rules" not in args:
            return self.response(200, {"filters": filter_list})
        return self.response(200, {"filters": filter_list, "rules": rule_list})

    @api_blueprint.arguments(CustomFilterCreateSchema(), location="json")
    def post(self, args: dict[str, Any], namespace: str) -> Response:
        """Create a custom filter."""
        if not is_single_tree():
            abort_with_message(
                405, "Custom filters cannot be edited in a multi-tree setup"
            )
        require_permissions([PERM_EDIT_CUSTOM_FILTER])
        try:
            namespace = GRAMPS_NAMESPACES[namespace]
        except KeyError:
            abort(404)

        new_filter = build_filter(args, namespace)
        filters.reload_custom_filters()
        for filter_rule in filters.CustomFilters.get_filters(namespace):
            if new_filter.get_name() == filter_rule.get_name():
                abort(422)
        filters.CustomFilters.add(namespace, new_filter)
        filters.CustomFilters.save()
        return self.response(201, {"message": "Added filter: " + new_filter.get_name()})

    @api_blueprint.arguments(CustomFilterCreateSchema(), location="json")
    def put(self, args: dict[str, Any], namespace: str) -> Response:
        """Update a custom filter."""
        if not is_single_tree():
            abort_with_message(
                405, "Custom filters cannot be edited in a multi-tree setup"
            )
        require_permissions([PERM_EDIT_CUSTOM_FILTER])
        try:
            namespace = GRAMPS_NAMESPACES[namespace]
        except KeyError:
            abort(404)

        new_filter = build_filter(args, namespace)
        filters.reload_custom_filters()
        for filter_rule in filters.CustomFilters.get_filters(namespace):
            if new_filter.get_name() == filter_rule.get_name():
                filters.CustomFilters.get_filters(namespace).remove(filter_rule)
                filters.CustomFilters.add(namespace, new_filter)
                filters.CustomFilters.save()
                return self.response(
                    200, {"message": "Updated filter: " + new_filter.get_name()}
                )
        abort(404)


class FilterDeleteQueryArgs(Schema):
    """Query arguments for DELETE /filters/<namespace>/<name>/."""

    force = fields.Str(
        validate=validate.Length(equal=0),
        metadata={
            "description": "If present (empty string), force-delete the filter and any dependent filters."
        },
    )


class FilterResource(ProtectedResource, GrampsJSONEncoder):
    """Filter resource."""

    @api_blueprint.response(200, CustomFilterResponseSchema())
    def get(self, namespace: str, name: str) -> Response:
        """Get a custom filter."""
        try:
            namespace = GRAMPS_NAMESPACES[namespace]
        except KeyError:
            abort(404)

        filter_list = get_custom_filters({"filters": [name]}, namespace)
        if not filter_list:
            abort(404)
        return self.response(200, filter_list[0])

    @api_blueprint.arguments(FilterDeleteQueryArgs, location="query")
    def delete(self, args: dict[str, Any], namespace: str, name: str) -> Response:
        """Delete a custom filter."""
        if not is_single_tree():
            abort_with_message(
                405, "Custom filters cannot be edited in a multi-tree setup"
            )
        require_permissions([PERM_EDIT_CUSTOM_FILTER])
        try:
            namespace = GRAMPS_NAMESPACES[namespace]
        except KeyError:
            abort(404)

        filters.reload_custom_filters()
        custom_filters = filters.CustomFilters.get_filters(namespace)
        for custom_filter in custom_filters:
            if name == custom_filter.get_name():
                filter_set: set[GenericFilter] = set()
                self._find_dependent_filters(namespace, custom_filter, filter_set)
                if len(filter_set) > 1:
                    if "force" not in args:
                        abort(405)
                for f in filter_set:
                    custom_filters.remove(f)
                filters.CustomFilters.save()
                return self.response(200, {"message": "Deleted filter: " + name})
        abort(404)

    def _find_dependent_filters(
        self,
        namespace: str,
        base_filter: GenericFilter,
        filter_set: set[GenericFilter],
    ) -> None:
        """Recursively collect base_filter and all filters that depend on it."""
        base_filter_name = base_filter.get_name()
        for custom_filter in filters.CustomFilters.get_filters(namespace):
            if custom_filter.get_name() == base_filter_name:
                continue
            for custom_filter_rule in custom_filter.get_rules():
                if base_filter_name in custom_filter_rule.values():
                    self._find_dependent_filters(namespace, custom_filter, filter_set)
                    break
        filter_set.add(base_filter)
