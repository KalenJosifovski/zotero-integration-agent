"""Run OMP once per Zotero item and validate its structured result."""

import json
import subprocess

from zotero_integration_agent.bridge import ZoteroItem
from zotero_integration_agent.contracts import ContractValidationError, validate_result
from zotero_integration_agent.tags import TagVocabulary


class OmpError(RuntimeError):
    """Signal that OMP did not produce a valid literature-note result."""


def analyse_item(
    item: ZoteroItem,
    vocabulary: TagVocabulary,
    omp_bin: str,
    model: str,
    *,
    corrections: int = 2,
) -> dict[str, object]:
    """Request and validate one OMP analysis, retrying validation failures.

    :param item: Zotero item and available local sources
    :param vocabulary: controlled subject-tag vocabulary
    :param omp_bin: OMP executable path
    :param model: configured OMP model
    :param corrections: maximum correction attempts after initial response
    :returns: validated structured result
    :raises OmpError: OMP cannot provide valid structured output
    """
    correction = ""
    for attempt in range(corrections + 1):
        output = _run_omp(item, vocabulary, omp_bin, model, correction)
        try:
            result = _extract_json(output)
            validate_result(result, vocabulary)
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
) -> str:
    """Execute isolated OMP invocation.

    :param item: source Zotero item
    :param vocabulary: controlled subject-tag vocabulary
    :param omp_bin: OMP executable path
    :param model: configured OMP model
    :param correction: validation feedback from prior attempt
    :returns: OMP standard output
    :raises OmpError: subprocess invocation fails
    """
    prompt = _prompt(item, vocabulary, correction)
    command = [
        omp_bin,
        "--no-session",
        "--print",
        "--tools=read,browser",
        "--max-time=10m",
        f"--model={model}",
        prompt,
    ]
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=620,
    )
    if completed.returncode != 0:
        raise OmpError(
            completed.stderr.strip() or f"OMP exited with {completed.returncode}"
        )
    return completed.stdout


def _prompt(item: ZoteroItem, vocabulary: TagVocabulary, correction: str) -> str:
    """Build restricted OMP prompt for one literature note.

    :param item: source Zotero item
    :param vocabulary: controlled subject-tag vocabulary
    :param correction: validation feedback from prior attempt
    :returns: complete OMP prompt
    """
    sources = {
        "pdf_paths": [
            attachment.get("path", "")
            for attachment in item.attachments
            if attachment.get("content_type") == "application/pdf"
            and attachment.get("path")
        ],
        "url": item.fields.get("url", ""),
    }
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
            "You create one literature note for a Zotero item. Use local PDFs with the read tool "
            "when supplied. If no readable local source exists, inspect the URL with the browser tool "
            "when useful; otherwise analyse supplied metadata. Do not write files or run shell commands.",
            "Return JSON only with exactly this shape: "
            '{"classification":{"subject_tags":["canonical/tag"],"needs_review":false},'
            '"note":{"summary":"...","key_findings":["..."],"methods":"...",'
            '"limitations":"...","why_it_matters":"...","related_notes":["Obsidian note title"]}}.',
            "Use only allowed_subject_tags. Use needs_review=true when available evidence is insufficient. "
            "Every note field must be present; use an empty list or 'Not stated' where appropriate.",
            json.dumps(payload, ensure_ascii=False, indent=2),
            correction,
        ]
        if part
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
