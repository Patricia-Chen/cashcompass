"""Degraded mode: the product keeps working when the model does not (NFR-08).

PRD section 9.6 requires that a model outage degrades the interface to rule-based
capture, filter-based queries and precomputed projections rather than to nothing,
and above all that it never fabricates. This module is that path. It is pure
application code: an intent classifier over the user's text, a direct call to the
same tools the model would have called, and a template that renders only fields
the envelope actually returned.

Because every sentence is built from envelope values, degraded answers pass the
figure verifier by construction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from app.agent.nlparse import parse as nl_parse
from app.agent.schemas import Envelope, ToolContext
from app.agent.tools import registry
from app.engines import anomaly as anomaly_engine

INTENT_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("affordability", (
        r"\bafford\b", r"\bcan i buy\b", r"\bshould i buy\b", r"\bis it worth\b",
        r"\bsave up for\b", r"\bdeposit for\b", r"\bcan i afford\b",
    )),
    ("forecast", (
        r"\brun out\b", r"\bshortfall\b", r"\bforecast\b", r"\bproject", r"\bnext \d+ months?\b",
        r"\bnext month\b", r"\b90 days?\b", r"\bthree months\b", r"\bmake rent\b", r"\blast until\b",
    )),
    ("anomaly", (r"\bduplicat", r"\bunusual\b", r"\bweird\b", r"\bcharged twice\b", r"\bwrong\b")),
    ("safe_to_spend", (
        # Adverbs must not defeat the match: "how much can I *safely* spend" is the
        # single most likely phrasing of this question, and the reduced-mode fallback
        # below advertises it verbatim.
        r"\bsafe(?:ly)?\b[\w\s]{0,12}\bspend\b",
        r"\bhow much\b[\w\s]{0,20}\bspend\b",
        r"\bcan i\b[\w\s]{0,15}\bspend\b",
        r"\bsafe to spend\b", r"\bleft to spend\b", r"\broom to spend\b",
        r"\bbudget\b", r"\bhow much is left\b", r"\bremaining\b", r"\bthis month\b",
    )),
]



@dataclass(slots=True)
class DegradedTurn:
    """The outcome of one rule-based turn: envelopes to persist, pending writes to
    confirm, and the text to show."""

    answer: str
    envelopes: list[dict[str, Any]]
    pending_writes: list[dict[str, Any]]
    intent: str
    tool_calls: list[dict[str, Any]]


def classify(text: str) -> str:
    lowered = text.lower()
    parsed = nl_parse(text)
    prospective = any(
        re.search(pattern, lowered) for pattern in dict(INTENT_PATTERNS)["affordability"]
    )
    if prospective and parsed.amount is not None:
        # "can I afford a HKD 4,000 flight" is a simulation, not a capture, even
        # though the parser finds an amount and a merchant in it.
        return "affordability"
    # An explicit question keyword outranks the capture heuristic, and the order
    # matters. The parser reads any number as an amount, so "show me the 90 day
    # forecast" is indistinguishable from a sentence about spending 90 -- routing
    # it to capture would offer to write a transaction nobody asked for.
    for intent, patterns in INTENT_PATTERNS:
        if any(re.search(pattern, lowered) for pattern in patterns):
            if intent == "affordability" and parsed.amount is None:
                continue
            return intent
    if parsed.amount is not None:
        return "capture"
    return "unknown"


def _call(ctx: ToolContext, name: str, arguments: dict[str, Any]) -> Envelope:
    return registry.execute(name, arguments, ctx)


_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def _month_label(value: Any) -> str:
    """Render a period start such as "2026-10-01" as "October 2026".

    Naming the month matters because this is the one figure in the answer a user
    reads as prose rather than as an amount, and an ISO date in a sentence reads
    like a debugging artefact.
    """
    text = str(value or "")
    parts = text.split("-")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        month = int(parts[1])
        if 1 <= month <= 12:
            return f"{_MONTHS[month - 1]} {parts[0]}"
    return text


def _disp(data: Any, *keys: str, fallback: str = "") -> str:
    """First present display string. Never formats a number itself."""
    node = data
    for key in keys:
        if not isinstance(node, dict):
            return fallback
        node = node.get(key)
    return str(node) if node is not None else fallback


def run(ctx: ToolContext, text: str) -> DegradedTurn:
    intent = classify(text)
    envelopes: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    def record(name: str, arguments: dict[str, Any], envelope: Envelope) -> None:
        calls.append({"name": name, "arguments": arguments})
        envelopes.append(envelope.to_dict())

    if intent == "capture":
        parsed = nl_parse(text)
        arguments = {"text": text}
        envelope = _call(ctx, "parse_natural_transaction", arguments)
        record("parse_natural_transaction", arguments, envelope)
        # An ambiguous envelope carries its detail in meta, an ok one in data.
        payload = envelope.data if isinstance(envelope.data, dict) else {}
        meta = envelope.meta or {}
        draft = payload.get("draft") or meta.get("draft") or {}
        missing_fields = payload.get("needs_clarification") or meta.get("needs_clarification") or []
        if envelope.status.value != "ok" or not draft.get("amount") or missing_fields:
            missing = ", ".join(str(item) for item in missing_fields) or envelope.error or (
                "Try the form on the Transactions screen, which does not need the model."
            )
            read_amount = _disp(draft, "amount")
            prefix = (
                f"I read an amount of {read_amount} {_disp(draft, 'currency', fallback='HKD')}, but "
                if read_amount else ""
            )
            return DegradedTurn(
                answer=(
                    "I am running in reduced mode because the language model is "
                    f"unavailable. {prefix}I still need: {missing}. Please use the "
                    "quick-capture form and fill those fields in directly."
                ),
                envelopes=envelopes, pending_writes=pending, intent=intent, tool_calls=calls,
            )
        write_args = {"draft": draft}
        write_env = _call(ctx, "record_transaction", write_args)
        record("record_transaction", write_args, write_env)
        pending_write = (write_env.data or {}).get("pending_write") if isinstance(write_env.data, dict) else None
        if pending_write:
            pending.append({**pending_write, "arguments": write_args})
            return DegradedTurn(
                answer=(
                    "I am running in reduced mode. I read this as "
                    f"{_disp(pending_write.get('diff', {}), 'fields', 'amount')} on "
                    f"{_disp(pending_write.get('diff', {}), 'fields', 'occurred_on')}, "
                    f"category {_disp(pending_write.get('diff', {}), 'fields', 'category')}. "
                    "Confirm the card below and it will be written to your ledger."
                ),
                envelopes=envelopes, pending_writes=pending, intent=intent, tool_calls=calls,
            )
        return DegradedTurn(
            answer=(write_env.error or "That write needs a confirmation token I could not obtain."),
            envelopes=envelopes, pending_writes=pending, intent=intent, tool_calls=calls,
        )

    if intent == "safe_to_spend":
        arguments: dict[str, Any] = {"expand_terms": True}
        envelope = _call(ctx, "get_budget_status", arguments)
        record("get_budget_status", arguments, envelope)
        return DegradedTurn(
            answer=_safe_to_spend_text(envelope), envelopes=envelopes,
            pending_writes=pending, intent=intent, tool_calls=calls,
        )

    if intent == "forecast":
        arguments = {}
        envelope = _call(ctx, "forecast_cashflow", arguments)
        record("forecast_cashflow", arguments, envelope)
        return DegradedTurn(
            answer=_forecast_text(envelope), envelopes=envelopes,
            pending_writes=pending, intent=intent, tool_calls=calls,
        )

    if intent == "affordability":
        parsed = nl_parse(text)
        if parsed.amount is None:
            return DegradedTurn(
                answer=(
                    "I am in reduced mode and could not find an amount in that "
                    "question. Tell me the price, for example 'can I afford a "
                    "HKD 4,000 flight', or use the Forecast screen."
                ),
                envelopes=envelopes, pending_writes=pending, intent=intent, tool_calls=calls,
            )
        arguments = {
            "amount": str(parsed.amount),
            "currency": parsed.currency or "HKD",
        }
        arguments = {key: value for key, value in arguments.items() if value is not None}
        envelope = _call(ctx, "simulate_purchase", arguments)
        record("simulate_purchase", arguments, envelope)
        return DegradedTurn(
            answer=_affordability_text(envelope, arguments), envelopes=envelopes,
            pending_writes=pending, intent=intent, tool_calls=calls,
        )

    if intent == "anomaly":
        arguments = {}
        envelope = _call(ctx, "detect_anomalies", arguments)
        record("detect_anomalies", arguments, envelope)
        return DegradedTurn(
            answer=_anomaly_text(envelope), envelopes=envelopes,
            pending_writes=pending, intent=intent, tool_calls=calls,
        )

    return DegradedTurn(
        answer=(
            "I am running in reduced mode: the language model is unavailable right "
            "now, so I cannot hold a free-form conversation. I can still answer "
            "'how much can I safely spend', 'when will I run out of money', 'can I "
            "afford HKD 4,000' and 'did I get charged twice', and the Transactions, "
            "Budgets and Forecast screens are fully working."
        ),
        envelopes=envelopes, pending_writes=pending, intent=intent, tool_calls=calls,
    )


# ── templates: every figure is read straight out of the envelope ──────────
def _safe_to_spend_text(envelope: Envelope) -> str:
    if envelope.status.value != "ok" or not isinstance(envelope.data, dict):
        return _unavailable(envelope, "safe-to-spend")
    data = envelope.data
    lines = [
        f"You can safely spend {_disp(data, 'safe_to_spend_display')} between now and "
        f"{_disp(data, 'period_end')}, which is {_disp(data, 'days_remaining')} days."
    ]
    budget = data.get("budget") or {}
    if budget.get("amount_hkd") is not None:
        lines.append(
            f"Your budget for {_month_label(data.get('month'))} is HKD {budget.get('amount_hkd')}, "
            f"of which HKD {budget.get('spent_hkd')} is spent "
            f"({budget.get('used_percent')}%)."
        )
    if data.get("is_over_committed") and data.get("over_commitment_message"):
        lines.append(str(data["over_commitment_message"]))
    breakdown = data.get("breakdown") or []
    if breakdown:
        terms = "; ".join(
            f"{term.get('label')} HKD {term.get('amount_hkd')}" for term in breakdown
        )
        lines.append(f"That figure is: {terms}.")
    lines.append(
        "_Reduced mode: the language model is unavailable, so this is a fixed "
        "rendering of the same computation the Dashboard shows._"
    )
    return "\n\n".join(lines)


def _forecast_text(envelope: Envelope) -> str:
    if envelope.status.value != "ok" or not isinstance(envelope.data, dict):
        return _unavailable(envelope, "cashflow projection")
    data = envelope.data
    shortfall = data.get("first_shortfall")
    if shortfall and isinstance(shortfall, dict) and shortfall.get("date"):
        lines = [
            f"Your balance is projected to fall below your safety buffer on "
            f"{shortfall.get('date')}, reaching HKD {shortfall.get('balance_hkd')}."
        ]
    else:
        lines = [
            f"No shortfall is projected within the next {_disp(data, 'horizon_days')} days."
        ]
    end = data.get("end_balance_hkd")
    if end is not None:
        lines.append(f"The projected balance at the end of the horizon is HKD {end}.")
    lines.append(
        "_Reduced mode: the language model is unavailable, so this is a fixed "
        "rendering of the projection the Forecast screen shows._"
    )
    return "\n\n".join(lines)


def _affordability_text(envelope: Envelope, arguments: dict[str, Any]) -> str:
    if envelope.status.value != "ok" or not isinstance(envelope.data, dict):
        return _unavailable(envelope, "affordability check")
    data = envelope.data
    verdict = str(data.get("verdict", "unknown")).replace("_", " ")
    lines = [f"Verdict: {verdict}."]
    before, after = data.get("safe_to_spend_before"), data.get("safe_to_spend_after")
    if before is not None and after is not None:
        lines.append(f"Safe-to-spend goes from HKD {before} to HKD {after}.")
    if data.get("shortfall_date_after"):
        lines.append(f"That would put your first shortfall on {data['shortfall_date_after']}.")
    # `reasons` is prose the affordability engine wrote about itself, so it needs no
    # rephrasing here and every figure in it is already inside this envelope (I2).
    for reason in (data.get("reasons") or [])[:4]:
        lines.append(str(reason))
    for impact in (data.get("goal_impacts") or [])[:3]:
        # The envelope keys a goal impact by `name`, and `detail` is already a
        # complete sentence; wrapping it in a second one reads as a duplicate.
        name = impact.get("name") or "your goal"
        detail = impact.get("detail")
        if detail:
            lines.append(f"Goal '{name}': {detail}")
        elif impact.get("months_delayed"):
            lines.append(f"Goal '{name}': delayed by about {impact['months_delayed']} month(s).")
        else:
            lines.append(f"Goal '{name}': unaffected.")
    for alternative in (data.get("alternatives") or [])[:2]:
        # Alternatives arrive as {kind, summary, params}; only the summary is prose.
        # Printing the dict would leak a Python repr into a user-facing answer.
        summary = alternative.get("summary") if isinstance(alternative, dict) else None
        if summary:
            lines.append(f"Alternative ({alternative.get('kind', 'option')}): {summary}")
    lines.append(
        "_Reduced mode: the verdict above is computed by the affordability engine "
        "and reported unchanged._"
    )
    return "\n\n".join(lines)


_ANOMALY_LABELS = {
    anomaly_engine.ANOMALY_DUPLICATE: "Possible duplicate",
    anomaly_engine.ANOMALY_UNUSUAL: "Unusual amount",
}
MAX_FINDINGS_SHOWN = 8


def _anomaly_text(envelope: Envelope) -> str:
    if envelope.status.value != "ok" or not isinstance(envelope.data, dict):
        return _unavailable(envelope, "anomaly check")
    data = envelope.data
    # `detect_anomalies` returns one `findings` list plus a `summary`, not separate
    # `duplicates` and `unusual` keys. Reading keys the tool never emits made this
    # renderer report "no duplicate charges and no unusual amounts" for every
    # window, which is a false all-clear on the one feature whose whole job is to
    # catch a charge the user did not mean to pay.
    findings = [row for row in (data.get("findings") or []) if isinstance(row, dict)]
    if not findings:
        headline = data.get("summary") or (
            "No duplicate charges and no unusual amounts in the window I checked."
        )
        return f"{headline}\n\n_Reduced mode: the language model is unavailable._"

    headline = data.get("summary") or (
        f"{data.get('count', len(findings))} finding(s) in the last "
        f"{data.get('window_days')} days."
    )
    lines = [str(headline)]
    for row in findings[:MAX_FINDINGS_SHOWN]:
        label = _ANOMALY_LABELS.get(str(row.get("kind")), "Finding")
        # `explanation` is engine prose and already names the amount and the
        # threshold it was judged against, which is what §9.11 requires. A finding
        # is a dict, so it is never interpolated whole: that would print a repr.
        lines.append(
            f"{label}: {row.get('merchant')} on {row.get('occurred_on')} -- "
            f"{row.get('explanation')}"
        )
    if len(findings) > MAX_FINDINGS_SHOWN:
        lines.append(
            f"{len(findings) - MAX_FINDINGS_SHOWN} further finding(s) are listed on "
            "the Notifications screen."
        )
    lines.append("_Reduced mode: the language model is unavailable._")
    return "\n\n".join(lines)


def _unavailable(envelope: Envelope, subject: str) -> str:
    reason = envelope.error or f"the tool returned status '{envelope.status.value}'"
    return (
        f"I cannot give you a {subject} right now: {reason}. I am also running in "
        "reduced mode because the language model is unavailable, so I will not "
        "estimate a figure. The Dashboard and Forecast screens compute the same "
        "numbers directly from your ledger."
    )
