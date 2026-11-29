"""Persist remote motion admission ahead of any controller effect."""

from contextlib import closing, contextmanager
from errno import EACCES, EAGAIN
import json
from os import getpid
from pathlib import Path
import sqlite3


class MotionConflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def retained_receipt(entry, fingerprint):
    previous, state, receipt = entry
    if fingerprint != previous:
        raise MotionConflict("MOTION_ID_CONFLICT", "Operation ID already used with another command")
    if state == "pending":
        raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery")
    if state == "closed_unverified":
        raise MotionConflict("MOTION_CLOSED_UNVERIFIED", "Local recovery closed the motion without a verified outcome")
    return receipt


def retained_status(entry, node_id, operation_id):
    if entry is None:
        return None
    command, state, receipt = entry
    return {
        "schema": "wanda.motion-command-status/v1", "node_id": node_id, "operation_id": operation_id,
        "operation": json.loads(command)["operation"],
        "state": "outcome_uncertain" if state == "pending" else state, "receipt": receipt,
    }


class MotionJournal:
    """One mounted controller owns a private local journal at a time."""

    def __init__(self, directory):
        from fcntl import LOCK_EX, LOCK_NB, flock

        root = Path(directory).resolve()
        root.mkdir(mode=0o700, exist_ok=True)
        if not root.is_dir() or root.stat().st_mode & 0o077:
            raise ValueError("The motion journal directory must be private to the service user")
        self.path = root / "motion.sqlite"
        self._ownership = (root / "controller.lock").open("a+b")
        self._owner_pid = getpid()
        try:
            try:
                flock(self._ownership, LOCK_EX | LOCK_NB)
            except OSError as error:
                if error.errno not in (EACCES, EAGAIN):
                    raise
                raise ValueError("The motion journal already has an active controller") from error
            with self._transaction() as database:
                database.execute("""
                    CREATE TABLE IF NOT EXISTS commands (
                        node TEXT NOT NULL, actor TEXT NOT NULL, operation_id TEXT NOT NULL,
                        command TEXT NOT NULL, state TEXT NOT NULL
                            CHECK (state IN ('pending', 'accepted', 'closed_unverified')),
                        receipt TEXT, PRIMARY KEY (node, actor, operation_id)
                    )
                """)
        except BaseException:
            self.close()
            raise

    def close(self):
        self._ownership.close()

    @contextmanager
    def _transaction(self):
        if self._ownership.closed or getpid() != self._owner_pid:
            raise sqlite3.ProgrammingError("Motion journal requires its original owning process and open lock")
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("PRAGMA synchronous=FULL")
            yield database

    def lookup(self, key):
        with self._transaction() as database:
            row = database.execute(
                "SELECT command, state, receipt FROM commands WHERE node=? AND actor=? AND operation_id=?", key,
            ).fetchone()
        if row is None:
            return None
        command, state, receipt = row
        return command, state, json.loads(receipt) if receipt is not None else None

    def has_pending(self):
        with self._transaction() as database:
            return database.execute("SELECT 1 FROM commands WHERE state='pending' LIMIT 1").fetchone() is not None

    def admit(self, key, command):
        with self._transaction() as database:
            database.execute("INSERT INTO commands VALUES (?, ?, ?, ?, 'pending', NULL)", (*key, command))

    def remember_acceptance(self, key, receipt):
        with self._transaction() as database:
            updated = database.execute(
                "UPDATE commands SET state='accepted', receipt=? WHERE node=? AND actor=? AND operation_id=? AND state='pending'",
                (json.dumps(receipt, allow_nan=False), *key),
            ).rowcount
            if updated != 1:
                raise sqlite3.IntegrityError("Motion acceptance requires one pending command")

    def discard_known_refusal(self, key):
        with self._transaction() as database:
            database.execute("DELETE FROM commands WHERE node=? AND actor=? AND operation_id=? AND state='pending'", key)

    def close_uncertain_after_home(self):
        with self._transaction() as database:
            database.execute("UPDATE commands SET state='closed_unverified' WHERE state='pending'")
