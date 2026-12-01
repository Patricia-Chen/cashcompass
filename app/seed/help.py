"""Seeding of the help-document knowledge base (FR-36).

Documents are Markdown files in `app/seed/help_docs/`, versioned with the code:
the file stem is the slug and the first `# ` line is the title. Seeding is
idempotent through `HelpRepo.upsert` -- unchanged documents are left alone and
changed ones have their retrieval chunks rebuilt. The caller owns the commit,
matching `ensure_taxonomy`.
"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy.orm import Session

from app.data.repositories import HelpRepo

log = logging.getLogger(__name__)

DOCS_DIR = Path(__file__).resolve().parent / "help_docs"
VERSION = "1"


def _parse(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8").strip()
    lines = text.splitlines()
    title = path.stem.replace("-", " ").title()
    body = text
    if lines and lines[0].startswith("# "):
        title = lines[0][2:].strip()
        body = "\n".join(lines[1:]).strip()
    return title, body


def ensure_help_documents(db: Session) -> int:
    """Upsert every shipped help document. Safe to call repeatedly."""
    repo = HelpRepo(db)
    count = 0
    for path in sorted(DOCS_DIR.glob("*.md")):
        title, body = _parse(path)
        repo.upsert(slug=path.stem, title=title, body=body, version=VERSION)
        count += 1
    log.info("help documents ensured: %d file(s)", count)
    return count
