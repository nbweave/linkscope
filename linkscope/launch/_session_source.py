"""Private RAM-key privacy and lifetime boundary around the canonical source.

Clean values and constructor/request controls retain their original meaning.
Known credential reflection is refused before the source can retain a response,
and before a capture or journal can cross into canonical persistence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from html import unescape
import json
from threading import Lock
from typing import Any
from urllib.parse import unquote

from linkscope.sources.base import SourceError, SourceHttpError, SourceResponseError, SourceTimeout

_REFUSAL = "Session source credential reflection refused; details withheld."
# Explicit process-local service integration; ordinary launch has no observer.
_service_preflight_policy: ContextVar[Any] = ContextVar("planner_service_preflight_policy", default=None)


class _Privacy:
    def __init__(self, key: str):
        self._key = key
        self._escaped = json.dumps(key)[1:-1]

    def __repr__(self):
        return "<private session source privacy>"

    def reflected(self, value: Any) -> bool:
        """Inspect data without repr, serialization or changing source evidence."""
        pending, seen = [value], set()
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                if self._key in item or self._escaped in item or self._key in unquote(unescape(item)):
                    return True
            elif isinstance(item, (bytes, bytearray)):
                if self._key.encode() in item or self._escaped.encode() in item:
                    return True
            elif isinstance(item, (Mapping, Sequence, set, frozenset)) or (is_dataclass(item) and not isinstance(item, type)):
                if id(item) in seen:
                    continue
                seen.add(id(item))
                if isinstance(item, Mapping):
                    pending.extend(item.keys())
                    pending.extend(item.values())
                elif is_dataclass(item):
                    pending.extend(getattr(item, field.name) for field in fields(item))
                else:
                    pending.extend(item)
        return False

    def check(self, value: Any) -> Any:
        try:
            if self.reflected(value):
                raise SourceResponseError(_REFUSAL)
        except SourceError:
            raise
        except Exception:
            raise SourceResponseError("Session source data privacy could not be validated.") from None
        return value

    def _exception_reflected(self, error: BaseException) -> bool:
        pending, seen, reflects = [error], set(), False
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            if self.reflected(current.args) or self.reflected(str(current)):
                reflects = True
                break
            pending.extend(value for value in (current.__cause__, current.__context__) if value is not None)
            if isinstance(current, BaseExceptionGroup):
                pending.extend(current.exceptions)
        return reflects

    def exception(self, error: BaseException) -> BaseException:
        try:
            reflects = self._exception_reflected(error)
        except Exception:
            reflects = True
        if not reflects:
            return error
        if isinstance(error, SourceHttpError):
            return SourceHttpError(error.status_code, _REFUSAL, error.retry_after)
        if isinstance(error, SourceTimeout):
            return SourceTimeout(_REFUSAL)
        if isinstance(error, TimeoutError):
            return TimeoutError(_REFUSAL)
        if isinstance(error, ConnectionError):
            return ConnectionError(_REFUSAL)
        return SourceResponseError(_REFUSAL)

    def call(self, function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            safe = self.exception(error)
            if safe is error:
                raise
            raise safe from None


class _Response:
    """Guard each actual read, including error text and successful raw JSON."""

    def __init__(self, response, privacy):
        self._response, self._privacy = response, privacy

    def __repr__(self):
        return "<private guarded source response>"

    def __getattr__(self, name):
        value = self._privacy.call(getattr, self._response, name)
        if callable(value):
            def invoke(*args, **kwargs):
                return self._privacy.check(self._privacy.call(value, *args, **kwargs))
            return invoke
        return self._privacy.check(value)


class _Transport:
    def __init__(self, transport, privacy):
        self._transport, self._privacy = transport, privacy

    def __repr__(self):
        return "<private guarded source transport>"

    def __getattr__(self, name):
        value = self._privacy.call(getattr, self._transport, name)
        return self._privacy.check(value)

    def request(self, *args, **kwargs):
        # Exact original request, headers, timeout and retry owner are preserved.
        response = self._privacy.call(self._transport.request, *args, **kwargs)
        return _Response(response, self._privacy)

    def close(self):
        return self._privacy.call(self._transport.close)


class _Capture:
    def __init__(self, capture, privacy):
        self._capture, self._privacy = capture, privacy

    def __repr__(self):
        return "<private guarded classification capture>"

    def __getattr__(self, name):
        value = self._privacy.call(getattr, self._capture, name)
        return self._privacy.check(value)

    def snapshot(self):
        return self._privacy.check(self._privacy.call(self._capture.snapshot))


class _Telemetry(Sequence):
    def __init__(self, buffer, privacy):
        self._buffer, self._privacy = buffer, privacy

    def __len__(self):
        return len(self._buffer)

    def __getitem__(self, index):
        return self._privacy.check(self._buffer[index])


class SessionSource:
    """Duck-typed facade; original source alone owns requests, math and profiles."""

    def __init__(self, source, key: str):
        self._source, self._privacy = source, _Privacy(key)
        self._close_lock, self._closed = Lock(), False
        self._service_preflight_observer = None
        # Install only on this owned instance, before its first source method.
        source._transport = _Transport(source._transport, self._privacy)

    def __repr__(self):
        return "<private owned canonical session source>"

    def __getattr__(self, name):
        value = self._privacy.call(getattr, self._source, name)
        if callable(value):
            def invoke(*args, **kwargs):
                result = self._privacy.call(value, *args, **kwargs)
                if hasattr(result, "__enter__") and hasattr(result, "__exit__"):
                    return self._context(result)
                return self._privacy.check(result)
            return invoke
        return self._privacy.check(value)

    @contextmanager
    def _context(self, manager):
        try:
            with manager as value:
                yield self._privacy.check(value)
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            safe = self._privacy.exception(error)
            if safe is error:
                raise
            raise safe from None

    @contextmanager
    def _capture_classification_context(self, **kwargs):
        try:
            with self._source._capture_classification_context(**kwargs) as capture:
                yield _Capture(capture, self._privacy)
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            safe = self._privacy.exception(error)
            if safe is error:
                raise
            raise safe from None

    @contextmanager
    def _capture_collection_telemetry(self):
        try:
            with self._source._capture_collection_telemetry() as buffer:
                yield _Telemetry(buffer, self._privacy)
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            safe = self._privacy.exception(error)
            if safe is error:
                raise
            raise safe from None

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._service_preflight_observer = None
        try:
            self._source.close()
        except BaseException:
            raise SourceError("Canonical session source close failed; details withheld.") from None
