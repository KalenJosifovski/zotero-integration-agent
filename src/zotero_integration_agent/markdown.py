"""Render canonical Obsidian literature notes and Zotero pointer notes."""

import json
import re
import unicodedata
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from zotero_integration_agent.bridge import ZoteroItem


MY_NOTES_HEADING = "## My Notes"


def note_filename(item: ZoteroItem) -> str:
    """Return stable, human-readable filename ending in Zotero item key.

    :param item: source Zotero item
    :returns: safe Markdown filename
    """
    slug = _slug(item.title) or "zotero-item"
    return f"{slug}--{item.item_key}.md"


def render_note(
    item: ZoteroItem,
    result: dict[str, object],
    existing: str | None = None,
) -> str:
    """Render canonical Markdown while retaining user-authored notes.

    :param item: source Zotero item
    :param result: validated OMP result
    :param existing: existing Markdown content, if any
    :returns: complete Markdown literature note
    """
    classification = _mapping(result, "classification")
    note = _mapping(result, "note")
    tags = _string_list(classification, "subject_tags")
    frontmatter = _frontmatter(item, tags, _created_date(existing))
    related = _string_list(note, "related_notes")
    related_lines = "\n".join(f"- [[{entry}]]" for entry in related) or "- None yet"
    key_findings = _string_list(note, "key_findings")
    finding_lines = "\n".join(f"- {entry}" for entry in key_findings) or "- Not stated"
    user_notes = _my_notes(existing)
    return "\n".join(
        [
            frontmatter,
            "",
            f"# {item.title}",
            "",
            "## Summary",
            str(note["summary"]).strip() or "Not stated",
            "",
            "## Key findings",
            finding_lines,
            "",
            "## Methods",
            str(note["methods"]).strip() or "Not stated",
            "",
            "## Limitations",
            str(note["limitations"]).strip() or "Not stated",
            "",
            "## Why it matters",
            str(note["why_it_matters"]).strip() or "Not stated",
            "",
            "## Related notes",
            related_lines,
            "",
            MY_NOTES_HEADING,
            user_notes,
            "",
        ]
    )


def obsidian_uri(relative_path: str) -> str:
    """Build URI that opens canonical note in Kalen's Obsidian vault.

    :param relative_path: note path relative to wiki vault
    :returns: Obsidian open URI
    """
    return f"obsidian://open?{urlencode({'vault': 'wiki', 'file': relative_path})}"


def pointer_html(relative_path: str) -> str:
    """Render compact, identifiable Zotero child note.

    :param relative_path: canonical note path relative to wiki vault
    :returns: Zotero note HTML
    """
    uri = obsidian_uri(relative_path)
    return (
        "<!-- zotero-integration-agent -->"
        "<h1>AI Literature Note</h1>"
        f'<p><a href="{uri}">Open canonical note in Obsidian</a></p>'
    )


def write_note(path: Path, text: str) -> None:
    """Write rendered Markdown note.

    :param path: target Markdown path
    :param text: complete note content
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _frontmatter(item: ZoteroItem, tags: list[str], created: str) -> str:
    """Render YAML-compatible metadata from Zotero-owned source fields.

    :param item: source Zotero item
    :param tags: validated canonical tags
    :param created: original note creation date
    :returns: YAML frontmatter block
    """
    creators = [_creator_name(creator) for creator in item.creators]
    lines = [
        "---",
        "type: literature",
        f"zotero_key: {item.item_key}",
        f"zotero_uri: zotero://select/library/items/{item.item_key}",
        f"title: {json.dumps(item.title, ensure_ascii=False)}",
        "authors:",
        *[f"  - {json.dumps(creator, ensure_ascii=False)}" for creator in creators],
        f"year: {json.dumps(_year(item.fields.get('date', '')), ensure_ascii=False)}",
        f"doi: {json.dumps(item.fields.get('DOI', ''), ensure_ascii=False)}",
        f"source: {json.dumps(_source_kind(item), ensure_ascii=False)}",
        "tags:",
        *[f"  - {tag}" for tag in tags],
        f"created: {created}",
        f"updated: {date.today().isoformat()}",
        "---",
    ]
    return "\n".join(lines)


def _my_notes(existing: str | None) -> str:
    """Extract preserved user-owned note tail.

    :param existing: existing Markdown content, if any
    :returns: preserved user note text
    """
    if not existing or MY_NOTES_HEADING not in existing:
        return ""
    return existing.split(MY_NOTES_HEADING, maxsplit=1)[1].strip()


def _created_date(existing: str | None) -> str:
    """Keep the original created date when re-rendering a note.

    :param existing: existing Markdown content, if any
    :returns: existing or current ISO date
    """
    if existing:
        match = re.search(
            r"^created:\s*(\d{4}-\d{2}-\d{2})\s*$", existing, re.MULTILINE
        )
        if match:
            return match.group(1)
    return date.today().isoformat()


def _slug(value: str) -> str:
    """Create bounded filename slug.

    :param value: source title
    :returns: filesystem-safe slug
    """
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "_", normalized).strip("_")
    return slug[:80]


def _creator_name(creator: dict[str, str]) -> str:
    """Format Zotero creator for YAML frontmatter.

    :param creator: Zotero creator mapping
    :returns: display name
    """
    first = creator.get("first_name", "").strip()
    last = creator.get("last_name", "").strip()
    return ", ".join(part for part in (last, first) if part) or creator.get(
        "name", "Unknown"
    )


def _year(value: str) -> str:
    """Extract publication year when available.

    :param value: Zotero date field
    :returns: four-digit year or original date value
    """
    match = re.search(r"\b\d{4}\b", value)
    return match.group(0) if match else value


def _source_kind(item: ZoteroItem) -> str:
    """Describe strongest source material supplied to OMP.

    :param item: source Zotero item
    :returns: source category
    """
    if any(
        attachment.get("content_type") == "application/pdf"
        for attachment in item.attachments
    ):
        return "pdf"
    if item.fields.get("url"):
        return "webpage"
    return "metadata"


def _mapping(value: dict[str, object], key: str) -> dict[str, object]:
    """Return nested mapping after contract validation.

    :param value: validated result mapping
    :param key: nested key
    :returns: nested mapping
    """
    nested = value[key]
    if not isinstance(nested, dict):
        raise TypeError(f"{key} must be a mapping")
    return nested


def _string_list(value: dict[str, object], key: str) -> list[str]:
    """Return string list after contract validation.

    :param value: validated result mapping
    :param key: nested key
    :returns: string entries
    """
    entries = value[key]
    if not isinstance(entries, list):
        raise TypeError(f"{key} must be a list")
    return [str(entry) for entry in entries]
