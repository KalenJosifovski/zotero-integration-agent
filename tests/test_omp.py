"""Tests for local-first OMP source selection."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.omp import (
    OmpDeadlineError,
    analyse_item,
    _prompt,
    _run_omp,
    _sources,
)
from zotero_integration_agent.tags import TagVocabulary


VOCABULARY_PATH = Path(__file__).parents[1] / "config" / "tag-vocabulary.json"


def make_item(attachments: list[dict[str, str]]) -> ZoteroItem:
    """Build an item with a local URL and supplied attachments.

    :param attachments: attachment descriptors returned by the local bridge
    :returns: representative Zotero item
    """
    return ZoteroItem(
        library_id=1,
        item_key="ABCD1234",
        title="A source title",
        creators=[],
        fields={"url": "https://example.com/source"},
        tags=["ai/pending"],
        attachments=attachments,
        item_type="webpage",
    )


class OmpSourceTests(unittest.TestCase):
    """Verify the agent receives the best available saved Zotero source."""

    def test_snapshot_cache_is_used_with_a_pdf(self) -> None:
        """Supply saved PDF and extracted snapshot text as local sources."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            snapshot = root / "article.html"
            snapshot.write_text(
                "<html><body>Saved page</body></html>", encoding="utf-8"
            )
            extracted_text = root / ".zotero-ft-cache"
            extracted_text.write_text("Saved page text", encoding="utf-8")
            pdf = root / "article.pdf"
            pdf.write_bytes(b"%PDF-1.7")
            sources = _sources(
                make_item(
                    [
                        {"content_type": "text/html", "path": str(snapshot)},
                        {"content_type": "application/pdf", "path": str(pdf)},
                    ]
                )
            )

        assert sources == {
            "pdf_paths": [str(pdf)],
            "snapshot_text_paths": [str(extracted_text)],
            "snapshot_html_paths": [],
            "url": "",
        }

    def test_local_prompt_forbids_browser_fallback(self) -> None:
        """Require analysis to use only supplied local sources and metadata."""
        vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)
        prompt = _prompt(make_item([]), vocabulary, "")
        payload = json.loads(prompt.split("\n\n")[-1])

        assert "Do not use a browser" in prompt
        assert payload["sources"]["url"] == ""

    def test_browser_fallback_prompt_allows_only_the_canonical_url(self) -> None:
        """Expose the canonical URL only in the controlled web-native fallback."""
        vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)
        prompt = _prompt(make_item([]), vocabulary, "", browser_fallback=True)
        payload = json.loads(prompt.split("\n\n")[-1])

        assert "Open only sources.url" in prompt
        assert '"source_usable":true' in prompt
        assert payload["sources"]["url"] == "https://example.com/source"

    def test_raw_snapshot_html_is_not_supplied_without_extracted_text(self) -> None:
        """Exclude a raw snapshot when Zotero has no extracted-text cache."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            snapshot = Path(temporary_directory) / "article.html"
            snapshot.write_text(
                "<html><body>Saved page</body></html>", encoding="utf-8"
            )
            sources = _sources(
                make_item([{"content_type": "text/html", "path": str(snapshot)}])
            )

        assert sources["snapshot_text_paths"] == []
        assert sources["snapshot_html_paths"] == []

    def test_omp_timeout_becomes_isolated_omp_error(self) -> None:
        """Translate a subprocess timeout into the worker's recoverable error type."""
        vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)
        with patch(
            "zotero_integration_agent.omp.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["omp"], 620),
        ) as run:
            with self.assertRaises(OmpDeadlineError):
                _run_omp(make_item([]), vocabulary, "omp", "model", "")

        assert run.call_args.kwargs["timeout"] == 900
        assert "--max-time=15m" in run.call_args.args[0]

    def test_corrections_share_one_fifteen_minute_budget(self) -> None:
        """Do not let a correction call extend an item's 15-minute queue slot."""
        vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)
        with (
            patch(
                "zotero_integration_agent.omp._run_omp",
                return_value="not json",
            ) as run_omp,
            patch(
                "zotero_integration_agent.omp.time.monotonic",
                side_effect=[0, 0, 901],
            ),
        ):
            with self.assertRaises(OmpDeadlineError):
                analyse_item(make_item([]), vocabulary, "omp", "model", corrections=1)

        run_omp.assert_called_once()
