"""Process one pending Zotero item without creating per-item files."""

import hashlib
import json
import logging
import secrets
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


def process_one(settings: Settings, logger: logging.Logger) -> str:
    """Process first pending Zotero item and return concise outcome.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: processing outcome string
    """
    token = settings.token_path.read_text(encoding="utf-8").strip()
    client = BridgeClient(settings.bridge_url, token)
    item = client.next_pending()
    if item is None:
        return "No pending Zotero items."

    store = StateStore(settings.state_path)
    try:
        return _process_item(item, client, store, settings, logger)
    except (BridgeError, OmpError, OSError) as error:
        logger.exception("Processing %s failed", item.item_key)
        store.record_failure(item.item_key, str(error))
        try:
            client.apply(item, [], "ai/failed", pointer_html(_known_path(store, item)))
        except BridgeError:
            logger.exception("Could not mark %s as ai/failed in Zotero", item.item_key)
        return f"Failed {item.item_key}: {error}"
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
    """Analyse, render, and apply one Zotero item.

    :param item: pending Zotero item
    :param client: authenticated bridge client
    :param store: durable local state store
    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: processing outcome string
    """
    vocabulary = TagVocabulary.from_file(settings.vocabulary_path)
    result = analyse_item(item, vocabulary, settings.omp_bin, settings.model)
    classification = _mapping(result, "classification")
    needs_review = bool(classification["needs_review"])
    subject_tags = (
        _string_list(classification, "subject_tags") if not needs_review else []
    )
    workflow_tag = "ai/review" if needs_review else "ai/processed"
    state = store.get(item.item_key)
    filename = state.relative_path if state else f"01_Literature/{note_filename(item)}"
    note_path = settings.vault_dir / filename
    existing = note_path.read_text(encoding="utf-8") if note_path.exists() else None
    markdown = render_note(item, result, existing)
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


def _known_path(store: StateStore, item: ZoteroItem) -> str:
    """Return known or deterministic relative note path for failure pointer.

    :param store: local state store
    :param item: Zotero item
    :returns: relative Obsidian path
    """
    state = store.get(item.item_key)
    return state.relative_path if state else f"01_Literature/{note_filename(item)}"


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
