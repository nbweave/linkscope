# -*- coding: utf-8 -*-
"""Shared offline fakes for the live donor-read falsifier tests (F2).

Contract: docs/agent-runs/LIVE-DONOR-READS-20261004/contract.md, sections 3, 6, 7, 9.
Everything here is offline: the vendor transport is the recorded-shape
FakeTransport behind a recording wrapper, and the donor-read page side is
replaced through the contract's own injection points (the session class in
``linkscope.pipeline.donor_reads`` and its ``fetcher_factory`` keyword). Nothing
here opens a socket, and every wait is bounded.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import threading
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.sources.ahrefs import PATHS, AhrefsSource, HttpResponse
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport

CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")
SUBJECTS = (CLIENT, *RIVALS)
DAY = date(2026, 9, 13)
POLICY_ID = "donor-read-v1"
TARGETS = {"starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5"}
STAGE_FILES = (
    "raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json",
)
DONOR_READS_NAME = "donor-reads.json"
WAIT = 10.0  # every real-time wait in these tests is bounded by this


# ---- ordering and time -----------------------------------------------------

class EventLog:
    """One global, lock-protected sequence of paid calls and donor-read events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []

    def add(self, kind: str, **data: Any) -> int:
        with self._lock:
            seq = len(self.events)
            self.events.append({"seq": seq, "kind": kind, "thread": threading.current_thread().name, **data})
            return seq

    def of(self, kind: str) -> list[dict[str, Any]]:
        with self._lock:
            return [event for event in self.events if event["kind"] == kind]


class FakeClock:
    """A monotonic fake clock shared by the run deadline and the session."""

    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = start

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += seconds
            return self._now


# ---- vendor side -----------------------------------------------------------

class RecordingTransport:
    """The healthy recorded fixture with an exact non-spam population and a call journal.

    ``parallel`` opts the source into the collection scheduler. ``spam_only``
    marks every classification row ``is_spam: true`` so a real session has no
    eligible row and never fetches. ``failure`` is ``(path, target, status)``.
    ``before(path, params)`` runs before the call is journaled.
    """

    def __init__(
        self, log: EventLog | None = None, *, parallel: bool = False, total: int = 2,
        spam_only: bool = False, failure: tuple[str, str, int] | None = None,
        before: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.log = log if log is not None else EventLog()
        self.supports_concurrent_requests = parallel
        self.total = total
        self.spam_only = spam_only
        self.failure = failure
        self.before = before
        self.fallback = FakeTransport.for_case("healthy")
        self.lock = threading.RLock()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def request(self, method, path, *, params=None, headers=None, timeout=None):  # noqa: ANN001, ANN201
        params = dict(params or {})
        host = params.get("target")
        if self.before is not None:
            self.before(path, params)
        with self.lock:
            self.calls.append((path, dict(params)))
        self.log.add("paid", path=path, target=host, exact="where" in params)
        if self.failure is not None and (path, host) == self.failure[:2]:
            return HttpResponse(status_code=self.failure[2], body={"error": "synthetic refusal"})
        if path == PATHS["backlinks-stats"]:
            return HttpResponse(status_code=200, body={
                "metrics": {"live": 20, "live_refdomains": self.total},
            })
        if path == PATHS["refdomains"] and "where" in params:
            return HttpResponse(status_code=200, body={"refdomains": []})
        with self.lock:
            response = self.fallback.request(
                method, path, params=params, headers=headers, timeout=timeout,
            )
        if self.spam_only and path == PATHS["all-backlinks"] and response.status_code == 200:
            body = json.loads(json.dumps(response.body))
            for row in body.get("backlinks", []):
                row["is_spam"] = True
            return HttpResponse(status_code=200, body=body, headers=dict(response.headers))
        return response

    def close(self) -> None:
        return None


def live_source(transport: RecordingTransport, *, budget: int = 10) -> AhrefsSource:
    return AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, exact_nonspam_row_budget=budget,
        today=DAY, retries=0, sleep=lambda _seconds: None, clock=lambda: 0.0,
        report_budget=290.0,
    )


def settings_mapping(**overrides: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "geo": "tier1", "vertical": "standard", "currency": "USD", "country_code": "US",
        "monotonicity": True, "horizon": 12,
        "backlink_sample_limit": 100, "top_pages_limit": 25, "organic_keywords_limit": 25,
        "preflight_unknown": "require", "remaining_units": 1_000_000_000,
        "tariff_targets": dict(TARGETS),
    }
    result.update(overrides)
    return result


def pipeline_settings(donor_reads: str | None = None, **overrides: Any) -> PipelineSettings:
    """A parsed PipelineSettings; donor reads are set on the contract field (7.2) only when given."""
    cfg = parse_pipeline_settings(settings_mapping(**overrides))
    if donor_reads is not None:
        cfg.donor_reads = donor_reads  # type: ignore[attr-defined]
    return cfg


# ---- identities and documents ----------------------------------------------

def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


VOLATILE_KEYS = frozenset({"produced_at", "ahrefs_date", "ahrefs_date_year_ago"})


def strip_volatile(value: Any) -> Any:
    """Drop wall-clock stamps; everything else must match byte for byte."""
    if isinstance(value, dict):
        return {key: strip_volatile(item) for key, item in value.items() if key not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [strip_volatile(item) for item in value]
    return value


def stable_document(path: Path) -> str:
    return canonical(strip_volatile(json.loads(path.read_text(encoding="utf-8"))))


def subject_donor_rows(raw: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
    """(domain, canonical donor JSON) per published subject: client j=0, then rivals."""
    subjects = [raw["client"], *raw["competitors"]]
    return [(item["domain"], [canonical(donor) for donor in item.get("donors", [])]) for item in subjects]


def snapshot_strings(rows: Any) -> list[str]:
    """Normalise an offered snapshot to canonical per-donor JSON, whatever container carries it."""
    if isinstance(rows, (bytes, bytearray)):
        rows = rows.decode("utf-8")
    if isinstance(rows, str):
        rows = json.loads(rows)
    result: list[str] = []
    for item in rows:
        if isinstance(item, (bytes, bytearray)):
            item = item.decode("utf-8")
        if isinstance(item, str):
            item = json.loads(item)
        result.append(canonical(item))
    return result


def offer_arguments(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """``offer(j, domain, snapshot_rows)`` (contract 5.1), positional or by name."""
    names = ("j", "domain", "snapshot_rows")
    values = list(args) + [None] * (3 - len(args))
    for index, name in enumerate(names):
        if name in kwargs:
            values[index] = kwargs[name]
    if values[2] is None and "rows" in kwargs:
        values[2] = kwargs["rows"]
    return values[0], values[1], values[2]


def ahrefs_context_vars() -> dict[str, Any]:
    """The four Ahrefs ContextVars contract 3.2 forbids in a donor-read thread."""
    from linkscope.sources import _exact_run, ahrefs

    return {
        "_TELEMETRY_CAPTURE": ahrefs._TELEMETRY_CAPTURE.get(),
        "_TOP_PAGES_REUSE": ahrefs._TOP_PAGES_REUSE.get(),
        "_COLLECTION_ABORT": ahrefs._COLLECTION_ABORT.get(),
        "_exact_run._RUN": _exact_run._RUN.get(),
    }


def find_values(value: Any, predicate: Callable[[Any], bool]) -> list[Any]:
    found: list[Any] = []
    if predicate(value):
        found.append(value)
    if isinstance(value, Mapping):
        for item in value.values():
            found.extend(find_values(item, predicate))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(find_values(item, predicate))
    return found


# ---- contract modules (imported at use, so a missing module fails the test) --

def plan_module() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_read_plan")


def hook_module() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_read_hook")


def sessions_module() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_reads")


def fetch_module() -> Any:
    return importlib.import_module("linkscope.pagereads.fetch")


def policy_sha() -> str:
    return plan_module().policy_sha256()


# ---- donor-read session fakes ------------------------------------------------

class SessionRecord:
    """What the wiring did to its session(s): construction, lifecycle calls, offers."""

    def __init__(self, log: EventLog | None = None) -> None:
        self.log = log if log is not None else EventLog()
        self.constructions: list[dict[str, Any]] = []
        self.start_context: list[dict[str, Any]] = []
        self.start_threads: list[str] = []

    def calls(self, kind: str) -> list[dict[str, Any]]:
        return self.log.of(kind)

    def offers(self) -> list[dict[str, Any]]:
        return self.log.of("offer")


class FetcherProbe:
    """A stand-in page fetcher: any use runs ``action`` (which raises).

    Attribute access itself raises, so a session cannot read a field off it
    and continue as if it had fetched.
    """

    def __init__(self, action: Callable[[], None]) -> None:
        object.__setattr__(self, "_action", action)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        object.__getattribute__(self, "_action")()
        raise AssertionError("FetcherProbe action must raise")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        object.__getattribute__(self, "_action")()
        raise AssertionError("FetcherProbe action must raise")


def install_spy_session(
    monkeypatch: Any, record: SessionRecord, *,
    overrides: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    failing_offer: Callable[[Any, Any], bool] | None = None,
) -> type:
    """Replace ``linkscope.pipeline.donor_reads.DonorReadSession`` with a recording subclass of the real one.

    The real session still does all the work; ``overrides`` may replace
    constructor keywords (for example ``fetcher_factory`` or ``clock``).
    ``failing_offer(j, domain)`` makes that offer raise before it reaches the session.
    """
    module = sessions_module()
    real = module.DonorReadSession
    local = threading.local()

    class SpyDonorReadSession(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if overrides is not None:
                kwargs.update(overrides(dict(kwargs)))
            record.constructions.append({"args": args, "kwargs": dict(kwargs)})
            record.log.add("construct")
            super().__init__(*args, **kwargs)

        def start(self, *args: Any, **kwargs: Any) -> Any:
            record.start_context.append(ahrefs_context_vars())
            record.start_threads.append(threading.current_thread().name)
            record.log.add("start")
            return super().start(*args, **kwargs)

        def bind_wave(self, domains: Any, abort_event: Any, *args: Any, **kwargs: Any) -> Any:
            offer = super().bind_wave(domains, abort_event, *args, **kwargs)
            record.log.add("bind", domains=list(domains), offered=offer is not None)
            if offer is None:
                return None

            def recorded(*o_args: Any, **o_kwargs: Any) -> Any:
                j, domain, rows = offer_arguments(o_args, o_kwargs)
                record.log.add("offer", j=j, domain=domain, rows=snapshot_strings(rows),
                               context=ahrefs_context_vars())
                if failing_offer is not None and failing_offer(j, domain):
                    raise RuntimeError("synthetic offer failure")
                local.inside = True
                try:
                    return offer(*o_args, **o_kwargs)
                finally:
                    local.inside = False

            return recorded

        def offer(self, *o_args: Any, **o_kwargs: Any) -> Any:
            if not getattr(local, "inside", False):
                j, domain, rows = offer_arguments(o_args, o_kwargs)
                record.log.add("offer", j=j, domain=domain, rows=snapshot_strings(rows),
                               context=ahrefs_context_vars())
                if failing_offer is not None and failing_offer(j, domain):
                    raise RuntimeError("synthetic offer failure")
            return super().offer(*o_args, **o_kwargs)

        def cancel(self, reason: Any, *args: Any, **kwargs: Any) -> Any:
            record.log.add("cancel", reason=reason)
            return super().cancel(reason, *args, **kwargs)

        def join(self, *args: Any, **kwargs: Any) -> Any:
            record.log.add("join")
            return super().join(*args, **kwargs)

        def close(self, *args: Any, **kwargs: Any) -> Any:
            record.log.add("close")
            return super().close(*args, **kwargs)

    monkeypatch.setattr(module, "DonorReadSession", SpyDonorReadSession)
    return SpyDonorReadSession


def install_fake_session(monkeypatch: Any, record: SessionRecord) -> type:
    """Replace the session with a pure recorder (for failure paths: it never fetches or joins)."""
    module = sessions_module()

    class FakeDonorReadSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            record.constructions.append({"args": args, "kwargs": dict(kwargs)})
            record.log.add("construct")
            self.cancelled = False

        def start(self) -> None:
            record.start_context.append(ahrefs_context_vars())
            record.start_threads.append(threading.current_thread().name)
            record.log.add("start")

        def bind_wave(self, domains: Any, abort_event: Any) -> Any:
            record.log.add("bind", domains=list(domains))
            return self.offer

        def offer(self, *args: Any, **kwargs: Any) -> None:
            j, domain, rows = offer_arguments(args, kwargs)
            record.log.add("offer", j=j, domain=domain, rows=snapshot_strings(rows),
                           after_cancel=self.cancelled, context=ahrefs_context_vars())

        def cancel(self, reason: Any = None) -> None:
            self.cancelled = True
            record.log.add("cancel", reason=reason)

        def join(self) -> None:
            record.log.add("join")

        def close(self) -> None:
            record.log.add("close")

        def __getattr__(self, name: str) -> Any:
            if name.startswith("__"):
                raise AttributeError(name)

            def other(*args: Any, **kwargs: Any) -> None:
                record.log.add("other", name=name)

            return other

    monkeypatch.setattr(module, "DonorReadSession", FakeDonorReadSession)
    return FakeDonorReadSession


class RecordingListener:
    """A listener for ``donor_read_hook.listening(...)`` at the collect level (contract 3.2, 5.1)."""

    def __init__(self, log: EventLog, *, fail_on: Callable[[Any, Any], bool] | None = None) -> None:
        self.log = log
        self.fail_on = fail_on
        self.binds: list[list[str]] = []

    def bind_wave(self, domains: Any, abort_event: Any) -> Any:
        self.binds.append(list(domains))
        self.log.add("bind", domains=list(domains))
        return self.offer

    def offer(self, *args: Any, **kwargs: Any) -> None:
        j, domain, rows = offer_arguments(args, kwargs)
        self.log.add("offer", j=j, domain=domain, rows=snapshot_strings(rows),
                     context=ahrefs_context_vars())
        if self.fail_on is not None and self.fail_on(j, domain):
            raise RuntimeError("synthetic offer failure")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def other(*args: Any, **kwargs: Any) -> None:
            self.log.add("listener_call", name=name, args=[repr(item) for item in args])

        return other


# ---- launch side ----------------------------------------------------------

def in_process_invoke(calls: list[list[str]]) -> Callable[..., Any]:
    """Run ``python -m linkscope.pipeline|linkscope.narrative`` in this process, so spies see the child's work."""
    from linkscope.launch import runtime

    def invoke(args: list[str], *, env: Any = None, redact: Any = None, timeout: Any = None) -> Any:
        calls.append(list(args))
        module, argv = args[2], list(args[3:])
        if module == "linkscope.pipeline":
            from linkscope.pipeline.__main__ import main
        elif module == "linkscope.narrative":
            from linkscope.narrative.cli import main
        else:  # pragma: no cover - the adapter only runs these two
            raise AssertionError(f"unexpected child module {module}")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return runtime.InvokeResult(int(code or 0), out.getvalue(), err.getvalue())

    return invoke


def write_author_response(handoff: Path) -> None:
    """The host author's response: the offline fake provider's valid document."""
    from linkscope.narrative.providers import FakeNarrativeProvider

    packet = json.loads((handoff / "evidence.json").read_text(encoding="utf-8"))
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    document = FakeNarrativeProvider().generate(packet, identity)
    (handoff / "response.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def file_hashes(directory: Path, names: Iterable[str]) -> dict[str, str | None]:
    return {
        name: (sha256_bytes((directory / name).read_bytes()) if (directory / name).is_file() else None)
        for name in names
    }
