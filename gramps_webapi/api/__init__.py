#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2026      David Straub
# Copyright (C) 2026           Douglas Blank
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

"""REST API blueprint."""

from typing import List, Optional, Type

from flask import current_app
from webargs import fields, validate

from ..const import API_PREFIX
from .auth import jwt_required
from .blueprint import api_blueprint
from .cache import thumbnail_cache_decorator, tile_cache_decorator
from .media import get_media_handler
from .resources.access_tokens import (
    UserAccessTokenItemResource,
    UserAccessTokenListResource,
    UserAccessTokenResource,
)
from .resources.anniversaries import AnniversariesIcsResource
from .resources.base import Resource, object_request_body
from .resources.backups import (
    BackupResource,
    BackupRestoreResource,
    BackupsResource,
    BackupUploadRestoreResource,
)
from .resources.bookmarks import (
    BookmarkEditResource,
    BookmarkResource,
    BookmarksResource,
)
from .resources.chat import ChatResource
from .resources.mcp import McpProposalResource, McpResource
from .resources.citations import CitationResource, CitationsResource
from .resources.config import ConfigResource, ConfigsResource
from .resources.date_formats import DateFormatsResource
from .resources.dna import DnaMatchParserResource, PersonDnaMatchesResource
from .resources.events import EventResource, EventSpanResource, EventsResource
from .resources.export_media import MediaArchiveFileResource, MediaArchiveResource
from .resources.exporters import (
    ExporterFileResource,
    ExporterFileResultResource,
    ExporterResource,
    ExportersResource,
)
from .resources.face_detection import MediaFaceDetectionResource
from .resources.facts import FactsResource
from .resources.families import FamiliesResource, FamilyResource
from .resources.file import MediaFileResource
from .resources.filters import FilterResource, FiltersResource, FiltersResources
from .resources.history import (
    ObjectHistoryResource,
    TransactionHistoryResource,
    TransactionHistoryUsersResource,
    TransactionsHistoryResource,
    TransactionUndoResource,
)
from .resources.holidays import HolidayResource, HolidaysResource
from .resources.import_media import MediaUploadZipResource
from .resources.importers import (
    ImporterFileResource,
    ImporterResource,
    ImportersResource,
    RestoreFileResource,
)
from .resources.living import LivingDatesResource, LivingResource
from .resources.media import MediaObjectResource, MediaObjectsResource
from .resources.merge import (
    MergeCitationResource,
    MergeEventResource,
    MergeFamilyResource,
    MergeMediaResource,
    MergeNoteResource,
    MergePersonResource,
    MergePlaceResource,
    MergeRepositoryResource,
    MergeSourceResource,
)
from .resources.metadata import (
    MetadataResearcherResource,
    MetadataResource,
    MetadataServerResource,
)
from .resources.name_formats import NameFormatsResource
from .resources.name_groups import NameGroupsResource
from .resources.notes import NoteResource, NotesResource
from .resources.object_query import (
    CitationQueryResource,
    EventQueryResource,
    FamilyQueryResource,
    MediaQueryResource,
    NoteQueryResource,
    PersonQueryResource,
    PlaceQueryResource,
    RepositoryQueryResource,
    SourceQueryResource,
    TagQueryResource,
)
from .resources.objects import (
    CreateObjectsResource,
    DeleteObjectsByHandleResource,
    DeleteObjectsResource,
    EditObjectsByHandleResource,
)
from .resources.ocr import MediaOcrResource
from .resources.oidc import (
    OIDCCallbackResource,
    OIDCConfigResource,
    OIDCLinkCompleteResource,
    OIDCLinkResource,
    OIDCLoginResource,
    OIDCLogoutResource,
    OIDCTokenExchangeResource,
)
from .resources.people import PeopleResource, PersonResource
from .resources.places import (
    PlaceCoordinatesResource,
    PlaceResource,
    PlacesResource,
)
from .resources.push_subscriptions import UserPushSubscriptionsResource
from .resources.relations import (
    RelationPathsResource,
    RelationResource,
    RelationsResource,
)
from .resources.reports import (
    ReportFileResource,
    ReportFileResultResource,
    ReportResource,
    ReportsResource,
)
from .resources.repositories import RepositoriesResource, RepositoryResource
from .resources.search import SearchIndexResource, SearchResource
from .resources.sources import SourceResource, SourcesResource
from .resources.tags import TagResource, TagsResource
from .resources.tasks import TaskListResource, TaskResource
from .resources.timeline import (
    FamilyTimelineResource,
    PersonTimelineResource,
    TimelineFamiliesResource,
    TimelinePeopleResource,
)
from .resources.token import (
    TokenCreateOwnerResource,
    TokenRefreshResource,
    TokenResource,
    TokenSyncResource,
)
from .resources.transactions import TransactionsResource
from .resources.translations import TranslationResource, TranslationsResource
from .resources.trees import (
    CheckTreeResource,
    DisableTreeResource,
    EnableTreeResource,
    TreeConfigResource,
    TreeResource,
    TreesResource,
    UpgradeTreeSchemaResource,
)
from .resources.oidc_accounts import UserOIDCAccountResource, UserOIDCAccountsResource
from .resources.types import (
    CustomTypeResource,
    CustomTypesResource,
    DefaultTypeMapResource,
    DefaultTypeResource,
    DefaultTypesResource,
    TypesResource,
)
from .resources.user import (
    RegistrationConfigResource,
    UserChangePasswordResource,
    UserConfirmEmailResource,
    UserCreateOwnerResource,
    UserRegisterResource,
    UserResetPasswordResource,
    UserResource,
    UsersResource,
    UserTriggerResetPasswordResource,
    UserWelcomeResource,
)
from .resources.user_merge import UserMergeResource
from .resources.verify import VerifyResource
from .resources.ydna import PersonYDnaResource
from .util import abort_with_message, get_db_handle, get_tree_from_jwt, parser, use_args


def register_endpt(
    resource: Type[Resource],
    url: str,
    name: str,
    tags: Optional[List[str]] = None,
    request_body: Optional[dict] = None,
    object_name: Optional[str] = None,
):
    """Register an endpoint.

    `name` is already unique per call site, so `{verb}_{name}` gives every
    HTTP method of every resource its own OpenAPI operationId from one
    place, instead of relying on each resource class to derive one for
    itself. Without a distinct operationId, tools that generate clients (or
    MCP servers) from openapi.json cannot tell operations apart.

    `request_body` documents the JSON payload of a POST/PUT endpoint (e.g.
    via `object_request_body()`); omit it for endpoints that take no body
    or a non-JSON one (such as Media's raw file upload).

    `object_name` names the Gramps object type (e.g. "Person") used to
    build CRUD summary text ("Get a Gramps Person record", ...). Pass it
    for endpoints that operate on a single typed object; omit it for
    endpoints (transactions, tokens, queries, ...) that don't.
    """
    operation_name = name.replace("-", "_")
    for verb in ("get", "post", "put", "delete", "patch"):
        method = getattr(resource, verb, None)
        if method is None:
            continue
        doc_kwargs: dict = {"operationId": f"{verb}_{operation_name}"}
        if object_name is not None:
            collection_name = name.replace("-", " ").replace("_", " ")
            if verb == "get":
                summary = (
                    f"Get a Gramps {object_name} record"
                    if "<string:handle>" in url
                    else f"List Gramps {collection_name} with filters"
                )
            elif verb == "post":
                summary = f"Create a Gramps {object_name} record"
            elif verb == "put":
                summary = f"Update a Gramps {object_name} record"
            elif verb == "delete":
                summary = f"Delete a Gramps {object_name} record"
            else:
                summary = None
            if summary is not None:
                doc_kwargs["summary"] = summary
        if request_body is not None and verb in ("post", "put"):
            doc_kwargs["requestBody"] = request_body
        # setattr rather than plain assignment: mypy rejects assigning to a
        # method.
        setattr(resource, verb, api_blueprint.doc(**doc_kwargs)(method))
    # Register all HTTP methods explicitly so Werkzeug always finds the route
    # and returns 405 (not 404) for methods the view doesn't implement.
    # flask-smorest still only documents methods actually defined on the class.
    kwargs = {}
    if tags is not None:
        kwargs["tags"] = tags
    api_blueprint.add_url_rule(
        url,
        endpoint=name,
        view_func=resource,
        methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"],
        **kwargs,
    )


# Objects
register_endpt(CreateObjectsResource, "/objects/", "objects", tags=["Transactions"])
register_endpt(
    DeleteObjectsResource, "/objects/delete/", "delete_objects", tags=["Transactions"]
)
register_endpt(
    DeleteObjectsByHandleResource,
    "/objects/delete-by-handle/",
    "delete_objects_by_handle",
    tags=["Transactions"],
)
register_endpt(
    EditObjectsByHandleResource,
    "/objects/edit-by-handle/",
    "edit_objects_by_handle",
    tags=["Transactions"],
)
# Transactions
register_endpt(
    TransactionsResource, "/transactions/", "transactions", tags=["Transactions"]
)
register_endpt(
    TransactionsHistoryResource,
    "/transactions/history/",
    "transactions_history",
    tags=["Transactions"],
)
register_endpt(
    TransactionHistoryUsersResource,
    "/transactions/history/users/",
    "transaction_history_users",
    tags=["Transactions"],
)
register_endpt(
    TransactionHistoryResource,
    "/transactions/history/<int:transaction_id>",
    "transaction_history",
    tags=["Transactions"],
)
register_endpt(
    TransactionUndoResource,
    "/transactions/history/<int:transaction_id>/undo",
    "transaction_undo",
    tags=["Transactions"],
)
register_endpt(
    ObjectHistoryResource,
    "/transactions/history/objects/<string:obj_class>/<string:obj_handle>",
    "object_history",
    tags=["Transactions"],
)
# Token
register_endpt(TokenResource, "/token/", "token", tags=["Token"])
register_endpt(TokenRefreshResource, "/token/refresh/", "token_refresh", tags=["Token"])
register_endpt(TokenSyncResource, "/token/sync/", "token_sync", tags=["Token"])
register_endpt(
    TokenCreateOwnerResource,
    "/token/create_owner/",
    "token_create_owner",
    tags=["Token"],
)
# OIDC
register_endpt(OIDCLoginResource, "/oidc/login/", "oidcloginresource", tags=["OIDC"])
register_endpt(
    OIDCCallbackResource, "/oidc/callback/", "oidccallbackresource", tags=["OIDC"]
)
register_endpt(
    OIDCCallbackResource,
    "/oidc/callback/<string:provider_id>",
    "oidccallbackresource_provider",
    tags=["OIDC"],
)
register_endpt(OIDCConfigResource, "/oidc/config/", "oidcconfigresource", tags=["OIDC"])
register_endpt(
    OIDCTokenExchangeResource,
    "/oidc/tokens/",
    "oidctokenexchangeresource",
    tags=["OIDC"],
)
register_endpt(OIDCLogoutResource, "/oidc/logout/", "oidclogoutresource", tags=["OIDC"])
register_endpt(OIDCLinkResource, "/oidc/link/", "oidclinkresource", tags=["OIDC"])
register_endpt(
    OIDCLinkCompleteResource,
    "/oidc/link/complete/",
    "oidclinkcompleteresource",
    tags=["OIDC"],
)
# People
register_endpt(
    PersonTimelineResource,
    "/people/<string:handle>/timeline",
    "person-timeline",
    tags=["Timeline"],
)
register_endpt(
    PersonResource,
    "/people/<string:handle>",
    "person",
    tags=["People"],
    request_body=object_request_body("Person"),
    object_name="Person",
)
register_endpt(
    PersonDnaMatchesResource,
    "/people/<string:handle>/dna/matches",
    "person-dna-matches",
    tags=["DNA"],
)
register_endpt(
    PersonYDnaResource, "/people/<string:handle>/ydna", "person-ydna", tags=["DNA"]
)
register_endpt(
    PeopleResource,
    "/people/",
    "people",
    tags=["People"],
    request_body=object_request_body("Person"),
    object_name="Person",
)
register_endpt(PersonQueryResource, "/people/query/", "people-query", tags=["People"])
register_endpt(
    MergePersonResource,
    "/people/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-person",
    tags=["People"],
)
# Families
register_endpt(
    FamilyTimelineResource,
    "/families/<string:handle>/timeline",
    "family-timeline",
    tags=["Timeline"],
)
register_endpt(
    FamilyResource,
    "/families/<string:handle>",
    "family",
    tags=["Families"],
    request_body=object_request_body("Family"),
    object_name="Family",
)
register_endpt(
    FamiliesResource,
    "/families/",
    "families",
    tags=["Families"],
    request_body=object_request_body("Family"),
    object_name="Family",
)
register_endpt(
    FamilyQueryResource, "/families/query/", "families-query", tags=["Families"]
)
register_endpt(
    MergeFamilyResource,
    "/families/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-family",
    tags=["Families"],
)
# Events
register_endpt(
    EventSpanResource,
    "/events/<string:handle1>/span/<string:handle2>",
    "event-span",
    tags=["Events"],
)
register_endpt(
    EventResource,
    "/events/<string:handle>",
    "event",
    tags=["Events"],
    request_body=object_request_body("Event"),
    object_name="Event",
)
register_endpt(
    EventsResource,
    "/events/",
    "events",
    tags=["Events"],
    request_body=object_request_body("Event"),
    object_name="Event",
)
register_endpt(EventQueryResource, "/events/query/", "events-query", tags=["Events"])
register_endpt(
    MergeEventResource,
    "/events/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-event",
    tags=["Events"],
)
# Timelines
register_endpt(
    TimelinePeopleResource, "/timelines/people/", "timeline-people", tags=["Timeline"]
)
register_endpt(
    TimelineFamiliesResource,
    "/timelines/families/",
    "timeline-families",
    tags=["Timeline"],
)
# Places
register_endpt(
    PlaceResource,
    "/places/<string:handle>",
    "place",
    tags=["Places"],
    request_body=object_request_body("Place"),
    object_name="Place",
)
register_endpt(
    PlacesResource,
    "/places/",
    "places",
    tags=["Places"],
    request_body=object_request_body("Place"),
    object_name="Place",
)
register_endpt(PlaceQueryResource, "/places/query/", "places-query", tags=["Places"])
register_endpt(
    PlaceCoordinatesResource,
    "/places/coordinates/",
    "places-coordinates",
    tags=["Places"],
)
register_endpt(
    MergePlaceResource,
    "/places/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-place",
    tags=["Places"],
)
# Citations
register_endpt(
    CitationResource,
    "/citations/<string:handle>",
    "citation",
    tags=["Citations"],
    request_body=object_request_body("Citation"),
    object_name="Citation",
)
register_endpt(
    CitationsResource,
    "/citations/",
    "citations",
    tags=["Citations"],
    request_body=object_request_body("Citation"),
    object_name="Citation",
)
register_endpt(
    CitationQueryResource, "/citations/query/", "citations-query", tags=["Citations"]
)
register_endpt(
    MergeCitationResource,
    "/citations/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-citation",
    tags=["Citations"],
)
# Sources
register_endpt(
    SourceResource,
    "/sources/<string:handle>",
    "source",
    tags=["Sources"],
    request_body=object_request_body("Source"),
    object_name="Source",
)
register_endpt(
    SourcesResource,
    "/sources/",
    "sources",
    tags=["Sources"],
    request_body=object_request_body("Source"),
    object_name="Source",
)
register_endpt(
    SourceQueryResource, "/sources/query/", "sources-query", tags=["Sources"]
)
register_endpt(
    MergeSourceResource,
    "/sources/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-source",
    tags=["Sources"],
)
# Repositories
register_endpt(
    RepositoryResource,
    "/repositories/<string:handle>",
    "repository",
    tags=["Repositories"],
    request_body=object_request_body("Repository"),
    object_name="Repository",
)
register_endpt(
    RepositoriesResource,
    "/repositories/",
    "repositories",
    tags=["Repositories"],
    request_body=object_request_body("Repository"),
    object_name="Repository",
)
register_endpt(
    RepositoryQueryResource,
    "/repositories/query/",
    "repositories-query",
    tags=["Repositories"],
)
register_endpt(
    MergeRepositoryResource,
    "/repositories/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-repository",
    tags=["Repositories"],
)
# Media
register_endpt(
    MediaObjectResource,
    "/media/<string:handle>",
    "media_object",
    tags=["Media"],
    request_body=object_request_body("Media"),
    object_name="Media",
)
# MediaObjectsResource's POST takes a raw file upload (multipart), not JSON,
# so it gets no request_body doc here.
register_endpt(
    MediaObjectsResource,
    "/media/",
    "media_objects",
    tags=["Media"],
    object_name="Media",
)
register_endpt(MediaQueryResource, "/media/query/", "media-query", tags=["Media"])
register_endpt(
    MergeMediaResource,
    "/media/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-media",
    tags=["Media"],
)
# Notes
register_endpt(
    NoteResource,
    "/notes/<string:handle>",
    "note",
    tags=["Notes"],
    request_body=object_request_body("Note"),
    object_name="Note",
)
register_endpt(
    NotesResource,
    "/notes/",
    "notes",
    tags=["Notes"],
    request_body=object_request_body("Note"),
    object_name="Note",
)
register_endpt(NoteQueryResource, "/notes/query/", "notes-query", tags=["Notes"])
register_endpt(
    MergeNoteResource,
    "/notes/<string:phoenix_handle>/merge/<string:titanic_handle>",
    "merge-note",
    tags=["Notes"],
)
# Tags
register_endpt(
    TagResource,
    "/tags/<string:handle>",
    "tag",
    tags=["Tags"],
    request_body=object_request_body("Tag"),
    object_name="Tag",
)
register_endpt(
    TagsResource,
    "/tags/",
    "tags",
    tags=["Tags"],
    request_body=object_request_body("Tag"),
    object_name="Tag",
)
register_endpt(TagQueryResource, "/tags/query/", "tags-query", tags=["Tags"])
# Trees
register_endpt(TreeResource, "/trees/<string:tree_id>", "tree", tags=["Trees"])
register_endpt(TreesResource, "/trees/", "trees", tags=["Trees"])
register_endpt(
    DisableTreeResource,
    "/trees/<string:tree_id>/disable",
    "disable_tree",
    tags=["Trees"],
)
register_endpt(
    EnableTreeResource, "/trees/<string:tree_id>/enable", "enable_tree", tags=["Trees"]
)
register_endpt(
    CheckTreeResource, "/trees/<string:tree_id>/repair", "repair_tree", tags=["Trees"]
)
register_endpt(
    UpgradeTreeSchemaResource,
    "/trees/<string:tree_id>/migrate",
    "migrate_tree",
    tags=["Trees"],
)
register_endpt(
    TreeConfigResource,
    "/trees/<string:tree_id>/config",
    "tree_config",
    tags=["Trees"],
)
# Types
register_endpt(
    CustomTypeResource, "/types/custom/<string:datatype>", "custom-type", tags=["Types"]
)
register_endpt(CustomTypesResource, "/types/custom/", "custom-types", tags=["Types"])
register_endpt(
    DefaultTypeMapResource,
    "/types/default/<string:datatype>/map",
    "default-type-map",
    tags=["Types"],
)
register_endpt(
    DefaultTypeResource,
    "/types/default/<string:datatype>",
    "default-type",
    tags=["Types"],
)
register_endpt(DefaultTypesResource, "/types/default/", "default-types", tags=["Types"])
register_endpt(TypesResource, "/types/", "types", tags=["Types"])
# Name Formats
register_endpt(
    NameFormatsResource, "/name-formats/", "name-formats", tags=["Name Formats"]
)
# Name Groups
register_endpt(
    NameGroupsResource,
    "/name-groups/<string:surname>/<string:group>",
    "set-name-group",
    tags=["Name Groups"],
)
register_endpt(
    NameGroupsResource,
    "/name-groups/<string:surname>",
    "get-name-group",
    tags=["Name Groups"],
)
register_endpt(NameGroupsResource, "/name-groups/", "name-groups", tags=["Name Groups"])
# Bookmarks
register_endpt(
    BookmarkResource, "/bookmarks/<string:namespace>", "bookmark", tags=["Bookmarks"]
)
register_endpt(BookmarksResource, "/bookmarks/", "bookmarks", tags=["Bookmarks"])
register_endpt(
    BookmarkEditResource,
    "/bookmarks/<string:namespace>/<string:handle>",
    "bookmark_edit",
    tags=["Bookmarks"],
)
# Filters
register_endpt(
    FilterResource,
    "/filters/<string:namespace>/<string:name>",
    "filter",
    tags=["Filters"],
)
register_endpt(
    FiltersResource,
    "/filters/<string:namespace>",
    "filters-namespace",
    tags=["Filters"],
)
register_endpt(FiltersResources, "/filters/", "filters", tags=["Filters"])
# Translations
register_endpt(
    TranslationResource,
    "/translations/<string:language>",
    "translation",
    tags=["Translations"],
)
register_endpt(
    TranslationsResource, "/translations/", "translations", tags=["Translations"]
)
# Parsers
register_endpt(
    DnaMatchParserResource, "/parsers/dna-match", "dna-match-parser", tags=["DNA"]
)
# Relations
register_endpt(
    RelationResource,
    "/relations/<string:handle1>/<string:handle2>",
    "relation",
    tags=["Relations"],
)
register_endpt(
    RelationsResource,
    "/relations/<string:handle1>/<string:handle2>/all",
    "relations",
    tags=["Relations"],
)
register_endpt(
    RelationPathsResource,
    "/relations/<string:handle1>/<string:handle2>/paths",
    "relation-paths",
    tags=["Relations"],
)
# Living
register_endpt(
    LivingDatesResource,
    "/living/<string:handle>/dates",
    "living-dates",
    tags=["Living"],
)
register_endpt(LivingResource, "/living/<string:handle>", "living", tags=["Living"])
# Reports
register_endpt(
    ReportFileResource,
    "/reports/<string:report_id>/file",
    "report-file",
    tags=["Reports"],
)
register_endpt(
    ReportResource, "/reports/<string:report_id>", "report", tags=["Reports"]
)
register_endpt(ReportsResource, "/reports/", "reports", tags=["Reports"])
register_endpt(
    ReportFileResultResource,
    "/reports/<string:report_id>/file/processed/<string:filename>",
    "report-file-result",
    tags=["Reports"],
)
# Facts
register_endpt(FactsResource, "/facts/", "facts", tags=["Facts"])
# Exporters
register_endpt(
    ExporterFileResource,
    "/exporters/<string:extension>/file",
    "exporter-file",
    tags=["Exporters"],
)
register_endpt(
    ExporterFileResultResource,
    "/exporters/<string:extension>/file/processed/<string:filename>",
    "exporter-file-result",
    tags=["Exporters"],
)
register_endpt(
    ExporterResource, "/exporters/<string:extension>", "exporter", tags=["Exporters"]
)
register_endpt(ExportersResource, "/exporters/", "exporters", tags=["Exporters"])
# Importers
register_endpt(
    ImporterFileResource,
    "/importers/<string:extension>/file",
    "importer-file",
    tags=["Importers"],
)
register_endpt(
    RestoreFileResource,
    "/importers/<string:extension>/file/restore",
    "restore-file",
    tags=["Importers"],
)
register_endpt(
    ImporterResource, "/importers/<string:extension>", "importer", tags=["Importers"]
)
register_endpt(ImportersResource, "/importers/", "importers", tags=["Importers"])
# Backups
register_endpt(BackupsResource, "/backups/", "backups", tags=["Backups"])
register_endpt(
    BackupUploadRestoreResource,
    "/backups/restore",
    "backup-upload-restore",
    tags=["Backups"],
)
register_endpt(
    BackupResource, "/backups/<string:backup_id>", "backup", tags=["Backups"]
)
register_endpt(
    BackupRestoreResource,
    "/backups/<string:backup_id>/restore",
    "backup-restore",
    tags=["Backups"],
)
# Holidays
register_endpt(
    HolidayResource,
    "/holidays/<string:country>/<int:year>/<int:month>/<int:day>",
    "holiday",
    tags=["Holidays"],
)
register_endpt(HolidaysResource, "/holidays/", "holidays", tags=["Holidays"])
# Metadata
register_endpt(MetadataResource, "/metadata/", "metadata", tags=["Metadata"])
register_endpt(
    DateFormatsResource, "/date-formats/", "date_formats", tags=["Date Formats"]
)
register_endpt(
    MetadataResearcherResource,
    "/metadata/researcher/",
    "metadata_researcher",
    tags=["Metadata"],
)
register_endpt(
    MetadataServerResource,
    "/metadata/server/",
    "metadata_server",
    tags=["Metadata"],
)
# Anniversaries
register_endpt(
    AnniversariesIcsResource,
    "/anniversaries.ics",
    "anniversaries_ics",
    tags=["Anniversaries"],
)
# User
register_endpt(UsersResource, "/users/", "users", tags=["Users"])
register_endpt(UserResource, "/users/<string:user_name>/", "user", tags=["Users"])
register_endpt(
    UserPushSubscriptionsResource,
    "/users/-/push-subscriptions/",
    "user-push-subscriptions",
    tags=["Users"],
)
register_endpt(
    UserAccessTokenResource,
    "/users/-/access-tokens/<string:scope>/",
    "user_access_token",
    tags=["Users"],
)
register_endpt(
    UserAccessTokenListResource,
    "/users/-/access-tokens/<string:scope>/tokens/",
    "user_access_token_list",
    tags=["Users"],
)
register_endpt(
    UserAccessTokenItemResource,
    "/users/-/access-tokens/<string:scope>/tokens/<int:token_id>/",
    "user_access_token_item",
    tags=["Users"],
)
register_endpt(
    UserMergeResource,
    "/users/<string:user_name>/merge/",
    "user_merge",
    tags=["Users"],
)
register_endpt(
    UserRegisterResource,
    "/users/<string:user_name>/register/",
    "register",
    tags=["Users"],
)
register_endpt(
    RegistrationConfigResource,
    "/register/config/",
    "register_config",
    tags=["Users"],
)
register_endpt(
    UserCreateOwnerResource,
    "/users/<string:user_name>/create_owner/",
    "user_create_owner",
    tags=["Users"],
)
register_endpt(
    UserConfirmEmailResource, "/users/-/email/confirm/", "confirm_email", tags=["Users"]
)
register_endpt(
    UserChangePasswordResource,
    "/users/<string:user_name>/password/change",
    "change_password",
    tags=["Users"],
)
register_endpt(
    UserResetPasswordResource,
    "/users/-/password/reset/",
    "reset_password",
    tags=["Users"],
)
register_endpt(
    UserTriggerResetPasswordResource,
    "/users/<string:user_name>/password/reset/trigger/",
    "trigger_reset_password",
    tags=["Users"],
)
register_endpt(
    UserWelcomeResource,
    "/users/<string:user_name>/welcome/",
    "user_welcome",
    tags=["Users"],
)
register_endpt(
    UserOIDCAccountsResource,
    "/users/-/oidc-accounts/",
    "user_oidc_accounts",
    tags=["Users"],
)
register_endpt(
    UserOIDCAccountResource,
    "/users/-/oidc-accounts/<int:account_id>/",
    "user_oidc_account",
    tags=["Users"],
)
# Search
register_endpt(SearchResource, "/search/", "search", tags=["Search"])
register_endpt(SearchIndexResource, "/search/index/", "search_index", tags=["Search"])

# Verify
register_endpt(
    VerifyResource, "/trees/<string:tree_id>/verify", "verify", tags=["Trees"]
)

# Chat
register_endpt(ChatResource, "/chat/", "chat", tags=["Chat"])

# MCP
register_endpt(McpResource, "/mcp", "mcp", tags=["MCP"])
register_endpt(
    McpProposalResource,
    "/mcp/proposals/<string:proposal_id>",
    "mcp_proposal",
    tags=["MCP"],
)

# Config
register_endpt(ConfigsResource, "/config/", "configs", tags=["Config"])
register_endpt(ConfigResource, "/config/<string:key>/", "config", tags=["Config"])

# Tasks
register_endpt(TaskListResource, "/tasks/", "tasks", tags=["Tasks"])
register_endpt(TaskResource, "/tasks/<string:task_id>", "task", tags=["Tasks"])

# Media files
register_endpt(
    MediaFileResource, "/media/<string:handle>/file", "media_file", tags=["Media"]
)

# Face detection
register_endpt(
    MediaFaceDetectionResource,
    "/media/<string:handle>/face_detection",
    "media_face_detection",
    tags=["Media"],
)
# OCR
register_endpt(
    MediaOcrResource, "/media/<string:handle>/ocr", "media_ocr", tags=["Media"]
)

# Media export
register_endpt(MediaArchiveResource, "/media/archive/", "media_archive", tags=["Media"])

# Media export
register_endpt(
    MediaArchiveFileResource,
    "/media/archive/<string:filename>",
    "media_archive_filename",
    tags=["Media"],
)

# Media import
register_endpt(
    MediaUploadZipResource,
    "/media/archive/upload/zip",
    "media_archive_upload_zip",
    tags=["Media"],
)


# Thumbnails
# Shared query params: jwt (auth via URL), checksum (frontend service worker
# cache busting by URL versioning; ignored by the backend).
@api_blueprint.route("/media/<string:handle>/tile/<int:z>/<int:x>/<int:y>")
@api_blueprint.doc(operationId="get_media_tile")
@jwt_required
@use_args(
    {
        "jwt": fields.String(required=False),
        "checksum": fields.String(required=False),
        "max_zoom": fields.Integer(required=False),
    },
    location="query",
)
@tile_cache_decorator
def get_media_map_tile(args, handle: str, z: int, x: int, y: int):
    """Get a map tile for a georeferenced media image."""
    if z > 28:
        abort_with_message(400, "Tile zoom level must be between 0 and 28")
    if x >= 2**z or y >= 2**z:
        abort_with_message(400, "Tile coordinates out of range for zoom level")
    tree = get_tree_from_jwt()
    db_handle = get_db_handle()
    handler = get_media_handler(db_handle, tree=tree).get_file_handler(
        handle, db_handle=db_handle
    )
    response = handler.send_map_tile(z=z, x=x, y=y, max_zoom=args.get("max_zoom"))
    if args.get("checksum"):
        # URL is versioned by media checksum, so it's safe to cache long-term
        response.headers["Cache-Control"] = "max-age=31536000, immutable"
    return response


@api_blueprint.route("/media/<string:handle>/thumbnail/<int:size>")
@api_blueprint.doc(operationId="get_media_thumbnail")
@jwt_required
@use_args(
    {
        "square": fields.Boolean(load_default=False),
        "jwt": fields.String(required=False),
        "checksum": fields.String(required=False),
    },
    location="query",
)
@thumbnail_cache_decorator
def get_thumbnail(args, handle, size):
    """Get a file's thumbnail."""
    tree = get_tree_from_jwt()
    db_handle = get_db_handle()
    handler = get_media_handler(db_handle, tree=tree).get_file_handler(
        handle, db_handle=db_handle
    )
    return handler.send_thumbnail(size=size, square=args["square"])


def _abort_if_invalid_crop(x1: int, y1: int, x2: int, y2: int) -> None:
    """Abort unless the crop region (in percent) lies within the image.

    Pillow pads crops outside the image, so unchecked coordinates could
    allocate an arbitrarily large image.
    """
    if not (0 <= x1 < x2 <= 100 and 0 <= y1 < y2 <= 100):
        abort_with_message(400, "Crop region must lie within 0 and 100 percent")


@api_blueprint.route(
    "/media/<string:handle>/cropped/<int:x1>/<int:y1>/<int:x2>/<int:y2>"
)
@api_blueprint.doc(operationId="get_media_cropped")
@jwt_required
@use_args(
    {
        "square": fields.Boolean(load_default=False),
        "jwt": fields.String(required=False),
        "checksum": fields.String(required=False),
    },
    location="query",
)
@thumbnail_cache_decorator
def get_cropped(args, handle: str, x1: int, y1: int, x2: int, y2: int):
    """Get the thumbnail of a cropped file."""
    _abort_if_invalid_crop(x1, y1, x2, y2)
    tree = get_tree_from_jwt()
    db_handle = get_db_handle()
    handler = get_media_handler(db_handle, tree=tree).get_file_handler(
        handle, db_handle=db_handle
    )
    return handler.send_cropped(x1=x1, y1=y1, x2=x2, y2=y2, square=args["square"])


@api_blueprint.route(
    "/media/<string:handle>/cropped/<int:x1>/<int:y1>/<int:x2>/<int:y2>/thumbnail/<int:size>"
)
@api_blueprint.doc(operationId="get_media_cropped_thumbnail")
@jwt_required
@use_args(
    {
        "square": fields.Boolean(load_default=False),
        "jwt": fields.String(required=False),
        "checksum": fields.String(required=False),
    },
    location="query",
)
@thumbnail_cache_decorator
def get_thumbnail_cropped(
    args, handle: str, x1: int, y1: int, x2: int, y2: int, size: int
):
    """Get the thumbnail of a cropped file."""
    _abort_if_invalid_crop(x1, y1, x2, y2)
    tree = get_tree_from_jwt()
    db_handle = get_db_handle()
    handler = get_media_handler(db_handle, tree=tree).get_file_handler(
        handle, db_handle=db_handle
    )
    return handler.send_thumbnail_cropped(
        size=size, x1=x1, y1=y1, x2=x2, y2=y2, square=args["square"]
    )
