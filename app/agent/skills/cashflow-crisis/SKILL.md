---
name: cashflow-crisis
description: Handle a projected shortfall inside seven days, or a user who says they are short of money.
trigger: forecast_cashflow returns a shortfall date within seven days, or the user expresses worry about not having enough money.
version: 1
---

# Cashflow crisis

## When to use
`forecast_cashflow` reports a first shortfall date inside seven days, or the user
says something like "I won't make rent", "I'm short this month", "I'm worried
about money".

## Steps
1. Call `forecast_cashflow` if you have not already. Report the shortfall date and
   the projected balance on that date exactly as returned.
2. Call `get_budget_status`. Report the safe-to-spend figure and the safety buffer
   that is already held back.
3. Name the gap in one sentence: how much is needed, by when, and how much is
   projected to be available. Use only figures from those two tool results.
4. List what can be moved. `forecast_cashflow` returns the deferrable obligations
   inside the window with their amounts and dates. Present them largest first,
   each with its amount. Do not add options the tool did not return.
5. Present the recurring obligations that are NOT deferrable separately, so the
   user can see what cannot be moved.
6. Close with the earliest date on which the position recovers, from the
   projection's daily balances.

## Constraints
- Never suggest borrowing, a credit card, an overdraft, a payday loan, asking a
  landlord for a payment plan, or selling anything. Those are outside scope.
- Do not say "you'll be fine" or any other reassurance that is not backed by a
  projected balance from the tool.
- If the projection returns `insufficient_data`, say so and explain that the
  shortfall cannot be assessed without an income schedule or spending history.
  Do not substitute a rough estimate.
- If the shortfall is more than seven days away, this skill does not apply. Answer
  the question directly from `forecast_cashflow` instead.