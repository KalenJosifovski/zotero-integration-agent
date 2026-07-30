"""Tests for canonical Obsidian literature-note rendering."""

import unittest

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.markdown import note_filename, obsidian_uri, render_note


def make_item() -> ZoteroItem:
    """Build representative Zotero item.

    :returns: Zotero item fixture
    """
    return ZoteroItem(
        library_id=1,
        item_key="ABCD1234",
        title="Protein Design: An Overview",
        creators=[{"first_name": "Jane", "last_name": "Smith"}],
        fields={"date": "2025-05-10", "DOI": "10.1000/example", "url": ""},
        tags=["ai/pending"],
        attachments=[],
    )


def make_result() -> dict[str, object]:
    """Build validated-result-shaped fixture.

    :returns: structured result fixture
    """
    return {
        "classification": {"subject_tags": ["topic/chemistry"], "needs_review": False},
        "note": {
            "summary": "Summary.",
            "key_findings": ["Finding."],
            "methods": "Method.",
            "limitations": "Limitation.",
            "why_it_matters": "Importance.",
            "related_notes": ["Protein Engineering"],
        },
    }


class MarkdownTests(unittest.TestCase):
    """Verify stable note paths and user-note preservation."""

    def test_filename_includes_stable_zotero_key(self) -> None:
        """Include Zotero key even when title-derived slug changes later."""
        assert note_filename(make_item()).endswith("--ABCD1234.md")

    def test_render_preserves_my_notes(self) -> None:
        """Preserve user-owned tail while replacing generated sections."""
        existing = "# Old\n\n## My Notes\n\nMy experimental thought.\n"
        rendered = render_note(make_item(), make_result(), existing)

        assert "## Summary\nSummary." in rendered
        assert "## My Notes\nMy experimental thought." in rendered
        assert "zotero_uri: zotero://select/library/items/ABCD1234" in rendered

    def test_render_preserves_created_date(self) -> None:
        """Keep original note creation date while refreshing generated content."""
        existing = "---\ncreated: 2026-01-15\n---\n\n## My Notes\n\nKeep this.\n"
        rendered = render_note(make_item(), make_result(), existing)

        assert "created: 2026-01-15" in rendered

    def test_obsidian_uri_targets_wiki_vault(self) -> None:
        """Create URI for configured Obsidian vault name."""
        assert obsidian_uri("01_Literature/example.md").startswith(
            "obsidian://open?vault=wiki"
        )
