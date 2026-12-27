# -*- coding: utf-8 -*-
"""Optional evidence acquisition, normalization and application for collection.

Only explicitly concurrent transports overlap the subject wave. Auxiliary
results stay private until accepted; injected evidence, joined results and
synchronous fallbacks retain their distinct precedence and runtime hooks.
"""

from __future__ import annotations

import math
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from threading import Event
from typing import Any, Callable, Iterator, Mapping, Sequence

from linkscope.collect import _projection
from linkscope.collect.models import Scratch
from linkscope.modules.rdap import lookup_domain_age
from linkscope.modules.structure import discover_structure
from linkscope.pipeline.concurrency import concurrent_cancellation, submit_with_context
from linkscope.pipeline.deadline import current_deadline
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources.base import MetricSource


@dataclass(slots=True)
class AuxSession:
    """Coordinator-owned auxiliary futures; workers never mutate artifacts."""

    event: Event
    executor: ThreadPoolExecutor
    futures: list[tuple[str, Future[Any]]]

    def discard(self) -> None:
        """Cancel queued work, join bounded calls, and ignore partial results."""
        self.event.set()
        for _name, future in self.futures:
            future.cancel()
        self.executor.shutdown(wait=True, cancel_futures=True)
        for _name, future in self.futures:
            if future.done() and not future.cancelled():
                try:
                    future.result()
                except BaseException:
                    pass

    def results(self) -> dict[str, Any]:
        """Join successful work and preserve canonical result labels."""
        out: dict[str, Any] = {}
        try:
            for name, future in self.futures:
                value = future.result()
                if name == "combined":
                    out.update(value)
                else:
                    out[name] = value
        except BaseException:
            self.event.set()
            for _name, future in self.futures:
                future.cancel()
            raise
        finally:
            self.executor.shutdown(wait=True, cancel_futures=True)
        return out


@contextmanager
def discard_aux_on_failure(session: Any | None) -> Iterator[None]:
    """Retain pending auxiliary work until a phase hands it to its successor.

    Success neither joins nor cancels: the next phase still owns the session.
    Any exceptional exit, including interruption, must join/discard bounded
    workers before unwinding. Cleanup is secondary to the original exception;
    an injected discard failure must not replace the reason collection stopped.
    Normal typed FAILED results continue to use their explicit discard path.
    """
    try:
        yield
    except BaseException:
        if session is not None:
            try:
                session.discard()
            except BaseException:
                pass
        raise


def start_aux_session(
    source: MetricSource,
    age_hosts: Sequence[str],
    client_host: str,
    *,
    fetch_structure: bool,
    rdap_transport: Any,
    structure_transport: Any,
    on: date,
    abort_event: Event,
) -> AuxSession | None:
    """Overlap explicitly thread-safe enrichment with the Ahrefs subject wave."""
    use_rdap, use_structure = _eligible_auxiliary_work(
        source, age_hosts, fetch_structure=fetch_structure,
        rdap_transport=rdap_transport, structure_transport=structure_transport,
    )
    if not use_rdap and not use_structure:
        return None

    active = current_deadline()
    if active is not None:
        if use_rdap:
            active.run.start_local("rdap")
        if use_structure:
            active.run.start_local("own_http")
    jobs = _auxiliary_jobs(
        age_hosts, client_host, on=on, use_rdap=use_rdap, use_structure=use_structure,
        rdap_transport=rdap_transport, structure_transport=structure_transport,
    )
    executor = ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="collect-aux")
    futures: list[tuple[str, Future[Any]]] = []
    try:
        with concurrent_cancellation(abort_event):
            for name, function in jobs:
                futures.append((name, submit_with_context(executor, function)))
    except BaseException:
        abort_event.set()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    return AuxSession(abort_event, executor, futures)


def _eligible_auxiliary_work(
    source: MetricSource, age_hosts: Sequence[str], *, fetch_structure: bool,
    rdap_transport: Any, structure_transport: Any,
) -> tuple[bool, bool]:
    """Only independent opt-in transports may overlap the paid subject wave."""
    if int(getattr(source, "_collection_parallelism", 1)) <= 1:
        return False, False
    if not callable(getattr(source, "_collection_abort_scope", None)) or not callable(
        getattr(source, "_abort_collection_wave", None)
    ):
        return False, False
    source_transport = getattr(source, "_transport", None)

    def eligible(transport: Any) -> bool:
        return (
            transport is not None
            and transport is not source_transport
            and bool(getattr(transport, "supports_concurrent_fetches", False))
        )

    return bool(age_hosts) and eligible(rdap_transport), fetch_structure and eligible(structure_transport)


def _auxiliary_jobs(
    age_hosts: Sequence[str], client_host: str, *, on: date,
    use_rdap: bool, use_structure: bool, rdap_transport: Any, structure_transport: Any,
) -> list[tuple[str, Any]]:
    """Serialize a shared auxiliary transport; separate transports may overlap."""
    def fetch_ages() -> dict[str, Any]:
        return {
            host: lookup_domain_age(host, rdap_transport, today=on)
            for host in age_hosts
        }

    def fetch_site_structure() -> Any:
        return discover_structure(client_host, structure_transport)

    jobs: list[tuple[str, Any]]
    if use_rdap and use_structure and rdap_transport is structure_transport:

        def fetch_combined() -> dict[str, Any]:
            return {"ages": fetch_ages(), "structure": fetch_site_structure()}

        jobs = [("combined", fetch_combined)]
    else:
        jobs = []
        if use_rdap:
            jobs.append(("ages", fetch_ages))
        if use_structure:
            jobs.append(("structure", fetch_site_structure))
    return jobs


def years_between(reg: date, today: date) -> float:
    return max(0.0, (today - reg).days / 365.25)


def parse_numeric_age(val: Any) -> float | None:
    if val is None or isinstance(val, (bool, list, dict, set, tuple)):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) and f >= 0 else None
    except (TypeError, ValueError, OverflowError, ArithmeticError):
        return None


def parse_iso_date(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    try:
        return date.fromisoformat(val[:10]).isoformat()
    except (ValueError, TypeError):
        return None


def normalize_domain_age(
    injected: Any, today: date, *, sources: Callable[[], Any],
) -> dict[str, Any] | None:
    if injected is None or isinstance(injected, bool):
        return None
    if isinstance(injected, (int, float)):
        num = parse_numeric_age(injected)
        return (
            {"available": True, "registration_date": None, "age_years": num, "source": "unknown"}
            if num is not None
            else None
        )
    if isinstance(injected, str):
        reg = parse_iso_date(injected)
        if reg is None:
            return None
        reg_date = date.fromisoformat(reg)
        return {
            "available": True,
            "registration_date": reg,
            "age_years": years_between(reg_date, today),
            "source": "rdap",
        }
    if not isinstance(injected, Mapping) or injected.get("available") is False:
        return None
    reg_iso = parse_iso_date(injected.get("registration_date"))
    age = parse_numeric_age(injected.get("age_years"))
    if age is None and reg_iso is not None:
        calc = years_between(date.fromisoformat(reg_iso), today)
        age = calc if math.isfinite(calc) and calc >= 0 else None
    if age is None and reg_iso is None:
        return None
    src = injected.get("source")
    if src not in sources():
        src = "rdap" if reg_iso else "unknown"
    return {"available": True, "registration_date": reg_iso, "age_years": age, "source": src}


def apply_domain_age(
    profile: dict[str, Any], injected: Any, today: date, scratch: Scratch, *,
    sources: Callable[[], Any],
) -> None:
    domain = profile["domain"]
    res = normalize_domain_age(injected, today, sources=sources)
    if res is None:
        profile["domain_age"] = {
            "available": False,
            "registration_date": None,
            "age_years": None,
        }
        scratch.note(DiagnosticCode.MISSING_DOMAIN_AGE, subjects=[domain])
    else:
        profile["domain_age"] = res


def parse_count_val(val: Any) -> int | None:
    # A bool is a flag, never a measured page count: True must not become 1 and
    # False must not become a measured zero. parse_numeric_age already rejects
    # bool, and normalize_indexed_pages rejects a scalar bool; only a bool
    # nested in a count/value envelope reached this parser.
    if val is None or isinstance(val, (bool, list, dict, set, tuple)):
        return None
    try:
        f = float(val)
        if math.isfinite(f) and f >= 0:
            i = int(val)
            return i if i >= 0 else None
    except (TypeError, ValueError, OverflowError, ArithmeticError):
        pass
    return None


def normalize_indexed_pages(
    injected: Any, captured_at: str, *, sources: Callable[[], Any],
) -> dict[str, Any] | None:
    if injected is None or isinstance(injected, bool):
        return None
    if isinstance(injected, (int, float)):
        cnt = parse_count_val(injected)
        return (
            {"available": True, "count": cnt, "source": "google_cse", "captured_at": captured_at}
            if cnt is not None
            else None
        )
    if not isinstance(injected, Mapping) or injected.get("available") is False:
        return None
    cnt = parse_count_val(injected.get("count", injected.get("value")))
    if cnt is None:
        return None
    src = injected.get("source")
    if src not in sources():
        src = "google_cse"
    cap = injected.get("captured_at")
    if not isinstance(cap, str) or not cap.strip():
        cap = captured_at
    return {"available": True, "count": cnt, "source": src, "captured_at": cap}


def apply_indexed_pages(
    profile: dict[str, Any], injected: Any, captured_at: str, scratch: Scratch, *,
    sources: Callable[[], Any],
) -> None:
    domain = profile["domain"]
    res = normalize_indexed_pages(injected, captured_at, sources=sources)
    if res is None:
        profile["indexed_pages"] = {"available": False, "count": None}
        scratch.note(DiagnosticCode.MISSING_INDEXED_PAGES, subjects=[domain])
    else:
        profile["indexed_pages"] = res


def lookup_injected(store: Any, domain: str, input_host: str) -> Any:
    if store is None:
        return None
    if isinstance(store, Mapping):
        if domain in store:
            return store[domain]
        if input_host in store:
            return store[input_host]
        return None
    return store


def enrich_collection_profiles(
    profiles: list[dict[str, Any]], *, on: date, produced_at: str,
    ages_store: Any, index_store: Any, structure_in: Any,
    aux_session: Any | None, scratch: Scratch,
    transports: Callable[[], tuple[Any, Any]], lookup_age: Callable[..., Any],
    discover: Callable[..., Any], deadline: Callable[[], Any],
    apply_age: Callable[[dict[str, Any], Any, date, Scratch], None],
    apply_index: Callable[[dict[str, Any], Any, str, Scratch], None],
    structure_sources: Callable[[], Any],
) -> None:
    # Resolve late transport bindings before joining, as before, but retain
    # ownership if an override fails here. Once results() is entered it owns
    # its own cancellation/join; do not duplicate that cleanup on its errors.
    with discard_aux_on_failure(aux_session):
        client = profiles[0]
        rdap_transport, structure_transport = transports()
    aux_results = aux_session.results() if aux_session is not None else {}
    active = deadline()
    if active is not None:
        active.check("collect-aux:after-join")
    parallel_ages = aux_results.get("ages")

    for profile in profiles:
        host = profile["domain"]
        original = profile.get("input_host") or host
        injected_age = lookup_injected(ages_store, host, original)
        if injected_age is None:
            # An explicit joined None is an unavailable result, not a retry.
            if isinstance(parallel_ages, Mapping) and host in parallel_ages:
                injected_age = parallel_ages[host]
            elif rdap_transport is not None:
                fetched_age = lookup_age(host, rdap_transport, today=on)
                if fetched_age is not None:
                    injected_age = fetched_age
        apply_age(profile, injected_age, on, scratch)
        apply_index(
            profile, lookup_injected(index_store, host, original), produced_at, scratch,
        )
    if structure_in is None:
        if "structure" in aux_results:
            structure_in = aux_results["structure"]
        elif structure_transport is not None:
            structure_in = discover(client["domain"], structure_transport)
    _projection._apply_site_structure(client, structure_in, structure_sources())
