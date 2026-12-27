"""Pure, nontransferable settings fact for a verified budget host report suffix."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import Decimal
from pathlib import Path
from typing import Any
from weakref import ref


def _immutable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted((key, _immutable(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_immutable(item) for item in value)
    if value is None or isinstance(value, (str, bool, int, float, Decimal)):
        return value
    # Opaque injected components retain their original instance identity.
    return type(value), id(value)


def _settings_view(settings: Any) -> tuple:
    return tuple((item.name, _immutable(getattr(settings, item.name))) for item in fields(settings))


@dataclass(frozen=True)
class _Admission:
    settings_ref: Any
    outdir: Path
    budget: Decimal
    settings_view: tuple


def clear(settings: Any) -> None:
    settings.__dict__.pop("_budget_host_report_admission", None)


def _grant(settings: Any, outdir: Path, budget: Decimal) -> None:
    settings._budget_host_report_admission = _Admission(ref(settings), outdir, budget, _settings_view(settings))


def admitted(settings: Any, path: Path | None = None) -> bool:
    fact = getattr(settings, "_budget_host_report_admission", None)
    return (
        isinstance(fact, _Admission) and fact.settings_ref() is settings
        and settings.narrative_mode == "host" and settings.tariff_targets is None
        and settings.client_budget == fact.budget
        and _settings_view(settings) == fact.settings_view
        and (path is None or path.parent == fact.outdir)
    )
