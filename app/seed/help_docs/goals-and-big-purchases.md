# Goals and big purchases

## Savings goals

A goal is a named target with an amount and a deadline -- a laptop, a trip home, a deposit. Create one on the Goals screen or through the agent. For each goal CashCompass computes:

- **saved** -- what you have contributed so far;
- **recommended monthly contribution** -- what it takes to hit the target by the deadline given what is already saved;
- **progress** -- percent funded and months remaining.

Contributions are recorded explicitly; a goal is never funded silently by "leftover" money.

## The big-purchase planner

When the agent detects a large-purchase intent ("I want a new iPhone by December"), it loads the big-purchase-planner skill: it clarifies the target and deadline, computes the required contribution, checks the plan against your projection for conflicts, and produces a month-by-month schedule. If the plan is feasible it offers to create the goal -- with a confirmation card, like every write.

## Affordability checks

Ask "can I afford a HKD 3,200 trip to Tokyo next month?" and the simulation returns:

- a **verdict** (yes / yes-with-conditions / no) computed from the 90-day projection;
- **quantified impacts** -- the new safe-to-spend, the daily allowance after the purchase, and whether the purchase creates or moves a shortfall date;
- **alternatives** -- for example what a later date or a smaller amount would change.

The threshold for "large" is yours: Settings holds a large-purchase threshold (default HKD 2,000). When you record a transaction at or above it, the agent automatically offers an affordability check in the same conversation.

The simulation never touches the ledger; only recording the purchase does, and only after you confirm.
