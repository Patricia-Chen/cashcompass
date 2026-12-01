# The 90-day forecast and shortfall dates

## What the projection is

The Forecast screen shows your projected balance, day by day, for the next 90 days. It is built from:

- today's real balances across all accounts;
- scheduled recurring income (allowance, salary, stipend) and recurring expenses (rent, bills);
- your recent discretionary spending, projected forward at its observed daily pace.

The projection is a single deterministic path -- there are no Monte-Carlo bands and no scenario comparison. The assumption list next to the chart is read-only and shows exactly what went in.

## The shortfall date

The **shortfall date** is the first projected day your total balance falls below your safety buffer. It is marked on the chart and referenced by safe-to-spend, by affordability checks and by the cashflow-crisis skill. If no day in the horizon breaches the buffer, the forecast says so plainly.

## When a shortfall is coming

If a shortfall lands within seven days -- or you tell the agent you are worried about money -- the cashflow-crisis skill activates: it lists the expenses that can actually be deferred, quantifies the gap, and lays out options (delay a purchase, reduce a category, move a goal deadline). It never suggests borrowing products or investment moves; that is outside the agent's scope by design.

You can enable an event alert for "projected shortfall within seven days" in Notifications. It is off by default and links straight into the crisis analysis when it fires.

## Refresh

The projection refreshes daily at 04:00 as a system job and immediately whenever you record or edit a transaction, so the Dashboard always shows a current path.
