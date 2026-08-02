"""Validate OMP output before Zotero receives derived changes."""

from typing import Any

from zotero_integration_agent.tags import TagValidationError, TagVocabulary


class ContractValidationError(ValueError):
    """Signal that a worker result cannot be safely read by the plugin."""


REQUIRED_NOTE_FIELDS = (
    "summary",
    "key_findings",
    "methods",
    "limitations",
    "why_it_matters",
    "related_notes",
)


def validate_result(
    result: dict[str, Any],
    vocabulary: TagVocabulary,
    *,
    require_source_usable: bool = False,
) -> None:
    """Validate OMP result, agent tags, and literature-note structure.

    :param result: structured OMP output for one Zotero item
    :param vocabulary: controlled tag vocabulary
    :param require_source_usable: require browser fallback to report usable page content
    :raises ContractValidationError: result does not satisfy the plugin contract
    """
    classification = _require_mapping(result, "classification")
    tags = _require_string_list(classification, "subject_tags")
    needs_review = classification.get("needs_review")
    if not isinstance(needs_review, bool):
        raise ContractValidationError("classification.needs_review must be a boolean")
    if require_source_usable and not isinstance(
        classification.get("source_usable"), bool
    ):
        raise ContractValidationError("classification.source_usable must be a boolean")
    try:
        vocabulary.validate_subject_tags(tags)
    except TagValidationError as error:
        raise ContractValidationError(str(error)) from error

    note = _require_mapping(result, "note")
    for field in REQUIRED_NOTE_FIELDS:
        value = note.get(field)
        if field in {"key_findings", "related_notes"}:
            _require_string_list(note, field)
        elif not isinstance(value, str):
            raise ContractValidationError(f"note.{field} must be a string")


def _require_mapping(mapping: dict[str, Any], key: str) -> dict[str, Any]:
    """Return required nested mapping.

    :param mapping: parent result mapping
    :param key: required mapping key
    :returns: nested mapping value
    :raises ContractValidationError: value is not a mapping
    """
    value = mapping.get(key)
    if not isinstance(value, dict):
        raise ContractValidationError(f"{key} must be an object")
    return value


def _require_string(mapping: dict[str, Any], key: str) -> str:
    """Return required non-empty string.

    :param mapping: parent result mapping
    :param key: required string key
    :returns: stripped string value
    :raises ContractValidationError: value is absent or blank
    """
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractValidationError(f"{key} must be a non-empty string")
    return value.strip()


def _require_string_list(mapping: dict[str, Any], key: str) -> list[str]:
    """Return required list of non-empty strings.

    :param mapping: parent result mapping
    :param key: required list key
    :returns: list of stripped string values
    :raises ContractValidationError: value is not a valid string list
    """
    value = mapping.get(key)
    is_string_list = isinstance(value, list) and all(
        isinstance(entry, str) and entry.strip() for entry in value
    )
    if not is_string_list:
        raise ContractValidationError(f"{key} must be a list of non-empty strings")
    return [entry.strip() for entry in value]
