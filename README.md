# linkscope

Deterministic backlink portfolio analysis, donor classification, configurable tier budgeting, traffic forecasting, and styled values-only Excel reporting.

`linkscope` turns raw client and competitor backlink/SEO metrics into auditable JSON stage artifacts and a multi-sheet client workbook. Every calculation is deterministic, schema-validated, and verifiable offline without live API keys.

## Pipeline Stages

```
raw.json (client + N competitors, 3..6)
   │
   ▼
1. collect      ──► bounded Ahrefs/DataForSEO source adapters + API unit budget preflight
   │
   ▼
2. classify     ──► rule-based donor taxonomy (crowd, articles, submits, regional_directory, pbn, web3, other)
   │                + optional bounded HTML page-evidence extraction (linkscope.pagereads)
   ▼
3. analysis     ──► 13 competitor metrics, non-spam referring-domain growth, outlier flags, type shares
   │
   ▼
4. tariffs      ──► configurable tier profiles (2..N tiers, custom pricing tables, volume/retention policies)
   │
   ▼
5. forecast     ──► horizon traffic & referring-domain projections per tier
   │
   ▼
6. plan         ──► month-by-month link placement schedule, anchor distribution, page allocation
   │
   ▼
7. narrative    ──► optional closed-fact narrative generation validated against narrative-response.schema.json
   │
   ▼
8. report       ──► styled, values-only Excel workbook (.xlsx) + layout/clipping audit
```

## Quickstart

Requires Python `>=3.13.5,<3.14` and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --frozen --group content-evidence
```

### Offline Demo (Fixture Replay)

Run the offline verification gate (static checks + offline test suite under a Python `sys.addaudithook` network guard):

```bash
uv run --frozen python tools/verify.py --quick   # ruff + import-linter + complexity ratchet
uv run --frozen python tools/verify.py           # full static + offline pytest + branch coverage
```

Run a complete offline fixture replay (collect → classify → analyze → tariffs → forecast → plan → report):

```bash
uv run --frozen linkscope-pipeline \
  --domain client.example \
  --country-code US \
  --geo tier1 \
  --vertical standard \
  --source fixture \
  --outdir /tmp/backlink-demo
```

### Configurable Tier Profiles

Tier structures, currencies, unit prices, and volume/retention policies are data-driven rather than hardcoded:

```bash
# Use a built-in preset (4-tier default: starter / standard / growth / scale)
uv run --frozen linkscope-pipeline \
  --domain client.example \
  --country-code US \
  --geo tier1 \
  --vertical standard \
  --source fixture \
  --profile default \
  --outdir /tmp/backlink-demo-usd

# Or load a custom JSON profile (e.g. 3-tier SaaS in EUR)
uv run --frozen linkscope-pipeline \
  --domain client.example \
  --country-code DE \
  --geo tier2 \
  --vertical saas \
  --source fixture \
  --tiers-config examples/profiles/three_tier_saas_eur.json \
  --outdir /tmp/backlink-demo-saas
```

See [`docs/tier-profiles.md`](docs/tier-profiles.md) and [`examples/profiles/`](examples/profiles/) for full configuration schemas (`TierSpec`, `PricingTable`, `VolumePolicy`).

## Architecture Highlights

- **Deterministic Calculations & Resume**: Every pipeline stage writes canonical JSON artifacts and hashes inputs into `manifest.json` so resumed runs reuse verified outputs and invalidate cleanly when inputs or tier profiles change.
- **Offline Network Guard**: `tools/offline_tests.py` and `linkscope/network_guard.py` install a `sys.addaudithook` blocking every socket/DNS syscall during offline tests and imports, raising `NetworkGuardDenied`.
- **Enforced Import Boundaries**: `.importlinter` enforces four architectural contracts — domain packages never import the pipeline runner, policy/identity modules stay decoupled from delivery, and `linkscope.pagereads` remains a strict leaf package.
- **Complexity Ratchet**: `tools/check_complexity_baseline.py` enforces a Ruff `C901` McCabe complexity baseline so refactors cannot silently accumulate cyclomatic debt.
- **Published JSON Schemas**: Every stage document (`raw`, `classified`, `analysis`, `tariffs`, `forecast`, `plan`, `tier-profile`, `narrative-evidence`, `narrative-response`) is validated against schemas in `design/schemas/`.
- **Values-Only Excel Workbooks**: `linkscope/reporting/` renders styled, print-ready `.xlsx` workbooks with deterministic cell bindings and an automated layout/clipping audit (`tools/workbook_layout_audit.py`).

## Repository Layout

```
linkscope/
  acceptance/       # schema & contract acceptance checks
  analysis/         # competitor averages, growth dynamics, anomalies, type shares
  budget/           # API request/unit estimation and preflight capacity checks
  collect/          # bounded collection orchestration & competitor approval gate
  forecast/         # traffic & referring-domain horizon projections
  launch/           # CLI launch wrapper & run directory lifecycle
  modules/          # stable public facades & rule-based donor classifier
  narrative/        # closed-fact evidence packet & narrative validation
  pagereads/        # strict leaf package: guarded HTML fetch + sandboxed parser
  pipeline/         # manifest, resume, delivery policy, stage runner
  plan/             # monthly link schedule, page & anchor allocation
  reporting/        # styled values-only Excel workbook renderer & diagnostics
  sources/          # Ahrefs / DataForSEO adapters & offline fakes
  tariffs/          # configurable tier profile engine, pricing, volume caps
design/schemas/     # JSON Schemas for all pipeline artifacts and tier profiles
docs/               # architecture & tier-profile documentation
examples/profiles/  # sample JSON tier profiles (USD, EUR SaaS, multi-market)
tools/              # CLI entrypoints, offline guard, verify gate, layout audit
tests/              # offline unit, property (Hypothesis), contract & loopback tests
```

## Verification

| Check | Command |
| :--- | :--- |
| Lint | `uv run --frozen python -m ruff check linkscope tools` |
| Import contracts | `uv run --frozen lint-imports --no-cache` |
| Complexity ratchet | `uv run --frozen python tools/check_complexity_baseline.py` |
| Offline test suite | `uv run --frozen python tools/offline_tests.py -q` |
| Loopback fetcher suite | `uv run --frozen --group content-evidence python -m pytest -q tests/fleet/test_content_fetch.py tests/fleet/test_content_fetch_rules.py tests/fleet/test_donor_read_boundaries_loopback.py` |
| Full local gate | `uv run --frozen python tools/verify.py` |

## Security & Offline Guarantees

- **No committed credentials**: Live API tokens are never stored in the repository and are not required to develop, test, or run offline replays.
- **Fail-closed page fetcher**: `linkscope/pagereads/fetch.py` enforces URL safety rules, global-IP-only DNS pinning (blocking private/loopback/NAT64 ranges), RFC 9309 `robots.txt`, redirect/byte/time caps, and isolated parser subprocesses.

## License

MIT — see [`LICENSE`](LICENSE).
