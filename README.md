# CashCompass

An AI money companion for students and early-career earners: fixed income, fixed
bills, and a lot of small spending in between. Base currency is **HKD**. The agent
interface is **English only**.

The product answers three questions, and everything else exists to support them:

| # | Hero feature | Where |
|---|---|---|
| **F1** | Say what you spent in one sentence; it becomes a structured, categorised ledger row you confirm before it is written | quick-capture box on every screen, and `/chat` |
| **F2** | "How much can I safely spend?" — one number derived from balances, expected income, committed outflows, goal contributions and a safety buffer, plus a 90-day projection | `/dashboard`, `/forecast` |
| **F3** | "Can I afford this?" — a verdict with quantified impacts and costed alternatives (defer, instalments, reduce a goal) | `/chat`, `/forecast` |

**Design invariant:** the model never produces a monetary figure. Every number is
computed in Python from stored rows, and every figure in a response is reconciled
against tool output before it is shown (`app/agent/verifier.py`). If the model is
unreachable the product degrades to rule-based operation rather than guessing
(NFR-08) — see `app/agent/degraded.py`.

---

## Quick start

Prerequisites: **Python 3.12** and **PostgreSQL 16**. Redis is optional (the rate
limiter fails open without it).

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt -r requirements-dev.txt   # Windows
# .venv/bin/pip install -r requirements.txt -r requirements-dev.txt     # Linux/macOS

copy .env.example .env          # then fill in SECRET_KEY and the model settings
```

Create the schema, load the taxonomy and the three demonstration personas:

```bash
python scripts\create_schema.py
python scripts\seed.py --reset
```

Run:

```bash
python -m uvicorn app.main:app --port 8000
```

Sign in at <http://127.0.0.1:8000/login> with any of:

### Or the whole stack in one command (Docker)

```bash
copy .env.example .env      # fill in SECRET_KEY and the model settings
docker compose up --build   # -> http://localhost:8000, schema + taxonomy + help
                            #    documents + rates + the three personas seeded
```

| Username | Password | Persona |
|---|---|---|
| `persona_a` | `demo1234` | Undergraduate in hall, allowance from parents plus a part-time job |
| `persona_b` | `demo1234` | Postgraduate researcher, multi-currency income, rent due before the stipend lands |
| `persona_c` | `demo1234` | Early-career professional, fixed salary, saving an emergency fund |

Each persona carries twelve months of labelled history, so every screen is
populated and the projection has something to project.

---

## Verifying a build

```bash
python scripts\smoke.py --base-url http://127.0.0.1:8000   # end-to-end, real HTTP + real DB
python -m pytest tests -q                                   # engines, matcher, verifier, routing
```

`scripts/smoke.py` drives the product the way a user does — logs in, captures a
transaction, confirms it, undoes it, runs all three hero features through an
agent turn, imports a CSV statement end to end, renders every screen, and checks
that one persona cannot see another's ledger. Exit code 0 means the deployment is
usable, which makes it a post-deploy gate rather than a development convenience.

`GET /healthz` is liveness; `GET /readyz` reports the database, the schema and
whether a model is reachable.

---

## Configuration

All configuration is environment variables read by `app/config.py`. The two that
change behaviour the most:

- **`LLM_ENABLED`** — set to `false` to run fully rule-based on purpose. Every
  feature still works; only the narrative is templated. This is the mode CI and
  offline demos use.
- **`LLM_BASE_URL`** — only needed for a proxy or relay endpoint. Without it the
  key is sent to `api.openai.com`.

If the provider is unreachable, `app/llm/client.py` bounds the call (including the
TCP connect phase, which is what actually hangs) and then opens a circuit breaker
so subsequent requests degrade immediately instead of each paying the timeout.
`GET /readyz` reports how long the circuit stays open.

---

## Layout

```
app/
  agent/       loop, context assembly, tools (18), skills, verifier, degraded mode,
               memory, confirm tokens, the deterministic NL parser
  engines/     safe_to_spend, projection, affordability, categorise, anomaly, fx,
               goals, report, ingest -- pure functions over value types, no DB
               and no model access
  data/        ORM models, the ownership-scoped repository layer, undo
  web/         routes, Jinja2 templates, static assets (no build step)
  auth/        argon2id, session cookie, CSRF
  guards/      rate limits and the daily token budget
  llm/         LiteLLM wrapper: model tiers, attempt deadlines, circuit breaker
  scheduler/   in-process jobs: fx refresh, projection refresh, alert evaluation,
               weekly summary, monthly report
  seed/        system taxonomy (PRD §17.1), per-user bootstrap, help documents
scripts/       create_schema.py, seed.py, smoke.py, docker_entrypoint.py, persona generator
eval/          labelled datasets, run_eval.py, results (JSON + Markdown report)
tests/         unit and regression tests (no DB, no network)
Dockerfile  docker-compose.yml  scripts/deploy/   packaging + runbook; SWAS host provisioned
```

The server-rendered UI is Jinja2 + HTMX + Chart.js with a hand-rolled design
system in `app/web/static/app.css`. There is no SPA build pipeline.

---

## Documents

`Project_Proposal_Toward_Reliable_AI_Agents.docx` is the approved project proposal.
`Testing_Report.docx` records the testing methodology, the labelled datasets and
the measured results; the raw evaluation outputs live in `eval/results/`.

## Status

Implemented and verified end to end: authentication and sessions; the ledger with
multi-currency and per-transaction rate snapshotting; the five-stage categorisation
pipeline; budgets; savings goals; safe-to-spend; the 90-day projection; the
affordability simulator; anomaly detection; the agent tool loop (18 tools) with
confirmation gating and a 24-hour undo window; the reduced-mode path;
notifications; weekly and monthly report generation with the in-application
reader and scheduler; CSV statement import and receipt vision capture with
dedupe review; the help-document knowledge base with full-text retrieval and
citations; every screen. Agent answers arrive complete — there is no token
streaming (PRD D14).

Packaging and deployment are in place (`Dockerfile`, `docker-compose.yml`, a
seeding container entrypoint, `scripts/deploy/`); the production deployment runs
on one Alibaba Cloud SWAS instance in Shenzhen via docker compose, gated by
`scripts/smoke.py` after every deploy.

Deferred: pgvector embedding retrieval (help retrieval runs on PostgreSQL
full-text search), Alembic migrations (the schema bootstraps with `create_all`),
CI wiring. The categorisation evaluation runner ships in `eval/run_eval.py`.
