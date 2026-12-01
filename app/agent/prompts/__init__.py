"""Versioned system-prompt registry.

Every prompt that ships lives here behind an immutable version id. A persisted
trace records the version that produced it, so a behavioural regression can be
attributed to a specific prompt edit instead of guessed at, and an evaluation run
can be re-executed against the exact prompt it was scored on.
"""
from __future__ import annotations

from app.agent.prompts.system import CURRENT_VERSION, PROMPTS, get_system_prompt

__all__ = ["CURRENT_VERSION", "PROMPTS", "get_system_prompt"]