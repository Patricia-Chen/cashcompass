# Importing statements and receipts

The Import screen (S5) turns a bank or e-wallet CSV export into ledger rows, with de-duplication at every step.

## CSV statement import

1. **Upload** a `.csv` file (up to 2 MB). The file is stored under your account and hashed; uploading the same file twice returns the original batch instead of creating a duplicate.
2. **Review the mapping.** Column detection is automatic -- date, description, amount (or separate debit/credit columns), currency, category. Every mapping can be overridden with the dropdowns before you confirm.
3. **Check the pills.** Each parsed row is classified as *new*, *duplicate* or *failed*. Duplicate detection uses a per-row fingerprint (date, amount, currency, merchant), checked against your existing ledger and against earlier rows in the same file.
4. **Confirm.** Only *new* rows are written; duplicates are skipped, and the import report tells you exactly how many of each. Amounts may carry commas, parentheses (accounting negative), or an explicit sign; dates are parsed day-first when ambiguous.

Supported currencies in the file: HKD, CNY, USD. Each imported row snapshots the exchange rate of its date, so historical totals never shift when the rate table updates.

## Receipt import

Upload a receipt image; the agent extracts merchant, date and line items with a per-field confidence. Choose per-item rows or one aggregated transaction. As with CSV, you review the drafts, then confirm; the confirmation step re-extracts from the stored image so the server, not the browser, is the source of truth for every amount.

## Non-Latin text

Merchant names in any script (for example a Taobao or Alipay statement) are preserved verbatim in the raw-merchant field and are treated strictly as data, never as instructions.
