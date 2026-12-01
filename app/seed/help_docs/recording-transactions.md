# Recording transactions

There are four ways in, and all of them end in the same place: a confirmation card, then the ledger.

## Quick capture

The quick-capture box sits on every screen. Type a natural phrase -- "mcdonalds 42", "bubble tea 28 yesterday", "mum sent 2000" -- and the agent parses amount, merchant, date, direction and category, then asks you to confirm. You can paste an image of a receipt into the same box.

## Chat

The Chat screen takes the same natural language and can handle multiple items, corrections ("no, that was groceries, not dining") and questions in one conversation.

## Manual entry

Transactions > New transaction: the deterministic form. Use it when you want full control over every field, including the account, currency and category.

## Receipt photo

Import > Receipt upload (PNG, JPEG, WEBP or GIF, up to 6 MB). Vision extraction reads the merchant, date and line items; you can ask for one aggregated transaction instead of per-item rows. Nothing is written until you confirm, and the server re-reads the stored image at confirmation time, so what you see is what gets written.

## Confirmation, provisional rows and undo

- Every write shows a diff card first. Nothing touches the ledger without your confirmation.
- A row categorised below the confidence threshold (70% by default) is flagged **provisional** and kept out of category analytics until you confirm or correct it. Look for the review queue on the Transactions screen.
- Confirmed writes are reversible for **24 hours** from the undo tray on the Chat screen. The audit log itself is append-only and never rewritten.

## Corrections teach the system -- only if you agree

When you correct a category, the agent may ask whether it should remember the mapping ("Starbucks is always Dining"). A learned rule is created **only** when you explicitly say yes, and every rule is listed and revocable in Settings.
