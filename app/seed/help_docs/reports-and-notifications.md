# Reports and notifications

## Scheduled reports

CashCompass writes two reports on a schedule, without being asked:

- **Weekly summary** -- every Sunday at 20:00, covering the current week: spending to date by category, variance against the previous week, budget progress, safe-to-spend, the look-ahead (shortfall risk, goals) and up to three observations grounded in your own data.
- **Monthly report** -- the 1st of each month at 09:00, covering the last completed month, with the same structure plus budget utilisation.

Both appear in the in-application reader on the **Reports** screen, newest first. You can also ask the agent to regenerate either one at any time ("generate my weekly summary"); regenerating a period overwrites the stored copy.

There is deliberately **no PDF, no spreadsheet and no email** -- reading happens inside the application only.

## The notification centre

The product sends nothing outbound, ever. Scheduled jobs and alerts write rows into the in-application inbox; the bell in the navigation shows the unread count and everything waits for you on your next visit.

## Event alerts

Three alerts exist, all **off by default** and individually enableable in Notifications:

1. **Budget threshold** -- fires at 80% and again at 100% of the monthly budget.
2. **Projected shortfall within seven days** -- links into the cashflow-crisis analysis.
3. **Unusual transaction** -- duplicate charges or amounts far outside your normal range, from the nightly anomaly scan.

Each alert has a cooldown, so a condition that stays true does not re-fire every hour. Quiet hours (Settings) hold non-critical notifications until morning.

## Figures you can trust

Every number in a report or alert is computed by application code over stored rows and reconciled by the figure verifier before display; the language model only writes the narrative around figures it is given.
