"""Load reusable XML prompt sections without interpolating unknown placeholders."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET

from app.core.exceptions import PromptError


class XmlPromptTemplate:
    """Tiny XML prompt loader with explicit {{placeholder}} replacement."""

    def __init__(self, path: Path):
        """Parse a project-owned prompt file or raise a prompt configuration error."""
        self.path = path
        try:
            self.root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as exc:
            raise PromptError(f"Cannot load prompt XML {path}: {exc}") from exc

    def section(self, tag: str) -> str:
        """Return the requested prompt section."""
        node = self.root.find(tag)
        if node is None:
            raise PromptError(f"Prompt XML {self.path} has no <{tag}> section")
        return "".join(node.itertext()).strip()

    def render(self, tag: str, **values: object) -> str:
        """Fill the named section with explicit placeholder values."""
        text = self.section(tag)
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", str(value))
        return text
