# Examples

Everything here is illustrative. Tenants, data classes, model identifiers, prices and approval references are synthetic. Prices carry a source and date so lint can check staleness, and they are not quotes.

- `basic/` is the smallest complete configuration: two models, one tenant, one rule and the required catch-all. It matches the README.
- `records/` holds one decision record, its outcome record and one cost export row, each valid against its schema.

The golden decision fixtures in `tests/golden/` use their own, larger catalog and policy, built to exercise every reason code and strategy.
