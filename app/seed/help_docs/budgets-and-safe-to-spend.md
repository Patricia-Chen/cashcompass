# Budgets and safe-to-spend

## The monthly budget

Budgets holds one number: your total spending limit for the current month, in HKD. There is no envelope budgeting and no rollover -- what you set is what the Dashboard progress bar measures. Optional per-category caps can be added on the same screen; they are advisory and show as warnings when crossed.

Set the budget from the screen or through the agent ("set my October budget to 4000"). Changing it is a write, so it goes through a confirmation card like everything else.

## Safe-to-spend

Safe-to-spend answers one question: **how much can I spend today without endangering anything I already know is coming?** It is the hero figure on the Dashboard, and it expands into five terms:

1. **Current total balance** across all your accounts, in HKD.
2. **Minus upcoming committed obligations** -- rent and other recurring expenses already scheduled before your next income.
3. **Minus expected recurring spending** -- the daily pace of your habitual spending over the days the money has to last.
4. **Minus your safety buffer** -- the reserve you configured in Settings (default HKD 500). It is never counted as spendable.
5. **Divided by the days remaining** in the current income period, which gives the daily allowance shown next to the headline.

Every figure comes from application code over your stored rows -- the language model never computes money, and a verifier reconciles every number the agent quotes before you see it.

## Budget alerts

The notifications system can watch the budget for you: an alert at 80% and at 100% of the monthly total. Like all event alerts it is **off by default**; enable it in Notifications, where it also shows its cooldown so you are not spammed.

## Asking the agent

"Review my month" triggers the budget-review skill: variance against the budget, attribution by category, and a recommendation for next month, all grounded in your own ledger.
