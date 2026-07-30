"""Persist small, durable integration-agent state in SQLite."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ItemState:
    """Record the canonical note location and most recent processing result."""

    item_key: str
    relative_path: str
    source_fingerprint: str
    status: str


class StateStore:
    """Own durable state without retaining source text or OMP responses."""

    def __init__(self, path: Path):
        """Open state database and initialise schema.

        :param path: SQLite database path
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS item_state (
                item_key TEXT PRIMARY KEY,
                relative_path TEXT NOT NULL,
                source_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_error TEXT
            )
            """
        )

    def close(self) -> None:
        """Close SQLite connection."""
        self._connection.close()

    def get(self, item_key: str) -> ItemState | None:
        """Return prior state for item.

        :param item_key: Zotero item key
        :returns: state record or `None`
        """
        row = self._connection.execute(
            "SELECT item_key, relative_path, source_fingerprint, status "
            "FROM item_state WHERE item_key = ?",
            (item_key,),
        ).fetchone()
        return ItemState(*row) if row else None

    def save(self, state: ItemState) -> None:
        """Insert or update successful item state.

        :param state: state record to persist
        """
        self._connection.execute(
            """
            INSERT INTO item_state (item_key, relative_path, source_fingerprint, status, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                relative_path = excluded.relative_path,
                source_fingerprint = excluded.source_fingerprint,
                status = excluded.status,
                updated_at = excluded.updated_at,
                last_error = NULL
            """,
            (
                state.item_key,
                state.relative_path,
                state.source_fingerprint,
                state.status,
                _timestamp(),
            ),
        )
        self._connection.commit()

    def record_failure(self, item_key: str, error: str) -> None:
        """Record concise failure diagnostics for manual requeueing.

        :param item_key: Zotero item key
        :param error: concise processing failure message
        """
        self._connection.execute(
            """
            INSERT INTO item_state
                (item_key, relative_path, source_fingerprint, status, updated_at, last_error)
            VALUES (?, '', '', 'ai/failed', ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at,
                last_error = excluded.last_error
            """,
            (item_key, _timestamp(), error[:1000]),
        )
        self._connection.commit()


def _timestamp() -> str:
    """Return current UTC timestamp.

    :returns: ISO-8601 timestamp
    """
    return datetime.now(UTC).isoformat()
