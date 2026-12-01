"""`load_skill` -- the only way a skill body enters the context (PRD section 9.3).

Skills ship as files in the repository, are versioned with the code, and are read
on demand. The tool is read-only, cannot fail in an interesting way, and returns
`ambiguous` with the known names when the model asks for a skill that does not
exist, rather than letting it invent a procedure.
"""
from __future__ import annotations

from app.agent import skills
from app.agent.schemas import Envelope, ToolArgs, ToolContext
from app.agent.tools.registry import tool
from pydantic import Field


class LoadSkillArgs(ToolArgs):
    name: str = Field(min_length=1, max_length=64, description="Skill name from the index in the system prompt.")


@tool(
    "load_skill",
    "Read the body of a packaged procedure listed in the skill index. Call this "
    "when a skill's trigger matches the user's request, then follow its steps.",
    args=LoadSkillArgs, kind="retrieval",
)
def load_skill(ctx: ToolContext, args: LoadSkillArgs) -> Envelope:
    skill = skills.get(args.name)
    if skill is None:
        return Envelope.ambiguous(
            f"No skill named '{args.name}'.", known_skills=skills.names()
        )
    return Envelope.ok(
        {"name": skill.name, "version": skill.version, "body": skill.body},
        skill_version=skill.version,
        source=str(skill.path.name),
    )