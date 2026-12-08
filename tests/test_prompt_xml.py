import unittest
from pathlib import Path

import pytest

from app.core.text import extract_json_object
from app.llm.prompts import XmlPromptTemplate


class PromptXmlTest(unittest.TestCase):
    def test_summary_prompt_has_required_sections(self) -> None:
        path = Path(__file__).resolve().parents[1] / "app" / "prompts" / "meeting_summary.xml"
        prompt = XmlPromptTemplate(path)
        self.assertIn("транскрипт", prompt.section("system").lower())
        self.assertIn(
            "BLOCK",
            prompt.render("block_analysis", block_index=1, total_blocks=1, transcript="BLOCK"),
        )
        self.assertIn("[]", prompt.render("synthesis", partials_json="[]"))


@pytest.mark.parametrize(
    ("name", "section", "placeholder"),
    [
        ("speaker_resolution", "candidates", "transcript"),
        ("reference_validation", "validate", "candidates"),
        ("meeting_summary", "mentions", "transcript"),
        ("meeting_summary", "reduce", "partials_json"),
    ],
)
def test_prompt_placeholders(name: str, section: str, placeholder: str) -> None:
    """Validate prompt XML and the placeholder contract for the main worker stages."""
    location = Path(__file__).resolve().parents[1] / "app" / "prompts"
    prompt = XmlPromptTemplate(location / f"{name}.xml")
    assert prompt.section("system")
    assert "SYNTHETIC" in prompt.render(section, **{placeholder: "SYNTHETIC"})


def test_malformed_provider_json() -> None:
    """Reject malformed and non-object payloads."""
    for text in ("", "{invalid}", '["array"]', "plain text"):
        with pytest.raises(ValueError):
            extract_json_object(text)


if __name__ == "__main__":
    unittest.main()
