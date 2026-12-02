"""Slack control syntax shared by the signed product and standalone surfaces."""

from __future__ import annotations

import re
from dataclasses import dataclass

COMMANDS = {"stop", "sleep", "wake", "status", "continue"}


@dataclass(frozen=True)
class SlackCommand:
    name: str
    argument: str = ""

    @classmethod
    def parse(cls, prompt: str) -> SlackCommand | None:
        plain = prompt.strip().lower().lstrip("/")
        if plain in COMMANDS:
            return cls(plain)
        match = re.fullmatch(r"/?answer(?:\s+([\s\S]*))?", prompt.strip(), re.IGNORECASE)
        if match:
            return cls("answer", match[1] or "")
        match = re.fullmatch(r"/?(model|harness|goal)(?:\s+([^\n]*))?", prompt.strip(), re.IGNORECASE)
        return cls(match[1].lower(), (match[2] or "").strip()) if match else None
