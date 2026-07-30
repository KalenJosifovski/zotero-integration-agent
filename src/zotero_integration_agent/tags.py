"""Load and validate the integration agent's controlled tag vocabulary."""

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self


class TagValidationError(ValueError):
    """Signal that requested tags violate the controlled vocabulary."""


@dataclass(frozen=True, slots=True)
class TagVocabulary:
    """Represent agent-assignable Zotero tags and their facet limits."""

    facet_tags: dict[str, frozenset[str]]
    facet_limits: dict[str, int]
    max_total_subject_tags: int
    agent_workflow_tags: frozenset[str]
    user_workflow_tags: frozenset[str]

    @classmethod
    def from_file(cls, path: Path) -> Self:
        """Load vocabulary from a JSON configuration file.

        :param path: path to controlled-vocabulary JSON file
        :returns: immutable tag vocabulary
        :raises TagValidationError: configuration has invalid facet definitions
        """
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_mapping(raw)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> Self:
        """Create vocabulary from parsed JSON data.

        :param raw: parsed controlled-vocabulary document
        :returns: immutable tag vocabulary
        :raises TagValidationError: vocabulary fields are invalid
        """
        facets = raw.get("subject_facets")
        if not isinstance(facets, dict) or not facets:
            raise TagValidationError("subject_facets must be a non-empty object")

        facet_tags: dict[str, frozenset[str]] = {}
        facet_limits: dict[str, int] = {}
        for facet, definition in facets.items():
            if not isinstance(facet, str) or not isinstance(definition, dict):
                raise TagValidationError(
                    "each subject facet must have an object definition"
                )
            tags = definition.get("tags")
            limit = definition.get("max_tags")
            if not isinstance(tags, list) or not all(
                isinstance(tag, str) for tag in tags
            ):
                raise TagValidationError(f"{facet} tags must be a list of strings")
            if not isinstance(limit, int) or limit < 1:
                raise TagValidationError(f"{facet} max_tags must be a positive integer")
            expected_prefix = f"{facet}/"
            if any(not tag.startswith(expected_prefix) for tag in tags):
                raise TagValidationError(
                    f"{facet} tags must start with {expected_prefix!r}"
                )
            facet_tags[facet] = frozenset(tags)
            facet_limits[facet] = limit

        return cls(
            facet_tags=facet_tags,
            facet_limits=facet_limits,
            max_total_subject_tags=_positive_int(raw.get("max_total_subject_tags")),
            agent_workflow_tags=_tag_set(
                raw.get("agent_workflow_tags"), "agent_workflow_tags"
            ),
            user_workflow_tags=_tag_set(
                raw.get("user_workflow_tags"), "user_workflow_tags"
            ),
        )

    @property
    def subject_tags(self) -> frozenset[str]:
        """Return every agent-assignable canonical subject tag."""
        return frozenset().union(*self.facet_tags.values())

    def validate_subject_tags(self, tags: list[str]) -> None:
        """Validate requested canonical subject tags.

        :param tags: subject tags proposed for an item
        :raises TagValidationError: tags are unknown, duplicated, or exceed limits
        """
        if len(tags) != len(set(tags)):
            raise TagValidationError("subject tags must not contain duplicates")
        unknown = sorted(set(tags) - self.subject_tags)
        if unknown:
            raise TagValidationError(
                f"subject tags are not in the vocabulary: {unknown}"
            )
        if len(tags) > self.max_total_subject_tags:
            raise TagValidationError("subject tags exceed the total tag limit")

        facet_counts = Counter(tag.split("/", 1)[0] for tag in tags)
        for facet, count in facet_counts.items():
            if count > self.facet_limits[facet]:
                raise TagValidationError(f"{facet} tags exceed the facet limit")

    def validate_agent_workflow_tag(self, tag: str) -> None:
        """Validate agent-owned workflow tag.

        :param tag: workflow tag requested by agent
        :raises TagValidationError: tag is not an agent-owned `ai/*` tag
        """
        if tag not in self.agent_workflow_tags:
            raise TagValidationError(f"workflow tag is not agent-assignable: {tag}")


def _positive_int(value: object) -> int:
    """Validate positive integer configuration value.

    :param value: candidate configuration value
    :returns: validated positive integer
    :raises TagValidationError: value is not a positive integer
    """
    if not isinstance(value, int) or value < 1:
        raise TagValidationError("max_total_subject_tags must be a positive integer")
    return value


def _tag_set(value: object, name: str) -> frozenset[str]:
    """Validate a configured workflow-tag list.

    :param value: candidate list value
    :param name: configuration field name for diagnostics
    :returns: immutable set of tag strings
    :raises TagValidationError: value is not a list of strings
    """
    if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
        raise TagValidationError(f"{name} must be a list of strings")
    return frozenset(value)
