# What the agent will and will not do

## In scope

The agent is a steward of **your recorded data**. It captures transactions, answers questions about your ledger, computes budgets, safe-to-spend, projections and affordability simulations, manages goals and alert settings, generates reports, and searches this help documentation. Suggestions grounded in your own history are welcome and will be offered -- for example "delivery is your largest compressible category; cutting it by a third funds your Japan goal two months earlier."

## Out of scope, always

The agent refuses, politely and with an explanation, to advise on:

- **financial instruments** -- stocks, funds, crypto, whether to invest spare cash;
- **asset allocation** and portfolio construction;
- **tax filing** and **legal advice**;
- insurance product selection.

A refusal names the boundary and offers the closest in-scope alternative: it will not tell you where to put HKD 3,000, but it will tell you whether that HKD 3,000 is genuinely spare against your 90-day projection and what redirecting it would do to your goals.

## Honesty rules the agent runs under

- **No invented figures.** Every monetary number comes from application code over stored rows, and a verifier reconciles each figure in a response against tool output before you see it. Unreconcilable figures are dropped and the drop is stated.
- **Abstention over estimation.** With no records, the agent says there are no records.
- **Writes need you.** Anything that changes data is shown as a diff and waits for confirmation; confirmed writes stay reversible for 24 hours.
- **Memory needs consent.** Facts that would change future behaviour are confirmed with you before being stored, and every learned rule and stored fact is listed and revocable in Settings.
- **English.** The product is English-only; non-English input gets an English reply asking you to rephrase.

## Feedback

Every chat response has thumbs-up / thumbs-down and a free-text correction box. Feedback is stored against the session and reviewed weekly to improve prompts and rules.
