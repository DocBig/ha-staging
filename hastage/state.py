"""Zustand in SQLite: Verlauf und vorgemerkter Neustart."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY,
    ts       TEXT NOT NULL,
    project  TEXT NOT NULL,
    action   TEXT NOT NULL,
    ok       INTEGER NOT NULL,
    summary  TEXT NOT NULL DEFAULT '',
    backup   TEXT,
    src_hash TEXT
);
CREATE INDEX IF NOT EXISTS events_project ON events(project, id);
CREATE TABLE IF NOT EXISTS pending_restart (
    project TEXT PRIMARY KEY,
    ts      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS git_pull (
    project   TEXT PRIMARY KEY,
    sha       TEXT NOT NULL,
    subject   TEXT NOT NULL,
    commit_ts TEXT NOT NULL,
    src_hash  TEXT NOT NULL,
    ts        TEXT NOT NULL,
    test_branch TEXT NOT NULL DEFAULT ''
);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class State:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "state.db"
        with closing(self._conn()) as c:
            c.executescript(SCHEMA)
            # Datenbanken aus 2.2.x kennen die Spalte noch nicht
            if "test_branch" not in {r["name"] for r in c.execute("PRAGMA table_info(git_pull)")}:
                try:
                    c.execute("ALTER TABLE git_pull ADD COLUMN test_branch TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):  # Weboberfläche und CLI gleichzeitig gestartet
                        raise

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def add_event(self, project: str, action: str, ok: bool, summary: str = "",
                  backup: str | None = None, src_hash: str | None = None) -> None:
        with closing(self._conn()) as c, c:
            c.execute(
                "INSERT INTO events(ts, project, action, ok, summary, backup, src_hash) "
                "VALUES (?,?,?,?,?,?,?)",
                (now(), project, action, int(ok), summary, backup, src_hash),
            )

    def last_deploy(self, project: str):
        with closing(self._conn()) as c:
            return c.execute(
                "SELECT * FROM events WHERE project=? AND ok=1 AND src_hash IS NOT NULL "
                "AND action IN ('deploy','rollback','dry-run') ORDER BY id DESC LIMIT 1", (project,)).fetchone()

    def last_event(self, project: str):
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM events WHERE project=? ORDER BY id DESC LIMIT 1",
                             (project,)).fetchone()

    def state_event(self, project: str):
        """Letzte Aktion, die den Zustand bestimmt: Ein gescheiterter Abruf lässt das Staging unberührt."""
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM events WHERE project=? AND NOT (action='pull' AND ok=0) "
                             "ORDER BY id DESC LIMIT 1", (project,)).fetchone()

    def set_pull(self, project: str, sha: str, subject: str, commit_ts: str, src_hash: str,
                 test_branch: str = "") -> None:
        """test_branch: leer, wenn der Standard-Zweig aus der Projektdatei geholt wurde."""
        with closing(self._conn()) as c, c:
            c.execute("INSERT OR REPLACE INTO git_pull(project, sha, subject, commit_ts, src_hash, ts, test_branch) "
                      "VALUES (?,?,?,?,?,?,?)", (project, sha, subject, commit_ts, src_hash, now(), test_branch))

    def last_pull(self, project: str):
        """Commit und Staging-Hash des letzten Abrufs aus Git."""
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM git_pull WHERE project=?", (project,)).fetchone()

    def history(self, project: str | None = None, limit: int = 20):
        with closing(self._conn()) as c:
            if project:
                q = c.execute("SELECT * FROM events WHERE project=? ORDER BY id DESC LIMIT ?",
                              (project, limit))
            else:
                q = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
            return q.fetchall()

    def mark_restart(self, project: str) -> None:
        with closing(self._conn()) as c, c:
            c.execute("INSERT OR REPLACE INTO pending_restart(project, ts) VALUES (?,?)",
                      (project, now()))

    def pending_restart(self) -> list[sqlite3.Row]:
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM pending_restart ORDER BY ts").fetchall()

    def clear_restart(self, projects: dict[str, str] | None = None) -> None:
        """Ohne Argument alles löschen, sonst nur Vormerkungen, die seitdem nicht erneuert wurden."""
        with closing(self._conn()) as c, c:
            if projects is None:
                c.execute("DELETE FROM pending_restart")
            else:
                for name, ts in projects.items():
                    c.execute("DELETE FROM pending_restart WHERE project=? AND ts<=?", (name, ts))

    def last_restart_failure(self):
        with closing(self._conn()) as c:
            row = c.execute("SELECT * FROM events WHERE action='restart' ORDER BY id DESC LIMIT 1").fetchone()
            return row if row and not row["ok"] else None
