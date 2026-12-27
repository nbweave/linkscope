"""Ahrefs request-attempt and deadline policy; no transport ownership.

The adapter supplies ``api``, its live module namespace, so existing deadline,
exception, status-set and error-text monkeypatches remain late-bound. Calls to
adapter methods stay on ``self`` for the same reason. Successful responses are
handed to the Wave 5 consumption seam. Top-page reuse is limited to the
facade-owned worker scope and uses the response owner's JSON snapshot.
"""

from __future__ import annotations

import inspect
from types import ModuleType
from typing import TYPE_CHECKING, Any, Mapping

from linkscope.pipeline.concurrency import check_concurrent_cancellation
from linkscope.sources import _ahrefs_accounting as _accounting
from linkscope.sources import _ahrefs_response as _response
from linkscope.sources import _exact_run

if TYPE_CHECKING:
    from linkscope.sources.ahrefs import AhrefsSource


def remaining_budget(self: AhrefsSource, api: ModuleType) -> float:
    active = api.current_deadline()
    if active is not None:
        return active.run.remaining(
            local_name="ahrefs",
            local_duration=self._report_budget,
        )
    now = self._clock()
    with self._state_lock:
        if self._started_at is None:
            self._started_at = now
        started_at = self._started_at
    return max(0.0, self._report_budget - (now - started_at))


def check_budget(
    self: AhrefsSource, api: ModuleType, point: str = "ahrefs:request"
) -> None:
    active = api.current_deadline()
    if active is not None:
        try:
            active.run.check(
                point,
                local_name="ahrefs",
                local_duration=self._report_budget,
            )
        except api.DeadlineExceeded as exc:
            raise api.SourceTimeout(str(exc)) from exc
    if self._remaining_budget() <= 0:
        raise api.SourceTimeout(
            "Ahrefs report wall-clock budget exhausted (TZ 12.2)"
        )


def sleep_with_budget(self: AhrefsSource, api: ModuleType, requested: float) -> None:
    """Never let Retry-After or a configured pause cross a deadline."""
    self._check_budget("ahrefs:before-retry-wait")
    requested = max(0.0, float(requested))
    remaining = self._remaining_budget()
    actual = min(requested, remaining)
    if actual > 0:
        self._sleep(actual)
    if actual < requested:
        raise api.SourceTimeout(
            "Ahrefs retry wait does not fit the remaining report budget"
        )
    self._check_budget("ahrefs:after-retry-wait")


def retry_wait(
    self: AhrefsSource,
    status: int | None,
    retry_after: float | None,
    attempt: int,
) -> float:
    if status == 429 and retry_after is not None:
        return float(retry_after)
    if attempt < len(self._pauses):
        return float(self._pauses[attempt])
    return float(self._pauses[-1]) if self._pauses else 0.0


def _signal_abort(self: AhrefsSource, reason: str) -> None:
    if reason == "http_retry_exhausted":
        getter = getattr(self, "_collection_abort_event", None)
        event = getter() if callable(getter) else None
        abort_with_reason = getattr(event, "abort_with_reason", None)
        if callable(abort_with_reason):
            abort_with_reason(reason)
            return

    hook = getattr(self, "_abort_collection_wave", None)
    if not callable(hook):
        return

    try:
        sig = inspect.signature(hook)
        params = sig.parameters
        accepts_reason = "reason" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (ValueError, TypeError):
        accepts_reason = True

    if accepts_reason:
        hook(reason=reason)
    else:
        hook()


def _retry_response(
    self: AhrefsSource,
    api: ModuleType,
    resp: Any,
    attempt: int,
    attempts: int,
) -> Exception | None:
    """Raise a terminal HTTP failure or wait and return the retry's error.

    None admits response consumption. A retry returns only after its wait;
    neither branch decodes a successful body or records a charge.
    """
    status = int(getattr(resp, "status_code", 0))
    retry_after = getattr(resp, "retry_after", None)
    if status in api.NO_RETRY_STATUS or (
        status >= 400 and status not in api.RETRYABLE_STATUS
    ):
        if status in {401, 403}:
            _signal_abort(self, "credentials")
        raise api.SourceHttpError(status, api._error_text(resp), retry_after)
    if status in api.RETRYABLE_STATUS:
        if attempt + 1 >= attempts:
            _signal_abort(self, "http_retry_exhausted")
            raise api.SourceHttpError(
                status, api._error_text(resp), retry_after
            )
        last_error = api.SourceHttpError(
            status, api._error_text(resp), retry_after
        )
        self._sleep_with_budget(
            self._retry_wait(status, retry_after, attempt)
        )
        return last_error
    if status >= 400:
        raise api.SourceHttpError(status, api._error_text(resp), retry_after)
    return None


def _settle_response(
    self: AhrefsSource, api: ModuleType, resp: Any, attempt: int, attempts: int,
    *, state: _exact_run.State | None, rows: int,
) -> Exception | None:
    """Observe explicit bounded error fees before any retry or optional exit."""
    if state is None:
        return _retry_response(self, api, resp, attempt, attempts)
    billed = False
    status = int(getattr(resp, "status_code", 0))
    if status >= 400:
        assert state.capsule is not None
        billed = _accounting.record_bounded_error_fee(
            self, api, resp, rows=rows, price=state.capsule.envelope.price,
        )
        if billed:
            _exact_run.observe_response(self, api, state)
            # Credential rejection remains systemic even if its fee revoked
            # fallback. Other cancellations must not become optional absence.
            if status not in api._CREDENTIAL_STATUS:
                check_concurrent_cancellation()
                self._check_collection_abort()
                if not _exact_run.bounded_accepted(self):
                    raise _exact_run.EnvelopeRefused()
    try:
        return _retry_response(self, api, resp, attempt, attempts)
    except api.SourceHttpError as exc:
        if billed:
            exc._exact_nonspam_fee_recorded = True
        raise


def request(
    self: AhrefsSource,
    api: ModuleType,
    path: str,
    params: Mapping[str, Any],
    *,
    cost_key: str | None,
    rows: int,
    per_row: int | None = None,
    charge: bool = True,
) -> Any:
    headers = {
        "Authorization": f"Bearer {self._api_key}",
        "Accept": "application/json",
    }
    last_error: Exception | None = None
    attempts = self._collection_request_attempts
    for attempt in range(attempts):
        check_concurrent_cancellation()
        self._check_collection_abort()
        self._check_budget("ahrefs:before-call")
        exact_state = _exact_run.debit_attempt(
            self, api, path=path, params=params, cost_key=cost_key,
            rows=rows, per_row=per_row, charge=charge,
        )
        try:
            resp = self._transport.request(
                "GET",
                path,
                params=params,
                headers=headers,
                timeout=min(self._timeout, self._remaining_budget()),
            )
            self._check_budget("ahrefs:after-call")
        except (TimeoutError, ConnectionError) as exc:
            if isinstance(exc, api.SourceTimeout) and (
                isinstance(exc.__cause__, api.DeadlineExceeded)
                or self._remaining_budget() <= 0
            ):
                raise
            if attempt + 1 >= attempts:
                _signal_abort(self, "network_exhausted")
                last_error = (
                    exc
                    if isinstance(exc, api.SourceTimeout)
                    else api.SourceTimeout(
                        str(exc) or "Ahrefs network request failed"
                    )
                )
                raise last_error from exc
            last_error = (
                exc
                if isinstance(exc, api.SourceTimeout)
                else api.SourceTimeout(
                    str(exc) or "Ahrefs network request failed"
                )
            )
            self._sleep_with_budget(self._retry_wait(None, None, attempt))
            continue

        retry_error = _settle_response(
            self, api, resp, attempt, attempts,
            state=exact_state, rows=rows,
        )
        if retry_error is not None:
            last_error = retry_error
            continue
        body = self._consume_response(
            resp, cost_key=cost_key, rows=rows, per_row=per_row, charge=charge
        )
        if exact_state is not None:
            _exact_run.observe_response(self, api, exact_state)
        return body
    raise last_error or api.SourceError("Ahrefs request failed")


def _top_pages_reuse(
    self: AhrefsSource,
    api: ModuleType,
    path: str,
    params: Mapping[str, Any],
    cost_key: str | None,
    charge: bool,
    rows: int,
) -> tuple[dict[tuple[str, str, int], str], tuple[str, str, int]] | None:
    capture = api._TOP_PAGES_REUSE.get()
    if capture is None or capture[0] is not self or not charge:
        return None
    if cost_key != "top-pages" or path != api.PATHS["top-pages"]:
        return None
    try:
        # Include every semantic option, not just host/date/limit. This is
        # deliberately an exact match, never a superset or cross-target read.
        query = api.json.dumps(
            dict(params), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        return None
    return capture[1], (path, query, int(rows))


def request_with_reuse(
    self: AhrefsSource,
    api: ModuleType,
    path: str,
    params: Mapping[str, Any],
    *,
    cost_key: str | None,
    rows: int,
    per_row: int | None = None,
    charge: bool = True,
) -> Any:
    """Reuse one top-page response within an admitted subject worker.

    A local hit is not a vendor response: it has no new charge or telemetry.
    Misses retain the existing attempt/consumption seams and return identity.
    """
    reuse = _top_pages_reuse(self, api, path, params, cost_key, charge, rows)
    if reuse is not None:
        cache, key = reuse
        if key in cache:
            check_concurrent_cancellation()
            self._check_collection_abort()
            self._check_budget("ahrefs:before-call")
            return api.json.loads(cache[key])
    body = request(
        self, api, path, params,
        cost_key=cost_key, rows=rows, per_row=per_row, charge=charge,
    )
    if reuse is not None:
        snapshot = _response.top_pages_snapshot(api, body, rows)
        if snapshot is not None:
            cache, key = reuse
            cache.clear()
            cache[key] = snapshot
    return body
