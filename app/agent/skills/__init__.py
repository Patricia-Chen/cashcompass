"""Skills: packaged procedures loaded on demand (PRD section 9.3).

Only a skill's name and description live in the system prompt. The body is read
through the `load_skill` tool when the model judges the trigger to apply, which
keeps the permanent prompt small and makes the procedure itself versioned with
the code rather than pasted into a prompt.

A skill is a directory containing `SKILL.md` with a small `key: value` header.
Skills are enabled or disabled by configuration; there is no management UI.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    trigger: str
    body: str
    version: str
    path: Path

    def index_entry(self) -> str:
        return f"- `{self.name}` -- {self.description} Trigger: {self.trigger}"


_cache: dict[str, Skill] | None = None


def _parse(text: str, path: Path) -> Skill:
    """`---` delimited header, then the body. Parsed by hand on purpose: a skill
    file is authored by a human and should not need a YAML runtime to be valid."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path.name}: missing '---' header")
    header: dict[str, str] = {}
    index = 1
    while index < len(lines) and lines[index].strip() != "---":
        if ":" in lines[index]:
            key, _, value = lines[index].partition(":")
            header[key.strip().lower()] = value.strip()
        index += 1
    body = "\n".join(lines[index + 1:]).strip()
    name = header.get("name") or path.parent.name
    if "description" not in header:
        raise ValueError(f"{path.name}: header needs a description")
    return Skill(
        name=name,
        description=header["description"],
        trigger=header.get("trigger", ""),
        body=body,
        version=header.get("version", "0"),
        path=path,
    )


def load_all(*, enabled: frozenset[str] | None = None) -> dict[str, Skill]:
    """Read every SKILL.md on disk. Cached: skills ship with the code, so a
    change means a redeploy, not a reload."""
    global _cache
    if _cache is not None:
        return _cache
    found: dict[str, Skill] = {}
    for path in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        try:
            skill = _parse(path.read_text(encoding="utf-8"), path)
        except Exception as exc:  # noqa: BLE001 - one bad skill must not break the agent
            log.error("skipping malformed skill %s: %s", path.parent.name, exc)
            continue
        if enabled is not None and skill.name not in enabled:
            continue
        found[skill.name] = skill
    _cache = found
    return found


def index(*, enabled: frozenset[str] | None = None) -> str:
    skills = load_all(enabled=enabled)
    if not skills:
        return "(no skills are enabled)"
    return "\n".join(skill.index_entry() for skill in skills.values())


def get(name: str, *, enabled: frozenset[str] | None = None) -> Skill | None:
    return load_all(enabled=enabled).get(name)


def names(*, enabled: frozenset[str] | None = None) -> list[str]:
    return sorted(load_all(enabled=enabled))


def invalidate_cache() -> None:
    """For tests that write a temporary skill directory."""
    global _cache
    _cache = None