# Multi-currency: HKD base, CNY and USD

## The rule

The base currency is **HKD**, fixed system-wide. The supported currencies are HKD, CNY and USD; a transaction can be recorded in any of them. Every transaction stores four things: the original amount, its currency, the exchange rate **captured at write time**, and the resulting HKD amount.

## Why the snapshot matters

Because the rate is stored on the row, historical figures never change when rates move. A 500 CNY dinner recorded in September stays the same HKD number in October's report, even if the rate drifted. Aggregation, budgets, safe-to-spend, the projection and reports all operate on the HKD amounts; the original currency is shown alongside, never instead.

## The rate table

A dated exchange-rate table is refreshed daily at 03:00 from a free public rate API (frankfurter.app). If the refresh fails, the most recent stored rate is reused and the staleness is recorded -- conversion never blocks a write. Adding a fourth currency is a data change, not a code change, but v1 ships with the three.

## Recording foreign-currency transactions

- Quick capture and chat understand currency: "taobao order 259 cny", "$45 usd lunch".
- The manual form has a currency selector; the HKD equivalent is shown before you confirm.
- CSV imports may carry a currency column; the mapping step on the Import screen lets you point at it, and rows without one are read as HKD.

## Reading figures

Every total you see -- Dashboard, Budgets, Forecast, Reports -- is in HKD. Per-transaction views show both the original amount and the converted figure, so you can always audit the conversion against the rate of that day.
