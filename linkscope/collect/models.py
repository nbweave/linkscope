"""Collection results, failures and private phase records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Mapping, Sequence

from linkscope.collect.constants import RAW_DIAGNOSTIC_CODES
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.base import MetricSource


class CollectError(Exception):
    """Typed failure of module 1. The module never calls ``sys.exit``."""


class CollectSourceError(CollectError):
    """Provider failed. Collection returns FAILED and writes nothing."""


class CollectIncompleteError(CollectError):
    """Collection aborted: the endpoint did not answer completely."""

    def __init__(
        self,
        subject: str,
        endpoint: str,
        detail: str,
        *,
        kind: str = "incomplete",
        status_code: int | None = None,
    ) -> None:
        self.subject = subject
        self.endpoint = endpoint
        self.kind = kind
        self.status_code = status_code
        super().__init__(f"{subject} {endpoint}: {detail}")


@dataclass
class CollectResult:
    """Outcome of one collection run. ``document`` is raw.json or ``None``."""

    status: ResultStatus
    document: dict[str, Any] | None
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    run_id: str = ""
    extra_homepage_ur_calls: int = 0
    call_log: list[dict[str, Any]] = field(default_factory=list)
    failure: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is not ResultStatus.FAILED

    def payload(self) -> dict[str, Any]:
        """raw.json when it exists, otherwise a FAILED envelope. Not written."""
        if self.document is not None:
            return self.document
        out: dict[str, Any] = {
            "status": ResultStatus.FAILED.value,
            "error": self.error or "collection failed",
        }
        if self.run_id:
            out["run_id"] = self.run_id
        if self.diagnostics:
            out["diagnostics"] = list(self.diagnostics)
        return out


@dataclass
class Scratch:
    """Ordered diagnostic and call telemetry accumulated during one run."""

    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    extra_homepage_ur_calls: int = 0
    call_log: list[dict[str, Any]] = field(default_factory=list)
    successful_calls: int = 0

    def note(
        self,
        code: DiagnosticCode | str,
        *,
        subjects: Sequence[str] | None = None,
        detail: str | None = None,
    ) -> None:
        value = code.value if isinstance(code, DiagnosticCode) else code
        if value not in RAW_DIAGNOSTIC_CODES:
            return
        for item in self.diagnostics:
            if item.get("code") != value:
                continue
            if subjects:
                existing = list(item.setdefault("subjects", []))
                for host in subjects:
                    if host not in existing:
                        existing.append(host)
                item["subjects"] = existing
            if detail and not item.get("detail"):
                item["detail"] = detail
            return
        row: dict[str, Any] = {"code": value}
        if subjects:
            row["subjects"] = list(subjects)
        if detail:
            row["detail"] = detail
        self.diagnostics.append(row)

    def partial(self, subject: str, detail: str) -> None:
        self.note(DiagnosticCode.API_PARTIAL_DATA, subjects=[subject], detail=detail)


_PRELOADED_UNSET = object()
_Scratch = Scratch


@dataclass(frozen=True, slots=True)
class _SubjectJob:
    domain: str
    input_host: str
    selection: str | None
    is_client: bool
    preloaded_domain_rating: Any = _PRELOADED_UNSET


@dataclass(slots=True)
class _SubjectOutcome:
    profile: dict[str, Any] | None
    scratch: _Scratch
    telemetry: tuple[Any, ...]
    error: CollectIncompleteError | CollectSourceError | None = None


@dataclass(frozen=True, slots=True)
class _CollectionLaunch:
    """Validated launch identity and inputs; no worker may mutate this record."""

    form: Mapping[str, Any]
    run: str
    produced_at: str
    on: date
    year_ago: date
    client_host: str
    client_input: str
    snap: dict[str, Any]
    sample_limit: int
    top_pages_limit: int
    organic_keywords_limit: int
    country_param: str
    ages_store: Any
    index_store: Any
    structure_in: Any


@dataclass(frozen=True, slots=True)
class _AdmittedSource:
    """Only a passed preflight produces this input to competitor selection."""

    source: MetricSource
    supplied: list[str] | None
    n_select: int


@dataclass(frozen=True, slots=True)
class _SelectedSubjects:
    """Canonical subject order and the separate, noncanonical candidate pool."""

    source: MetricSource
    chosen: list[tuple[str, str]]
    candidate_rows: list[dict[str, Any]]
    selection: str


@dataclass(frozen=True, slots=True)
class _AcceptedWave:
    """Accepted ordered profiles, with auxiliary work still owned by the coordinator."""

    profiles: list[dict[str, Any]]
    aux_session: Any | None
    commit_telemetry: Callable[[Sequence[Any]], None] | None


# Existing engine imports and pickles keep their historical class paths.
for _phase_record in (
    _SubjectJob, _SubjectOutcome, _CollectionLaunch,
    _AdmittedSource, _SelectedSubjects, _AcceptedWave,
):
    _phase_record.__module__ = "linkscope.collect.engine"
del _phase_record


@dataclass(frozen=True, slots=True)
class _SubjectInputs:
    """Only the dates, country and endpoint depths needed by subject workers."""

    on: date
    year_ago: date
    country: str
    sample_limit: int
    top_pages_limit: int
    organic_keywords_limit: int


@dataclass(frozen=True, slots=True)
class _AuxiliaryInputs:
    """The enrichment inputs that determine auxiliary-wave admission."""

    ages_store: Any
    structure_in: Any
    rdap_transport: Any
    structure_transport: Any
