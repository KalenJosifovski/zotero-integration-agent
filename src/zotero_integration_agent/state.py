"""Persist small, durable integration-agent state in SQLite."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ItemState:
    """Record the canonical note location and most recent processing result."""

    item_key: str
    relative_path: str
    source_fingerprint: str
    status: str


@dataclass(frozen=True, slots=True)
class RetryState:
    """Record one retryable analysis mode and its next eligible attempt."""

    item_key: str
    attempts: int
    next_attempt_at: datetime
    last_error: str
    kind: str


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
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS retry_schedule (
                item_key TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'analysis'
            )
            """
        )
        columns = {
            str(row[1])
            for row in self._connection.execute("PRAGMA table_info(retry_schedule)")
        }
        if "kind" not in columns:
            self._connection.execute(
                "ALTER TABLE retry_schedule ADD COLUMN kind TEXT NOT NULL DEFAULT 'analysis'"
            )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS source_deferral (
                item_key TEXT PRIMARY KEY,
                started_at TEXT NOT NULL
            )
            """
        )
        self._connection.commit()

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

    def schedule_retry(
        self,
        item_key: str,
        delay: timedelta,
        error: str,
        kind: str = "analysis",
        now: datetime | None = None,
    ) -> RetryState:
        """Schedule the next retry and return its durable state.

        :param item_key: Zotero item key with a retryable deadline
        :param delay: delay before the next attempt becomes eligible
        :param error: concise OMP deadline diagnostic
        :param kind: retry mode, either ``analysis`` or ``browser``
        :param now: current UTC time, supplied by tests when needed
        :returns: scheduled retry state
        """
        if kind not in {"analysis", "browser"}:
            raise ValueError("retry kind must be analysis or browser")
        current_time = now or datetime.now(UTC)
        previous = self.retry_state(item_key)
        attempts = (previous.attempts if previous and previous.kind == kind else 0) + 1
        next_attempt_at = current_time + delay
        state = RetryState(item_key, attempts, next_attempt_at, error[:1000], kind)
        self._connection.execute(
            """
            INSERT INTO retry_schedule (item_key, attempts, next_attempt_at, last_error, kind)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                attempts = excluded.attempts,
                next_attempt_at = excluded.next_attempt_at,
                last_error = excluded.last_error,
                kind = excluded.kind
            """,
            (
                item_key,
                attempts,
                next_attempt_at.isoformat(),
                state.last_error,
                state.kind,
            ),
        )
        self._connection.commit()
        return state

    def retry_state(self, item_key: str) -> RetryState | None:
        """Return retry state for one Zotero item, if any.

        :param item_key: Zotero item key
        :returns: retry state or ``None``
        """
        row = self._connection.execute(
            "SELECT item_key, attempts, next_attempt_at, last_error, kind "
            "FROM retry_schedule WHERE item_key = ?",
            (item_key,),
        ).fetchone()
        if not row:
            return None
        return RetryState(
            row[0], row[1], datetime.fromisoformat(row[2]), row[3], row[4]
        )

    def due_retry_keys(self, now: datetime | None = None) -> set[str]:
        """Return keys whose retry deadline has passed.

        :param now: current UTC time, supplied by tests when needed
        :returns: due retry item keys
        """
        current_time = now or datetime.now(UTC)
        rows = self._connection.execute(
            "SELECT item_key FROM retry_schedule WHERE next_attempt_at <= ?",
            (current_time.isoformat(),),
        ).fetchall()
        return {str(row[0]) for row in rows}

    def clear_retry(self, item_key: str) -> None:
        """Remove retry scheduling after success, terminal failure, or manual requeue.

        :param item_key: Zotero item key
        """
        self._connection.execute(
            "DELETE FROM retry_schedule WHERE item_key = ?", (item_key,)
        )
        self._connection.commit()

    def source_wait_elapsed(
        self, item_key: str, now: datetime | None = None
    ) -> timedelta:
        """Record or return elapsed time while waiting for a local source.

        :param item_key: Zotero item key awaiting a local attachment
        :param now: current UTC time, supplied by tests when needed
        :returns: elapsed time since the first unavailable-source observation
        """
        row = self._connection.execute(
            "SELECT started_at FROM source_deferral WHERE item_key = ?", (item_key,)
        ).fetchone()
        current_time = now or datetime.now(UTC)
        if row:
            return current_time - datetime.fromisoformat(row[0])
        self._connection.execute(
            "INSERT INTO source_deferral (item_key, started_at) VALUES (?, ?)",
            (item_key, current_time.isoformat()),
        )
        self._connection.commit()
        return timedelta()

    def clear_source_wait(self, item_key: str) -> None:
        """Remove a resolved local-source wait record.

        :param item_key: Zotero item key with a source now available or bypassed
        """
        self._connection.execute(
            "DELETE FROM source_deferral WHERE item_key = ?", (item_key,)
        )
        self._connection.commit()


def _timestamp() -> str:
    """Return current UTC timestamp.

    :returns: ISO-8601 timestamp
    """
    return datetime.now(UTC).isoformat()
