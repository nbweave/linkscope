# -*- coding: utf-8 -*-
"""Private document-vs-model disagreement list. Public wrapper lives in units.py."""

from __future__ import annotations

from linkscope.budget._estimate import estimate_report as _default_estimate_report
from linkscope.budget._model import (
    DOC_CLASSIFICATION_PLUS_BASE,
    DOC_DOMAINS,
    DOC_DONORS_FIT,
    DOC_MONTHLY_REPORTS,
    DOC_N3_MONTHLY_ESTIMATE,
    DOC_N3_MONTHLY_UPPER,
    DOC_N3_UNITS_ESTIMATE,
    DOC_N3_UNITS_FLOOR,
    DOC_N3_UNITS_UPPER,
    DOC_PLAN_UNITS,
    Divergence,
    PLANS,
    RowLimits,
    pages_for,
)

estimate_report_impl = _default_estimate_report


def document_divergences() -> tuple[Divergence, ...]:
    """Private implementation of linkscope.budget.units.document_divergences."""
    estimate_report = estimate_report_impl
    doc_mode = estimate_report(3, "Standard", field_cost_mode="document")
    vendor = estimate_report(3, "Standard", field_cost_mode="vendor")
    n6_vendor = estimate_report(6, "Standard", field_cost_mode="vendor")
    n6_doc = estimate_report(6, "Standard", field_cost_mode="document")
    out: list[Divergence] = []

    def add(ref, doc, model, why) -> None:
        out.append(
            Divergence(
                document_ref=ref,
                document_value=doc,
                model_value=model,
                why=why,
            )
        )

    add(
        "2.1 calls implied by floor 1 300",
        26,
        doc_mode.calls,
        "agrees: 6 calls per domain * 4 domains + organic-competitors + organic-keywords",
    )
    add(
        "2.1 lower bound units",
        DOC_N3_UNITS_FLOOR,
        doc_mode.units_floor,
        "agrees at N=3 with no homepage extra: 26 * 50",
    )
    add(
        "2.1 our estimate",
        DOC_N3_UNITS_ESTIMATE,
        vendor.units_model,
        "document 2 330 is the 19-call appendix B subset (5 keyword fields, "
        "top-pages of the client only, no all-backlinks). The script's 26 "
        "calls at published field costs are "
        f"{vendor.units_model}",
    )
    add(
        "2.1 our estimate vs document-flat 26-call model",
        DOC_N3_UNITS_ESTIMATE,
        doc_mode.units_model,
        "even at 1 unit/field the 26-call inventory is 4 180, not 2 330; "
        "appendix B already says 2 330 is a different call set",
    )
    add(
        "2.1 upper bound",
        DOC_N3_UNITS_UPPER,
        vendor.units_model,
        "4 180 is 1 unit/field on 26 calls. organic-keywords volume and "
        "sum_traffic cost 10 each, organic-competitors traffic costs 10; "
        f"vendor-select planned units are {vendor.units_model}",
    )
    add(
        "2.1 upper bound vs document-flat model",
        DOC_N3_UNITS_UPPER,
        doc_mode.units_model,
        "agrees if and only if field_cost_mode=document",
    )
    add(
        "2.1 monthly at 2 330",
        DOC_N3_MONTHLY_ESTIMATE,
        vendor.monthly_model,
        f"{DOC_MONTHLY_REPORTS} * 2 330 = {DOC_N3_MONTHLY_ESTIMATE} is consistent arithmetic on the 19-call "
        f"estimate; {DOC_MONTHLY_REPORTS} * {vendor.units_model} = {vendor.monthly_model}",
    )
    add(
        "2.1 monthly at 4 180",
        DOC_N3_MONTHLY_UPPER,
        vendor.monthly_model,
        f"{DOC_MONTHLY_REPORTS} * 4 180 = {DOC_N3_MONTHLY_UPPER}; vendor monthly is {vendor.monthly_model}",
    )
    add(
        "2.1 remaining vs 400 000 at 2 330",
        DOC_PLAN_UNITS - DOC_N3_MONTHLY_ESTIMATE,
        DOC_PLAN_UNITS - vendor.monthly_model,
        "reference calculation subtracts narrow monthly estimate from 400 000 and ignores "
        "background use; vendor monthly exceeds the limit by "
        f"{vendor.monthly_model - DOC_PLAN_UNITS}",
    )
    add(
        "2.1 N=6 is absent",
        "4 domains throughout",
        f"{n6_vendor.n_domains} domains, {n6_vendor.calls} calls, "
        f"{n6_vendor.units_model} vendor units, "
        f"{n6_doc.units_model} document-flat units",
        "N is 3..6. At N=6 the collector makes 44 calls, "
        "not 26. The narrow reference assumed three competitors",
    )

    for (donors, fields), (class_u, plus, reports) in DOC_CLASSIFICATION_PLUS_BASE.items():
        limits = RowLimits(classification_donors=donors)
        b = estimate_report(
            3,
            "Standard",
            limits,
            field_cost_mode="vendor",
            classification_fields=fields,
        )
        add(
            f"2.2 {donors} donors x {fields} fields, classification units",
            class_u,
            b.classification_units,
            "agrees on units when every row is retrieved: donors * fields * 4. "
            f"On Standard that is {pages_for(donors, 250)} pages per domain, "
            f"{b.classification_calls} extra calls, which the table does not count",
        )
        add(
            f"2.2 {donors} x {fields} plus base 2 330",
            plus,
            b.units_model,
            f"document adds 2 330; model adds the 26-call vendor base "
            f"({vendor.units_model}) + classification = {b.units_model}",
        )
        add(
            f"2.2 {donors} x {fields} reports in 400 000",
            reports,
            round(DOC_PLAN_UNITS / b.units_model, 1) if b.units_model else 0,
            "document divides 400 000 by (classification + 2 330)",
        )

    for plan_name, (per_report, leftover, donors_fit) in DOC_DONORS_FIT.items():
        monthly = PLANS[plan_name].monthly_units
        model_per = round(monthly / DOC_MONTHLY_REPORTS)
        vendor_base = estimate_report(3, plan_name, field_cost_mode="vendor")
        leftover_model = model_per - vendor_base.units_model
        fit = max(0, leftover_model) // (10 * DOC_DOMAINS)
        add(
            f"3 {plan_name} units per report (limit/176)",
            per_report,
            model_per,
            "agrees: 400 000/176 rounds to 2 273, same as the document",
        )
        add(
            f"3 {plan_name} leftover after base 2 330",
            leftover,
            leftover_model,
            f"document subtracts 2 330; vendor base on this plan is "
            f"{vendor_base.units_model}",
        )
        add(
            f"3 {plan_name} donors/domain at 10 fields x 4 domains",
            donors_fit,
            fit,
            "document leftover / 40; model uses vendor base and the same 40",
        )

    add(
        "2.3 DataForSEO domains",
        4,
        "N+1",
        "every DataForSEO row is priced for four domains; at N=6 that is seven",
    )
    add(
        "cycle",
        "calendar month, 176 reports",
        "reset on the 14th; 176 is still the load figure",
        "preflight of 4.4 must count days until the 14th, not until the 1st. "
        "The 176-report month is a working-day load, not a billing cycle",
    )
    return tuple(out)
