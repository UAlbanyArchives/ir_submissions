import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class SyncState:
    jotform_id: str
    libanswers_ticket_id: Optional[str] = None
    nocodb_record_id: Optional[str] = None
    local_directory: str = ""
    jotform_modified: str = ""
    last_synced: str = ""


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

    def mark_step(self, jotform_id: str, jotform_modified: str, step: str) -> None:
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """INSERT OR IGNORE INTO submission_progress
                   (jotform_id, jotform_modified, step) VALUES (?, ?, ?)""",
                (jotform_id, jotform_modified, step),
            )

    def prepare_notification(
        self, jotform_id: str, jotform_modified: str, ticket_id: str,
        record_id: str, ticket_details: str,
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
                          local_directory, jotform_modified, last_synced
                   FROM synchronization_state WHERE jotform_id = ?""",
                (jotform_id,),
            ).fetchone()
        return SyncState(*row) if row else None

    def save_relationship(self, state: SyncState) -> None:
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """
                INSERT INTO synchronization_state (
                    jotform_id, libanswers_ticket_id, nocodb_record_id,
                    local_directory, jotform_modified, last_synced
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(jotform_id) DO UPDATE SET
                    libanswers_ticket_id=excluded.libanswers_ticket_id,
                    nocodb_record_id=excluded.nocodb_record_id,
                    local_directory=excluded.local_directory,
                    jotform_modified=excluded.jotform_modified,
                    last_synced=excluded.last_synced
                """,
                (
                    state.jotform_id,
                    state.libanswers_ticket_id,
                    state.nocodb_record_id,
                    state.local_directory,
                    state.jotform_modified,
                    state.last_synced,
                ),
            )

    def mark_synced(self, jotform_id: str, jotform_modified: str) -> None:
        state = self.get(jotform_id)
        if state is None:
            return
        state.jotform_modified = jotform_modified
        state.last_synced = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        self.save_relationship(state)
