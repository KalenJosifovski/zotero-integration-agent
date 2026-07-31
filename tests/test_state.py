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
