"""Tests for one-way Zotero-to-Wiki handoff behavior."""

import logging
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from zotero_integration_agent.bridge import QueuedItems, ZoteroItem
from zotero_integration_agent.config import Settings
from zotero_integration_agent.processor import (
    IDLE_POLL_SECONDS,
    PDF_ACQUISITION_GRACE_PERIOD,
    SOURCE_WAIT_LIMIT,
    BatchOutcome,
    _has_full_text_source,
    _can_use_browser_fallback,
    _record_failure,
    _process_item,
    requeue_eligible_needs,
    _wait_for_local_source,
    process_batch,
    run_forever,
)
from zotero_integration_agent.omp import OmpDeadlineError, OmpError
from zotero_integration_agent.state import StateStore


PROJECT_DIR = Path(__file__).parents[1]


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
        item_type="webpage",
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
        item_type=item.item_type,
    )


def make_ready_item(root: Path, item_key: str = "ABCD1234") -> ZoteroItem:
    """Build a pending item with a readable local PDF.

    :param root: temporary directory containing the PDF fixture
    :param item_key: stable item key for this fixture
    :returns: representative ready item
    """
    pdf_path = root / f"{item_key}.pdf"
    pdf_path.write_bytes(b"%PDF")
    item = make_item()
    return ZoteroItem(
        library_id=item.library_id,
        item_key=item_key,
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
        item_type=item.item_type,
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
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            ready_item = make_ready_item(root)

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch("zotero_integration_agent.processor.analyse_item") as analyse,
                patch("zotero_integration_agent.processor._commit_analysis") as commit,
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    [make_waiting_item(), ready_item], []
                )
                analyse.return_value = {}
                outcome = process_batch(settings, logging.getLogger(__name__))

        assert outcome.analysed == 1
        assert outcome.deferred == 1
        assert commit.call_args.args[0] == ready_item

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
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch.object(
                    StateStore,
                    "source_wait_elapsed",
                    return_value=PDF_ACQUISITION_GRACE_PERIOD,
                ),
                patch("zotero_integration_agent.processor.analyse_item") as analyse,
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    [make_item()], []
                )
                outcome = process_batch(settings, logging.getLogger(__name__))

        assert outcome.state_changes == 1
        analyse.assert_not_called()
        bridge_client.return_value.apply.assert_called_once_with(
            make_item(), [], "ai/needs-fulltext"
        )

    def test_source_less_webpage_uses_controlled_browser_fallback(self) -> None:
        """Analyse eligible web-native content through its canonical URL after grace."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            item = ZoteroItem(
                library_id=1,
                item_key="WEBPAGE1",
                title="A web page",
                creators=[],
                fields={"url": "https://example.com/post"},
                tags=["ai/pending"],
                attachments=[],
                item_type="webpage",
            )
            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch.object(
                    StateStore,
                    "source_wait_elapsed",
                    return_value=PDF_ACQUISITION_GRACE_PERIOD,
                ),
                patch(
                    "zotero_integration_agent.processor.analyse_item",
                    return_value={"classification": {"source_usable": False}},
                ) as analyse,
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    [item], []
                )
                outcome = process_batch(settings, logging.getLogger(__name__))

        assert outcome.state_changes == 1
        analyse.assert_called_once()
        assert analyse.call_args.kwargs["browser_fallback"] is True
        bridge_client.return_value.apply.assert_called_once_with(
            item, [], "ai/needs-fulltext"
        )

    def test_journal_without_local_pdf_cannot_use_browser_fallback(self) -> None:
        """Keep journal-like records local-PDF-only despite a canonical web URL."""
        item = ZoteroItem(
            library_id=1,
            item_key="JOURNAL1",
            title="A journal article",
            creators=[],
            fields={"url": "https://example.com/article"},
            tags=["ai/pending"],
            attachments=[],
            item_type="journalArticle",
        )

        assert not _can_use_browser_fallback(item)

    def test_web_native_snapshot_is_accepted_with_small_text_floor(self) -> None:
        """Accept web-native extracted text without the former 10 KB cutoff."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            snapshot = root / "article.html"
            snapshot.write_text("<html></html>", encoding="utf-8")
            extracted_text = root / ".zotero-ft-cache"
            extracted_text.write_text("x" * 200, encoding="utf-8")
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
                item_type="blogPost",
            )

            accepted = _has_full_text_source(snapshot_item)

        assert accepted

    def test_journal_snapshot_requires_a_pdf(self) -> None:
        """Reject a journal landing-page snapshot even when its text is substantial."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            snapshot = root / "article.html"
            snapshot.write_text("<html></html>", encoding="utf-8")
            (root / ".zotero-ft-cache").write_text("x" * 5_000, encoding="utf-8")
            item = make_item()
            journal_item = ZoteroItem(
                library_id=item.library_id,
                item_key=item.item_key,
                title=item.title,
                creators=item.creators,
                fields=item.fields,
                tags=item.tags,
                attachments=[{"content_type": "text/html", "path": str(snapshot)}],
                item_type="journalArticle",
            )

            accepted = _has_full_text_source(journal_item)

        assert not accepted

    def test_new_item_waits_for_pdf_acquisition(self) -> None:
        """Defer a new item briefly to allow automatic PDF retrieval."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = StateStore(Path(temporary_directory) / "state.sqlite")
            with patch.object(store, "source_wait_elapsed", return_value=timedelta()):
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

    def test_batch_runs_only_selected_analyses_concurrently(self) -> None:
        """Run no more than the configured analysis-worker limit in parallel."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            items = [
                make_ready_item(root, item_key)
                for item_key in ("READY001", "READY002", "READY003")
            ]
            active = 0
            maximum_active = 0
            lock = threading.Lock()

            def analyse_concurrently(
                *_args: object, **_kwargs: object
            ) -> dict[str, object]:
                nonlocal active, maximum_active
                with lock:
                    active += 1
                    maximum_active = max(maximum_active, active)
                time.sleep(0.05)
                with lock:
                    active -= 1
                return {}

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch(
                    "zotero_integration_agent.processor.analyse_item",
                    side_effect=analyse_concurrently,
                ) as analyse,
                patch("zotero_integration_agent.processor._commit_analysis"),
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    items, []
                )
                outcome = process_batch(
                    settings, logging.getLogger(__name__), max_workers=2
                )

        assert outcome.analysed == 2
        assert analyse.call_count == 2
        assert maximum_active == 2

    def test_failed_analysis_does_not_stop_other_selected_items(self) -> None:
        """Mark one failed item and commit another result from the same batch."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            failed_item = make_ready_item(root, "FAILED01")
            ready_item = make_ready_item(root, "READY001")

            def analyse_or_fail(
                item: ZoteroItem, *_args: object, **_kwargs: object
            ) -> dict[str, object]:
                if item.item_key == failed_item.item_key:
                    raise OmpError("synthetic OMP failure")
                return {}

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch(
                    "zotero_integration_agent.processor.analyse_item",
                    side_effect=analyse_or_fail,
                ),
                patch("zotero_integration_agent.processor._commit_analysis") as commit,
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    [failed_item, ready_item], []
                )
                outcome = process_batch(
                    settings, logging.getLogger(__name__), max_workers=2
                )

        assert outcome.analysed == 1
        assert outcome.failed == 1
        assert commit.call_args.args[0] == ready_item
        assert bridge_client.return_value.apply.call_args.args[0] == failed_item
        assert bridge_client.return_value.apply.call_args.args[2] == "ai/failed"

    def test_due_retry_is_processed_before_ordinary_pending_work(self) -> None:
        """Prioritise a due transient deadline retry over the ordinary backlog."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            ready_retry_item = make_ready_item(root, "RETRY001")
            retry_item = ZoteroItem(
                library_id=ready_retry_item.library_id,
                item_key=ready_retry_item.item_key,
                title=ready_retry_item.title,
                creators=ready_retry_item.creators,
                fields=ready_retry_item.fields,
                tags=["ai/retry"],
                attachments=ready_retry_item.attachments,
                item_type=ready_retry_item.item_type,
            )
            pending_item = make_ready_item(root, "PENDING1")
            store = StateStore(settings.state_path)
            store.schedule_retry(retry_item.item_key, timedelta(seconds=-1), "deadline")
            store.close()

            with (
                patch(
                    "zotero_integration_agent.processor.BridgeClient"
                ) as bridge_client,
                patch(
                    "zotero_integration_agent.processor.analyse_item", return_value={}
                ),
                patch("zotero_integration_agent.processor._commit_analysis") as commit,
            ):
                bridge_client.return_value.queued_items.return_value = QueuedItems(
                    [pending_item], [retry_item]
                )
                process_batch(settings, logging.getLogger(__name__), max_workers=1)

        assert commit.call_args.args[0] == retry_item

    def test_deadline_is_scheduled_as_retry_before_terminal_failure(self) -> None:
        """Give deadline failures a bounded automatic retry state."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            store = StateStore(root / "state.sqlite")
            client = Mock()
            retry_scheduled = _record_failure(
                make_item(),
                client,
                store,
                logging.getLogger(__name__),
                OmpDeadlineError("deadline exceeded"),
            )
            state = store.retry_state("ABCD1234")
            store.close()

        assert retry_scheduled == 1
        assert state is not None and state.attempts == 1
        assert client.apply.call_args.args[2] == "ai/retry"

    def test_browser_fallback_retries_once_then_requires_fulltext(self) -> None:
        """Treat repeated browser access failure as missing content, not ai/failed."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            store = StateStore(root / "state.sqlite")
            client = Mock()
            first = _record_failure(
                make_item(),
                client,
                store,
                logging.getLogger(__name__),
                OmpError("browser unavailable"),
                browser_fallback=True,
            )
            second = _record_failure(
                make_item(),
                client,
                store,
                logging.getLogger(__name__),
                OmpError("browser unavailable"),
                browser_fallback=True,
            )
            store.close()

        assert first == 1
        assert second == 1
        assert client.apply.call_args.args[2] == "ai/needs-fulltext"

    def test_requeue_eligible_needs_dry_run_does_not_change_zotero(self) -> None:
        """Report qualifying historical web snapshots before their explicit migration."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            support_dir = root / "support"
            support_dir.mkdir()
            (support_dir / "bridge-token").write_text("token\n", encoding="utf-8")
            settings = Settings(PROJECT_DIR, support_dir, root / "wiki")
            snapshot = root / "article.html"
            snapshot.write_text("<html></html>", encoding="utf-8")
            (root / ".zotero-ft-cache").write_text("x" * 200, encoding="utf-8")
            item = make_item()
            eligible_item = ZoteroItem(
                library_id=item.library_id,
                item_key=item.item_key,
                title=item.title,
                creators=item.creators,
                fields=item.fields,
                tags=["ai/needs-fulltext"],
                attachments=[{"content_type": "text/html", "path": str(snapshot)}],
                item_type="webpage",
            )
            with patch(
                "zotero_integration_agent.processor.BridgeClient"
            ) as bridge_client:
                bridge_client.return_value.needs_fulltext_items.return_value = [
                    eligible_item
                ]
                outcome = requeue_eligible_needs(
                    settings, logging.getLogger(__name__), dry_run=True
                )

        assert outcome == "Would requeue 1 items: ABCD1234."
        bridge_client.return_value.apply.assert_not_called()

    def test_idle_supervisor_waits_ten_minutes_before_next_queue_scan(self) -> None:
        """Avoid repeated Zotero checks when the worker has no progress to make."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            settings = Settings(PROJECT_DIR, root / "support", root / "wiki")
            sleep = Mock(side_effect=StopIteration)
            with patch(
                "zotero_integration_agent.processor.process_batch",
                return_value=BatchOutcome(),
            ):
                with self.assertRaises(StopIteration):
                    run_forever(settings, logging.getLogger(__name__), sleep=sleep)

        sleep.assert_called_once_with(IDLE_POLL_SECONDS)
