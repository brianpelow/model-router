# Cost export and FOCUS 1.5

The router exports one row per day, tenant, model and attribution key, defined by [`schema/cost-export.schema.json`](../schema/cost-export.schema.json). FOCUS 1.5, ratified December 3, 2026, adds AI model billing properties to its SKU price details. The mapping below is how each row is described in FOCUS terms.

| Export field | FOCUS 1.5 | Notes |
|---|---|---|
| `model_id` | `ModelId` | The router's catalog id. The provider's identifier is in the catalog entry |
| `model_developer` | `ModelDeveloper` | |
| `model_family` | `ModelFamily` | |
| `model_version` | `ModelVersion` | |
| `input_tokens`, `output_tokens` | `TokenDirection` (input, output) | One FOCUS row per direction when emitted as FOCUS |
| `cache_read_tokens`, `cache_write_tokens` | `TokenCacheAction` (read, write) | |
| `model_cost` | Billed and effective cost | Settled from provider-reported usage at catalog prices |
| `fallback_cost` | Billed and effective cost | Failed attempts that billed, kept separate so retry spend stays visible |
| `allocated_fixed_cost`, `allocated_people_cost` | Not a FOCUS column | Showback allocation by request share, framework section 3.5 |
| `attribution` | Tags | Declared attribution attributes such as `cost_center` or `use_case` |

The FOCUS emitter itself ships in batch 3. Until then this page defines the mapping the emitter must follow.
