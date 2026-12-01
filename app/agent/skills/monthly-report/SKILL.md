---
name: monthly-report
description: Structure and wording for the monthly report -- income, spending, variance, position, next month.
trigger: the monthly scheduled job, or the user asks for their monthly report.
version: 1
---

# Monthly report

## When to use
The monthly scheduled job, or an explicit request for "my monthly report".

## Structure
Produce exactly these five sections, in this order, each headed and short.

1. **Position** -- opening balance, closing balance, net change. From
   `get_budget_status` and `forecast_cashflow`.
2. **Income** -- every income row for the month with its amount and date, from
   `aggregate_spending` filtered to income. Total at the end.
3. **Spending** -- categories in descending order of amount, from
   `aggregate_spending` grouped by category. Name the top three explicitly; group
   the rest as "everything else" only if the tool returned a total to compare
   against.
4. **Variance** -- against the budget, and against the previous month. One
   sentence per material category, each carrying its figure.
5. **Next month** -- the projected shortfall date if any, the recurring
   obligations already known, and the recommended budget figure with its inputs
   stated.

## Constraints
- Every figure in the report is traceable to a tool result. The report is a
  rendering of tool output, not a summary written from memory of the conversation.
- No advice about instruments, no forecasts beyond the projection horizon.
- If a section has no data, write "no records for this month" in that section.
  Never omit the section and never estimate it.
- Length: aim for under 350 words. The report is stored as Markdown and rendered
  in the application.