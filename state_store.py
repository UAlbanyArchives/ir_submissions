import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def event(event_type, details=None, basis="observed", dedupe_key=None):
    """Describe a history event; basis is "observed" or "assumed"."""
    return {"type": event_type, "details": details, "basis": basis, "dedupe_key": dedupe_key}


@dataclass
class SyncState:
    jotform_id: str
    libanswers_ticket_id: Optional[str] = None
    nocodb_record_id: Optional[str] = None
    local_directory: str = ""
    jotform_modified: str = ""
    last_synced: str = ""
    libanswers_message_id: Optional[str] = None


class SyncStateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS synchronization_state (
                    jotform_id TEXT PRIMARY KEY,
                    libanswers_ticket_id TEXT,
                    nocodb_record_id TEXT,
                    local_directory TEXT,
                    jotform_modified TEXT,
                    last_synced TEXT
                )
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(synchronization_state)")}
            if "libanswers_message_id" not in columns:
                connection.execute("ALTER TABLE synchronization_state ADD COLUMN libanswers_message_id TEXT")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS submission_progress (
                    jotform_id TEXT NOT NULL,
                    jotform_modified TEXT NOT NULL,
                    step TEXT NOT NULL,
                    PRIMARY KEY (jotform_id, jotform_modified, step)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS accessibility_notifications (
                    jotform_id TEXT NOT NULL,
                    jotform_modified TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    ticket_details TEXT NOT NULL,
                    PRIMARY KEY (jotform_id, jotform_modified)
                )
                """
            )
            # Append-only history, deliberately unlinked from the state tables so it
            # survives deletion of source records.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS submission_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    submission_id TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    basis TEXT NOT NULL DEFAULT 'observed',
                    dedupe_key TEXT,
                    details TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS submission_events_dedupe
                   ON submission_events (submission_id, event_type, dedupe_key)
                   WHERE dedupe_key IS NOT NULL"""
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS submission_events_by_submission
                   ON submission_events (submission_id, id)"""
            )
            for operation in ("UPDATE", "DELETE"):
                connection.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS submission_events_no_{operation.lower()}
                        BEFORE {operation} ON submission_events
                        BEGIN SELECT RAISE(ABORT, 'submission_events is append-only'); END"""
                )

    @staticmethod
    def _insert_events(connection, submission_id, events):
        for item in events:
            connection.execute(
                """INSERT OR IGNORE INTO submission_events
                   (submission_id, occurred_at, event_type, basis, dedupe_key, details)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    submission_id,
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    item["type"],
                    item.get("basis") or "observed",
                    item.get("dedupe_key"),
                    json.dumps(item.get("details") or {}, sort_keys=True, default=str),
                ),
            )

    def record_event(self, submission_id: str, *events) -> None:
        with sqlite3.connect(self.db_path) as connection:
            self._insert_events(connection, submission_id, events)

    def events(self, submission_id: str):
        with sqlite3.connect(self.db_path) as connection:
            rows = connection.execute(
                """SELECT occurred_at, event_type, basis, details FROM submission_events
                   WHERE submission_id = ? ORDER BY id""",
                (submission_id,),
            ).fetchall()
        return [
            {"occurred_at": at, "event_type": kind, "basis": basis, "details": json.loads(details)}
            for at, kind, basis, details in rows
        ]

    def record_failure(self, submission_id: str, failure_type: str, error: Exception) -> None:
        """Record a failure once per distinct error, not on every retry."""
        message = str(error)[:500]
        self.record_event(submission_id, event(
            failure_type, {"error_type": type(error).__name__, "error": message},
            dedupe_key=f"{type(error).__name__}:{message}",
        ))

    def record_recovery(self, submission_id: str, recovery_type: str) -> None:
        """Record a recovery only when the latest failure/recovery event is a failure."""
        with sqlite3.connect(self.db_path) as connection:
            row = connection.execute(
                """SELECT event_type FROM submission_events
                   WHERE submission_id = ?
                     AND (event_type LIKE '%\\_failed' ESCAPE '\\'
                          OR event_type LIKE '%\\_recovered' ESCAPE '\\')
                   ORDER BY id DESC LIMIT 1""",
                (submission_id,),
            ).fetchone()
            if row and row[0].endswith("_failed"):
                self._insert_events(connection, submission_id, [event(recovery_type)])

    @contextmanager
    def poll_lock(self):
        lock_path = str(Path(self.db_path).resolve()) + ".lock"
        with open(lock_path, "a+b") as lock:
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise RuntimeError("Another polling process holds the synchronization lock") from None
            else:
                import fcntl
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Another polling process holds the synchronization lock") from None
            try:
                yield
            finally:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def has_step(self, jotform_id: str, jotform_modified: str, step: str) -> bool:
        with sqlite3.connect(self.db_path) as connection:
            row = connection.execute(
                """SELECT 1 FROM submission_progress
                   WHERE jotform_id = ? AND jotform_modified = ? AND step = ?""",
                (jotform_id, jotform_modified, step),
            ).fetchone()
        return row is not None

    def mark_step(self, jotform_id: str, jotform_modified: str, step: str, events=()) -> None:
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """INSERT OR IGNORE INTO submission_progress
                   (jotform_id, jotform_modified, step) VALUES (?, ?, ?)""",
                (jotform_id, jotform_modified, step),
            )
            self._insert_events(connection, jotform_id, events)

    def prepare_notification(
        self, jotform_id: str, jotform_modified: str, ticket_id: str,
        record_id: str, ticket_details: str, events=(),
    ) -> None:
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """INSERT INTO accessibility_notifications
                   (jotform_id, jotform_modified, ticket_id, record_id, ticket_details)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(jotform_id, jotform_modified) DO UPDATE SET
                       ticket_id=excluded.ticket_id,
                       record_id=excluded.record_id,
                       ticket_details=excluded.ticket_details""",
                (jotform_id, jotform_modified, ticket_id, record_id, ticket_details),
            )
            self._insert_events(connection, jotform_id, events)

    def pending_notifications(self, jotform_id: str):
        with sqlite3.connect(self.db_path) as connection:
            return connection.execute(
                """SELECT n.jotform_modified, n.ticket_id, n.record_id, n.ticket_details
                   FROM accessibility_notifications n
                   WHERE n.jotform_id = ?
                     AND EXISTS (
                         SELECT 1 FROM submission_progress p
                         WHERE p.jotform_id = n.jotform_id
                           AND p.jotform_modified = n.jotform_modified
                           AND p.step = 'notification_sent'
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM submission_progress p
                         WHERE p.jotform_id = n.jotform_id
                           AND p.jotform_modified = n.jotform_modified
                           AND p.step = 'notification_finalized'
                     )
                   ORDER BY n.jotform_modified""",
                (jotform_id,),
            ).fetchall()

    def pending_notification_ids(self):
        with sqlite3.connect(self.db_path) as connection:
            return [
                row[0] for row in connection.execute(
                    """SELECT DISTINCT n.jotform_id FROM accessibility_notifications n
                       JOIN submission_progress sent
                         ON sent.jotform_id = n.jotform_id
                        AND sent.jotform_modified = n.jotform_modified
                        AND sent.step = 'notification_sent'
                       LEFT JOIN submission_progress finalized
                         ON finalized.jotform_id = n.jotform_id
                        AND finalized.jotform_modified = n.jotform_modified
                        AND finalized.step = 'notification_finalized'
                       WHERE finalized.jotform_id IS NULL"""
                ).fetchall()
            ]

    def get(self, jotform_id: str) -> Optional[SyncState]:
        with sqlite3.connect(self.db_path) as connection:
            row = connection.execute(
                """SELECT jotform_id, libanswers_ticket_id, nocodb_record_id,
                          local_directory, jotform_modified, last_synced, libanswers_message_id
                   FROM synchronization_state WHERE jotform_id = ?""",
                (jotform_id,),
            ).fetchone()
        return SyncState(*row) if row else None

    def save_relationship(self, state: SyncState, events=()) -> None:
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """
                INSERT INTO synchronization_state (
                    jotform_id, libanswers_ticket_id, nocodb_record_id,
                    local_directory, jotform_modified, last_synced, libanswers_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(jotform_id) DO UPDATE SET
                    libanswers_ticket_id=excluded.libanswers_ticket_id,
                    nocodb_record_id=excluded.nocodb_record_id,
                    local_directory=excluded.local_directory,
                    jotform_modified=excluded.jotform_modified,
                    last_synced=excluded.last_synced,
                    libanswers_message_id=excluded.libanswers_message_id
                """,
                (
                    state.jotform_id,
                    state.libanswers_ticket_id,
                    state.nocodb_record_id,
                    state.local_directory,
                    state.jotform_modified,
                    state.last_synced,
                    state.libanswers_message_id,
                ),
            )
            self._insert_events(connection, state.jotform_id, events)

    def mark_synced(self, jotform_id: str, jotform_modified: str, events=()) -> None:
        state = self.get(jotform_id)
        if state is None:
            return
        state.jotform_modified = jotform_modified
        state.last_synced = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        self.save_relationship(state, events)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect the synchronization database")
    parser.add_argument("command", choices=["history"])
    parser.add_argument("submission_id")
    parser.add_argument(
        "--db",
        default=os.environ.get(
            "STATE_DB_PATH", str(Path(os.environ.get("OUTPUT_DIR", "/data")) / "sync.sqlite3")
        ),
    )
    args = parser.parse_args(argv)
    if not Path(args.db).is_file():
        parser.error(f"database not found: {args.db}")
    history = SyncStateStore(args.db).events(args.submission_id)
    if not history:
        print(f"No events recorded for submission {args.submission_id}")
        return 1
    for item in history:
        print(f"{item['occurred_at']}  {item['event_type']}  [{item['basis']}]  "
              f"{json.dumps(item['details'], sort_keys=True)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
