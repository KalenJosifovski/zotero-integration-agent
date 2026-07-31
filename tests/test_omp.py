"""Tests for local-first OMP source selection."""

import json
import tempfile
import unittest
from pathlib import Path

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.omp import _prompt, _sources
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
    )


class OmpSourceTests(unittest.TestCase):
    """Verify the agent receives the best available saved Zotero source."""

    def test_snapshot_cache_precedes_raw_html(self) -> None:
        """Prefer Zotero's extracted snapshot text over the raw HTML file."""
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
            "url": "https://example.com/source",
        }

    def test_prompt_requires_local_sources_before_browser(self) -> None:
        """State local-first evidence handling in the OMP instruction."""
        vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)
        prompt = _prompt(make_item([]), vocabulary, "")
        payload = json.loads(prompt.split("\n\n")[-1])

        assert (
            "Do not use the browser while any readable local source exists." in prompt
        )
        assert payload["sources"]["url"] == "https://example.com/source"

    def test_raw_snapshot_html_is_used_without_extracted_text(self) -> None:
        """Use the saved snapshot HTML when Zotero has no text cache."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            snapshot = Path(temporary_directory) / "article.html"
            snapshot.write_text(
                "<html><body>Saved page</body></html>", encoding="utf-8"
            )
            sources = _sources(
                make_item([{"content_type": "text/html", "path": str(snapshot)}])
            )

        assert sources["snapshot_text_paths"] == []
        assert sources["snapshot_html_paths"] == [str(snapshot)]
