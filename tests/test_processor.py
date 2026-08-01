"""Tests for one-way Zotero-to-Wiki handoff behavior."""

import logging
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.config import Settings
from zotero_integration_agent.processor import (
    PDF_ACQUISITION_GRACE_PERIOD,
    SOURCE_WAIT_LIMIT,
    _has_full_text_source,
    _process_item,
    _wait_for_local_source,
    process_one,
)
from zotero_integration_agent.state import StateStore


def make_item() -> ZoteroItem:
    """Build a pending Zotero item.

    :returns: representative pending item
    """
    return ZoteroItem(
        library_id=1,
        item_key="ABCD1234",
        title="A source title",
        creators=[],
        fields={},
        tags=["ai/pending"],
        attachments=[],
    )


def make_waiting_item() -> ZoteroItem:
    """Build an item whose expected local attachment is not downloaded.

    :returns: representative deferred Zotero item
    """
    item = make_item()
    return ZoteroItem(
        library_id=item.library_id,
        item_key="WAITING1",
        title=item.title,
        creators=item.creators,
        fields=item.fields,
        tags=item.tags,
        attachments=[
            {
                "content_type": "application/pdf",
                "path": "",
                "requires_local_file": "true",
            }
        ],
    )


class ProcessorTests(unittest.TestCase):
    """Verify existing Markdown notes are strict one-way handoffs."""

    def test_existing_note_is_marked_handed_off_without_omp_or_rewrite(self) -> None:
        """Skip a requeued item while preserving its Markdown contents exactly."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            vault_dir = root / "wiki"
            note_path = vault_dir / "01_Literature/renamed-by-wiki--ABCD1234.md"
            note_path.parent.mkdir(parents=True)
            original = "# Owned by the Wiki Agent\n"
            note_path.write_text(original, encoding="utf-8")
            settings = Settings(root, root / "support", vault_dir)
            store = StateStore(settings.state_path)
            client = Mock()

            with patch("zotero_integration_agent.processor.analyse_item") as analyse:
                outcome = _process_item(
                    make_item(), client, store, settings, logging.getLogger(__name__)
                )

            store.close()

            assert outcome == "Skipped ABCD1234: already handed off."
            assert note_path.read_text(encoding="utf-8") == original
            analyse.assert_not_called()
            client.apply.assert_called_once()
            assert client.apply.call_args.args[1:3] == ([], "ai/handed-off")

    def test_deferred_attachment_does_not_block_ready_item(self) -> None:
        """Process a ready item when an earlier pending item is still downloading."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(root, support_dir, root / "wiki")
            pdf_path = root / "article.pdf"
            pdf_path.write_bytes(b"%PDF")
            item = make_item()
            ready_item = ZoteroItem(
                library_id=item.library_id,
                item_key=item.item_key,
                title=item.title,
                creators=item.creators,
                fields=item.fields,
                tags=item.tags,
                attachments=[
                    {
                        "content_type": "application/pdf",
                        "path": str(pdf_path),
                        "requires_local_file": "true",
                    }
                ],
            )

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch("zotero_integration_agent.processor._process_item") as process,
            ):
                bridge_client.return_value.pending_items.return_value = [
                    make_waiting_item(),
                    ready_item,
                ]
                process.return_value = "Processed ABCD1234 as ai/processed."
                outcome = process_one(settings, logging.getLogger(__name__))

        assert outcome == "Processed ABCD1234 as ai/processed."
        assert process.call_args.args[0] == ready_item

    def test_expired_attachment_wait_stops_deferring(self) -> None:
        """Stop deferring when a local attachment has waited for 24 hours."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            with patch.object(
                store, "source_wait_elapsed", return_value=SOURCE_WAIT_LIMIT
            ):
                should_wait = _wait_for_local_source(make_waiting_item(), store)
            store.close()

        assert not should_wait

    def test_missing_full_text_is_marked_without_creating_a_note(self) -> None:
        """Stop a source-less item without calling the note-generation path."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(root, support_dir, root / "wiki")

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch.object(
                    StateStore,
                    "source_wait_elapsed",
                    return_value=PDF_ACQUISITION_GRACE_PERIOD,
                ),
                patch("zotero_integration_agent.processor._process_item") as process,
            ):
                bridge_client.return_value.pending_items.return_value = [make_item()]
                outcome = process_one(settings, logging.getLogger(__name__))

        assert outcome == "Needs full text: ABCD1234"
        process.assert_not_called()
        bridge_client.return_value.apply.assert_called_once_with(
            make_item(), [], "ai/needs-fulltext"
        )

    def test_substantive_snapshot_is_accepted_as_full_text(self) -> None:
        """Accept only a sufficiently large extracted snapshot-text cache."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            snapshot = root / "article.html"
            snapshot.write_text("<html></html>", encoding="utf-8")
            extracted_text = root / ".zotero-ft-cache"
            extracted_text.write_text("x" * 10_000, encoding="utf-8")
            item = make_item()
            snapshot_item = ZoteroItem(
                library_id=item.library_id,
                item_key=item.item_key,
                title=item.title,
                creators=item.creators,
                fields=item.fields,
                tags=item.tags,
                attachments=[
                    {
                        "content_type": "text/html",
                        "path": str(snapshot),
                        "requires_local_file": "true",
                    }
                ],
            )

            accepted = _has_full_text_source(snapshot_item)

        assert accepted

    def test_new_item_waits_for_pdf_acquisition(self) -> None:
        """Defer a new item briefly to allow automatic PDF retrieval."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            with patch.object(
                store, "source_wait_elapsed", return_value=timedelta()
            ):
                should_wait = _wait_for_local_source(make_item(), store)
            store.close()

        assert should_wait

    def test_pdf_acquisition_grace_stops_deferring_after_expiry(self) -> None:
        """Stop deferring an item when the PDF-acquisition grace period expires."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            with patch.object(
                store,
                "source_wait_elapsed",
                return_value=PDF_ACQUISITION_GRACE_PERIOD,
            ):
                should_wait = _wait_for_local_source(make_item(), store)
            store.close()

        assert not should_wait
