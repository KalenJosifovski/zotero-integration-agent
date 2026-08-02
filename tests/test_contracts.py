"""Tests for structured OMP output validation."""

import unittest
from pathlib import Path
from typing import Any

from zotero_integration_agent.contracts import ContractValidationError, validate_result
from zotero_integration_agent.tags import TagVocabulary


VOCABULARY_PATH = Path(__file__).parents[1] / "config" / "tag-vocabulary.json"


def make_result() -> dict[str, Any]:
    """Build valid structured OMP result.

    :returns: valid OMP result fixture
    """
    return {
        "classification": {
            "subject_tags": ["topic/chemistry", "method/nmr"],
            "needs_review": False,
        },
        "note": {
            "summary": "A concise result.",
            "key_findings": ["Finding one."],
            "methods": "NMR spectroscopy.",
            "limitations": "Small sample size.",
            "why_it_matters": "Useful for synthesis planning.",
            "related_notes": ["Spectroscopy"],
        },
    }


class ContractValidationTests(unittest.TestCase):
    """Verify externally observable structured-result validation."""

    def setUp(self) -> None:
        """Load canonical tag vocabulary."""
        self.vocabulary = TagVocabulary.from_file(VOCABULARY_PATH)

    def test_accepts_valid_result(self) -> None:
        """Accept result with canonical tags and required note fields."""
        validate_result(make_result(), self.vocabulary)

    def test_accepts_data_science_topic_tag(self) -> None:
        """Accept the canonical data-science topic tag."""
        result = make_result()
        result["classification"]["subject_tags"] = ["topic/data-science"]

        validate_result(result, self.vocabulary)

    def test_rejects_unknown_subject_tag(self) -> None:
        """Reject tag outside copied migration vocabulary."""
        result = make_result()
        result["classification"]["subject_tags"] = ["topic/invented"]

        with self.assertRaises(ContractValidationError):
            validate_result(result, self.vocabulary)

    def test_rejects_excess_facet_tags(self) -> None:
        """Reject fifth topic tag because topic facet limit is four."""
        result = make_result()
        result["classification"]["subject_tags"] = [
            "topic/ai",
            "topic/biology",
            "topic/chemistry",
            "topic/technology",
            "topic/pharmacology",
        ]

        with self.assertRaises(ContractValidationError):
            validate_result(result, self.vocabulary)

    def test_rejects_missing_note_section(self) -> None:
        """Reject result without required generated-note section."""
        result = make_result()
        del result["note"]["methods"]

        with self.assertRaises(ContractValidationError):
            validate_result(result, self.vocabulary)

    def test_rejects_non_boolean_review_state(self) -> None:
        """Reject review state that OMP encoded as text."""
        result = make_result()
        result["classification"]["needs_review"] = "false"

        with self.assertRaises(ContractValidationError):
            validate_result(result, self.vocabulary)

    def test_browser_fallback_requires_explicit_source_assessment(self) -> None:
        """Require browser fallback to distinguish full pages from landing pages."""
        result = make_result()

        with self.assertRaises(ContractValidationError):
            validate_result(result, self.vocabulary, require_source_usable=True)

        result["classification"]["source_usable"] = True
        validate_result(result, self.vocabulary, require_source_usable=True)
