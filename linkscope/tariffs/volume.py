"""Compute T, G, D and L independently from money-target assembly."""

from __future__ import annotations

from dataclasses import dataclass as _dataclass
from decimal import Decimal
from typing import Any, Mapping

from linkscope.pipeline.status import DiagnosticCode
from linkscope.tariffs.constants import G_BASIS_ALL, G_BASIS_NON_SPAM, ZERO
from linkscope.tariffs.constants import MONTHS as MONTHS
from linkscope.tariffs.inputs import (
    Subjects as _Subjects,
    _growth_evidence,
    first_metric,
    growth_keys as growth_keys,
    paces_map as paces_map,
    rd_keys,
    resolve_g_basis,
    subjects,
)
from linkscope.tariffs.models import Diagnostic, TariffSettings, TariffsInputError, Volume
from linkscope.tariffs.settings import parse_settings, requested_horizon
from linkscope.tariffs.shares import resolve_shares
from linkscope.tariffs.support import ceil_positive, median


def compute_volume(
    analysis: Mapping[str, Any],
    settings: Mapping[str, Any] | TariffSettings,
) -> tuple[Volume, tuple[Diagnostic, ...], dict[str, Decimal]]:
    """T, G, D, L. Basket assembly is not part of this function."""
    parsed = parse_settings(settings)
    return volume_and_shares(analysis, parsed)


def volume_and_shares(
    analysis: Mapping[str, Any],
    settings: TariffSettings,
) -> tuple[Volume, tuple[Diagnostic, ...], dict[str, Decimal]]:
    subjects_value = subjects(analysis)
    n_comp = len(subjects_value.competitors)
    diags: list[Diagnostic] = []
    if n_comp < 3:
        # No code in the document: schema diagnostics do not hold it. Keep computing.
        diags.append(
            Diagnostic(
                code=DiagnosticCode.API_PARTIAL_DATA.value,
                detail=f"competitors={n_comp}; INSUFFICIENT_COMPETITORS is a pipeline code, not a tariff diagnostic",
            )
        )

    basis, basis_diag = resolve_g_basis(subjects_value, settings.g_basis)
    if basis_diag is not None:
        diags.append(basis_diag)

    growth = _growth_rates(subjects_value, basis, diags)
    client_rd, g = _donor_gap(subjects_value, basis, diags)

    n_requested = requested_horizon(settings)
    d, n_used, cap_applied, unreachable, actual_horizon, vol_diags = target_donors(
        g=g,
        t_med=growth.median,
        t_max=growth.maximum,
        n_requested=n_requested,
        client_rd=client_rd,
        cap_rate=settings.nature_cap_rate,
    )
    diags.extend(vol_diags)

    k = settings.k
    links_required = (d / k) if k > ZERO else ZERO

    shares = resolve_shares(
        analysis,
        subjects_value,
        settings,
        paces_by_domain=dict(growth.share_paces),
    )
    volume = Volume(
        T_median=growth.median,
        T_max=growth.maximum,
        G=g,
        G_basis=basis,
        N=n_used,
        N_requested=n_requested,
        D=d,
        k=k,
        L=links_required,
        nature_cap_applied=cap_applied,
        horizon_unreachable=unreachable,
        actual_horizon=actual_horizon,
        client_rd=client_rd,
        n_competitors=n_comp,
    )
    return volume, tuple(diags), shares


@_dataclass(frozen=True)
class _GrowthRates:
    """T statistics and original-basis share evidence are distinct outputs."""

    median: Decimal
    maximum: Decimal
    share_paces: tuple[tuple[str, Decimal | None], ...]


def _growth_rates(
    subjects_value: _Subjects, basis: str, diags: list[Diagnostic]
) -> _GrowthRates:
    original = _growth_evidence(subjects_value, basis)
    selected = original
    # The all-donor fallback belongs to T alone. G and share selection keep
    # their original basis, including an all-missing non-spam pace map.
    if not original.paces and original.basis == G_BASIS_NON_SPAM:
        selected = _growth_evidence(subjects_value, G_BASIS_ALL)
        if selected.paces:
            diags.append(
                Diagnostic(
                    code=DiagnosticCode.NOT_AVAILABLE.value,
                    detail="non-spam donor growth absent; T uses all-donor growth",
                )
            )
    if not selected.paces:
        raise TariffsInputError(
            "no competitor donor-growth values; cannot compute T",
            code=DiagnosticCode.API_PARTIAL_DATA.value,
        )
    missing_growth = len(selected.domain_paces) - len(selected.paces)
    if missing_growth:
        diags.append(
            Diagnostic(
                code=DiagnosticCode.API_PARTIAL_DATA.value,
                detail=f"donor growth missing for {missing_growth} competitor(s)",
            )
        )
    return _GrowthRates(
        median=median(selected.paces),
        maximum=max(selected.paces),
        share_paces=original.domain_paces,
    )


def _donor_gap(
    subjects_value: _Subjects, basis: str, diags: list[Diagnostic]
) -> tuple[Decimal, Decimal]:
    """Validate G evidence only after T, without dropping duplicate rows."""
    client_rd = first_metric(subjects_value.client_metrics, rd_keys(basis))
    if client_rd is None:
        raise TariffsInputError(
            f"client has no {basis} value; cannot compute G",
            code=DiagnosticCode.API_PARTIAL_DATA.value,
        )
    competitor_rds: list[Decimal] = []
    missing_rd = 0
    for _domain, metrics in subjects_value.competitors:
        value = first_metric(metrics, rd_keys(basis))
        if value is None:
            missing_rd += 1
            continue
        competitor_rds.append(value)
    if not competitor_rds:
        raise TariffsInputError(
            f"no competitor {basis} values; cannot compute G",
            code=DiagnosticCode.API_PARTIAL_DATA.value,
        )
    if missing_rd:
        diags.append(
            Diagnostic(
                code=DiagnosticCode.API_PARTIAL_DATA.value,
                detail=f"{basis} missing for {missing_rd} competitor(s)",
            )
        )
    mean_rd = sum(competitor_rds, ZERO) / Decimal(len(competitor_rds))
    if mean_rd == ZERO:
        raise TariffsInputError(
            "competitor average referring domains is 0; comparison is meaningless",
            code="FAILED",
        )
    return client_rd, mean_rd - client_rd


def target_donors(
    *,
    g: Decimal,
    t_med: Decimal,
    t_max: Decimal,
    n_requested: int,
    client_rd: Decimal,
    cap_rate: Decimal,
) -> tuple[Decimal, int, bool, bool, Decimal | None, list[Diagnostic]]:
    """Compute monthly donor demand D, actual horizon N, nature cap, and diagnostics."""
    diags: list[Diagnostic] = []
    n_used = n_requested
    cap_applied = False
    unreachable = False
    actual_horizon: Decimal | None = None

    if client_rd < ZERO:
        raise TariffsInputError(
            f"client referring domains {client_rd} is negative; "
            "nature cap and retention target are undefined",
            code="FAILED",
        )

    if client_rd == ZERO:
        diags.append(
            Diagnostic(
                code=DiagnosticCode.BUDGET_BELOW_MINIMUM.value,
                detail="client referring domains is 0; nature cap skipped, floor applies",
            )
        )
        return ZERO, n_used, False, False, None, diags

    if g <= ZERO:
        d = max(ZERO, t_med)
        cap = cap_rate * client_rd
        if d > cap:
            diags.append(
                Diagnostic(
                    code=DiagnosticCode.RETENTION_CAP_APPLIED.value,
                    detail=f"retention demand {d} reduced to nature cap {cap}; G={g} <= 0",
                )
            )
            d = cap
            cap_applied = True
        return d, n_used, cap_applied, False, None, diags

    d = t_max + g / Decimal(n_requested)
    cap = cap_rate * client_rd
    if d > cap:
        cap_applied = True
        unreachable = True
        if cap <= t_max:
            actual_horizon = None
            detail = (
                f"nature cap {cap} <= T_max {t_max}; gap never closes, "
                f"requested N={n_requested}"
            )
        else:
            actual_horizon = g / (cap - t_max)
            if actual_horizon > Decimal(n_requested):
                n_used = ceil_positive(actual_horizon)
            detail = (
                f"nature cap {cap} < required D {d}; "
                f"actual horizon {actual_horizon}, requested N={n_requested}"
            )
        d = cap
        diags.append(
            Diagnostic(
                code=DiagnosticCode.HORIZON_UNREACHABLE.value,
                detail=detail,
            )
        )
    return d, n_used, cap_applied, unreachable, actual_horizon, diags
