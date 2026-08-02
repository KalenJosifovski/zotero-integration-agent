"""Run the bounded-concurrency Zotero-to-Wiki handoff worker."""

import fcntl
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from zotero_integration_agent.bridge import BridgeClient, BridgeError, ZoteroItem
from zotero_integration_agent.config import Settings
from zotero_integration_agent.markdown import (
    note_filename,
    pointer_html,
    render_note,
    write_note,
)
from zotero_integration_agent.omp import OmpDeadlineError, OmpError, analyse_item
from zotero_integration_agent.state import ItemState, StateStore
from zotero_integration_agent.tags import TagVocabulary


SOURCE_WAIT_LIMIT = timedelta(hours=24)
PDF_ACQUISITION_GRACE_PERIOD = timedelta(minutes=10)
MINIMUM_SNAPSHOT_TEXT_CHARS = 200
MAX_CONCURRENT_ANALYSES = 5
IDLE_POLL_SECONDS = 600
WEB_NATIVE_ITEM_TYPES = frozenset(
    {"blogPost", "encyclopediaArticle", "forumPost", "newspaperArticle", "webpage"}
)
RETRY_DELAYS = (timedelta(minutes=15), timedelta(minutes=45))
BROWSER_RETRY_DELAYS = (timedelta(minutes=45),)


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """Summarise one queue scan and its selected analysis batch."""

    analysed: int = 0
    deferred: int = 0
    state_changes: int = 0
    failed: int = 0

    @property
    def made_progress(self) -> bool:
        """Return whether this batch changed any item state or made a note."""
        return bool(self.analysed or self.state_changes or self.failed)

    @property
    def message(self) -> str:
        """Return a concise human-readable outcome."""
        if self.made_progress:
            return (
                f"Analysed {self.analysed}; state changes {self.state_changes}; "
                f"failed {self.failed}; deferred {self.deferred}."
            )
        if self.deferred:
            return f"Waiting for PDF acquisition or local attachments: {self.deferred}."
        return "No pending Zotero items."


def run_once(settings: Settings, logger: logging.Logger) -> str:
    """Run one source-gated concurrent batch when no supervisor owns the lock.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: concise batch outcome
    """
    with _worker_lock(settings.support_dir / "worker.lock") as acquired:
        if not acquired:
            return "Worker already running."
        return process_batch(settings, logger).message


def run_forever(
    settings: Settings,
    logger: logging.Logger,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Continuously drain ready batches and poll only while idle.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :param sleep: injectable idle wait function
    """
    with _worker_lock(settings.support_dir / "worker.lock") as acquired:
        if not acquired:
            logger.warning("Worker already running; exiting duplicate supervisor")
            return
        while True:
            try:
                outcome = process_batch(settings, logger)
            except (BridgeError, OSError) as error:
                logger.exception("Queue scan failed: %s", error)
                outcome = BatchOutcome()
            if not outcome.made_progress:
                sleep(IDLE_POLL_SECONDS)


def process_batch(
    settings: Settings,
    logger: logging.Logger,
    *,
    max_workers: int = MAX_CONCURRENT_ANALYSES,
) -> BatchOutcome:
    """Process up to ``max_workers`` ready items after one queue scan.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :param max_workers: maximum simultaneous OMP analyses
    :returns: summary of source gating and completed work
    :raises BridgeError: the local Zotero bridge cannot be queried
    :raises ValueError: ``max_workers`` is not positive
    """
    if max_workers < 1:
        raise ValueError("max_workers must be positive")
    token = settings.token_path.read_text(encoding="utf-8").strip()
    client = BridgeClient(settings.bridge_url, token)
    store = StateStore(settings.state_path)
    try:
        queued = client.queued_items()
        due_retry_keys = store.due_retry_keys()
        retry_items = [item for item in queued.retry if item.item_key in due_retry_keys]
        retry_kinds = {
            item.item_key: store.retry_state(item.item_key).kind
            for item in retry_items
            if store.retry_state(item.item_key) is not None
        }
        for item in queued.pending:
            store.clear_retry(item.item_key)
        items = [*retry_items, *queued.pending]
        if not items:
            return BatchOutcome()
        ready_items: list[tuple[ZoteroItem, bool]] = []
        deferred = 0
        state_changes = 0
        failed = 0
        for item in items:
            browser_retry = retry_kinds.get(item.item_key) == "browser"
            if _existing_note_path(item, store, settings):
                try:
                    _handoff_existing_item(item, client, store, settings, logger)
                    state_changes += 1
                except (BridgeError, OSError) as error:
                    retry_scheduled = _record_failure(
                        item, client, store, logger, error
                    )
                    state_changes += retry_scheduled
                    failed += 1 - retry_scheduled
                continue
            if not browser_retry and _wait_for_local_source(item, store):
                deferred += 1
                continue
            store.clear_source_wait(item.item_key)
            if not _has_full_text_source(item):
                if _can_use_browser_fallback(item):
                    ready_items.append((item, True))
                    continue
                client.apply(item, [], "ai/needs-fulltext")
                store.clear_retry(item.item_key)
                logger.info("Marked %s as ai/needs-fulltext", item.item_key)
                state_changes += 1
                continue
            ready_items.append((item, False))

        selected_items = ready_items[:max_workers]
        if not selected_items:
            return BatchOutcome(
                deferred=deferred, state_changes=state_changes, failed=failed
            )

        vocabulary = TagVocabulary.from_file(settings.vocabulary_path)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures: dict[Future[dict[str, object]], tuple[ZoteroItem, bool]] = {
                executor.submit(
                    analyse_item,
                    item,
                    vocabulary,
                    settings.omp_bin,
                    settings.model,
                    browser_fallback=browser_fallback,
                ): (item, browser_fallback)
                for item, browser_fallback in selected_items
            }
            analysed = 0
            for future in as_completed(futures):
                item, browser_fallback = futures[future]
                try:
                    result = future.result()
                    if browser_fallback and not _browser_source_is_usable(result):
                        client.apply(item, [], "ai/needs-fulltext")
                        store.clear_retry(item.item_key)
                        logger.info(
                            "Marked %s as ai/needs-fulltext after browser fallback",
                            item.item_key,
                        )
                        state_changes += 1
                        continue
                    _commit_analysis(item, result, client, store, settings, logger)
                    analysed += 1
                except (BridgeError, OmpError, OSError) as error:
                    retry_scheduled = _record_failure(
                        item,
                        client,
                        store,
                        logger,
                        error,
                        browser_fallback=browser_fallback,
                    )
                    state_changes += retry_scheduled
                    failed += 1 - retry_scheduled
        return BatchOutcome(
            analysed=analysed,
            deferred=deferred,
            state_changes=state_changes,
            failed=failed,
        )
    finally:
        store.close()


@contextmanager
def _worker_lock(path: Path) -> Iterator[bool]:
    """Yield whether this process exclusively owns the local worker lock.

    The operating system releases the advisory lock automatically if the worker
    crashes, leaving pending Zotero items safe to retry.

    :param path: durable lock-file path in the support directory
    :yields: whether the caller acquired exclusive ownership
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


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


def requeue_eligible_needs(
    settings: Settings, logger: logging.Logger, *, dry_run: bool = False
) -> str:
    """Requeue existing needs-fulltext items that satisfy the current source policy.

    :param settings: local integration-agent settings
    :param logger: configured application logger
    :param dry_run: report eligible items without changing Zotero tags
    :returns: concise migration outcome
    :raises BridgeError: installed Zotero bridge is unavailable
    """
    token = settings.token_path.read_text(encoding="utf-8").strip()
    client = BridgeClient(settings.bridge_url, token)
    eligible_items = [
        item for item in client.needs_fulltext_items() if _has_full_text_source(item)
    ]
    if dry_run:
        keys = ", ".join(item.item_key for item in eligible_items) or "none"
        return f"Would requeue {len(eligible_items)} items: {keys}."
    for item in eligible_items:
        client.apply(item, [], "ai/pending")
        logger.info("Requeued %s under current source policy", item.item_key)
    return f"Requeued {len(eligible_items)} eligible needs-fulltext items."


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
    if _existing_note_path(item, store, settings):
        return _handoff_existing_item(item, client, store, settings, logger)

    vocabulary = TagVocabulary.from_file(settings.vocabulary_path)
    result = analyse_item(item, vocabulary, settings.omp_bin, settings.model)
    return _commit_analysis(item, result, client, store, settings, logger)


def _handoff_existing_item(
    item: ZoteroItem,
    client: BridgeClient,
    store: StateStore,
    settings: Settings,
    logger: logging.Logger,
) -> str:
    """Mark an existing Markdown note as handed off without analysing it.

    :param item: pending Zotero item with an existing Markdown handoff
    :param client: authenticated bridge client
    :param store: durable local state store
    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: concise handoff outcome
    """
    handed_off_path = _existing_note_path(item, store, settings)
    if not handed_off_path:
        raise OSError(f"Existing note disappeared for {item.item_key}")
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


def _commit_analysis(
    item: ZoteroItem,
    result: dict[str, object],
    client: BridgeClient,
    store: StateStore,
    settings: Settings,
    logger: logging.Logger,
) -> str:
    """Write one completed OMP analysis and apply its Zotero-side result.

    :param item: analysed Zotero item
    :param result: validated OMP result
    :param client: authenticated bridge client
    :param store: durable local state store
    :param settings: local integration-agent settings
    :param logger: configured application logger
    :returns: concise processing outcome
    """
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
    store.clear_retry(item.item_key)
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


def _record_failure(
    item: ZoteroItem,
    client: BridgeClient,
    store: StateStore,
    logger: logging.Logger,
    error: Exception,
    *,
    browser_fallback: bool = False,
) -> int:
    """Persist and apply an isolated item-processing failure.

    :param item: failed Zotero item
    :param client: authenticated bridge client
    :param store: durable local state store
    :param logger: configured application logger
    :param error: source error from analysis or result application
    :param browser_fallback: use the bounded browser-fallback retry policy
    """
    logger.error("Processing %s failed", item.item_key, exc_info=error)
    if browser_fallback and isinstance(error, OmpError):
        return _record_browser_fallback_failure(item, client, store, logger, error)
    if isinstance(error, OmpDeadlineError):
        retry_state = store.retry_state(item.item_key)
        attempts = retry_state.attempts if retry_state else 0
        if attempts < len(RETRY_DELAYS):
            state = store.schedule_retry(
                item.item_key, RETRY_DELAYS[attempts], str(error)
            )
            try:
                client.apply(
                    item, [], "ai/retry", pointer_html(_known_path(store, item))
                )
                logger.info(
                    "Scheduled retry %s for %s at %s",
                    state.attempts,
                    item.item_key,
                    state.next_attempt_at.isoformat(),
                )
                return 1
            except BridgeError:
                logger.exception(
                    "Could not mark %s as ai/retry in Zotero", item.item_key
                )
    store.record_failure(item.item_key, str(error))
    store.clear_retry(item.item_key)
    try:
        client.apply(item, [], "ai/failed", pointer_html(_known_path(store, item)))
    except BridgeError:
        logger.exception("Could not mark %s as ai/failed in Zotero", item.item_key)
    return 0


def _record_browser_fallback_failure(
    item: ZoteroItem,
    client: BridgeClient,
    store: StateStore,
    logger: logging.Logger,
    error: OmpError,
) -> int:
    """Retry one browser fallback once, then conservatively require full text.

    :param item: web-native item whose browser fallback failed
    :param client: authenticated bridge client
    :param store: durable retry state
    :param logger: configured application logger
    :param error: browser-enabled OMP error
    :returns: one when Zotero state changed, otherwise zero
    """
    retry_state = store.retry_state(item.item_key)
    attempts = (
        retry_state.attempts if retry_state and retry_state.kind == "browser" else 0
    )
    if attempts < len(BROWSER_RETRY_DELAYS):
        state = store.schedule_retry(
            item.item_key,
            BROWSER_RETRY_DELAYS[attempts],
            str(error),
            kind="browser",
        )
        try:
            client.apply(item, [], "ai/retry", pointer_html(_known_path(store, item)))
            logger.info(
                "Scheduled browser fallback retry %s for %s at %s",
                state.attempts,
                item.item_key,
                state.next_attempt_at.isoformat(),
            )
            return 1
        except BridgeError:
            logger.exception("Could not mark %s as ai/retry in Zotero", item.item_key)
            return 0
    store.clear_retry(item.item_key)
    try:
        client.apply(item, [], "ai/needs-fulltext")
        logger.info(
            "Marked %s as ai/needs-fulltext after browser fallback failure",
            item.item_key,
        )
        return 1
    except BridgeError:
        logger.exception(
            "Could not mark %s as ai/needs-fulltext in Zotero", item.item_key
        )
        return 0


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
        if (
            item.item_type in WEB_NATIVE_ITEM_TYPES
            and attachment.get("content_type") == "text/html"
            and _snapshot_text_is_usable(path)
        ):
            return True
    return False


def _can_use_browser_fallback(item: ZoteroItem) -> bool:
    """Return whether an item has a safe canonical URL for browser fallback.

    :param item: source-less Zotero item
    :returns: whether it is a supported web-native item with an HTTP(S) URL
    """
    if item.item_type not in WEB_NATIVE_ITEM_TYPES:
        return False
    url = item.fields.get("url", "")
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _browser_source_is_usable(result: dict[str, object]) -> bool:
    """Return the browser fallback's explicit substantive-page assessment.

    :param result: validated browser-fallback OMP result
    :returns: whether the supplied page held substantive readable content
    """
    classification = _mapping(result, "classification")
    return classification.get("source_usable") is True


def _snapshot_text_is_usable(snapshot_path: Path) -> bool:
    """Return whether Zotero extracted enough non-whitespace snapshot text.

    :param snapshot_path: local HTML snapshot path
    :returns: whether its extracted-text cache is a usable web-native source
    """
    extracted_text = snapshot_path.parent / ".zotero-ft-cache"
    if not extracted_text.is_file():
        return False
    text = extracted_text.read_text(encoding="utf-8", errors="ignore")
    return (
        sum(not character.isspace() for character in text)
        >= MINIMUM_SNAPSHOT_TEXT_CHARS
    )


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
