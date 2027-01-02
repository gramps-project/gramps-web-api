# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2021-2024      David Straub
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

"""Execute tasks."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any, Callable, Dict, List, Optional, Union

import sqlalchemy as sa
from celery import Task, shared_task
from celery.result import AsyncResult
from flask import current_app, jsonify
from gramps.gen.db import DbTxn
from gramps.gen.db.base import DbReadBase
from gramps.gen.errors import HandleError
from gramps.gen.lib.json_utils import object_to_dict
from gramps.gen.merge.diff import diff_items
from werkzeug.exceptions import HTTPException

from gramps_webapi.api.search.indexer import SearchIndexer

from ..auth import TaskTree, get_owner_emails, user_db
from ..const import GRAMPS_OBJECT_PLURAL
from ..i18n import get_translation
from ..undodb import migrate as migrate_undodb
from ..util.task_state import (
    LOCK_BACKUP,
    LOCK_MEDIA_USAGE,
    LOCK_SEARCH_INDEX,
    LOCK_SEARCH_INDEX_INCREMENTAL,
    LOCK_WRITE,
    TaskLocked,
    acquire,
    mark_failed,
    progress_reporter,
    run_tracked,
)
from ..verify_lib import run_verify
from .backup import (
    extract_data,
    find_missing_media,
    read_backup,
    restore_tree_config,
    restore_users,
    write_backup,
)
from .backup_store import get_backup_store
from .check import check_database
from .emails import (
    email_confirm_email,
    email_new_user,
    email_reset_pw,
    email_welcome,
)
from .export import prepare_options, run_export
from .media import (
    MediaHandlerS3,
    delete_expired_local_archives,
    get_local_archive_dir,
    get_media_handler,
    update_usage_media,
)
from .media_importer import MediaImporter
from .report import run_report
from .resources.bulk_edit import edit_objects_by_handle
from .resources.delete import (
    delete_all_objects,
    delete_objects_by_handle,
    remove_deleted_from_search_indices,
)
from .resources.restore import (
    apply_reset_changeset,
    changeset_people_delta,
    compute_reset_changeset,
    load_backup_db,
    summarize_changeset,
)
from .resources.util import (
    abort_with_message,
    dry_run_import,
    run_import,
    transaction_to_json,
)
from .search import get_search_indexer
from .telemetry import send_telemetry
from .util import (
    UserTaskProgress,
    check_quota_people,
    close_db,
    get_config,
    get_db_manager,
    get_db_outside_request,
    get_locale_for_language,
    gramps_object_from_dict,
    send_email,
    update_usage_ai,
    update_usage_people,
    upgrade_gramps_database,
)


def get_task_result_cutoff() -> datetime:
    """Return the earliest ``created_at`` that is still within the Celery result TTL."""
    from celery import current_app as celery_app

    ttl = getattr(celery_app.conf, "result_expires", None)
    if ttl is None:
        ttl = timedelta(seconds=86400)
    elif not isinstance(ttl, timedelta):
        ttl = timedelta(seconds=int(ttl))
    return datetime.now(timezone.utc).replace(tzinfo=None) - ttl


def _purge_expired_task_rows() -> None:
    """Delete task_tree rows older than the Celery result TTL.

    Rows still holding a lock are kept: they are released by the reaper.
    """
    cutoff = get_task_result_cutoff()
    user_db.session.query(TaskTree).filter(
        TaskTree.created_at < cutoff, TaskTree.lock_key.is_(None)
    ).delete(synchronize_session=False)
    user_db.session.commit()


def _acquire(
    task_id: str, task: Task, lock_key: str | None, kwargs: dict
) -> str | None:
    """Record the task, aborting with 409 if its lock is held by another task.

    Returns the ID of the active task a coalesced dispatch was folded into.
    """
    tree = kwargs.get("tree")
    try:
        _purge_expired_task_rows()
        return acquire(task_id, task.name, tree, kwargs.get("user_id"), lock_key)
    except TaskLocked as exc:
        abort_with_message(
            HTTPStatus.CONFLICT,
            "Another task is already running on this tree",
            error_type="task_locked",
            extra={"task": task_reference(AsyncResult(exc.holder_id))},
        )
    except sa.exc.SQLAlchemyError:
        user_db.session.rollback()
        if lock_key is not None:
            # without its row, the lock can't be enforced
            logging.getLogger(__name__).error(
                "Could not acquire lock %s on tree %s", lock_key, tree, exc_info=True
            )
            abort_with_message(
                HTTPStatus.SERVICE_UNAVAILABLE, "Task tracking is unavailable"
            )
        logging.getLogger(__name__).warning(
            "task_tree DB operation failed for task %s; dispatching anyway",
            task_id,
            exc_info=True,
        )
        return None


def run_task(task: Task, **kwargs) -> Union[AsyncResult, Any]:
    """Send a task to the task queue or run immediately if no queue set up.

    A task declared with a ``lock_key`` is exclusive per tree and key (see
    util/task_state.py): a second dispatch aborts with 409 or, for a
    coalescing key, is folded into the active task. The result then refers to
    the active task, or is None when running without a queue. Dry runs don't
    change the tree, so they never lock.
    """
    lock_key = None if kwargs.get("dry_run") else getattr(task, "lock_key", None)
    if not current_app.config["CELERY_CONFIG"]:
        task_id = None
        if lock_key is not None:
            task_id = str(uuid.uuid4())
            if _acquire(task_id, task, lock_key, kwargs) is not None:
                return None
        with current_app.app_context():
            try:
                return run_tracked(task_id, lambda: task(**kwargs))
            except HTTPException:
                # the task aborted with an API error - preserve status & message
                raise
            except Exception as exc:
                abort_with_message(500, str(exc))
    task_id = str(uuid.uuid4())
    holder_id = _acquire(task_id, task, lock_key, kwargs)
    if holder_id is not None:
        return AsyncResult(holder_id)
    try:
        return task.apply_async(kwargs=kwargs, task_id=task_id)
    except Exception as exc:
        try:
            mark_failed(task_id, str(exc))
        except sa.exc.SQLAlchemyError:
            logging.getLogger(__name__).warning(
                "Failed to mark task %s as failed", task_id, exc_info=True
            )
        raise


def task_reference(task: AsyncResult) -> dict[str, str]:
    """Return the location of the task status endpoint and the task ID."""
    return {"href": f"/api/tasks/{task.id}", "id": task.id}


def make_task_response(task: AsyncResult):
    """Make a 202 response with the location of the task status endpoint."""
    payload = {"task": task_reference(task)}
    response = jsonify(payload)
    response.status_code = HTTPStatus.ACCEPTED
    return response


def clip_progress(x: float) -> float:
    """Clip the progress to [0, 1), else return -1."""
    if x < 0 or x >= 1:
        return -1
    return x


@shared_task()
def send_email_reset_password(
    email: str, user_name: str, token: str, locale: Optional[str] = None
):
    """Send an email for password reset."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body, body_html = email_reset_pw(
        base_url=base_url, user_name=user_name, token=token, locale=locale
    )
    subject = _("Reset your Gramps password")
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@shared_task()
def send_email_welcome(
    email: str,
    user_name: str,
    inviter: str,
    token: str,
    days: int,
    locale: Optional[str] = None,
):
    """Send a welcome e-mail to a user created by somebody else."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    app_name = get_config("APP_NAME")
    body, body_html = email_welcome(
        base_url=base_url,
        user_name=user_name,
        inviter=inviter,
        token=token,
        days=days,
        app_name=app_name,
        locale=locale,
    )
    subject = _("Welcome to %s") % app_name
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@shared_task()
def send_email_confirm_email(
    email: str, user_name: str, token: str, locale: Optional[str] = None
):
    """Send an email to confirm an e-mail address."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body, body_html = email_confirm_email(
        base_url=base_url,
        user_name=user_name,
        token=token,
        app_name=get_config("APP_NAME"),
        locale=locale,
    )
    subject = _("Confirm your e-mail address")
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@shared_task()
def send_email_new_user(
    username: str,
    fullname: str,
    email: str,
    tree: str,
    include_admins: bool,
    include_treeless: bool | None = None,
):
    """Send an email to owners to notify of a new registered user.

    `include_treeless` is ignored and only accepted for tasks queued by an
    earlier version: get_owner_emails() decides that by itself now.
    """
    # the owners' languages are unknown, so this e-mail stays in English
    _ = get_translation(None).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body = email_new_user(
        base_url=base_url, username=username, fullname=fullname, email=email
    )
    subject = _("New registered user")
    emails = get_owner_emails(tree=tree, include_admins=include_admins)
    if emails:
        send_email(subject=subject, body=body, to=emails)


def _search_reindex_full(
    tree: str, user_id: str, progress_cb: Optional[Callable] = None
) -> None:
    """Rebuild the search index."""
    indexer = get_search_indexer(tree)
    db = get_db_outside_request(
        tree=tree, view_private=True, readonly=True, user_id=user_id
    )
    try:
        indexer.reindex_full(db, progress_cb=progress_cb)
    finally:
        close_db(db)


def progress_callback_count(title: str = "", message: str = "") -> Callable:
    """Build a progress callback that stores progress in the result backend.

    Throttled to (at most) one report per integer percentage point, the
    same way `__main__.py`'s CLI `progress_callback_count_factory` throttles
    its logging: `pct`/`pct_prev` are derived from `current`/`total` alone,
    with `prev` defaulting to `current - 1` when a caller doesn't pass one.
    That makes the throttle self-contained -- a producer that calls back
    once per object with no `prev` (most of them: check.py, media.py,
    media_importer.py, delete.py, restore.py, and reindex_incremental's own
    per-object loop) still collapses to ~100 progress reports regardless of
    tree size. A producer that *does* pass real `prev` values (reindex_full,
    batched by chunk_size) throttles the same way, just computed from its
    own strides instead of single-object steps.
    """
    report = progress_reporter()

    def callback(current: int, total: int, prev: int | None = None) -> None:
        if total == 0:
            return
        pct = int(100 * current / total)
        if prev is None:
            prev = current - 1
        pct_prev = int(100 * prev / total)
        if current != 0 and pct == pct_prev:
            return
        report(
            {
                "current": current,
                "total": total,
                "progress": clip_progress(current / total),
                "title": title,
                "message": message,
            }
        )

    return callback


def set_progress_title(title: str = "", message: str = "") -> None:
    """Set a title/message indicating progress."""
    progress_reporter()({"title": title, "message": message})


@shared_task(bind=True, lock_key=LOCK_SEARCH_INDEX)
def search_reindex_full(self, tree: str, user_id: str, semantic: bool = False) -> None:
    """Rebuild the full-text search index.

    The ``semantic`` parameter is ignored; it is accepted so that jobs
    enqueued before semantic search was removed still run.
    """
    return _search_reindex_full(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating search index..."),
    )


def _search_reindex_incremental(
    tree: str, user_id: str, progress_cb: Optional[Callable] = None
) -> None:
    """Run an incremental reindex of the search index."""
    indexer = get_search_indexer(tree)
    db = get_db_outside_request(
        tree=tree, view_private=True, readonly=True, user_id=user_id
    )
    try:
        indexer.reindex_incremental(db, progress_cb=progress_cb)
    finally:
        close_db(db)


@shared_task(bind=True, lock_key=LOCK_SEARCH_INDEX_INCREMENTAL)
def search_reindex_incremental(
    self, tree: str, user_id: str, semantic: bool = False
) -> None:
    """Run an incremental reindex of the full-text search index.

    The ``semantic`` parameter is ignored; it is accepted so that jobs
    enqueued before semantic search was removed still run.
    """
    return _search_reindex_incremental(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating search index..."),
    )


def queue_search_index_build(tree: str, user_id: str) -> bool:
    """Start building a tree's search index if it isn't built yet.

    That is the case after an upgrade that changed the index, or for a tree
    that was never indexed. Returns whether the index is being built.

    Without a task queue, nothing is started: building in the request would
    block it for minutes on a large tree. The frontend then asks an admin to
    build the index instead. A failure to start is logged, not raised, so
    that it doesn't break the request that triggered it.
    """
    if get_search_indexer(tree).is_built():
        return False
    if not current_app.config["CELERY_CONFIG"]:
        return False
    try:
        run_task(search_reindex_full, tree=tree, user_id=user_id)
    except HTTPException as exc:
        if exc.code != HTTPStatus.CONFLICT:
            logging.getLogger(__name__).warning(
                "Could not start building the search index: %s", exc
            )
            return False
        # 409: a task holding the search index lock, i.e. this build, runs
    except Exception:  # pylint: disable=broad-except
        logging.getLogger(__name__).warning(
            "Could not start building the search index", exc_info=True
        )
        return False
    return True


def update_search_indices_after_import(tree: str, user_id: str) -> list[dict[str, str]]:
    """Bring the search indices up to date after an import or restore.

    With a task queue, the reindex runs as separate tasks so that the import
    result is available as soon as the data is committed and a failing reindex
    cannot make the import look failed. Returns references to those tasks;
    without a task queue, the reindex runs inline and nothing is returned.
    """
    result = run_task(search_reindex_incremental, tree=tree, user_id=user_id)
    if isinstance(result, AsyncResult):
        return [task_reference(result)]
    return []


@shared_task(bind=True, lock_key=LOCK_WRITE)
def import_file(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    delete: bool = True,
    dry_run: bool = False,
):
    """Import a file."""
    try:
        dry_run_result = dry_run_import(
            file_name=file_name,
            extension=extension,
            progress_cb=progress_callback_count(title="Reading file..."),
        )
        if dry_run_result is None:
            raise ValueError(f"Failed importing {extension} file")
        # the dry run's own messages are only reported for a dry run; for a real
        # import they are replaced below by the ones the actual import emitted
        object_counts = {k: v for k, v in dry_run_result.items() if k != "messages"}
        if dry_run:
            return dry_run_result
        check_quota_people(to_add=object_counts["people"], tree=tree, user_id=user_id)
        db_handle = get_db_outside_request(
            tree=tree, view_private=True, readonly=False, user_id=user_id
        )
        try:
            messages = run_import(
                db_handle=db_handle,
                file_name=file_name,
                extension=extension.lower(),
                delete=delete,
                task=self,
                progress_cb=progress_callback_count(title="Importing..."),
            )
        finally:
            close_db(db_handle)
    finally:
        # a rejected file (malformed, over quota) never reaches the import
        # that would otherwise delete it
        if delete and os.path.isfile(file_name):
            try:
                os.remove(file_name)
            except OSError as e:
                logging.getLogger(__name__).warning(
                    "Failed to delete temporary file %s: %s", file_name, e
                )
    update_usage_people(tree=tree, user_id=user_id)
    # imported media objects can refer to files already on disk
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**object_counts, "messages": messages, "index_tasks": index_tasks}


@shared_task(bind=True, lock_key=LOCK_WRITE)
def restore_backup(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    dry_run: bool = False,
):
    """Reset a tree to the state of an uploaded backup file.

    Computes the delta between the live tree and the backup (add/update/delete)
    and, unless ``dry_run`` is set, applies it in a single transaction. Returns a
    per-object-type summary of the changeset in both cases.
    """
    try:
        summary, _ = _reset_tree(
            tree=tree,
            user_id=user_id,
            file_name=file_name,
            extension=extension,
            dry_run=dry_run,
        )
    finally:
        try:
            os.remove(file_name)
        except OSError:
            pass
    if dry_run:
        return summary
    update_usage_people(tree=tree, user_id=user_id)
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**summary, "index_tasks": index_tasks}


def _reset_tree(
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    dry_run: bool,
    check_media: bool = False,
) -> tuple[dict[str, dict[str, int]], list[str] | None]:
    """Reset a tree to the state of a backup file, see `restore_backup`.

    Returns the changeset summary and, with `check_media`, the Gramps IDs of
    the backup's media objects whose files don't exist.
    """
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=dry_run, user_id=user_id
    )
    missing_media = None
    try:
        set_progress_title(title="Computing differences...")
        backup_db = load_backup_db(file_name=file_name, extension=extension.lower())
        try:
            changeset = compute_reset_changeset(db_handle, backup_db)
            if check_media:
                missing_media = find_missing_media(
                    get_media_handler(db_handle, tree=tree), backup_db
                )
        finally:
            backup_db.close()
        summary = summarize_changeset(db_handle, changeset)
        if not dry_run:
            check_quota_people(
                to_add=max(0, changeset_people_delta(changeset)),
                tree=tree,
                user_id=user_id,
            )
            apply_reset_changeset(
                db_handle,
                changeset,
                progress_cb=progress_callback_count(title="Restoring from backup..."),
            )
    finally:
        close_db(db_handle)
    return summary, missing_media


@shared_task(bind=True, lock_key=LOCK_BACKUP)
def create_backup(self, tree: str, user_id: str) -> dict[str, Any]:
    """Create a stored backup archive of a tree and prune the oldest ones."""
    store = get_backup_store()
    backup_id, file_path = store.new_path(tree)
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=True, user_id=user_id
    )
    try:
        manifest = write_backup(
            db_handle,
            tree=tree,
            tree_name=get_db_manager(tree).name,
            file_path=file_path,
            user=UserTaskProgress(task=self),
        )
    except HandleError:
        abort_with_message(
            422,
            "The family tree contains a reference to a record that does "
            "not exist, so it cannot be backed up. Running the check & "
            "repair tool on the tree should fix this.",
        )
    finally:
        close_db(db_handle)
    store.prune(tree, keep=current_app.config["BACKUP_KEEP"], keep_id=backup_id)
    return {
        "id": backup_id,
        "size": os.path.getsize(file_path),
        "restorable": True,
        "manifest": manifest,
    }


@shared_task(bind=True, lock_key=LOCK_WRITE)
def restore_backup_archive(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    data: bool,
    tree_settings: bool,
    users: bool,
    dry_run: bool = False,
):
    """Restore the selected parts of a tree from a backup archive.

    The archive, an upload or a copy of a stored backup, must have been
    validated with `read_backup` before, and is deleted afterwards. The Gramps
    data is restored first, so that a failure there leaves the tree settings
    and users untouched.
    """
    result: dict[str, Any] = {}
    try:
        backup = read_backup(file_name, verify=False)
        result["manifest"] = backup.manifest
        if data:
            with tempfile.TemporaryDirectory(prefix="gramps-restore-") as directory:
                summary, missing_media = _reset_tree(
                    tree=tree,
                    user_id=user_id,
                    file_name=extract_data(file_name, directory),
                    extension="gramps",
                    dry_run=dry_run,
                    check_media=True,
                )
            result["data"] = summary
            result["missing_media"] = missing_media
            if not dry_run:
                # right away, so that the data is consistent with its usage and
                # search indices even if restoring another part fails
                update_usage_people(tree=tree, user_id=user_id)
                run_task(update_media_usage_task, tree=tree, user_id=user_id)
                result["index_tasks"] = update_search_indices_after_import(
                    tree=tree, user_id=user_id
                )
        if tree_settings:
            result["tree_settings"] = restore_tree_config(
                tree, backup.tree_config, dry_run=dry_run
            )
        if users:
            result["users"] = restore_users(tree, backup.users, dry_run=dry_run)
    finally:
        try:
            os.remove(file_name)
        except OSError:
            pass
    return result


@shared_task(bind=True)
def export_db(
    self, tree: str, user_id: str, extension: str, options: Dict, view_private: bool
) -> dict[str, str | list[str]]:
    """Export a database."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=view_private, readonly=True, user_id=user_id
    )
    try:
        prepared_options = prepare_options(db_handle, options)
        file_name, file_type, messages = run_export(
            db_handle,
            extension,
            prepared_options,
            task=self,
            progress=progress_callback_count(title="Exporting..."),
        )
    finally:
        close_db(db_handle)

    extension = file_type.lstrip(".")
    return {
        "file_name": file_name,
        "file_type": file_type,
        "url": f"/api/exporters/{extension}/file/processed/{file_name}",
        "messages": messages,
    }


@shared_task()
def generate_report(
    tree: str,
    user_id: str,
    report_id: str,
    options: Dict,
    view_private: bool,
    locale: Optional[str] = None,
) -> Dict[str, str]:
    """Generate a Gramps report."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=view_private, readonly=True, user_id=user_id
    )
    try:
        file_name, file_type = run_report(
            db_handle=db_handle,
            report_id=report_id,
            report_options=options,
            language=locale,
        )
    finally:
        close_db(db_handle)

    return {
        "file_name": file_name,
        "file_type": file_type,
        "url": f"/api/reports/{report_id}/file/processed/{file_name}",
    }


@shared_task(bind=True)
def export_media(
    self, tree: str, user_id: str, view_private: bool, file_name: str | None = None
) -> Dict[str, Union[str, int]]:
    """Export media files to an archive named `file_name`.

    The archive is built under a temporary name, so that concurrent exports of
    the same archive never expose a partial file.
    """
    if file_name is None:
        # queued before archives were named after their contents
        file_name = f"{uuid.uuid4()}.zip"
    db_handle = get_db_outside_request(
        tree=tree, view_private=view_private, readonly=True, user_id=user_id
    )
    try:
        media_handler = get_media_handler(db_handle, tree=tree)
        retention = current_app.config["EXPORT_RETENTION_SECONDS"]
        # with S3 too, so that archives left by an interrupted upload expire
        delete_expired_local_archives(retention)
        archive_dir = get_local_archive_dir(tree)
        os.makedirs(archive_dir, exist_ok=True)
        # expires like an archive if left behind, but can't be downloaded
        partial_filename = os.path.join(archive_dir, f"tmp-{uuid.uuid4()}.zip")
        try:
            media_handler.create_file_archive(
                db_handle=db_handle,
                zip_filename=partial_filename,
                include_private=view_private,
                progress_cb=progress_callback_count(),
            )
        except BaseException:
            if os.path.exists(partial_filename):
                os.remove(partial_filename)
            raise
    finally:
        close_db(db_handle)

    try:
        file_size = os.path.getsize(partial_filename)
        if isinstance(media_handler, MediaHandlerS3):
            # serve the archive from object storage rather than through the API
            media_handler.upload_file_archive(
                partial_filename, tree=tree, retention=retention, file_name=file_name
            )
        else:
            os.replace(partial_filename, os.path.join(archive_dir, file_name))
    finally:
        if os.path.exists(partial_filename):
            os.remove(partial_filename)
    return {
        "file_name": file_name,
        "url": f"/api/media/archive/{file_name}",
        "file_size": file_size,
    }


@shared_task(bind=True, lock_key=LOCK_WRITE)
def import_media_archive(
    self, tree: str, user_id: str, file_name: str, delete: bool = True
):
    """Import a media archive."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        importer = MediaImporter(
            tree=tree,
            user_id=user_id,
            db_handle=db_handle,
            file_name=file_name,
            delete=delete,
        )
        result = importer(progress_cb=progress_callback_count())
    finally:
        close_db(db_handle)
    # media paths are indexed, and matching files by name can change them
    index_tasks: list[dict[str, str]] = []
    if importer.paths_changed:
        index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**result, "index_tasks": index_tasks}


@shared_task()
def media_ocr(
    tree: str,
    user_id: str,
    handle: str,
    view_private: bool,
    lang: str,
    output_format: str = "string",
):
    """Perform text recognition (OCR) on a media object."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=view_private, readonly=True, user_id=user_id
    )
    try:
        handler = get_media_handler(db_handle, tree).get_file_handler(
            handle, db_handle=db_handle
        )
        return handler.get_ocr(lang=lang, output_format=output_format)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def check_repair_database(self, tree: str, user_id: str):
    """Check and repair a Gramps database (tree)"""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        return check_database(db_handle, progress_cb=progress_callback_count())
    finally:
        close_db(db_handle)


@shared_task()
def verify_database(
    tree: str,
    user_id: str,
    options: Optional[Dict] = None,
    locale: Optional[str] = None,
):
    """Run genealogical data verification checks against a database."""
    translate = None
    if locale:
        gramps_locale = get_locale_for_language(locale, default=True)
        assert gramps_locale is not None
        translate = gramps_locale.translation.sgettext
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=True, user_id=user_id
    )
    try:
        return run_verify(db_handle, options, translate=translate)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def upgrade_database_schema(self, tree: str, user_id: str):
    """Upgrade the schema of the Gramps database and the associated undo database."""
    set_progress_title(title="Upgrading Gramps database schema...")
    upgrade_gramps_database(tree=tree, user_id=user_id, task=self)
    set_progress_title(title="Upgrading undo database schema...")
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        migrate_undodb(db_handle.undodb)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def delete_objects(
    self, tree: str, user_id: str, namespaces: Optional[List[str]] = None
):
    """Delete all objects of a given type."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        delete_all_objects(
            db_handle=db_handle,
            namespaces=namespaces,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)

    update_usage_people(tree=tree, user_id=user_id)
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    _search_reindex_incremental(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating full-text search index..."),
    )


@shared_task(bind=True, lock_key=LOCK_WRITE)
def delete_objects_by_handle_task(
    self, tree: str, user_id: str, namespace: str, handles: List[str]
) -> list[dict]:
    """Delete specific objects of one type by handle, updating usage and search indices."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        trans_dict = delete_objects_by_handle(
            db_handle=db_handle,
            namespace=namespace,
            handles=handles,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)
    if namespace == GRAMPS_OBJECT_PLURAL["Person"]:
        update_usage_people(tree=tree, user_id=user_id)
    elif namespace == GRAMPS_OBJECT_PLURAL["Media"]:
        run_task(update_media_usage_task, tree=tree, user_id=user_id)
    trans_dict_to_reindex = remove_deleted_from_search_indices(tree, trans_dict)
    if trans_dict_to_reindex:
        update_search_indices_from_transaction(
            trans_dict=trans_dict_to_reindex, tree=tree, user_id=user_id
        )
    return trans_dict


@shared_task(bind=True, lock_key=LOCK_WRITE)
def edit_objects_by_handle_task(
    self,
    tree: str,
    user_id: str,
    namespace: str,
    handles: List[str],
    operations: List[dict],
) -> list[dict]:
    """Edit specific objects of one type by handle, updating search indices."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        trans_dict = edit_objects_by_handle(
            db_handle=db_handle,
            namespace=namespace,
            handles=handles,
            operations=operations,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)
    if trans_dict:
        update_search_indices_from_transaction(
            trans_dict=trans_dict, tree=tree, user_id=user_id
        )
    return trans_dict


@shared_task(bind=True)
def process_transactions(
    self,
    tree: str,
    user_id: str,
    payload: list[dict],
    force: bool,
    message: str = "Raw transaction",
):
    """Process a set of database transactions, updating search indices as needed."""
    try:
        trans_dict = apply_transactions(
            tree=tree, user_id=user_id, payload=payload, force=force, message=message
        )
    except ValueError as exc:
        # a rejected transaction is the client's error, as in the synchronous
        # endpoint; aborting makes the task report it as a 400 rejection
        abort_with_message(400, str(exc))
    update_search_indices_from_transaction(
        trans_dict=trans_dict, tree=tree, user_id=user_id
    )
    return trans_dict


def apply_transactions(
    tree: str,
    user_id: str,
    payload: list[dict],
    force: bool,
    message: str = "Raw transaction",
) -> list[dict]:
    """Apply a set of database transactions without updating search indices."""
    num_people_deleted = sum(
        item["type"] == "delete" and item["_class"] == "Person" for item in payload
    )
    num_people_added = sum(
        item["type"] == "add" and item["_class"] == "Person" for item in payload
    )
    num_people_new = num_people_added - num_people_deleted
    # adding, deleting or re-pointing a media object changes the media usage
    media_changed = any(item.get("_class") == "Media" for item in payload)
    check_quota_people(to_add=num_people_new, tree=tree, user_id=user_id)
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=False, user_id=user_id
    )
    try:
        with DbTxn(message, db_handle) as trans:
            for item in payload:
                try:
                    class_name = item["_class"]
                    trans_type = item["type"]
                    handle = item["handle"]
                    old_data = item["old"]
                    if not force and not old_unchanged(
                        db_handle, class_name, handle, old_data
                    ):
                        if num_people_added or num_people_deleted:
                            update_usage_people(tree=tree, user_id=user_id)
                        raise ValueError("Object has changed")
                    new_data = item["new"]
                    if new_data:
                        new_obj = gramps_object_from_dict(new_data)
                    if trans_type == "delete":
                        handle_delete(trans, class_name, handle)
                        if (
                            class_name == "Person"
                            and handle == db_handle.get_default_handle()
                        ):
                            db_handle.set_default_person_handle(None)
                    elif trans_type == "add":
                        handle_add(trans, class_name, new_obj)
                    elif trans_type == "update":
                        handle_commit(trans, class_name, new_obj)
                    else:
                        if num_people_added or num_people_deleted:
                            update_usage_people(tree=tree, user_id=user_id)
                        raise ValueError("Unexpected transaction type")
                except (KeyError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
                    if num_people_added or num_people_deleted:
                        update_usage_people(tree=tree, user_id=user_id)
                    raise ValueError("Error while processing transaction")
            trans_dict = transaction_to_json(trans)
    finally:
        # close the *writeable* db handle regardless of errors
        close_db(db_handle)
    if num_people_new:
        update_usage_people(tree=tree, user_id=user_id)
    if media_changed:
        run_task(update_media_usage_task, tree=tree, user_id=user_id)
    return trans_dict


def handle_delete(trans: DbTxn, class_name: str, handle: str) -> None:
    """Handle a delete action."""
    del_func = trans.db.method("remove_%s", class_name)
    del_func(handle, trans)


def handle_commit(trans: DbTxn, class_name: str, obj) -> None:
    """Handle an update action."""
    com_func = trans.db.method("commit_%s", class_name)
    com_func(obj, trans)


def handle_add(trans: DbTxn, class_name: str, obj) -> None:
    """Handle an add action."""
    if class_name != "Tag" and not obj.gramps_id:
        raise ValueError("Gramps ID missing")
    handle_commit(trans, class_name, obj)


def old_unchanged(db: DbReadBase, class_name: str, handle: str, old_data: Dict) -> bool:
    """Check if the "old" object is still unchanged."""
    handle_func = db.method("get_%s_from_handle", class_name)
    assert handle_func is not None, "No handle function found"
    try:
        obj = handle_func(handle)
    except HandleError:
        # absent now: unchanged only if it was absent before (old_data is None or {})
        return not old_data
    obj_dict = object_to_dict(obj)  # json.loads(to_json(obj))
    if diff_items(class_name, old_data, obj_dict):
        return False
    return True


def _index_objects(
    indexer: SearchIndexer,
    trans_dict: list[dict],
    db_handle: DbReadBase,
) -> None:
    """Bring every object touched by a transaction up to date in one search index.

    Each object is indexed or removed according to whether it currently exists
    in the database, not according to the record type: tasks for the same tree
    can run out of order, and a transaction can delete an object and add it
    back, so replaying the records would leave the index stale.

    The whole transaction shares a single task, so an object that cannot be
    indexed must not abort the loop: nothing retries this task, and every
    object after the failing one would silently stay out of the index.
    """
    objects = dict.fromkeys((item["handle"], item["_class"]) for item in trans_dict)
    for handle, class_name in objects:
        try:
            if db_handle.method("has_%s_handle", class_name)(handle):
                indexer.add_or_update_object(handle, db_handle, class_name)
            else:
                indexer.delete_object(handle, class_name)
        except Exception:
            # handle and class name are identifiers rather than tree data,
            # so they are safe to log and are needed to find the object.
            # warning, not error: skipping the object is intended here
            logging.getLogger(__name__).warning(
                "Failed to update search index for %s %s",
                class_name,
                handle,
                exc_info=True,
            )


@shared_task(lock_key=LOCK_MEDIA_USAGE)
def update_media_usage_task(tree: str, user_id: str) -> None:
    """Recompute and store the media usage for a tree.

    Recomputing scans every media object's file, so this is run as a task
    rather than inline in the request, the same way search index updates are.

    Declared with a coalescing lock key (see util/task_state.py): a dispatch
    arriving while a rescan is already running for this tree is folded into
    it rather than queuing a second one, and the running rescan re-runs once
    more before releasing the lock. Rescans of a tree therefore never run
    concurrently, and uploads arriving faster than a rescan share it; uploads
    slower than a rescan, such as a sync uploading files one by one, still
    get one rescan each. Upload endpoints add the file size to the usage
    right away, so quota checks don't wait for the rescan.
    """
    update_usage_media(tree=tree, user_id=user_id)


@shared_task(bind=True)
def update_search_indices_from_transaction(
    self, trans_dict: list[dict], tree: str, user_id: str
) -> None:
    """Update the search indices from a transaction."""
    db_handle = get_db_outside_request(
        tree=tree, view_private=True, readonly=True, user_id=user_id
    )
    try:
        _index_objects(get_search_indexer(tree), trans_dict, db_handle)
    finally:
        close_db(db_handle)


@shared_task()
def send_telemetry_task(tree: str, payload: dict | None = None):
    """Send a telemetry payload built by the web process.

    The 24 h check, timestamp update and payload (including the server UUID)
    all happen in the web process, so a worker without access to the web
    container's persistent cache neither sends extra pings nor uses its own
    server UUID. ``tree`` is only passed for task tracking.
    """
    if payload is None:
        # task queued by an older version that built the payload in the worker
        return None
    send_telemetry(data=payload)


@shared_task(bind=True)
def process_chat(
    self,
    tree: str,
    user_id: str,
    query: str,
    include_private: bool,
    history: list | None = None,
    verbose: bool = False,
    message_history_raw: str | None = None,
    allow_write_proposals: bool = False,
    images: list[str] | None = None,
    previous_proposal: str | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """Process a chat query with the AI agent.

    If `allow_write_proposals` is true, the agent may propose changes, which
    are returned for the user to approve. `images` are base64 JPEGs as
    returned by `normalize_image`; they are not kept in the returned history.
    `previous_proposal` is "applied" if the user applied changes proposed in
    any earlier answer since the last prompt, and "not_applied" if nothing
    was applied and the previous answer had a proposal. `client` is the
    name and version of the app the user chats in, from its Gramps-Client
    header.
    """
    # import here to avoid error if AI dependencies are not installed
    from pydantic_ai import ModelMessagesTypeAdapter

    from gramps_webapi.api.llm import (
        answer_with_agent,
        clean_answer,
        extract_metadata_from_result,
        user_person_instructions,
    )
    from gramps_webapi.api.llm.deps import Proposal
    from gramps_webapi.api.llm.images import strip_images

    # Create the reporter in the main worker thread: run_sync hands off tool
    # calls to a thread-pool executor, which has no task context.
    report = progress_reporter()
    step = 0
    report({"step": 0, "tool": "", "message": "Processing your query..."})

    def progress_callback(tool_name: str, message: str) -> None:
        nonlocal step
        step += 1
        report({"step": step, "tool": tool_name, "message": message})

    proposal = Proposal() if allow_write_proposals else None
    result = answer_with_agent(
        prompt=query,
        tree=tree,
        include_private=include_private,
        user_id=user_id,
        history=history,
        progress_callback=progress_callback,
        message_history_raw=message_history_raw,
        proposal=proposal,
        images=images,
        previous_proposal=previous_proposal,
        client=client,
        user_person=user_person_instructions(tree, include_private, user_id),
    )
    # charged here rather than by the endpoint, so a chat run on the task
    # queue is charged too; each image is sent with every model request of
    # the turn, costing about as much as another message
    update_usage_ai(new=1 + len(images or []), tree=tree)

    response_text = clean_answer(
        result.response.text or "",
        tree=tree,
        include_private=include_private,
        user_id=user_id,
    )
    response_dict: dict[str, Any] = {
        "response": response_text,
        "message_history_raw": ModelMessagesTypeAdapter.dump_json(
            strip_images(result.all_messages())
        ).decode(),
    }

    if proposal and proposal.changes:
        response_dict["proposal"] = {
            "summary": proposal.summaries,
            "transaction": proposal.transaction,
        }

    if verbose:
        response_dict["metadata"] = extract_metadata_from_result(result)

    return response_dict
