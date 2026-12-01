"""End-to-end smoke test for the three hero features (PRD v1.1 US-1.1/2.1/3.1).

Drives the real HTTP surface of a running server with a real cookie, a real CSRF
token and a real database, so a pass here means the product works rather than that
a function returned the right shape.  Nothing is mocked.

    python scripts/smoke.py --base-url http://127.0.0.1:8010

Exit code 0 = every check passed.  The script prints one line per check and a
summary, which is what makes it usable as a post-deploy gate (NFR-20).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from typing import Any, Iterator

import httpx

PASSWORD = "demo1234"
USERNAME = "persona_a"

_passed: list[str] = []
_failed: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    line = f"  {'PASS' if ok else 'FAIL'}  {name}"
    if detail:
        line += f"  -- {detail}"
    print(line)
    (_passed if ok else _failed).append(name)
    return ok


def section(title: str) -> None:
    print(f"\n{title}")


def sse_events(response: httpx.Response) -> Iterator[tuple[str, dict[str, Any]]]:
    """Parse a text/event-stream body into (event, data) pairs."""
    event, data = "message", []
    for raw in response.iter_lines():
        line = raw.rstrip("\r")
        if line == "":
            if data:
                blob = "\n".join(data)
                try:
                    yield event, json.loads(blob)
                except json.JSONDecodeError:
                    yield event, {"raw": blob}
            event, data = "message", []
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if data:
        try:
            yield event, json.loads("\n".join(data))
        except json.JSONDecodeError:
            yield event, {"raw": "\n".join(data)}


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf-token"\s+content="([^"]*)"', html)
    return match.group(1) if match else ""


def strip_tags(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--username", default=USERNAME)
    parser.add_argument("--password", default=PASSWORD)
    parser.add_argument(
        "--timeout", type=float, default=300.0,
        help="Per-request seconds. A turn answered by a real model can take over a "
             "minute once the figure verifier asks for a regeneration, so the "
             "default is sized for LLM_ENABLED=true; CI runs rule-based and is fast.",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(base_url=base, timeout=args.timeout, follow_redirects=False) as client:
        # ── 0. platform health ──────────────────────────────────────────────
        section("0. Platform")
        health = client.get("/healthz")
        check("GET /healthz", health.status_code == 200, health.text[:80])
        ready = client.get("/readyz")
        body = ready.json() if ready.status_code == 200 else {}
        check("GET /readyz", ready.status_code == 200 and body.get("ready") is True,
              json.dumps(body)[:110])

        # A browser and a script have to be refused differently: the first is sent
        # to the login form, the second gets JSON. Rendering
        # {"detail": "not authenticated"} over a screen is what a reviewer sees.
        browser = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        anon = client.get("/dashboard", headers=browser)
        location = anon.headers.get("location") or ""
        check("anonymous browser is sent to the login form",
              anon.status_code in (302, 303) and "/login" in location,
              f"status {anon.status_code} -> {location}")
        check("the login redirect remembers where the user was going",
              "next=" in location, location)
        api_anon = client.get("/dashboard", headers={"Accept": "*/*"})
        check("anonymous API call is refused as JSON", api_anon.status_code == 401,
              f"status {api_anon.status_code} {api_anon.text[:48]}")

        # A cookie whose session row is gone -- exactly what reseeding leaves in
        # every open browser -- must not be read as a signed-in visitor. It used to
        # send /login straight back to /dashboard, which refused it: a lockout with
        # no route back to the form short of deleting cookies by hand.
        with httpx.Client(base_url=base, timeout=args.timeout, follow_redirects=False,
                          cookies={"cc_session": "stale-from-before-a-reseed"}) as stale:
            stale_login = stale.get("/login")
            check("a stale cookie can still reach the login form",
                  stale_login.status_code == 200 and "<form" in stale_login.text,
                  f"status {stale_login.status_code}")
            bounced = stale.get("/login", params={"next": "/goals"})
            check("a bounced visitor is told the session lapsed",
                  bounced.status_code == 200 and "no longer valid" in bounced.text,
                  f"status {bounced.status_code}")
            hostile = stale.get("/login", params={"next": "//evil.example.com"})
            check("next= cannot be used as an open redirect",
                  "evil.example.com" not in hostile.text, f"status {hostile.status_code}")

        # ── 1. authentication ───────────────────────────────────────────────
        section("1. Authentication")
        bad = client.post("/login", data={"username": args.username, "password": "wrong"})
        check("wrong password rejected", bad.status_code == 200 and "do not match" in bad.text,
              f"status {bad.status_code}")

        login = client.post("/login", data={"username": args.username, "password": args.password})
        check("demo login succeeds", login.status_code in (302, 303),
              f"status {login.status_code}, cookie={'cc_session' in client.cookies}")

        dash = client.get("/dashboard")
        token = csrf_of(dash.text)
        check("GET /dashboard renders", dash.status_code == 200, f"{len(dash.text)} bytes")
        check("CSRF token issued", len(token) >= 16, token[:12] + "...")
        client.headers["X-CSRF-Token"] = token

        # ── 2. F2 safe-to-spend + projection (H2) ───────────────────────────
        section("2. Hero feature F2 - safe-to-spend and 90-day projection")
        text = strip_tags(dash.text)
        check("dashboard shows a safe-to-spend figure",
              re.search(r"(?i)safe to spend", text) is not None)
        hkd = re.findall(r"HK?D?\s?[\d,]+\.\d{2}", text)
        check("dashboard shows money amounts", len(hkd) >= 3, f"{len(hkd)} found")

        forecast = client.get("/forecast")
        ftext = strip_tags(forecast.text)
        check("GET /forecast renders", forecast.status_code == 200)
        check("forecast exposes the 90-day horizon",
              re.search(r"(?i)(90[- ]day|next 90 days|horizon)", ftext) is not None)
        check("forecast states a closing balance or shortfall",
              re.search(r"(?i)(closing|shortfall|projected|runs out)", ftext) is not None)

        # ── 3. F1 natural-language capture (H1) ─────────────────────────────
        section("3. Hero feature F1 - natural-language capture")
        undoable: list[dict[str, Any]] = []
        # The marker makes the row uniquely identifiable to this run, so the
        # isolation check at the end cannot be satisfied by seeded data that
        # happens to mention the same merchant.
        marker = f"SMOKE{int(time.time()) % 100000}"
        quick = client.post("/capture/quick",
                            data={"text": f"lunch 45 at canteen {marker} yesterday"})
        qbody = quick.json() if quick.status_code == 200 else {}
        check("quick capture parses", quick.status_code == 200 and qbody.get("ok") is True,
              json.dumps(qbody)[:150])
        fields = (qbody.get("diff") or {}).get("fields") or {}
        check("parse produced an amount", bool(fields.get("amount")),
              json.dumps(fields)[:160])
        check("parse produced a category",
              bool(fields.get("category")) and fields.get("category") != "Uncategorised",
              json.dumps(fields)[:160])
        check("parse produced a merchant", bool(fields.get("merchant")),
              json.dumps(fields)[:160])
        check("parse resolved a date", bool(fields.get("occurred_on")),
              json.dumps(fields)[:160])

        confirm_token = qbody.get("confirm_token") or ""
        check("write is gated behind a confirm token", len(confirm_token) >= 8)

        confirmed = client.post("/chat/confirm", json={"confirm_token": confirm_token})
        cbody = confirmed.json() if confirmed.status_code == 200 else {}
        check("confirm commits the transaction",
              confirmed.status_code == 200 and cbody.get("ok") is True,
              confirmed.text[:200])
        undoable = cbody.get("undoable") or []
        check("confirm response offers an undo window", bool(undoable),
              json.dumps(undoable[:1])[:160])

        replay = client.post("/chat/confirm", json={"confirm_token": confirm_token})
        check("confirm token is single-use", replay.status_code in (410, 200)
              and (replay.status_code == 410 or replay.json().get("ok") is not True),
              f"status {replay.status_code}")

        txns = client.get("/transactions")
        check("captured row appears in the ledger",
              txns.status_code == 200 and marker in txns.text,
              f"status {txns.status_code}")

        # ── 4. F1/F2/F3 through the agent turn (SSE) ────────────────────────
        section("4. Agent turn over SSE")
        turns = {
            "F2 safe-to-spend": "how much can I safely spend today?",
            "F3 affordability": "can I afford a 9000 HKD laptop next month?",
            "F1 capture by chat": "spent 45 on lunch at canteen today",
        }
        confirm_from_chat = ""
        for label, utterance in turns.items():
            collected: list[tuple[str, dict[str, Any]]] = []
            with client.stream("POST", "/chat/messages",
                               data={"text": utterance}) as response:
                if response.status_code != 200:
                    check(f"{label} streams", False, f"status {response.status_code}")
                    continue
                for event, payload in sse_events(response):
                    collected.append((event, payload))
            names = [event for event, _ in collected]
            answer = "".join(
                str(p.get("text") or p.get("delta") or "") for e, p in collected
                if e in ("delta", "token", "answer", "done")
            )
            done = [p for e, p in collected if e == "done"]
            ok = "done" in names and (bool(answer.strip()) or bool(done))
            check(f"{label} completes a turn", ok,
                  f"events={sorted(set(names))} chars={len(answer)}")
            check(f"{label} answer carries no tool markup",
                  "<tool" not in answer.lower(), answer[:80])
            if answer.strip():
                print(f"        answer: {answer.strip()[:220]}")
            for _event, payload in collected:
                pending = (payload or {}).get("pending_write") if isinstance(payload, dict) else None
                if isinstance(pending, dict) and pending.get("confirm_token"):
                    confirm_from_chat = pending["confirm_token"]
            if not ok:
                print(f"        raw: {json.dumps(collected)[:400]}")

        if confirm_from_chat:
            chat_confirm = client.post("/chat/confirm",
                                       json={"confirm_token": confirm_from_chat})
            check("chat-captured write commits",
                  chat_confirm.status_code == 200 and chat_confirm.json().get("ok") is True,
                  chat_confirm.text[:160])

        # ── 5. undo (A9) ────────────────────────────────────────────────────
        section("5. Undo window")
        audit_id = (undoable[0] or {}).get("audit_id") if undoable else None
        if audit_id:
            undo = client.post(f"/undo/{audit_id}")
            ubody = undo.json() if undo.status_code == 200 else {}
            check("undo reverses the last write",
                  undo.status_code == 200 and ubody.get("ok") is True,
                  undo.text[:160])
            after = client.get("/transactions")
            check("undone row is no longer in the ledger",
                  after.status_code == 200 and marker not in after.text)
        else:
            check("undo reverses the last write", False, "no audit_id offered")

        chat_page = client.get("/chat")
        check("chat screen renders the undo tray",
              chat_page.status_code == 200 and 'id="undoTray"' in chat_page.text)

        # ── 6. remaining screens ────────────────────────────────────────────
        section("6. Every screen renders")
        for path in ("/transactions", "/budgets", "/goals", "/forecast",
                     "/notifications", "/settings", "/reports", "/chat"):
            page = client.get(path)
            check(f"GET {path}", page.status_code == 200, f"status {page.status_code}")

        # ── 6b. statement import (S5, FR-04) ─────────────────────────────
        section("6b. Statement import")
        import_marker = f"Smoke Import {int(time.time())}"
        csv_body = ("Date,Description,Amount,Currency\n"
                    f"2026-10-01,{import_marker},-12.34,HKD\n")
        imp_home = client.get("/import")
        check("GET /import renders", imp_home.status_code == 200,
              f"status {imp_home.status_code}")
        up = client.post("/import/upload",
                         files={"file": ("smoke.csv", csv_body.encode(), "text/csv")})
        review_at = up.headers.get("location", "")
        check("upload redirects to the review screen",
              up.status_code in (302, 303) and review_at.startswith("/import/"),
              f"status {up.status_code} -> {review_at}")
        review_page = client.get(review_at)
        check("review shows the uploaded row",
              review_page.status_code == 200 and import_marker in review_page.text)
        conf = client.post(review_at.rstrip("/") + "/confirm", data={})
        check("confirm redirects to the import result",
              conf.status_code in (302, 303), f"status {conf.status_code}")
        ledger = client.get("/transactions", params={"merchant": import_marker})
        check("imported row is in the ledger",
              ledger.status_code == 200 and import_marker in ledger.text)
        dup = client.post("/import/upload",
                          files={"file": ("smoke.csv", csv_body.encode(), "text/csv")})
        check("same-file re-upload returns the existing batch, not an error",
              dup.status_code in (302, 303)
              and (dup.headers.get("location") or "").startswith("/import/"),
              f"status {dup.status_code} -> {dup.headers.get('location')}")

        # ── 7. isolation (I4) ───────────────────────────────────────────────
        section("7. Ownership isolation")
        with httpx.Client(base_url=base, timeout=args.timeout, follow_redirects=False) as other:
            other.post("/login", data={"username": "persona_b", "password": PASSWORD})
            theirs = other.get("/transactions")
            check("persona_b cannot see persona_a's capture",
                  theirs.status_code == 200 and marker not in theirs.text,
                  f"status {theirs.status_code}")

    section("Summary")
    print(f"  passed {len(_passed)}   failed {len(_failed)}")
    if _failed:
        print("  failing checks:")
        for name in _failed:
            print(f"    - {name}")
    return 0 if not _failed else 1


if __name__ == "__main__":
    sys.exit(main())
