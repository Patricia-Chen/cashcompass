# Privacy and security

## What is collected

A username and a password. That is the whole account. CashCompass does not ask for an email address, a phone number, or any identity document, and it has no password-recovery flow for the same reason: there is nothing to recover to. If a password is lost, register a new username.

## What is stored

- Your ledger, accounts, income sources, budgets, goals and settings.
- The files you import: CSV statements and receipt images are stored server-side under your account so a confirmation step can re-read them (the server, not your browser, is the source of truth for amounts).
- An append-only audit log of every write (actor, timestamp, before, after, reason) and the agent's conversation history and trace for each turn.

## What leaves the system

Nothing is sent outbound on your behalf: no email, no SMS, no push, no IM bots. The only external calls the server makes are to the language-model provider (for the text and figures of your turn) and to the public exchange-rate API. Reports and notifications are written into the database and wait for you inside the application.

## How it is protected

- Passwords are hashed with argon2id; sessions are server-side cookies.
- Every mutating route is CSRF-protected and rate-limited per user and per IP.
- Data isolation is enforced in the data-access layer: every repository is bound to one authenticated user, so one account cannot express a query against another's rows.
- Imported file contents, merchant names and notes are treated as untrusted data everywhere -- they can never be interpreted as instructions by the agent.

## Your data out

Settings > Export downloads everything the account holds as JSON, with money as exact strings. There is no account-deletion flow in v1; the export is the exit ramp.
