"""Run OMP once per Zotero item and validate its structured result."""

import json
import subprocess
import time
from pathlib import Path

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.contracts import ContractValidationError, validate_result
from zotero_integration_agent.tags import TagVocabulary


class OmpError(RuntimeError):
    """Signal that OMP did not produce a valid literature-note result."""


class OmpDeadlineError(OmpError):
    """Signal that the bounded analysis job exhausted its time budget."""


ANALYSIS_BUDGET_SECONDS = 15 * 60


def analyse_item(
    item: ZoteroItem,
    vocabulary: TagVocabulary,
    omp_bin: str,
    model: str,
    *,
    corrections: int = 2,
    browser_fallback: bool = False,
) -> dict[str, object]:
    """Request and validate one OMP analysis, retrying validation failures.

    :param item: Zotero item and available local sources
    :param vocabulary: controlled subject-tag vocabulary
    :param omp_bin: OMP executable path
    :param model: configured OMP model
    :param corrections: maximum correction attempts after initial response
    :param browser_fallback: permit one controlled visit to the item's canonical URL
    :returns: validated structured result
    :raises OmpError: OMP cannot provide valid structured output
    """
    deadline = time.monotonic() + ANALYSIS_BUDGET_SECONDS
    correction = ""
    for attempt in range(corrections + 1):
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise OmpDeadlineError("OMP analysis exhausted its 15-minute budget")
        output = _run_omp(
            item,
            vocabulary,
            omp_bin,
            model,
            correction,
            timeout_seconds=remaining_seconds,
            browser_fallback=browser_fallback,
        )
        try:
            result = _extract_json(output)
            validate_result(result, vocabulary, require_source_usable=browser_fallback)
        except (ContractValidationError, json.JSONDecodeError, OmpError) as error:
            if attempt == corrections:
                raise OmpError(f"OMP output remained invalid: {error}") from error
            correction = (
                "Your prior output failed validation. Return corrected JSON only. "
                f"Validation error: {error}"
            )
            continue
        return result
    raise OmpError("OMP correction loop ended unexpectedly")


def _run_omp(
    item: ZoteroItem,
    vocabulary: TagVocabulary,
    omp_bin: str,
    model: str,
    correction: str,
    *,
    timeout_seconds: float = ANALYSIS_BUDGET_SECONDS,
    browser_fallback: bool = False,
) -> str:
    """Execute isolated OMP invocation.

    :param item: source Zotero item
    :param vocabulary: controlled subject-tag vocabulary
    :param omp_bin: OMP executable path
    :param model: configured OMP model
    :param correction: validation feedback from prior attempt
    :param browser_fallback: permit a browser only for the item's canonical URL
    :returns: OMP standard output
    :raises OmpError: subprocess invocation fails
    """
    prompt = _prompt(item, vocabulary, correction, browser_fallback=browser_fallback)
    command = [
        omp_bin,
        "--no-session",
        "--print",
        "--tools=read,browser",
        "--max-time=15m",
        f"--model={model}",
        prompt,
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise OmpDeadlineError("OMP analysis exhausted its 15-minute budget") from error
    if completed.returncode != 0:
        message = completed.stderr.strip() or f"OMP exited with {completed.returncode}"
        if "deadline exceeded" in message.lower():
            raise OmpDeadlineError(message)
        raise OmpError(message)
    return completed.stdout


def _prompt(
    item: ZoteroItem,
    vocabulary: TagVocabulary,
    correction: str,
    *,
    browser_fallback: bool = False,
) -> str:
    """Build restricted OMP prompt for one literature note.

    :param item: source Zotero item
    :param vocabulary: controlled subject-tag vocabulary
    :param correction: validation feedback from prior attempt
    :param browser_fallback: permit one controlled browser visit to the canonical URL
    :returns: complete OMP prompt
    """
    sources = _sources(item, include_url=browser_fallback)
    allowed_tags = sorted(vocabulary.subject_tags)
    payload = {
        "item": {
            "title": item.title,
            "fields": item.fields,
            "creators": item.creators,
            "existing_tags": item.tags,
        },
        "sources": sources,
        "allowed_subject_tags": allowed_tags,
        "facet_limits": vocabulary.facet_limits,
        "max_total_subject_tags": vocabulary.max_total_subject_tags,
    }
    return "\n\n".join(
        part
        for part in [
            _instructions(browser_fallback),
            "Return JSON only with exactly this shape: "
            + _result_shape(browser_fallback),
            "Use only allowed_subject_tags. Use needs_review=true when available evidence is insufficient. "
            "Every note field must be present; use an empty list or 'Not stated' where appropriate.",
            json.dumps(payload, ensure_ascii=False, indent=2),
            correction,
        ]
        if part
    )


def _sources(
    item: ZoteroItem, *, include_url: bool = False
) -> dict[str, list[str] | str]:
    """Return usable local sources in their required analysis priority.

    :param item: Zotero item with attachment descriptors
    :param include_url: include the canonical web URL for browser fallback only
    :returns: local source paths and, optionally, a single live URL
    """
    pdf_paths: list[str] = []
    snapshot_text_paths: list[str] = []
    for attachment in item.attachments:
        path = Path(attachment.get("path", ""))
        if not path.is_file():
            continue
        if attachment.get("content_type") == "application/pdf":
            pdf_paths.append(str(path))
        elif attachment.get("content_type") == "text/html":
            extracted_text = path.parent / ".zotero-ft-cache"
            if extracted_text.is_file():
                snapshot_text_paths.append(str(extracted_text))
    return {
        "pdf_paths": pdf_paths,
        "snapshot_text_paths": snapshot_text_paths,
        "snapshot_html_paths": [],
        "url": item.fields.get("url", "") if include_url else "",
    }


def _instructions(browser_fallback: bool) -> str:
    """Return the source-access instructions for one OMP invocation.

    :param browser_fallback: whether this is the controlled web fallback
    :returns: source-access instruction paragraph
    """
    if not browser_fallback:
        return (
            "You create one literature note for a Zotero item. Read only the supplied local "
            "sources in priority order and the supplied metadata. Do not use a browser, write "
            "files, or run shell commands."
        )
    return (
        "You create one literature note for a Zotero item. There is no qualifying local "
        "full-text source. Open only sources.url in the browser; do not search, follow links, "
        "download files, write files, or run shell commands. Set classification.source_usable "
        "to true only if that exact page contains substantive readable article or post content, "
        "not merely an abstract, paywall, landing page, navigation shell, or error page."
    )


def _result_shape(browser_fallback: bool) -> str:
    """Return the required OMP result shape for one source mode.

    :param browser_fallback: whether the result must report source usability
    :returns: JSON-shape instruction
    """
    source_usable = ',"source_usable":true' if browser_fallback else ""
    return (
        '{"classification":{"subject_tags":["canonical/tag"],'
        f'"needs_review":false{source_usable}}},'
        '"note":{"summary":"...","key_findings":["..."],"methods":"...",'
        '"limitations":"...","why_it_matters":"...","related_notes":["Obsidian note title"]}}.'
    )


def _extract_json(output: str) -> dict[str, object]:
    """Extract first JSON object from OMP text output.

    :param output: OMP standard output
    :returns: parsed JSON object
    :raises OmpError: no JSON object is present
    """
    decoder = json.JSONDecoder()
    for index, character in enumerate(output):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(output[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise OmpError("OMP output did not contain a JSON object")
