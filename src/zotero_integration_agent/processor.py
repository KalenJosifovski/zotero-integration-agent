"""Process one pending Zotero item without creating per-item files."""

import hashlib
import json
import logging
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

from zotero_integration_agent.bridge import BridgeClient, BridgeError, ZoteroItem
from zotero_integration_agent.config import Settings
from zotero_integration_agent.markdown import (
    note_filename,
    pointer_html,
    render_note,
    write_note,
)
from zotero_integration_agent.omp import OmpError, analyse_item
from zotero_integration_agent.state import ItemState, StateStore
from zotero_integration_agent.tags import TagVocabulary


SOURCE_WAIT_LIMIT = timedelta(hours=24)
PDF_ACQUISITION_GRACE_PERIOD = timedelta(minutes=10)
MINIMUM_SNAPSHOT_TEXT_CHARS = 10_000


def process_one(settings: Settings, logger: logging.Logger) -> str:
    """Process first pending Zotero item and return concise outcome.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: processing outcome string
    """
    token = settings.token_path.read_text(encoding="utf-8").strip()
    client = BridgeClient(settings.bridge_url, token)
    items = client.pending_items()
    if not items:
        return "No pending Zotero items."

    store = StateStore(settings.state_path)
    try:
        deferred_items: list[str] = []
        for item in items:
            if not _existing_note_path(
                item, store, settings
            ) and _wait_for_local_source(item, store):
                deferred_items.append(item.item_key)
                continue
            store.clear_source_wait(item.item_key)
            if (
                not _existing_note_path(item, store, settings)
                and not _has_full_text_source(item)
            ):
                client.apply(item, [], "ai/needs-fulltext")
                logger.info("Marked %s as ai/needs-fulltext", item.item_key)
                return f"Needs full text: {item.item_key}"
            try:
                return _process_item(item, client, store, settings, logger)
            except (BridgeError, OmpError, OSError) as error:
                logger.exception("Processing %s failed", item.item_key)
                store.record_failure(item.item_key, str(error))
                try:
                    client.apply(
                        item, [], "ai/failed", pointer_html(_known_path(store, item))
                    )
                except BridgeError:
                    logger.exception(
                        "Could not mark %s as ai/failed in Zotero", item.item_key
                    )
                return f"Failed {item.item_key}: {error}"
        return f"Waiting for PDF acquisition or local attachments: {', '.join(deferred_items)}"
    finally:
        store.close()


def initialise(settings: Settings) -> str:
    """Create local support files and register bridge token.

    :param settings: local integration-agent settings
    :returns: setup outcome string
    :raises BridgeError: installed Zotero bridge is unavailable
    """
    settings.support_dir.mkdir(parents=True, exist_ok=True)
    if settings.token_path.exists():
        token = settings.token_path.read_text(encoding="utf-8").strip()
    else:
        token = secrets.token_urlsafe(32)
        settings.token_path.write_text(token + "\n", encoding="utf-8")
        settings.token_path.chmod(0o600)
    BridgeClient(settings.bridge_url, token).setup(token)
    StateStore(settings.state_path).close()
    return f"Initialised Zotero Integration Agent at {settings.support_dir}"


def _process_item(
    item: ZoteroItem,
    client: BridgeClient,
    store: StateStore,
    settings: Settings,
    logger: logging.Logger,
) -> str:
    """Hand off one Zotero item by creating its first Markdown note.

    :param item: pending Zotero item
    :param client: authenticated bridge client
    :param store: durable local state store
    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: processing outcome string
    """
    handed_off_path = _existing_note_path(item, store, settings)
    if handed_off_path:
        workflow_tag = "ai/handed-off"
        client.apply(item, [], workflow_tag, pointer_html(handed_off_path))
        store.save(
            ItemState(
                item_key=item.item_key,
                relative_path=handed_off_path,
                source_fingerprint=_fingerprint(item),
                status=workflow_tag,
            )
        )
        logger.info(
            "Skipped %s: note already handed off at %s", item.item_key, handed_off_path
        )
        return f"Skipped {item.item_key}: already handed off."

    vocabulary = TagVocabulary.from_file(settings.vocabulary_path)
    result = analyse_item(item, vocabulary, settings.omp_bin, settings.model)
    classification = _mapping(result, "classification")
    needs_review = bool(classification["needs_review"])
    subject_tags = (
        _string_list(classification, "subject_tags") if not needs_review else []
    )
    workflow_tag = "ai/review" if needs_review else "ai/processed"
    filename = f"01_Literature/{note_filename(item)}"
    note_path = settings.vault_dir / filename
    markdown = render_note(item, result)
    write_note(note_path, markdown)
    client.apply(item, subject_tags, workflow_tag, pointer_html(filename))
    store.save(
        ItemState(
            item_key=item.item_key,
            relative_path=filename,
            source_fingerprint=_fingerprint(item),
            status=workflow_tag,
        )
    )
    logger.info("Processed %s as %s", item.item_key, workflow_tag)
    return f"Processed {item.item_key} as {workflow_tag}."


def _existing_note_path(
    item: ZoteroItem, store: StateStore, settings: Settings
) -> str | None:
    """Find an existing handoff note without opening its contents.

    :param item: pending Zotero item
    :param store: durable local state store
    :param settings: local integration-agent settings
    :returns: relative Markdown path when the item has already been handed off
    """
    state = store.get(item.item_key)
    candidates = [state.relative_path] if state and state.relative_path else []
    candidates.extend(
        path.relative_to(settings.vault_dir).as_posix()
        for path in settings.literature_dir.glob(f"*--{item.item_key}.md")
        if path.is_file()
    )
    return next(
        (
            relative_path
            for relative_path in candidates
            if (settings.vault_dir / relative_path).is_file()
        ),
        None,
    )


def _known_path(store: StateStore, item: ZoteroItem) -> str:
    """Return known or deterministic relative note path for failure pointer.

    :param store: local state store
    :param item: Zotero item
    :returns: relative Obsidian path
    """
    state = store.get(item.item_key)
    return state.relative_path if state else f"01_Literature/{note_filename(item)}"


def _wait_for_local_source(item: ZoteroItem, store: StateStore) -> bool:
    """Return whether an item should wait for a local attachment.

    :param item: pending Zotero item
    :param store: durable state for source wait timing
    :returns: whether processing should defer until a future worker run
    """
    if _has_full_text_source(item):
        return False
    wait_limit = (
        SOURCE_WAIT_LIMIT
        if _has_unavailable_local_attachment(item)
        else PDF_ACQUISITION_GRACE_PERIOD
    )
    return store.source_wait_elapsed(item.item_key) < wait_limit


def _has_full_text_source(item: ZoteroItem) -> bool:
    """Return whether an item has locally readable substantive full text.

    :param item: pending Zotero item
    :returns: whether a supported local source file exists
    """
    for attachment in item.attachments:
        path = Path(attachment.get("path", ""))
        if attachment.get("content_type") == "application/pdf" and path.is_file():
            return True
        if attachment.get("content_type") == "text/html":
            extracted_text = path.parent / ".zotero-ft-cache"
            if (
                extracted_text.is_file()
                and extracted_text.stat().st_size >= MINIMUM_SNAPSHOT_TEXT_CHARS
            ):
                return True
    return False


def _has_unavailable_local_attachment(item: ZoteroItem) -> bool:
    """Return whether Zotero expects a local attachment that is not available.

    :param item: pending Zotero item
    :returns: whether an expected local attachment has no readable path
    """
    return any(
        attachment.get("requires_local_file") == "true"
        and not Path(attachment.get("path", "")).is_file()
        for attachment in item.attachments
    )


def _fingerprint(item: ZoteroItem) -> str:
    """Hash metadata and attachment descriptors without retaining source text.

    :param item: Zotero item
    :returns: SHA-256 source fingerprint
    """
    payload: dict[str, Any] = {
        "key": item.item_key,
        "fields": item.fields,
        "attachments": item.attachments,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _mapping(value: dict[str, object], key: str) -> dict[str, object]:
    """Return validated nested mapping.

    :param value: validated OMP result
    :param key: nested mapping key
    :returns: nested mapping
    """
    nested = value[key]
    if not isinstance(nested, dict):
        raise TypeError(f"{key} must be a mapping")
    return nested


def _string_list(value: dict[str, object], key: str) -> list[str]:
    """Return validated nested string list.

    :param value: validated OMP result mapping
    :param key: nested list key
    :returns: string list
    """
    nested = value[key]
    if not isinstance(nested, list):
        raise TypeError(f"{key} must be a list")
    return [str(entry) for entry in nested]
