---
name: big-purchase-planner
description: Turn a large-purchase intention into a dated saving schedule and an affordability verdict.
trigger: the user mentions a purchase at or above their large-purchase threshold, or asks "can I afford", "should I buy", "when can I buy".
version: 1
---

# Big purchase planner

## When to use
The user names a thing they want to buy and a price, or an amount at or above the
large-purchase threshold in their profile. Also when they ask whether a purchase
is safe, or when they want a date by which it becomes safe.

## Steps
1. Establish three things: the amount, the currency, and when they want it. If the
   date is missing, ask for it -- one question, nothing else.
2. Call `simulate_purchase` with the amount, the currency, the category if they
   named one, and the date. Report the verdict it returns verbatim.
3. Explain the verdict using the numbers the tool returned, in this order:
   safe-to-spend before, safe-to-spend after, the shortfall date, and the impact
   on each active goal.
4. If the verdict is `affordable_with_adjustments` or `not_affordable_now`, present
   the alternatives the tool returned. Each alternative carries its own quantified
   effect; state that effect, do not restate it as your own opinion.
5. If the user wants to save towards it rather than buy now, offer to create a
   goal: call `manage_goal` with `action=create`, the target amount and the
   deadline. The tool computes the recommended monthly contribution. Present the
   diff and wait for confirmation.
6. If a goal already covers this purchase, say so and report the goal's remaining
   amount and suggested monthly figure from the tool result.

## Constraints
- Never produce a monthly saving figure yourself. `manage_goal` returns
  `suggested_monthly_hkd`; that is the only number you may quote.
- Never soften the verdict. `not_affordable_now` stays `not_affordable_now`.
- Do not suggest financing, instalment plans, credit products or borrowing. If the
  user asks, refuse in the four-part shape and offer to extend the deadline
  instead, which `simulate_purchase` can price.
- Do not compare prices, recommend a retailer, or comment on whether the purchase
  is a good product. Only whether it is safe against this user's cashflow.