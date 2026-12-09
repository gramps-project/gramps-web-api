#
# Gramps - a GTK+/GNOME based genealogy program
#
# Copyright (C) 2024       David Straub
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
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
#


"""SQLite database with undo history."""

from __future__ import annotations

import pickle
from collections import defaultdict
from contextlib import contextmanager
from time import time_ns
from typing import Any

import gramps
import orjson
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.db import REFERENCE_KEY, TXNADD, TXNDEL, TXNUPD, DbUndo, DbWriteBase
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP, KEY_TO_CLASS_MAP, KEY_TO_NAME_MAP
from gramps.gen.db.txn import DbTxn
from gramps.gen.lib.json_utils import (
    DataDict,
    data_to_string,
    object_to_string,
    string_to_dict,
)
from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    Text,
    and_,
    create_engine,
    inspect,
    or_,
    select,
    text,
)

from sqlalchemy.orm import (
    DeclarativeBase,
    Session,
    contains_eager,
    defer,
    mapped_column,
    relationship,
    sessionmaker,
)
from sqlalchemy.sql import func

_ = glocale.translation.gettext

# transactions per change query. Each one contributes a term of three bind
# parameters, so this stays clear of both SQLite's expression depth limit and
# the 999 parameter limit of SQLite versions before 3.32.
CHANGES_QUERY_CHUNK_SIZE = 200


def string_to_data_or_list(string: str):
    unserialized = orjson.loads(string)
    if isinstance(unserialized, list):
        return unserialized
    return DataDict(unserialized)


class Base(DeclarativeBase):
    pass


class Change(Base):
    """A change is a single addition, deletion, or modification of a Gramps object."""

    __tablename__ = "changes"
    __table_args__ = (
        PrimaryKeyConstraint("id", "connection_id"),
        # handles aren't guaranteed unique across object classes, so both
        # columns are needed to look up a single object's change history
        Index("ix_changes_obj_class_obj_handle", "obj_class", "obj_handle"),
        # the primary key starts with id, so it can't serve max(id) for a
        # single connection (DbUndoSQL.__len__). Also covers lookups by
        # connection_id alone.
        Index("ix_changes_connection_id_id", "connection_id", "id"),
    )

    id = mapped_column(Integer)
    connection_id = mapped_column(Integer, ForeignKey("connections.id"))
    obj_class = mapped_column(Text)
    trans_type = mapped_column(Integer)
    obj_handle = mapped_column(Text)
    ref_handle = mapped_column(Text)
    old_data = mapped_column(LargeBinary)
    new_data = mapped_column(LargeBinary)
    old_json = mapped_column(Text)
    new_json = mapped_column(Text)
    timestamp = mapped_column(BigInteger, index=True)

    connection = relationship("Connection", back_populates="changes")

    def _obj_to_json(self, string: str) -> dict[str, Any]:
        """Convert the JSON string to a dictionary."""
        if not string:
            return {}
        return string_to_dict(string)

    def _to_dict(self, old_data: bool = True, new_data: bool = True):
        """Return a dict representation of the change."""

        data = {
            "id": self.id,
            "obj_class": self.obj_class,
            "trans_type": self.trans_type,
            "obj_handle": self.obj_handle,
            "ref_handle": self.ref_handle,
            "timestamp": self.timestamp / 1e9,
        }
        if old_data:
            old = self._obj_to_json(self.old_json)
            data["old_data"] = old
        if new_data:
            new = self._obj_to_json(self.new_json)
            data["new_data"] = new
        return data


class Connection(Base):
    """A connection is a bunch of database transactions grouped together.

    In Gramps desktop, it will typically correspond to a session between opening and
    closing the app. In Gramps Web API, it will correspond to HTTP requests.
    """

    __tablename__ = "connections"

    id = mapped_column(Integer, primary_key=True)
    tree_id = mapped_column(Integer, index=True)
    user_id = mapped_column(Text, index=True)
    timestamp = mapped_column(BigInteger, index=True)

    changes = relationship("Change", back_populates="connection")
    transactions = relationship("Transaction", back_populates="connection")

    def _to_dict(self):
        """Return a dict representation of the connection."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "timestamp": self.timestamp / 1e9,
        }


class Transaction(Base):
    """A transaction corresponds to a Gramps database transaction.

    It consists of one or more changes.
    """

    __tablename__ = "transactions"

    id = mapped_column(Integer, primary_key=True)
    connection_id = mapped_column(Integer, ForeignKey("connections.id"), index=True)
    description = mapped_column(Text)
    first = mapped_column(Integer)
    last = mapped_column(Integer)
    undo = mapped_column(Integer)
    timestamp = mapped_column(BigInteger, index=True)

    connection = relationship("Connection", back_populates="transactions")

    def _to_dict(self, changes: list[dict[str, Any]]):
        """Return a dict representation of the transaction."""
        return {
            "id": self.id,
            "connection": self.connection._to_dict(),
            "description": self.description,
            "first": self.first,
            "last": self.last,
            "undo": bool(self.undo),
            "timestamp": self.timestamp / 1e9,
            "changes": changes,
        }


def _covering_transaction_id():
    """Correlated subquery selecting the transaction covering a change row.

    A transaction without a change range covers its whole connection, same as
    in `_get_changes_chunk`. More than one candidate can qualify, so the order
    decides: ranged transactions sort ahead of whole-connection ones, then
    lowest id, keeping the result stable across query plans.
    """
    return (
        select(Transaction.id)
        .where(
            Transaction.connection_id == Change.connection_id,
            or_(
                Transaction.first.is_(None),
                and_(Transaction.first <= Change.id, Transaction.last >= Change.id),
            ),
        )
        .order_by(Transaction.first.is_(None), Transaction.id)
        .limit(1)
        .scalar_subquery()
        .label("transaction_id")
    )


def _get_changes(
    session: Session,
    transactions: list[Transaction],
    old_data: bool,
    new_data: bool,
) -> dict[int, list[dict[str, Any]]]:
    """Return the changes of the given transactions, keyed by transaction ID.

    The history can be requested unpaginated, so the transactions are chunked
    to keep the SQL statement bounded.
    """
    result: dict[int, list[dict[str, Any]]] = {}
    for start in range(0, len(transactions), CHANGES_QUERY_CHUNK_SIZE):
        chunk = transactions[start : start + CHANGES_QUERY_CHUNK_SIZE]
        result.update(_get_changes_chunk(session, chunk, old_data, new_data))
    return result


def _get_changes_chunk(
    session: Session,
    transactions: list[Transaction],
    old_data: bool,
    new_data: bool,
) -> dict[int, list[dict[str, Any]]]:
    """Return the changes of the given transactions in a single query."""
    # a transaction without a change range covers its whole connection
    whole_connection = {
        transaction.connection_id
        for transaction in transactions
        if transaction.first is None
    }
    conditions = [
        and_(
            Change.connection_id == transaction.connection_id,
            Change.id >= transaction.first,
            Change.id <= transaction.last,
        )
        for transaction in transactions
        if transaction.first is not None
    ]
    if whole_connection:
        conditions.append(Change.connection_id.in_(whole_connection))
    # the legacy binary columns are never serialised, the JSON ones only on demand
    deferred = [defer(Change.old_data), defer(Change.new_data)]
    if not old_data:
        deferred.append(defer(Change.old_json))
    if not new_data:
        deferred.append(defer(Change.new_json))
    changes = (
        session.query(Change)
        .filter(or_(*conditions))
        .options(*deferred)
        .order_by(Change.connection_id, Change.id)
        .all()
    )
    changes_by_connection: dict[int, list[Change]] = defaultdict(list)
    for change in changes:
        changes_by_connection[change.connection_id].append(change)
    result = {}
    for transaction in transactions:
        candidates = changes_by_connection[transaction.connection_id]
        if transaction.first is not None:
            candidates = [
                change
                for change in candidates
                if transaction.first <= change.id <= transaction.last
            ]
        result[transaction.id] = [
            change._to_dict(old_data=old_data, new_data=new_data)
            for change in candidates
        ]
    return result


class DbUndoSQL(DbUndo):
    """SQL-based undo database."""

    def __init__(
        self,
        grampsdb: DbWriteBase,
        dburl: str,
        tree_id: int | None = None,
        user_id: str | None = None,
    ) -> None:
        DbUndo.__init__(self, grampsdb)
        self._connection_id: int | None = None
        self._schema_initialized = False
        self.tree_id = tree_id
        self.user_id = user_id
        self.undodb: list[bytes] = []
        # changes of the open transaction by ID, only written on commit, as
        # the undo DB is not notified when a transaction is aborted
        self._pending: dict[int, dict[str, Any]] = {}
        # highest change ID of this connection, once known
        self._last_id: int | None = None
        # verify pooled connections on checkout, as idle ones can be dropped
        # server-side between operations on this engine
        self.engine = create_engine(dburl, pool_pre_ping=True)

    @contextmanager
    def session_scope(self):
        """Provide a transactional scope around a series of operations."""
        if not self._schema_initialized:
            self._ensure_schema()
        SQLSession = sessionmaker(self.engine)
        session = SQLSession()
        try:
            yield session
            session.commit()
        except:
            session.rollback()
            raise
        finally:
            session.close()

    @property
    def connection_id(self) -> int:
        """Return the cached connection ID, creating it on first use."""
        if self._connection_id is None:
            self._connection_id = self._make_connection_id()
        return self._connection_id

    def open(self, value=None) -> None:
        """Open the backing storage.

        No-op: schema is created lazily on first DB access.
        """

    def _ensure_schema(self) -> None:
        """Create the undo DB tables if not already present."""
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            # create_all skips indexes of existing tables, so older databases
            # never get these. Only cheap on SQLite: on Postgres the
            # statement locks the table even when it's a no-op.
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_changes_obj_class_obj_handle "
                        "ON changes (obj_class, obj_handle)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_changes_connection_id_id "
                        "ON changes (connection_id, id)"
                    )
                )
        self._schema_initialized = True

    def _make_connection_id(self) -> int:
        """Insert a row into the connection table."""
        with self.session_scope() as session:
            new_connection = Connection(
                timestamp=time_ns(), tree_id=self.tree_id, user_id=self.user_id
            )
            session.add(new_connection)
            session.commit()
            return new_connection.id

    def close(self) -> None:
        """Close the backing storage."""
        self.engine.dispose()

    @staticmethod
    def _change_fields(value: bytes) -> dict[str, Any]:
        """Return the fields of a change from a pickled undo record."""
        obj_type, trans_type, handle, old_data, new_data = pickle.loads(value)
        if isinstance(handle, tuple):
            obj_handle, ref_handle = handle
        else:
            obj_handle, ref_handle = (handle, None)
        return {
            "obj_class": KEY_TO_CLASS_MAP.get(obj_type, str(obj_type)),
            "trans_type": trans_type,
            "obj_handle": obj_handle,
            "ref_handle": ref_handle,
            "old_json": None if old_data is None else data_to_string(old_data),
            "new_json": None if new_data is None else data_to_string(new_data),
            "timestamp": time_ns(),
        }

    @staticmethod
    def _record(fields: dict[str, Any]) -> bytes:
        """Return the pickled undo record of a change."""
        obj_class = int(CLASS_TO_KEY_MAP.get(fields["obj_class"], fields["obj_class"]))
        old_json, new_json = fields["old_json"], fields["new_json"]
        old_data = None if old_json is None else string_to_data_or_list(old_json)
        new_data = None if new_json is None else string_to_data_or_list(new_json)
        if fields["ref_handle"]:
            handle = (fields["obj_handle"], fields["ref_handle"])
        else:
            handle = fields["obj_handle"]
        return pickle.dumps(
            (obj_class, fields["trans_type"], handle, old_data, new_data),
            protocol=1,
        )

    def append(self, value) -> int:
        """Add a new entry on the end and return its index."""
        last_id = len(self) + 1
        self._pending[last_id] = self._change_fields(value)
        self._last_id = last_id
        return last_id - 1

    def _after_commit(
        self, transaction: DbTxn, undo: bool = False, redo: bool = False
    ) -> None:
        """Post-transaction commit processing."""
        msg = transaction.get_description()
        if redo:
            msg = _("_Redo %s") % msg
        if undo:
            msg = _("_Undo %s") % msg
        if undo or redo:
            timestamp = time_ns()  # update timestamp to now
        else:
            timestamp = int(transaction.timestamp * 1e9)  # integer nanoseconds
        if transaction.first is None:
            first = None
        else:
            first = transaction.first + 1  # Python index vs SQL id off-by-1
        if transaction.last is None:
            last = None
        else:
            last = transaction.last + 1
        # pending changes outside the transaction belong to aborted ones
        changes = {
            change_id: fields
            for change_id, fields in self._pending.items()
            if first is not None and last is not None and first <= change_id <= last
        }
        self._pending.clear()
        connection_id = self.connection_id  # outside session to prevent lock error
        with self.session_scope() as session:
            session.add_all(
                Change(connection_id=connection_id, id=change_id, **fields)
                for change_id, fields in sorted(changes.items())
            )
            new_transaction = Transaction(
                connection_id=connection_id,
                description=msg,
                timestamp=timestamp,
                first=first,
                last=last,
                undo=int(undo),
            )
            session.add(new_transaction)

    def __getitem__(self, index: int) -> bytes:
        """
        Returns an entry by index number.
        """
        if index + 1 in self._pending:
            return self._record(self._pending[index + 1])
        connection_id = self.connection_id  # outside session to prevent lock error
        with self.session_scope() as session:
            change = (
                session.query(Change)
                .filter(Change.connection_id == connection_id, Change.id == index + 1)
                .first()
            )

            if change is None:
                raise IndexError("list index out of range")

            return self._record(
                {
                    "obj_class": change.obj_class,
                    "trans_type": change.trans_type,
                    "obj_handle": change.obj_handle,
                    "ref_handle": change.ref_handle,
                    "old_json": change.old_json,
                    "new_json": change.new_json,
                }
            )

    def __setitem__(self, index: int, value: bytes) -> None:
        """
        Set an entry to a value.
        """
        fields = self._change_fields(value)
        if index + 1 in self._pending:
            self._pending[index + 1] = fields
            return
        connection_id = self.connection_id  # outside session to prevent lock error
        with self.session_scope() as session:
            change = (
                session.query(Change)
                .filter(Change.connection_id == connection_id, Change.id == index + 1)
                .first()
            )

            if change is None:
                raise IndexError("list index out of range")

            for key, field in fields.items():
                setattr(change, key, field)

            session.commit()

    def __len__(self) -> int:
        """Returns the number of entries."""
        if self._last_id is not None:
            # only this connection writes changes with its ID
            return self._last_id
        connection_id = self.connection_id  # outside session to prevent lock error
        with self.session_scope() as session:
            max_id = (
                session.query(func.max(Change.id))
                .filter(Change.connection_id == connection_id)
                .scalar()
            )
        return max_id or 0

    def _redo(self, update_history: bool) -> bool:
        """
        Access the last undone transaction, and revert the data to the state
        before the transaction was undone.
        """
        txn = self.redoq.pop()
        self.undoq.append(txn)
        transaction = txn
        db = self.db
        subitems = transaction.get_recnos()
        # sigs[obj_type][trans_type]
        sigs: list[list[list[int]]] = [
            [[] for trans_type in range(3)] for key in range(11)
        ]
        records = {record_id: self[record_id] for record_id in subitems}

        # Process all records in the transaction
        try:
            self.db._txn_begin()
            for record_id in subitems:
                key, trans_type, handle, old_data, new_data = pickle.loads(
                    records[record_id]
                )

                if key == REFERENCE_KEY:
                    self.db.undo_reference(new_data, handle)
                else:
                    self.db.undo_data(new_data, handle, key)
                    sigs[key][trans_type].append(handle)
            # now emit the signals
            self.undo_sigs(sigs, False)

            self.db._txn_commit()
        except:
            self.db._txn_abort()
            raise

        # Notify listeners
        if db.undo_callback:
            db.undo_callback(_("_Undo %s") % transaction.get_description())

        if db.redo_callback:
            if self.redo_count > 1:
                new_transaction = self.redoq[-2]
                db.redo_callback(_("_Redo %s") % new_transaction.get_description())
            else:
                db.redo_callback(None)

        if update_history and db.undo_history_callback:
            db.undo_history_callback()

        self._after_commit(transaction, undo=False, redo=True)

        return True

    def _undo(self, update_history: bool) -> bool:
        """
        Access the last committed transaction, and revert the data to the
        state before the transaction was committed.
        """
        txn = self.undoq.pop()
        self.redoq.append(txn)
        transaction = txn
        db = self.db
        subitems = transaction.get_recnos(reverse=True)
        # sigs[obj_type][trans_type]
        sigs: list[list[list[int]]] = [
            [[] for trans_type in range(3)] for key in range(11)
        ]
        records = {record_id: self[record_id] for record_id in subitems}

        # Process all records in the transaction
        try:
            self.db._txn_begin()
            for record_id in subitems:
                key, trans_type, handle, old_data, new_data = pickle.loads(
                    records[record_id]
                )

                if key == REFERENCE_KEY:
                    self.db.undo_reference(old_data, handle)
                else:
                    self.db.undo_data(old_data, handle, key)
                    sigs[key][trans_type].append(handle)
            # now emit the signals
            self.undo_sigs(sigs, True)

            self.db._txn_commit()
        except:
            self.db._txn_abort()
            raise

        # Notify listeners
        if db.undo_callback:
            if self.undo_count > 0:
                db.undo_callback(_("_Undo %s") % self.undoq[-1].get_description())
            else:
                db.undo_callback(None)

        if db.redo_callback:
            db.redo_callback(_("_Redo %s") % transaction.get_description())

        if update_history and db.undo_history_callback:
            db.undo_history_callback()

        self._after_commit(transaction, undo=True, redo=False)

        return True

    def undo_sigs(self, sigs, undo):
        """
        Helper method to undo/redo the signals for changes made
        We want to do deletes and adds first
        Note that if 'undo' we swap emits
        """
        for trans_type in [TXNDEL, TXNADD, TXNUPD]:
            for obj_type in range(11):
                handles = sigs[obj_type][trans_type]
                if handles:
                    if (
                        not undo
                        and trans_type == TXNDEL
                        or undo
                        and trans_type == TXNADD
                    ):
                        typ = "-delete"
                    else:
                        # don't update a handle if its been deleted, and note
                        # that 'deleted' handles are in the 'add' list if we
                        # are undoing
                        handles = [
                            handle
                            for handle in handles
                            if handle not in sigs[obj_type][TXNADD if undo else TXNDEL]
                        ]
                        if ((not undo) and trans_type == TXNADD) or (
                            undo and trans_type == TXNDEL
                        ):
                            typ = "-add"
                        else:  # TXNUPD
                            typ = "-update"
                    if handles:
                        self.db.emit(KEY_TO_NAME_MAP[obj_type] + typ, (handles,))


class DbUndoSQLWeb(DbUndoSQL):
    """SQL-based undo database with additional methods for Web API."""

    def reassign_user(self, old_user_id: str, new_user_id: str) -> None:
        """Attribute one user's changes in this tree to another user."""
        with self.session_scope() as session:
            query = session.query(Connection).filter(Connection.user_id == old_user_id)
            if self.tree_id is not None:
                query = query.filter(Connection.tree_id == self.tree_id)
            query.update({Connection.user_id: new_user_id}, synchronize_session=False)

    def get_user_ids(self) -> list[str]:
        """Get the IDs of all users with at least one transaction in this tree."""
        # a connection row is created on the first change, before it is
        # committed, so one whose writes were all aborted has no transactions
        committed = (
            select(Transaction.id)
            .where(Transaction.connection_id == Connection.id)
            .exists()
        )
        with self.session_scope() as session:
            rows = (
                session.query(Connection.user_id)
                .filter(Connection.tree_id == self.tree_id)
                .filter(Connection.user_id.is_not(None))
                .filter(committed)
                .distinct()
                .all()
            )
            return [user_id for (user_id,) in rows]

    def _transactions_query(
        self,
        session: Session,
        before: float | None = None,
        after: float | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        user_ids: list[str] | None = None,
    ):
        """Build the base query for this tree's transactions.

        `user_ids` keeps only transactions by these users; an empty list
        matches nothing.
        """
        query = (
            session.query(Transaction)
            .join(Transaction.connection)
            .filter(Connection.tree_id == self.tree_id)
        )
        if before:
            query = query.filter(Transaction.timestamp < before * 1e9)
        if after:
            query = query.filter(Transaction.timestamp > after * 1e9)
        if before_id is not None:
            query = query.filter(Transaction.id < before_id)
        if after_id is not None:
            query = query.filter(Transaction.id > after_id)
        if user_ids is not None:
            query = query.filter(Connection.user_id.in_(user_ids))
        return query

    def get_transactions_state(
        self,
        before: float | None = None,
        after: float | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        user_ids: list[str] | None = None,
    ) -> tuple[int | None, int]:
        """Get the highest transaction ID and the number of transactions.

        Transactions are append-only and immutable, so this pair changes
        whenever the result of a history query changes.
        """
        with self.session_scope() as session:
            query = self._transactions_query(
                session,
                before=before,
                after=after,
                before_id=before_id,
                after_id=after_id,
                user_ids=user_ids,
            )
            return query.with_entities(
                func.max(Transaction.id), func.count(Transaction.id)
            ).one()

    def get_transactions(
        self,
        page: int = 1,
        pagesize: int = 20,
        old_data: bool = True,
        new_data: bool = True,
        ascending: bool = True,
        before: float | None = None,
        after: float | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        user_ids: list[str] | None = None,
        known_count: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Get transactions as a JSONifiable list.

        `known_count` is returned in place of counting the matching
        transactions again.
        """
        with self.session_scope() as session:
            query = self._transactions_query(
                session,
                before=before,
                after=after,
                before_id=before_id,
                after_id=after_id,
                user_ids=user_ids,
            )
            count = query.count() if known_count is None else known_count
            if ascending:
                query = query.order_by(Transaction.id)
            else:
                query = query.order_by(Transaction.id.desc())
            if page and pagesize:
                query = query.limit(pagesize).offset((page - 1) * pagesize)
            transactions = query.options(contains_eager(Transaction.connection)).all()
            changes = _get_changes(session, transactions, old_data, new_data)
            return [
                transaction._to_dict(changes[transaction.id])
                for transaction in transactions
            ], count

    def get_transaction(
        self,
        transaction_id: int,
        old_data: bool = True,
        new_data: bool = True,
    ) -> dict[str, Any] | None:
        """Get a single transaction as a JSONifiable dict."""
        with self.session_scope() as session:
            transaction = (
                self._transactions_query(session)
                .filter(Transaction.id == transaction_id)
                .options(contains_eager(Transaction.connection))
                .scalar()
            )
            if transaction is None:
                return None
            changes = _get_changes(session, [transaction], old_data, new_data)
            return transaction._to_dict(changes[transaction.id])

    def _object_changes_query(
        self,
        session: Session,
        obj_class: str,
        obj_handle: str,
        before: float | None = None,
        after: float | None = None,
        user_ids: list[str] | None = None,
        trans_types: list[int] | None = None,
    ):
        """Build the base query for a single object's changes in this tree.

        Filters on the indexed (obj_class, obj_handle) pair, so this is a
        direct lookup rather than a scan of every change ever made.
        """
        query = (
            session.query(Change)
            .join(Change.connection)
            .filter(Connection.tree_id == self.tree_id)
            .filter(Change.obj_class == obj_class, Change.obj_handle == obj_handle)
        )
        if before is not None:
            query = query.filter(Change.timestamp < int(before * 1e9))
        if after is not None:
            query = query.filter(Change.timestamp > int(after * 1e9))
        if user_ids is not None:
            query = query.filter(Connection.user_id.in_(user_ids))
        if trans_types is not None:
            query = query.filter(Change.trans_type.in_(trans_types))
        return query

    def get_object_changes_state(
        self,
        obj_class: str,
        obj_handle: str,
        before: float | None = None,
        after: float | None = None,
        user_ids: list[str] | None = None,
        trans_types: list[int] | None = None,
    ) -> tuple[int | None, int]:
        """Get the latest change timestamp and count for a single object.

        Changes are append-only and immutable, so this pair changes whenever
        the result of an object history query changes.
        """
        with self.session_scope() as session:
            query = self._object_changes_query(
                session,
                obj_class,
                obj_handle,
                before=before,
                after=after,
                user_ids=user_ids,
                trans_types=trans_types,
            )
            return query.with_entities(
                func.max(Change.timestamp), func.count(Change.id)
            ).one()

    def get_object_changes(
        self,
        obj_class: str,
        obj_handle: str,
        page: int = 1,
        pagesize: int = 20,
        old_data: bool = True,
        new_data: bool = True,
        ascending: bool = True,
        before: float | None = None,
        after: float | None = None,
        user_ids: list[str] | None = None,
        trans_types: list[int] | None = None,
        known_count: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Get a single object's own change history as a JSONifiable list.

        Unlike `get_transactions`, this queries `Change` directly instead of
        resolving through `Transaction`'s first/last id-range logic: it's the
        object's own change rows that a history view wants, not the sibling
        changes that happened to share a transaction with them.

        `Change.id` is only unique within a connection (it is part of a
        composite primary key together with `connection_id`), so unlike
        `Transaction.id` it cannot be used as a global ordering key or
        cursor here; changes are ordered/filtered by timestamp instead.

        `known_count` is returned in place of counting the matching changes
        again.

        Each change row also gets the id of the transaction covering it (see
        `_covering_transaction_id`), which is `None` if there is none.
        """
        with self.session_scope() as session:
            query = self._object_changes_query(
                session,
                obj_class,
                obj_handle,
                before=before,
                after=after,
                user_ids=user_ids,
                trans_types=trans_types,
            )
            count = query.count() if known_count is None else known_count
            if ascending:
                query = query.order_by(
                    Change.timestamp, Change.connection_id, Change.id
                )
            else:
                query = query.order_by(
                    Change.timestamp.desc(),
                    Change.connection_id.desc(),
                    Change.id.desc(),
                )
            if page and pagesize:
                query = query.limit(pagesize).offset((page - 1) * pagesize)
            # the legacy binary columns are never serialised, the JSON ones only on demand
            deferred = [defer(Change.old_data), defer(Change.new_data)]
            if not old_data:
                deferred.append(defer(Change.old_json))
            if not new_data:
                deferred.append(defer(Change.new_json))
            rows = (
                query.options(contains_eager(Change.connection), *deferred)
                .add_columns(_covering_transaction_id())
                .all()
            )
            return [
                {
                    **change._to_dict(old_data=old_data, new_data=new_data),
                    "connection": change.connection._to_dict(),
                    "transaction_id": transaction_id,
                }
                for change, transaction_id in rows
            ], count


def _add_json_columns(undodb: DbUndoSQL) -> None:
    """Add old_json/new_json columns to the changes table if not already present.

    Only needed when migrating a database created before v3.0.
    """
    inspector = inspect(undodb.engine)
    columns = {col["name"] for col in inspector.get_columns("changes")}
    if "old_json" not in columns or "new_json" not in columns:
        with undodb.engine.begin() as conn:
            if "old_json" not in columns:
                conn.execute(
                    text("ALTER TABLE changes ADD COLUMN old_json TEXT DEFAULT NULL")
                )
            if "new_json" not in columns:
                conn.execute(
                    text("ALTER TABLE changes ADD COLUMN new_json TEXT DEFAULT NULL")
                )


def _add_object_index(undodb: DbUndoSQL) -> None:
    """Add an index on (obj_class, obj_handle) to the changes table if absent.

    Only needed when migrating a database created before this index was
    added to the schema. Unlike `_add_json_columns`'s row-by-row JSON
    backfill below, this needs no data migration: a single
    `CREATE INDEX IF NOT EXISTS` is built natively by the database engine,
    without reading or rewriting any row data through the ORM.
    """
    inspector = inspect(undodb.engine)
    index_names = {idx["name"] for idx in inspector.get_indexes("changes")}
    if "ix_changes_obj_class_obj_handle" not in index_names:
        with undodb.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_changes_obj_class_obj_handle "
                    "ON changes (obj_class, obj_handle)"
                )
            )


def migrate(undodb: DbUndoSQL) -> None:
    """Migrate the undo db to a new schema if needed."""
    undodb._ensure_schema()
    _add_json_columns(undodb)
    _add_object_index(undodb)
    with undodb.session_scope() as session:
        # return all rows where old_json AND new_json are NULL
        rows = (
            session.query(Change)
            .join(Connection)
            .filter(Connection.tree_id == undodb.tree_id)
            .filter(Change.old_json.is_(None), Change.new_json.is_(None))
            .all()
        )
        if not rows:
            # all up to date, done
            return
        # for all filtered rows, set old_json and new_json to empty string
        for row in rows:
            if str(row.obj_class) == str(REFERENCE_KEY):
                # reference needs special treatment
                if row.old_data is not None:
                    old_data = pickle.loads(row.old_data)
                    row.old_json = object_to_string(old_data)
                if row.new_data is not None:
                    new_data = pickle.loads(row.new_data)
                    row.new_json = object_to_string(new_data)
            else:
                obj_cls = getattr(gramps.gen.lib, row.obj_class)
                if row.old_data is not None:
                    old_data = pickle.loads(row.old_data)
                    obj = obj_cls().unserialize(old_data)
                    row.old_json = object_to_string(obj)
                if row.new_data is not None:
                    new_data = pickle.loads(row.new_data)
                    obj = obj_cls().unserialize(new_data)
                    row.new_json = object_to_string(obj)
