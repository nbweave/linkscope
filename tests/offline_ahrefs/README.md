# Offline Ahrefs harness

Recorded-shape fixtures and a substituted transport so Ahrefs client code
can be exercised without a key and without the network.

Nothing in this directory reads `AHREFS_API_KEY`. Nothing opens a socket.
Live calls to `api.ahrefs.com` are forbidden; wrap tests in `block_sockets()`
so a regression fails immediately.

Shapes follow Ahrefs API v3 (`docs.ahrefs.com`, fetched 2026-08-17).
Endpoints are the union of `collect_ahrefs.py` and specification 4.1 / 4.4.

## Layout

```
fixtures/healthy/     200, full documented fields the collector reads
fixtures/empty/       200, empty arrays or zero metrics
fixtures/partial/     200, wrapper present, required fields stripped
fixtures/errors/      http-401.json, http-429.json, http-500.json
```

`backlinks-stats` has a second healthy file, `backlinks-stats-year-ago.json`.
`FakeTransport.for_case("healthy")` serves it when `date` is older than
180 days, matching the collector's today / today-365 pair.

List fixtures use reserved names (`client.example`, `rival-a.example`, ...).
`organic-competitors` holds eight candidates so a caller can pick N in 3..6.
Do not hard-code three.

## Cases

| `for_case(...)`   | What you get                                      |
|-------------------|---------------------------------------------------|
| `healthy`         | 200 + fixture body for every known path           |
| `empty`           | 200, empty / zero                                 |
| `partial`         | 200, missing fields                               |
| `rate_limited`    | 429, body `{"error": "..."}`, `Retry-After: 2`    |
| `error_401`       | 401                                               |
| `error_500`       | 500                                               |
| `timeout`         | raises `AhrefsTimeout`                            |

## How AhrefsSource injects the transport

`AhrefsSource` talks only to a `Transport`. It must not call `httpx`,
`requests` or `urllib` from the methods that fetch metrics.

```python
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    Transport,
    block_sockets,
    injectable_kwargs,
)

class AhrefsSource:
    def __init__(self, transport: Transport, api_key: str | None = None) -> None:
        self._transport = transport
        if api_key is None:
            api_key = os.environ.get("AHREFS_API_KEY")
        if not api_key:
            raise RuntimeError("AHREFS_API_KEY is not set")
        self._api_key = api_key

    def domain_rating(self, target: str, on: str) -> float:
        resp = self._transport.request(
            "GET",
            "/v3/site-explorer/domain-rating",
            params={"target": target, "date": on},
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        if resp.status_code == 429:
            wait = resp.retry_after  # seconds, or None
        resp.raise_for_status()
        return resp.json()["domain_rating"]["domain_rating"]
```

Tests never take the environment branch:

```python
def test_dr():
    source = AhrefsSource(**injectable_kwargs("healthy"))
    # or: AhrefsSource(transport=FakeTransport.for_case("empty"), api_key=DUMMY_API_KEY)
    with block_sockets():
        value = source.domain_rating("client.example", "2026-08-17")
    assert value == 42.0
```

A live `httpx` wrapper belongs next to `AhrefsSource`, not here, and must
not be constructed in this test package. Production is the only place
that may read `AHREFS_API_KEY`; when the variable is absent the live
client fails with a clear message. That is correct.

`path` may be a URL path or a full `https://api.ahrefs.com/v3/...` URL.
Bare names (`domain-rating`) are accepted. `limits-and-usage` is
`/v3/subscription-info/limits-and-usage`, not under `site-explorer`.

Override a single route when a test needs a mix:

```python
t = FakeTransport.for_case("healthy")
t.override("GET", "organic-keywords", fixture_case="empty", fixture_name="organic-keywords")
t.register(
    "GET",
    "domain-rating",
    params_contains={"target": "rival-a.example"},
    body={"domain_rating": {"domain_rating": 71.4, "ahrefs_rank": 100}},
)
```

`select` and `limit` on list endpoints are honoured. The default row cap
is 250 (Standard, budget model). Pass `plan_row_cap=` to change it.

## Run

From the repository root:

```
PYTHONPATH=. pytest tests/offline_ahrefs -q
```
