# Architecture

`linkscope` is structured as a layered, offline-first pipeline where domain logic, orchestration, and I/O boundaries are enforced statically via [`import-linter`](.importlinter) and dynamically via `sys.addaudithook`.

## Layers & Facades

1. **Stable Public Facades (`linkscope/modules/`)**
   - Expose clean entrypoints for collection, classification, analysis, tariffs, forecasting, and planning while allowing internal packages to evolve without breaking callers or tests.
2. **Domain Packages (`analysis/`, `budget/`, `collect/`, `forecast/`, `plan/`, `tariffs/`, `narrative/`, `reporting/`, `acceptance/`)**
   - Pure, deterministic stage implementations operating on typed models and canonical JSON dictionaries.
   - Forbidden from importing `linkscope.pipeline.runner` so every domain stage remains independently testable.
3. **Orchestration & Identity (`linkscope/pipeline/`)**
   - `settings.py`, `manifest.py`, and `delivery_policy.py` compute deterministic input fingerprints and stage readiness without importing the delivery layer or runner.
   - `runner.py` coordinates stage execution, resume/invalidation, diagnostics aggregation, and durable publication of artifacts.
4. **External Source Adapters (`linkscope/sources/`)**
   - Encapsulate vendor HTTP contracts (Ahrefs, DataForSEO) behind `MetricSource` with explicit unit ledgers, strict response validation, and injectable offline transports.
5. **Leaf Page-Read Package (`linkscope/pagereads/`)**
   - Strictly isolated leaf package (cannot import `pipeline`, `collect`, `modules`, `sources`, `launch`, `narrative`, or `reporting`).
   - Provides guarded HTTP fetching (`fetch.py`), link-context evidence extraction (`evidence.py`), and bounded subprocess isolation for untrusted HTML parsing (`_parser_process.py`).

## Enforced Import Contracts

Defined in [`.importlinter`](../.importlinter) and checked on every `tools/verify.py` run:

| Contract | Rule |
| :--- | :--- |
| `domain-does-not-import-runner` | Domain packages never import `linkscope.pipeline.runner`. |
| `pipeline-policy-does-not-import-runner` | Pipeline delivery, manifest, and binding helpers never import `runner`. |
| `pipeline-settings-and-identity-do-not-import-disposition` | Settings and manifest hashing stay decoupled from delivery disposition. |
| `pagereads-is-a-leaf` | `linkscope.pagereads` imports no higher-level pipeline or domain packages. |

## Offline Network Guard

`linkscope/network_guard.py` defines `NetworkGuardDenied` (a `RuntimeError` subclass) with zero internal imports.

- `tools/offline_tests.py` registers a `sys.addaudithook` before pytest starts, blocking `socket.bind`, `socket.connect`, `socket.getaddrinfo`, `socket.gethostbyaddr`, `socket.gethostbyname`, `socket.getnameinfo`, `socket.sendmsg`, and `socket.sendto`.
- `linkscope/pagereads/fetch.py` explicitly lets `NetworkGuardDenied` propagate rather than catching it as an ordinary network timeout or DNS failure, guaranteeing an accidental live call always fails the test loudly.
- Loopback fixture server tests (`tests/fleet/test_content_fetch.py`) automatically skip under the offline guard and run in a dedicated loopback job in CI.

## Manifest & Resume Determinism

Each run directory maintains a `manifest.json` recording canonical SHA-256 hashes of inputs, active tier-profile parameters, and stage outputs. Resuming a run skips unchanged stages and invalidates downstream artifacts whenever upstream data or profile configuration changes.
