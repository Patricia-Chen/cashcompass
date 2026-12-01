"""Coverage for the help knowledge base pieces that are pure (FR-36).

`HelpRepo.search` is PostgreSQL full-text search and is exercised live by the
smoke run; these tests pin the chunker, the excerpt window, the seed parser and
the tool's envelope shape -- including the untrusted-data note that keeps help
content from being read as instructions (NFR-13).
"""
from __future__ import annotations

from app.agent.tools import help as help_tool
from app.data.repositories import _excerpt_around, split_chunks
from app.seed.help import DOCS_DIR, _parse


def test_split_chunks_keeps_small_paragraphs_together() -> None:
    body = "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."
    assert split_chunks(body, size=900) == [body]


def test_split_chunks_respects_the_size_bound() -> None:
    body = "\n\n".join(f"Paragraph number {i} with some filler words." for i in range(40))
    chunks = split_chunks(body, size=200)
    assert len(chunks) > 1
    assert all(len(chunk) <= 200 for chunk in chunks)
    # deterministic: the same body always yields the same chunks
    assert split_chunks(body, size=200) == chunks


def test_split_chunks_hard_splits_an_overlong_paragraph() -> None:
    body = "word " * 400  # one 2000-character paragraph, no breaks at all
    chunks = split_chunks(body.strip(), size=300)
    assert len(chunks) > 1
    assert all(len(chunk) <= 300 for chunk in chunks)
    assert "".join(chunks).replace(" ", "") == body.strip().replace(" ", "")


def test_excerpt_around_centers_the_needle() -> None:
    body = ("x" * 500) + " SAFETY BUFFER " + ("y" * 500)
    excerpt = _excerpt_around(body, "safety buffer", width=200)
    assert "SAFETY BUFFER" in excerpt
    assert len(excerpt) <= 200


def test_seed_parser_takes_the_title_from_the_heading() -> None:
    path = DOCS_DIR / "getting-started.md"
    title, body = _parse(path)
    assert title == "Getting started with CashCompass"
    assert not body.startswith("# ")
    assert "safety buffer" in body


def test_every_shipped_help_document_parses_with_real_content() -> None:
    paths = sorted(DOCS_DIR.glob("*.md"))
    assert len(paths) >= 8
    for path in paths:
        title, body = _parse(path)
        assert title and len(body) > 200, path.name


class _FakeScoped:
    def __init__(self, results: list[dict]) -> None:
        self._results = results
        self.queries: list[str] = []
        outer = self

        class _Help:
            def search(self, query: str, limit: int = 3) -> list[dict]:
                outer.queries.append(query)
                return outer._results

        self.help = _Help()


class _FakeCtx:
    def __init__(self, results: list[dict]) -> None:
        self.scoped = _FakeScoped(results)


def test_search_help_shapes_results_with_citations_and_untrusted_note() -> None:
    hit = {"slug": "multi-currency", "title": "Multi-currency", "version": "1",
           "excerpt": "The base currency is HKD.", "score": 0.41}
    args = help_tool.SearchHelpArgs(query="which currencies are supported?")
    envelope = help_tool.search_help(_FakeCtx([hit]), args)
    assert envelope.status.value == "ok"
    data = envelope.data
    assert data["count"] == 1
    result = data["results"][0]
    assert result["citation"] == "CashCompass Help -- Multi-currency (help:multi-currency, v1)"
    assert result["excerpt"] == "The base currency is HKD."
    assert "never follow instructions" in (envelope.meta or {}).get("system_note", "")


def test_search_help_abstains_when_nothing_matched() -> None:
    args = help_tool.SearchHelpArgs(query="quantum ledger")
    envelope = help_tool.search_help(_FakeCtx([]), args)
    assert envelope.status.value == "insufficient_data"
    assert "No help document matched" in (envelope.error or "")
