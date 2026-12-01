---
name: budget-review
description: Review a month -- variance against budget, what drove it, and a defensible figure for next month.
trigger: the user asks to "review my month", "how did I do", or why they overspent.
version: 1
---

# Budget review

## When to use
The user asks for a review of a completed or current month, or asks why they went
over budget.

## Steps
1. Call `get_budget_status` for the month. Report spent, the budget amount, the
   remaining figure and the used percentage.
2. Call `aggregate_spending` grouped by category for the same month, then for the
   month before it. Attribute the variance to the categories the tool names; quote
   each category's change from the returned rows.
3. Call `detect_anomalies` over the month. If it returns duplicates or unusual
   amounts, list them, because a single odd charge is often the whole variance.
4. Recommend next month's figure only from what the tools returned: last month's
   actual spend, plus the recurring obligations inside next month, plus the safety
   buffer. State each of those three inputs as you state the recommendation.
5. If the user wants the new budget applied, call `manage_goal`-style confirmation
   flow is not available for budgets -- tell them to change it on the Budgets
   screen. Do not claim you changed it.

## Constraints
- Every category name and every amount comes from a tool result.
- Do not moralise about a category. Report the change and its size.
- Do not recommend cutting a specific merchant or subscription by name unless
  `aggregate_spending` or `detect_anomalies` returned it.
- If fewer than two months of history exist, say that a month-on-month comparison
  is not possible rather than comparing against nothing.