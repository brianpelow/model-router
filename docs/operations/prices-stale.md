# Prices stale

## Signal

Alarms: price_stale_count. See [alarms.yaml](alarms.yaml) for where each one fires today.

## What the router is already doing

At runtime the router serves and flags `price_stale` on the outcome record (6.3). CI already fails lint for stale prices, so a stale price in production means the catalog aged past its threshold after it shipped.

## Triage

1. List models whose price `effective_date` is older than `price_staleness_days`.
2. Check whether the scheduled price-refresh pull request opened and is waiting for review (6.5).

## Mitigate

- Merge the price refresh, or update the price with its source and date in a pull request.

## Never

Never extend the staleness threshold to silence the alarm. It exists so cost figures stay defensible.

## Recovered when

New outcome records carry `price_stale: false`.
