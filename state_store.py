import sqlite3
import time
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
