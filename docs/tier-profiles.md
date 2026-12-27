# Tier Profiles

`linkscope` decouples tariff tier structure, currency, unit pricing, and volume/retention policies from the core planning engine. Any number of tiers (**1 to 8**) can be configured via a **JSON or TOML** file validated against [`design/schemas/tier-profile.schema.json`](../design/schemas/tier-profile.schema.json).

## Core Concepts

A tier profile (`TierProfile`) consists of three components:

1. **`tiers` (`list[TierSpec]`)**
   - `id`: Stable machine identifier (e.g. `starter`, `growth`, `scale`).
   - `label`: Display label rendered in reports and workbooks.
   - `role`: One of `anchor` (budget floor), `interpolated` (intermediate step), or `benchmark` (competitor-parity target).
   - `interpolation_position`: Number in `[0, 1]` controlling where the tier sits between the anchor tier (`0`) and the benchmark tier (`1`).
   - `fixed_budget` / `budget_multiplier`: Optional explicit budget pin or multiplier relative to the benchmark tier.
   - Top-level `anchor_tier_id` and `benchmark_tier_id` identify the two endpoints explicitly (optional; inferred from tier roles or first/last tier).

2. **`pricing` (`PricingTable`)**
   - `currency`: ISO 4217 currency code (e.g. `USD`, `EUR`, `GBP`).
   - `currency_symbol`: Display symbol (e.g. `$`, `€`, `£`).
   - `min_budget`: Monthly budget floor for the anchor tier.
   - `unit_prices`: Per-link prices for `crowd`, `submits`, `regional_directory`, `articles`, `homepage` (and optional `pbn`).
   - `outreach_by_vertical`: Vertical-specific outreach/article pricing overrides (e.g. `standard`, `saas`, `competitive`, `high_competition`).
   - `homepage_uses_outreach`: When `true`, homepage placements inherit the active vertical's outreach price.

3. **`volume_policy` (`VolumePolicy`)**
   - `retention_rate_k`: Expected link retention multiplier (e.g. `0.625` or `0.65`).
   - `nature_cap_rate`: Natural monthly velocity cap relative to the client's existing profile.
   - `default_horizon_months` / `heavy_vertical_horizon_months` / `heavy_verticals`: Planning horizon lengths (e.g. 12 months default, 18 months for heavy verticals such as `high_competition`).
   - `type_caps`: Optional hard per-type caps for the capped-alternative table (e.g. `{"submits": 100}`, or `{}` to disable).
   - `fallback_shares`: Default link-type share distribution used when competitor share data is absent or withheld.

## Built-in Presets & Example Configurations

Built-in presets selectable via `--profile`:

- `default` — 4-tier multi-market benchmark (`starter`, `standard`, `growth`, `scale`; markets `tier1` USD, `tier2` EUR, `emerging` USD)
- `saas_3tier` — 3-tier EUR SaaS profile (`starter`, `growth`, `scale`)
- `compact_2tier` — 2-tier USD profile (`baseline`, `target`)

Ready-to-use files live in [`examples/profiles/`](../examples/profiles/):

- [`examples/profiles/default_usd.json`](../examples/profiles/default_usd.json) — 4-tier USD benchmark (`starter`, `standard`, `growth`, `scale`).
- [`examples/profiles/three_tier_saas_eur.json`](../examples/profiles/three_tier_saas_eur.json) — 3-tier EUR SaaS profile (`starter`, `growth`, `scale`).
- [`examples/profiles/five_tier_agency.toml`](../examples/profiles/five_tier_agency.toml) — 5-tier USD TOML profile demonstrating `fixed_budget`, interpolation, and `budget_multiplier`.
- [`examples/profiles/multi_market.json`](../examples/profiles/multi_market.json) — Multi-market profile with regional pricing tables.

## CLI Usage

Select a built-in preset by name or pass any custom JSON or TOML file:

```bash
# Built-in preset
uv run --frozen linkscope-pipeline --profile saas_3tier --geo tier2 --vertical saas ...

# Custom JSON or TOML file
uv run --frozen linkscope-pipeline --tiers-config examples/profiles/five_tier_agency.toml --geo tier1 --vertical standard ...
```

The resolved profile metadata (`profile`, `tier_order`, `tier_labels`, `anchor_tier`, `benchmark_tier`, `currency_symbol`, `type_caps`) is recorded in `tariffs.json` and hashed into `run-manifest.json` so downstream stages (`forecast`, `plan`, `report`, and 6-sheet client export) stay synchronized with the selected tier structure.
