"""Tests for minimal durable processing state."""

import tempfile
import unittest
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
