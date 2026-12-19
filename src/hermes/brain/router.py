"""Per-request planner routing for combining local and cloud models.

Hermes already routes zero-model instant commands (`instant.py`) and lets
each role (`provider`, `live_provider`, `decider`, `stt`, `grounder`, `pointer`)
use its own backend. This module adds opt-in planner routing:

- `simple_provider`: used for short, single-step UI requests (e.g. a fast
  local Ollama model) when configured.
- `provider`: used for multi-step, analytical, or longer requests (and as the
  default when `simple_provider` is empty).
- `fallback_provider`: used once if the chosen planner fails or times out
  before executing any command on screen (`result.commands == 0`).

Routing is deterministic and zero-latency (no extra model call).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import Config

# Requests longer than this go to the primary planner.
SIMPLE_MAX_WORDS = 12
SIMPLE_MAX_CHARS = 100

# Leading verbs/phrases typical of simple, single-step UI commands.
_SIMPLE_LEAD = re.compile(
    r"^(?:"
    r"click|tap|press|hit|type|enter|focus|select|check|uncheck|toggle|"
    r"open|close|switch\s+to|go\s+to|scroll|zoom|find|search|look\s+up|"
    r"read|show|hide|maximize|minimize|restore|clear|copy|paste|undo|redo|"
    r"save|refresh|reload|back|forward|mute|unmute|"
    r"what(?:'s|\s+is)\s+(?:on|the|this|shown)|where\s+is"
    r")\b",
    re.IGNORECASE,
)

# Signals that a request is multi-step, creative, analytical, or compound.
_COMPLEX_MARKERS = re.compile(
    r"(?:"
    r"\b(?:and\s+then|then|after\s+that|afterwards|before\s+that|next|"
    r"first|second|finally|meanwhile|step\s+by\s+step|one\s+by\s+one|"
    r"summarize|summarise|compare|analyze|analyse|explain\s+why|debug|"
    r"write\s+(?:an?|the)\s+(?:email|message|reply|essay|report|doc|summary|post|script|code)|"
    r"draft|compose|refactor|review|plan|organize|organise|schedule|"
    r"all\s+(?:of\s+)?(?:the|my)|every|each|multiple|several|both)\b|"
    r"[;]|"
    r"\.\s+\w|"
    r"\band\s+(?:click|tap|press|type|enter|open|close|go|search|find|select|send|save|delete|submit|copy|paste|check|toggle)\b"
    r")",
    re.IGNORECASE,
)


def classify_complexity(text: str) -> str:
    """Return ``"simple"`` or ``"complex"`` for a user request."""
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return "complex"
    if len(cleaned) > SIMPLE_MAX_CHARS:
        return "complex"
    if len(cleaned.split()) > SIMPLE_MAX_WORDS:
        return "complex"
    if _COMPLEX_MARKERS.search(cleaned):
        return "complex"
    if _SIMPLE_LEAD.search(cleaned):
        return "simple"
    return "complex"


def pick_provider(text: str, cfg: Config, *, override: str | None = None) -> tuple[str, str]:
    """Choose ``(provider_spec, route)`` for a task.

    ``route`` is one of ``"override"``, ``"simple"``, or ``"primary"``.
    """
    if override:
        return override, "override"
    tier = getattr(cfg, "tier", 3)
    simple = (getattr(cfg, "simple_provider", "") or "").strip()
    if tier == 2:
        if simple:
            return simple, "simple"
        return cfg.provider, "primary"
    if simple and classify_complexity(text) == "simple":
        return simple, "simple"
    return cfg.provider, "primary"


def fallback_for(chosen: str, cfg: Config) -> str | None:
    """Return ``fallback_provider`` when configured and distinct from ``chosen``."""
    if getattr(cfg, "tier", 3) < 3:
        return None
    fb = (getattr(cfg, "fallback_provider", "") or "").strip()
    if not fb or fb == chosen:
        return None
    return fb
