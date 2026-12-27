# Stage Document Schemas

JSON Schema Draft 2020-12 definitions for all pipeline stage artifacts and tier profile configurations.
All schemas use `$schema: https://json-schema.org/draft/2020-12/schema` and local `$id` URIs under `https://linkscope.example/schemas/`.

## Core Artifacts

| File | Stage / Role |
| --- | --- |
| `tier-profile.schema.json` | Custom 1..8 tier profile configuration (JSON / TOML) |
| `raw.schema.json` | Stage 1 (`collect`) raw domain & competitor data |
| `classified.schema.json` | Stage 2 (`classify`) donor category classifications |
| `analysis.schema.json` | Stage 3 (`analyze`) comparative metrics, gaps, type shares, DR buckets |
| `tariffs.schema.json` | Stage 4 (`tariffs`) volume demand, pricing, and 1..8 integer tier baskets |
| `forecast.schema.json` | Stage 5 (`forecast`) 13-month organic traffic scenarios per configured tier |
| `plan.schema.json` | Stage 6 (`plan`) first-month anchor allocation per tier + 6-month strategy |
| `run.schema.json` | Pipeline run status, diagnostics, and delivery disposition |
| `narrative-evidence.schema.json` | Typed factual evidence packet for optional narrative generation |
| `narrative-response.schema.json` | Schema-validated narrative response envelope |

## Design Invariants

- **Competitor cardinality**: `analysis.json` supports `3..6` competitors (`MIN_COMPETITORS..MAX_COMPETITORS`); the client is always separate from competitor averages.
- **Dynamic tier cardinality**: `tariffs.json`, `forecast.json`, `plan.json`, and `narrative-evidence.json` support `1..8` tiers keyed by tier IDs (`^[a-z][a-z0-9_-]{0,31}$`) defined in the active `TierProfile`.
- **Currencies**: All currency fields accept any ISO-4217 3-letter code (`^[A-Z]{3}$`). No automatic FX conversion is performed between launch settings and pricing tables.
- **Self-contained schemas**: Every `$ref` resolves locally within its own schema file (`#/$defs/...`).
