"""Shared helpers for parsing structured JSON responses from LLMs."""
from __future__ import annotations

import json
import re
from typing import Any


def parse_json_object(raw_text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from an LLM completion."""
    text = raw_text.strip()
    candidates: list[str] = []

    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(text)

    brace_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if brace_match:
        candidates.append(brace_match.group(0).strip())

    for candidate in candidates:
        try:
            parsed = json.loads(candidate, strict=False)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return {}
