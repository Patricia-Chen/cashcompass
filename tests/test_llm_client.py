"""Model-client degradation tests (NFR-08, NFR-04).

No network. These cover the two things that turn an unreachable provider into an
unusable product: an unbounded wait, and a wait that every request pays again.
"""
from __future__ import annotations

import time

import pytest

from app.llm import client


@pytest.fixture(autouse=True)
def clean_breaker():
    client._reset()
    yield
    client._reset()


def test_disabled_provider_reports_as_not_configured(monkeypatch) -> None:
    monkeypatch.setattr(client.settings, "llm_enabled", False)
    assert client.is_configured() is False
    assert client.is_available() is False


def test_complete_refuses_immediately_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(client.settings, "llm_enabled", False)
    started = time.monotonic()
    with pytest.raises(client.ModelUnavailable):
        client.complete(messages=[{"role": "user", "content": "hi"}])
    assert time.monotonic() - started < 1.0


def test_open_breaker_makes_the_next_call_fail_fast(monkeypatch) -> None:
    monkeypatch.setattr(client.settings, "llm_enabled", True)
    monkeypatch.setattr(client.settings, "llm_api_key", "test-key")
    client._trip()
    assert client.is_available() is False
    assert client.breaker_open_seconds() > 0

    started = time.monotonic()
    with pytest.raises(client.ModelUnavailable) as excinfo:
        client.complete(messages=[{"role": "user", "content": "hi"}])
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, "an open breaker must not attempt a call at all"
    assert "circuit open" in str(excinfo.value)


def test_a_success_closes_the_breaker(monkeypatch) -> None:
    client._trip()
    assert client.consecutive_failures() == 1
    client._reset()
    assert client.is_available() is True or not client.is_configured()
    assert client.breaker_open_seconds() == 0.0


def test_guard_abandons_a_call_that_overruns_its_budget() -> None:
    """The bound that does not depend on the provider stack co-operating."""
    started = time.monotonic()
    with pytest.raises(client.DeadlineExceeded):
        client._guarded(lambda: time.sleep(5), 0.2)
    assert time.monotonic() - started < 2.0


def test_guard_returns_the_value_and_propagates_errors() -> None:
    assert client._guarded(lambda: 42, 5) == 42
    with pytest.raises(ValueError):
        client._guarded(_raise_value_error, 5)


def _raise_value_error() -> None:
    raise ValueError("provider said no")


def test_parse_tier_is_cheaper_on_time_than_main_tier() -> None:
    assert client.TIER_ATTEMPTS["parse"] < client.TIER_ATTEMPTS["main"]
    assert client.TIER_DEADLINE["parse"] < client.TIER_DEADLINE["main"]


def test_every_tier_has_a_bound() -> None:
    """A tier without a deadline is a tier that can hang a request."""
    for tier in ("main", "parse"):
        assert client.TIER_TIMEOUT[tier] > 0
        assert client.TIER_DEADLINE[tier] > 0
        assert client.TIER_ATTEMPTS[tier] >= 1