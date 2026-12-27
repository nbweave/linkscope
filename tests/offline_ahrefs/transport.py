"""Substituted Ahrefs transport: fixtures in, no sockets out.

AhrefsSource (wave 2) takes a `Transport` and never opens a connection
itself. Tests pass `FakeTransport.for_case(...)`. A live httpx wrapper
is out of this package and must not be invoked here.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlparse

from linkscope.sources.fixture_catalog import (
    AHREFS_API_BASE,
    CASES,
    DUMMY_API_KEY,
    ENDPOINTS,
    STANDARD_ROW_CAP,
    load_fixture,
)

# A backlinks-stats date older than this offset selects the year-ago fixture.
_HISTORY_SHIFT_DAYS = 180

# This package rejects a token longer than and different from the dummy value.
_MIN_REAL_LOOKING_KEY = 20


class Transport(Protocol):
    """Minimal HTTP-shaped client used by AhrefsSource.

    `path` may be a URL path (`/v3/site-explorer/domain-rating`) or a
    full `https://api.ahrefs.com/...` URL. Query string in the URL is
    merged with `params`. Implementations must not read AHREFS_API_KEY.
    """

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> TransportResponse: ...


@dataclass(slots=True)
class TransportResponse:
    """One HTTP-like result. 4xx/5xx stay here until `raise_for_status`."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    url: str = ""

    @property
    def text(self) -> str:
        if self.body is None:
            return ""
        if isinstance(self.body, str):
            return self.body
        return json.dumps(self.body, ensure_ascii=False)

    def json(self) -> Any:
        if isinstance(self.body, (dict, list)):
            return deepcopy(self.body)
        if isinstance(self.body, str) and self.body:
            return json.loads(self.body)
        raise ValueError("response has no JSON body")

    @property
    def retry_after(self) -> float | None:
        raw = self.headers.get("Retry-After")
        if raw is None:
            raw = self.headers.get("retry-after")
        if raw is None:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AhrefsHttpError(self)


class AhrefsHttpError(Exception):
    """HTTP 4xx/5xx from the transport (including recorded 429/401/500)."""

    def __init__(self, response: TransportResponse) -> None:
        self.response = response
        self.status_code = response.status_code
        self.retry_after = response.retry_after
        super().__init__(f"Ahrefs HTTP {response.status_code}: {response.text[:200]}")


class AhrefsTimeout(TimeoutError):
    """Recorded timeout. No bytes were sent."""


class UnknownRouteError(LookupError):
    """Client asked for a method/path the fake has no fixture for."""


@dataclass(slots=True)
class _Spec:
    status_code: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    timeout: bool = False
    fixture_case: str | None = None
    fixture_name: str | None = None


@dataclass(slots=True)
class _Route:
    method: str
    path: str
    spec: _Spec
    param_subset: dict[str, str] | None = None
    pred: Callable[[Mapping[str, str]], bool] | None = None


def _as_str_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    if not params:
        return {}
    out: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        out[str(key)] = str(value)
    return out


def _looks_like_real_key(token: str) -> bool:
    if token == DUMMY_API_KEY:
        return False
    if token in {"", "test", "dummy"}:
        return False
    return len(token) >= _MIN_REAL_LOOKING_KEY


def _reject_real_looking_key(headers: Mapping[str, str] | None) -> None:
    if not headers:
        return
    auth = ""
    for key, value in headers.items():
        if key.lower() == "authorization":
            auth = value
            break
    if not auth:
        return
    token = auth
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if _looks_like_real_key(token):
        raise RuntimeError(
            "FakeTransport refuses a real-looking API key. "
            f"Pass Authorization: Bearer {DUMMY_API_KEY} or omit the header."
        )


def normalize_path(method: str, path: str) -> tuple[str, str, dict[str, str]]:
    """Split method + URL-or-path into (METHOD, /v3/..., query-from-url)."""
    method_u = method.upper()
    raw = path.strip()
    query: dict[str, str] = {}
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        raw = parsed.path
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    raw = raw.split("?", 1)[0]
    if not raw.startswith("/"):
        if raw.startswith("v3/"):
            raw = "/" + raw
        elif raw.startswith("site-explorer/") or raw.startswith("subscription-info/"):
            raw = "/v3/" + raw
        elif raw == "limits-and-usage":
            raw = "/v3/subscription-info/limits-and-usage"
        else:
            raw = f"/v3/site-explorer/{raw}"
    if raw != "/":
        raw = raw.rstrip("/")
    return method_u, raw, query


def _is_historical_date(value: str) -> bool:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed <= date.today() - timedelta(days=_HISTORY_SHIFT_DAYS)


def _list_key(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    for key, value in body.items():
        if isinstance(value, list):
            return key
    return None


def _apply_select_and_limit(
    body: Any,
    params: Mapping[str, str],
    row_cap: int,
) -> Any:
    if not isinstance(body, dict):
        return body
    key = _list_key(body)
    if key is None:
        return body
    rows = list(body[key])
    select = params.get("select")
    if select:
        fields = [part.strip() for part in select.split(",") if part.strip()]
        trimmed: list[Any] = []
        for row in rows:
            if isinstance(row, dict):
                trimmed.append({field: row[field] for field in fields if field in row})
            else:
                trimmed.append(row)
        rows = trimmed
    limit_raw = params.get("limit")
    if limit_raw is not None:
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = len(rows)
        rows = rows[: max(0, limit)]
    if row_cap > 0:
        rows = rows[:row_cap]
    out = dict(body)
    out[key] = rows
    return out


class FakeTransport:
    """Maps (method, path, optional params) to a recorded fixture or error.

    Does not read AHREFS_API_KEY. Works when the variable is unset.
    """

    def __init__(self, *, plan_row_cap: int = STANDARD_ROW_CAP) -> None:
        self.plan_row_cap = plan_row_cap
        self._routes: list[_Route] = []
        self._default: _Spec | None = None
        self.calls: list[dict[str, Any]] = []

    @classmethod
    def for_case(cls, case: str, *, plan_row_cap: int = STANDARD_ROW_CAP) -> FakeTransport:
        """Build a transport that serves one of the recorded cases."""
        if case not in CASES:
            raise ValueError(f"unknown case {case!r}; expected one of {CASES}")
        transport = cls(plan_row_cap=plan_row_cap)
        if case == "rate_limited":
            transport.set_default(
                status_code=429,
                body=load_fixture("rate_limited", "unused"),
                headers={"Retry-After": "2"},
            )
            return transport
        if case == "error_401":
            transport.set_default(
                status_code=401,
                body=load_fixture("error_401", "unused"),
            )
            return transport
        if case == "error_500":
            transport.set_default(
                status_code=500,
                body=load_fixture("error_500", "unused"),
            )
            return transport
        if case == "timeout":
            transport.set_default(timeout=True)
            return transport
        for name, endpoint in ENDPOINTS.items():
            transport.register(
                "GET",
                endpoint.path,
                fixture_case=case,
                fixture_name=name,
            )
        if case == "healthy":
            # The collector requests the second backlinks-stats slice one year back.
            transport.register(
                "GET",
                ENDPOINTS["backlinks-stats"].path,
                fixture_case="healthy",
                fixture_name="backlinks-stats-year-ago",
                pred=lambda params: _is_historical_date(params.get("date", "")),
            )
        return transport

    def set_default(
        self,
        *,
        status_code: int = 200,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: bool = False,
    ) -> FakeTransport:
        self._default = _Spec(
            status_code=status_code,
            body=body,
            headers=dict(headers or {}),
            timeout=timeout,
        )
        return self

    def register(
        self,
        method: str,
        path: str,
        *,
        status_code: int = 200,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: bool = False,
        fixture_case: str | None = None,
        fixture_name: str | None = None,
        params_contains: Mapping[str, Any] | None = None,
        pred: Callable[[Mapping[str, str]], bool] | None = None,
    ) -> FakeTransport:
        method_u, norm, _ = normalize_path(method, path)
        spec = _Spec(
            status_code=status_code,
            body=body,
            headers=dict(headers or {}),
            timeout=timeout,
            fixture_case=fixture_case,
            fixture_name=fixture_name,
        )
        subset = _as_str_params(params_contains) or None
        route = _Route(method=method_u, path=norm, spec=spec, param_subset=subset, pred=pred)
        # Match narrow routes before broad routes.
        if subset or pred:
            self._routes.insert(0, route)
        else:
            self._routes.append(route)
        return self

    def override(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> FakeTransport:
        """Replace the first matching route, or add one."""
        method_u, norm, _ = normalize_path(method, path)
        self._routes = [r for r in self._routes if not (r.method == method_u and r.path == norm and r.pred is None and r.param_subset is None)]
        return self.register(method, path, **kwargs)

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> TransportResponse:
        return self.request("GET", url, params=params, headers=headers, timeout=timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> TransportResponse:
        del timeout  # Either a recorded timeout exists or the fixture returns.
        _reject_real_looking_key(headers)
        method_u, norm, url_query = normalize_path(method, path)
        merged = {**url_query, **_as_str_params(params)}
        self.calls.append({"method": method_u, "path": norm, "params": dict(merged)})
        route = self._match(method_u, norm, merged)
        if route is None:
            if self._default is not None:
                return self._materialize(self._default, norm, merged)
            raise UnknownRouteError(
                f"no fixture for {method_u} {norm} params={merged!r}"
            )
        return self._materialize(route.spec, norm, merged)

    def _match(self, method: str, path: str, params: Mapping[str, str]) -> _Route | None:
        for route in self._routes:
            if route.method != method or route.path != path:
                continue
            if route.param_subset and any(
                params.get(key) != value for key, value in route.param_subset.items()
            ):
                continue
            if route.pred is not None and not route.pred(params):
                continue
            return route
        return None

    def _materialize(
        self,
        spec: _Spec,
        path: str,
        params: Mapping[str, str],
    ) -> TransportResponse:
        if spec.timeout:
            raise AhrefsTimeout("Ahrefs request timed out (offline harness)")
        body = spec.body
        if spec.fixture_case and spec.fixture_name:
            body = load_fixture(spec.fixture_case, spec.fixture_name)
        body = deepcopy(body)
        if spec.status_code == 200:
            body = _apply_select_and_limit(body, params, self.plan_row_cap)
        url = AHREFS_API_BASE + path
        if params:
            query = "&".join(f"{k}={v}" for k, v in params.items())
            url = f"{url}?{query}"
        return TransportResponse(
            status_code=spec.status_code,
            headers=dict(spec.headers),
            body=body,
            url=url,
        )

    def close(self) -> None:
        return None

    def __enter__(self) -> FakeTransport:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def injectable_kwargs(case: str = "healthy") -> dict[str, Any]:
    """Kwargs a future AhrefsSource can take in tests.

    `api_key` is the dummy string, never an environment value and never
    a real-looking token. The source must still accept an explicit
    transport; this helper only bundles the pair.
    """

    return {
        "transport": FakeTransport.for_case(case),
        "api_key": DUMMY_API_KEY,
    }
