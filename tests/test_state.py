"""Tests for minimal durable processing state."""

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from zotero_integration_agent.state import ItemState, StateStore


class StateStoreTests(unittest.TestCase):
    """Verify state records retain paths without source content."""

    def test_save_replaces_existing_item_state(self) -> None:
        """Update same item record instead of creating duplicate jobs."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            store.save(
                ItemState("ABCD1234", "01_Literature/one.md", "first", "ai/processed")
            )
            store.save(
                ItemState("ABCD1234", "01_Literature/two.md", "second", "ai/review")
            )
            state = store.get("ABCD1234")
            store.close()

        assert state == ItemState(
            "ABCD1234", "01_Literature/two.md", "second", "ai/review"
        )

    def test_source_wait_tracks_first_unavailable_observation(self) -> None:
        """Retain the first source wait time across repeated worker runs."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            start = datetime(2026, 7, 31, tzinfo=UTC)
            store.source_wait_elapsed("ABCD1234", start)
            elapsed = store.source_wait_elapsed("ABCD1234", start + timedelta(hours=25))
            store.close()

        assert elapsed == timedelta(hours=25)

    def test_retry_schedule_tracks_attempts_and_due_time(self) -> None:
        """Retain retry count and expose a retry once its delay elapses."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            start = datetime(2026, 8, 2, tzinfo=UTC)
            state = store.schedule_retry(
                "ABCD1234", timedelta(minutes=15), "deadline", now=start
            )
            due = store.due_retry_keys(start + timedelta(minutes=15))
            store.close()

        assert state.attempts == 1
        assert due == {"ABCD1234"}
