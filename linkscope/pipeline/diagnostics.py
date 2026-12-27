# -*- coding: utf-8 -*-
"""Diagnostic bag and status mapping.

Public: collect(items) -> tuple[Diagnostic, ...]
        map_status(diagnostics, report_built=..., failure=...) -> ResultStatus
        generation_passed(...) -> bool
        DiagnosticCollector
  input:  DiagnosticCode values raised by modules
  output: ResultStatus + operator messages

Modules raise codes; this file maps the bag. It does not run the
pipeline (that is 2.8 / runner.py).

Must not: invent synonym codes, run modules, or treat a missing report
as SUCCESS_WITH_WARNINGS.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Iterator, Mapping, Sequence

from linkscope.pipeline.status import DiagnosticCode, ResultStatus


# Operator message on FAILED.
FAILED_OPERATOR_MESSAGE = (
    "Критический сбой, аудит не готов, обратитесь к ИИ-инженеру"
)


class FailureSituation(str, Enum):
    """3.6 situations with no warning code: the report is not built."""

    ZERO_COMPETITOR_MEAN = "ZERO_COMPETITOR_MEAN"
    AHREFS_BUDGET_EXHAUSTED = "AHREFS_BUDGET_EXHAUSTED"
    EMPTY_URL = "EMPTY_URL"


# Codes that by themselves yield REQUIRES_REVIEW.
REVIEW_CODES: frozenset[DiagnosticCode] = frozenset(
    {
        DiagnosticCode.FORECAST_POTENTIAL_ONLY,
        DiagnosticCode.NARRATIVE_UNAVAILABLE,
        DiagnosticCode.NARRATIVE_VALIDATION_FAILED,
        DiagnosticCode.NARRATIVE_STALE,
    }
)

# TARIFF_MONOTONICITY_BROKEN raises the status only when the setting is on.
MONOTONICITY_REVIEW_CODE = DiagnosticCode.TARIFF_MONOTONICITY_BROKEN

# Codes that actually raise REQUIRES_REVIEW on the tariff document.
# HORIZON_UNREACHABLE stays out of REVIEW_CODES: the run remains
# SUCCESS_WITH_WARNINGS. Monotonicity stays a separate conditional.
TARIFF_REVIEW_CODES: frozenset[DiagnosticCode] = frozenset(
    {DiagnosticCode.HORIZON_UNREACHABLE}
)


DEFAULT_MESSAGES: Mapping[DiagnosticCode, str] = {
    DiagnosticCode.FORECAST_POTENTIAL_ONLY: (
        "помесячные числа скрыты: вывод ограничен расчётом потенциала"
    ),
    DiagnosticCode.FORECAST_HIGH_POTENTIAL: (
        "настроенный порог предупреждения превышен: помесячные сценарии показаны полностью"
    ),
    DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN: (
        "порядок сценариев прогноза нарушен"
    ),
    DiagnosticCode.TARIFF_MONOTONICITY_BROKEN: (
        "количества между тарифами не монотонны"
    ),
    DiagnosticCode.NOT_MEASURED: "метрику на текущей ступени измерить не на чем",
    DiagnosticCode.TARIFF_MIX_DEVIATES: "состав тарифа отклонился от целевых долей",
    DiagnosticCode.INSUFFICIENT_COMPETITORS: "подходящих конкурентов меньше трёх",
    DiagnosticCode.ANOMALOUS_COMPETITOR: "конкурент помечен как выброс",
    DiagnosticCode.NOT_AVAILABLE: "показатель на текущей ступени не считается",
    DiagnosticCode.MISSING_DOMAIN_AGE: (
        "возраст домена недоступен, из среднего исключён"
    ),
    DiagnosticCode.MISSING_INDEXED_PAGES: (
        "число проиндексированных страниц недоступно, K_ассортимент = 1"
    ),
    DiagnosticCode.LOW_CLASSIFICATION_COVERAGE: (
        "покрытие классификации ниже порога"
    ),
    DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD: "доля Прочее выше порога",
    DiagnosticCode.OUTSIDE_CALIBRATION_RANGE: (
        "проект крупнее границ калибровки"
    ),
    DiagnosticCode.API_PARTIAL_DATA: "внешний API ответил без части полей",
    DiagnosticCode.HORIZON_UNREACHABLE: (
        "горизонт N недостижим из-за потолка естественности"
    ),
    DiagnosticCode.RETENTION_CAP_APPLIED: (
        "цель по донорам для удержания снижена до потолка естественности"
    ),
    DiagnosticCode.BUDGET_BELOW_MINIMUM: (
        "целевой бюджет ниже порога рынка, приравнен к полу"
    ),
    DiagnosticCode.ANCHOR_MIX_ADJUSTED: "сумма долей анкор-листа нормирована",
    DiagnosticCode.NARRATIVE_UNAVAILABLE: (
        "запрошенный нарратив недоступен; показан детерминированный текст"
    ),
    DiagnosticCode.NARRATIVE_VALIDATION_FAILED: (
        "ответ нарратива не прошёл проверку фактов; показан детерминированный текст"
    ),
    DiagnosticCode.NARRATIVE_STALE: (
        "ответ нарратива относится к другому запуску или другому пакету фактов"
    ),
}


def _as_code(item: Diagnostic | DiagnosticCode | str) -> DiagnosticCode:
    if isinstance(item, Diagnostic):
        return item.code
    if isinstance(item, DiagnosticCode):
        return item
    return DiagnosticCode(item)


def _as_failure(value: FailureSituation | str) -> FailureSituation:
    if isinstance(value, FailureSituation):
        return value
    return FailureSituation(value)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """One named warning. code / message / subject as specified for 2.10."""

    code: DiagnosticCode
    message: str
    subject: str | None = None

    @classmethod
    def construct(
        cls,
        code: DiagnosticCode | str,
        *,
        message: str | None = None,
        subject: str | None = None,
    ) -> Diagnostic:
        """Build a Diagnostic for any DiagnosticCode, including REQUIRED_RAISE_SITES."""
        resolved = code if isinstance(code, DiagnosticCode) else DiagnosticCode(code)
        text = DEFAULT_MESSAGES[resolved] if message is None else message
        return cls(code=resolved, message=text, subject=subject)

    def to_dict(self) -> dict[str, str]:
        payload = {"code": self.code.value, "message": self.message}
        if self.subject is not None:
            payload["subject"] = self.subject
        return payload


def collect(
    items: Iterable[Diagnostic | DiagnosticCode | str] = (),
    *,
    subject: str | None = None,
) -> tuple[Diagnostic, ...]:
    """Materialise diagnostics. Strings and enum members get default messages."""
    out: list[Diagnostic] = []
    for item in items:
        if isinstance(item, Diagnostic):
            out.append(item)
        else:
            out.append(Diagnostic.construct(item, subject=subject))
    return tuple(out)


def review_codes(
    diagnostics: Iterable[Diagnostic | DiagnosticCode | str],
    *,
    monotonicity: bool = False,
) -> frozenset[DiagnosticCode]:
    """Codes in the bag that raise REQUIRES_REVIEW."""
    codes = {_as_code(item) for item in diagnostics}
    raised = set(codes & REVIEW_CODES)
    if monotonicity and MONOTONICITY_REVIEW_CODE in codes:
        raised.add(MONOTONICITY_REVIEW_CODE)
    return frozenset(raised)


def map_status(
    diagnostics: Iterable[Diagnostic | DiagnosticCode | str] = (),
    *,
    report_built: bool = True,
    monotonicity: bool = False,
    failure: FailureSituation | str | None = None,
) -> ResultStatus:
    """Map a diagnostic bag onto ResultStatus.

    Priority: FAILED, then REQUIRES_REVIEW, then SUCCESS_WITH_WARNINGS,
    then SUCCESS. A missing report is always FAILED, even if the only
    codes look like warnings.
    """
    bag = tuple(diagnostics)
    if failure is not None:
        _as_failure(failure)
        return ResultStatus.FAILED
    if not report_built:
        return ResultStatus.FAILED
    if review_codes(bag, monotonicity=monotonicity):
        return ResultStatus.REQUIRES_REVIEW
    if bag:
        return ResultStatus.SUCCESS_WITH_WARNINGS
    return ResultStatus.SUCCESS


def generation_passed(
    diagnostics: Iterable[Diagnostic | DiagnosticCode | str] = (),
    *,
    report_built: bool = True,
    monotonicity: bool = False,
    failure: FailureSituation | str | None = None,
    status: ResultStatus | None = None,
) -> bool:
    """Whether this run counts as a passed generation.

    SUCCESS and SUCCESS_WITH_WARNINGS pass. FAILED does not.
    REQUIRES_REVIEW passes only when it is caused solely by
    FORECAST_POTENTIAL_ONLY. Other review causes fail generation even
    if the forecast code is also present.
    """
    bag = tuple(diagnostics)
    resolved = status if status is not None else map_status(
        bag,
        report_built=report_built,
        monotonicity=monotonicity,
        failure=failure,
    )
    if resolved in (ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS):
        return True
    if resolved is ResultStatus.FAILED:
        return False
    raised = review_codes(bag, monotonicity=monotonicity)
    return raised == {DiagnosticCode.FORECAST_POTENTIAL_ONLY}


@dataclass
class DiagnosticCollector:
    """Accumulator for one run. map_status reads collect() and failure."""

    monotonicity: bool = False
    report_built: bool = True
    _items: list[Diagnostic] = field(default_factory=list)
    _failures: list[FailureSituation] = field(default_factory=list)

    def add(self, diagnostic: Diagnostic) -> Diagnostic:
        self._items.append(diagnostic)
        return diagnostic

    def raise_code(
        self,
        code: DiagnosticCode | str,
        *,
        message: str | None = None,
        subject: str | None = None,
    ) -> Diagnostic:
        return self.add(Diagnostic.construct(code, message=message, subject=subject))

    def fail(self, situation: FailureSituation | str) -> FailureSituation:
        """Mark the run as FAILED. These situations have no warning code."""
        resolved = _as_failure(situation)
        self._failures.append(resolved)
        self.report_built = False
        return resolved

    def collect(self) -> tuple[Diagnostic, ...]:
        return tuple(self._items)

    @property
    def failure(self) -> FailureSituation | None:
        return self._failures[0] if self._failures else None

    def status(self) -> ResultStatus:
        return map_status(
            self._items,
            report_built=self.report_built,
            monotonicity=self.monotonicity,
            failure=self.failure,
        )

    def generation_passed(self) -> bool:
        return generation_passed(
            self._items,
            report_built=self.report_built,
            monotonicity=self.monotonicity,
            failure=self.failure,
        )

    def __iter__(self) -> Iterator[Diagnostic]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


# Table 12.4 for the agent report and for 2.8.
STATUS_MAPPING_TABLE: tuple[tuple[str, str, str], ...] = (
    ("нет диагностик, отчёт построен", "SUCCESS", "да"),
    (
        "есть предупреждения (данные отсутствуют / вне калибровки), отчёт построен",
        "SUCCESS_WITH_WARNINGS",
        "да",
    ),
    (
        "FORECAST_POTENTIAL_ONLY один даёт REQUIRES_REVIEW",
        "REQUIRES_REVIEW",
        "да",
    ),
    (
        "FORECAST_POTENTIAL_ONLY плюс другой review-код",
        "REQUIRES_REVIEW",
        "нет",
    ),
    (
        "TARIFF_MONOTONICITY_BROKEN при включённой монотонности",
        "REQUIRES_REVIEW",
        "нет",
    ),
    (
        "TARIFF_MONOTONICITY_BROKEN при выключенной монотонности",
        "SUCCESS_WITH_WARNINGS",
        "да",
    ),
    ("среднее по конкурентам равно нулю", "FAILED", "нет"),
    ("юниты Ahrefs исчерпаны в ходе запуска", "FAILED", "нет"),
    ("пустой URL сайта", "FAILED", "нет"),
    ("отчёт не построен", "FAILED", "нет"),
)


def mapping_rows() -> Sequence[tuple[str, str, str]]:
    return STATUS_MAPPING_TABLE
