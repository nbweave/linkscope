# -*- coding: utf-8 -*-
"""Structural compatibility of the budget units facade after the private split.

Does not re-pin estimate branches or numeric matrices. Those stay in
test_budget_units.py and test_budget_estimate_report_characterization.py.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import linkscope.budget as budget_pkg
import linkscope.budget._divergences as divergences_mod
import linkscope.budget._estimate as estimate_mod
import linkscope.budget._preflight as preflight_mod
import linkscope.budget.units as units


ROOT = Path(__file__).resolve().parents[2]
BUDGET_DIR = ROOT / "linkscope" / "budget"
BASELINE_BUDGET_PY_BYTES = 45000
UNITS_MAX_BYTES = 18000
BUDGET_PY_MAX_BYTES = BASELINE_BUDGET_PY_BYTES + BASELINE_BUDGET_PY_BYTES * 20 // 100

PUBLIC_FUNCTIONS = (
    "unit_cost",
    "n_domains",
    "resolve_plan",
    "apply_row_cap",
    "pages_for",
    "days_until_reset",
    "appendix_b_narrow_estimate",
    "estimate_report",
    "estimate_collect_upper_units",
    "preflight_may_start",
    "preflight_sensitivity",
    "document_divergences",
)
PUBLIC_TYPES = (
    "Plan",
    "RowLimits",
    "CallLine",
    "ReportBudget",
    "PreflightResult",
    "SensitivityRow",
    "Sensitivity",
    "Divergence",
)
WRAPPED = {
    "estimate_report": estimate_mod,
    "estimate_collect_upper_units": estimate_mod,
    "preflight_may_start": preflight_mod,
    "preflight_sensitivity": preflight_mod,
    "document_divergences": divergences_mod,
}
FUNCTION_SIGNATURES = {
    "unit_cost": "(rows: 'int', per_row_cost: 'int', base: 'int' = 50) -> 'int'",
    "n_domains": "(n_competitors: 'int') -> 'int'",
    "resolve_plan": "(plan: 'str | Plan') -> 'Plan'",
    "apply_row_cap": "(requested: 'int', row_cap: 'int | None') -> 'int'",
    "pages_for": "(rows: 'int', row_cap: 'int | None') -> 'int'",
    "days_until_reset": "(today: 'date', reset_day: 'int' = 14) -> 'int'",
    "appendix_b_narrow_estimate": "(n_competitors: 'int') -> 'int'",
    "estimate_report": (
        "(n_competitors: 'int', plan: 'str | Plan' = 'Standard', "
        "row_limits: 'RowLimits | None' = None, *, field_cost_mode: 'str' = 'vendor', "
        "assume_extra_homepage_ur: 'bool | float' = False, classification_fields: 'int' = 10, "
        "classification_per_row_cost: 'int | None' = None, paginate_classification: 'bool' = True, "
        "include_anchors: 'bool' = False, include_dofollow_sample: 'bool' = True, "
        "merge_dofollow_into_classification: 'bool' = False, monthly_reports: 'int' = 100) "
        "-> 'ReportBudget'"
    ),
    "estimate_collect_upper_units": (
        "(n_competitors: 'int', plan: 'str | Plan' = 'Standard', "
        "source_row_limits: 'RowLimits | None' = None, *, field_cost_mode: 'str' = 'vendor', "
        "backlink_sample_limit: 'int' = 100, top_pages_limit: 'int' = 25, "
        "organic_keywords_limit: 'int' = 25, organic_competitors_limit: 'int' = 20, "
        "anchors_limit: 'int' = 250, classification_fields: 'int' = 10, "
        "auto_selection: 'bool' = True) -> 'int'"
    ),
    "preflight_may_start": (
        "(balance: 'int | float', today: 'date', reset_day: 'int' = 14, "
        "n_competitors: 'int' = 3, dept_daily_use: 'float' = 0, "
        "report_units: 'int | float | None' = None, *, plan: 'str | Plan' = 'Standard', "
        "row_limits: 'RowLimits | None' = None, field_cost_mode: 'str' = 'vendor', "
        "assume_extra_homepage_ur: 'bool | float' = False, classification_fields: 'int' = 10, "
        "reserve: 'str' = 'model', **estimate_kwargs) -> 'PreflightResult'"
    ),
    "preflight_sensitivity": (
        "(balance: 'int | float', today: 'date', reset_day: 'int' = 14, "
        "n_competitors: 'int' = 3, dept_daily_use: 'float' = 5000, "
        "report_units: 'int | float | None' = None, factors: 'Iterable[float]' = (0.5, 1.0, 2.0), "
        "**kwargs) -> 'Sensitivity'"
    ),
    "document_divergences": "() -> 'tuple[Divergence, ...]'",
}
TYPE_FIELDS = {
    "Plan": ("name", "monthly_units", "row_cap"),
    "RowLimits": (
        "top_pages",
        "organic_keywords",
        "organic_competitors",
        "dofollow_backlinks",
        "url_rating_history",
        "classification_donors",
        "anchors",
    ),
    "CallLine": (
        "endpoint",
        "n_calls",
        "rows",
        "per_row_cost",
        "units_each",
        "units_total",
        "per_domain",
    ),
    "ReportBudget": (
        "n_competitors",
        "n_domains",
        "plan",
        "row_cap",
        "field_cost_mode",
        "calls",
        "calls_expected",
        "calls_max",
        "extra_homepage_ur_expected",
        "units_floor",
        "units_model",
        "units_uncertain_low",
        "units_uncertain_high",
        "monthly_reports",
        "monthly_floor",
        "monthly_model",
        "monthly_uncertain_low",
        "monthly_uncertain_high",
        "classification_calls",
        "classification_units",
        "classification_donors",
        "classification_fields",
        "rows_capped",
        "breakdown",
    ),
    "PreflightResult": (
        "allowed",
        "reason",
        "remaining_after_dept",
        "needed",
        "days_left",
        "dept_reserved",
        "balance",
        "dept_daily_use",
        "n_competitors",
    ),
    "SensitivityRow": ("factor", "dept_daily_use", "result"),
    "Sensitivity": ("rows", "flips"),
    "Divergence": ("document_ref", "document_value", "model_value", "why"),
}
REPORT_AS_DICT_KEYS = (
    "n_competitors",
    "n_domains",
    "plan",
    "calls",
    "calls_expected",
    "units_floor",
    "units_model",
    "units_uncertain_low",
    "units_uncertain_high",
    "monthly_floor",
    "monthly_model",
    "monthly_uncertain_low",
    "monthly_uncertain_high",
    "classification_calls",
    "classification_units",
)
PREFLIGHT_AS_DICT_KEYS = ("allowed", "reason", "remaining_after_dept", "needed")
BASELINE_PACKAGE_ALL = (
    "BASE_COST",
    "DEFAULT_DEPT_DAILY_UNITS",
    "DEFAULT_MONTHLY_REPORTS",
    "DEFAULT_RESET_DAY",
    "DOCUMENT_PER_ROW",
    "MAX_COMPETITORS",
    "MEASURED_MONTHLY_UNITS",
    "MEASURED_PLAN",
    "MEASURED_RESET_DAY",
    "MIN_COMPETITORS",
    "PLANS",
    "UNCERTAINTY",
    "VENDOR_PER_ROW",
    "CallLine",
    "Divergence",
    "Plan",
    "PreflightResult",
    "ReportBudget",
    "RowLimits",
    "Sensitivity",
    "appendix_b_narrow_estimate",
    "apply_row_cap",
    "days_until_reset",
    "document_divergences",
    "estimate_report",
    "n_domains",
    "pages_for",
    "preflight_may_start",
    "preflight_sensitivity",
    "resolve_plan",
    "unit_cost",
)


def test_public_symbols_keep_units_module_identity() -> None:
    assert tuple(budget_pkg.__all__) == BASELINE_PACKAGE_ALL
    for name in PUBLIC_FUNCTIONS + PUBLIC_TYPES:
        symbol = getattr(units, name)
        assert symbol.__module__ == "linkscope.budget.units"
    for name in budget_pkg.__all__:
        assert getattr(budget_pkg, name) is getattr(units, name)


def test_public_function_signatures_stay_frozen() -> None:
    for name, expected in FUNCTION_SIGNATURES.items():
        fn = getattr(units, name)
        assert str(inspect.signature(fn)) == expected
        assert fn.__qualname__ == name


def test_dataclass_fields_and_as_dict_keys_stay_frozen() -> None:
    for name, expected in TYPE_FIELDS.items():
        cls = getattr(units, name)
        assert tuple(field.name for field in dataclasses.fields(cls)) == expected
    report = units.estimate_report(3, "Standard")
    preflight = units.preflight_may_start(
        400_000, date(2026, 8, 17), report_units=2_330
    )
    assert tuple(report.as_dict()) == REPORT_AS_DICT_KEYS
    assert tuple(preflight.as_dict()) == PREFLIGHT_AS_DICT_KEYS


def test_wrappers_are_not_the_private_implementations() -> None:
    for name, module in WRAPPED.items():
        public = getattr(units, name)
        private = getattr(module, name)
        assert public is not private
        assert public.__module__ == "linkscope.budget.units"
        assert private.__module__ == module.__name__
        public_sig = inspect.signature(public)
        private_sig = inspect.signature(private)
        assert tuple(public_sig.parameters) == tuple(private_sig.parameters)
        for key in public_sig.parameters:
            left = public_sig.parameters[key]
            right = private_sig.parameters[key]
            assert left.kind == right.kind
            assert left.default == right.default


def test_private_modules_are_not_reexported() -> None:
    for name in ("_model", "_estimate", "_preflight", "_divergences"):
        assert name not in budget_pkg.__all__
        assert (BUDGET_DIR / f"{name}.py").is_file()


def test_units_source_keeps_unmeasured_dept_text_and_single_factor_field() -> None:
    text = (BUDGET_DIR / "units.py").read_text(encoding="utf-8")
    assert "not a live measurement" in text
    assert "DEFAULT_DEPT_DAILY_UNITS" in text
    model_text = (BUDGET_DIR / "_model.py").read_text(encoding="utf-8")
    assert model_text.count("class SensitivityRow") == 1
    assert model_text.count("    factor: float") == 1
    assert "class SensitivityRow" not in text


def _probe_import_order(*modules: str) -> None:
    script = (
        "import importlib, sys\n"
        "for name in sys.argv[1:]:\n"
        "    importlib.import_module(name)\n"
        "import linkscope.budget.units as units\n"
        "assert units.Plan.__module__ == 'linkscope.budget.units'\n"
        "assert units.estimate_report.__module__ == 'linkscope.budget.units'\n"
        "assert units.CallLine.__module__ == 'linkscope.budget.units'\n"
        "assert isinstance(units.estimate_report(3), units.ReportBudget)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    completed = subprocess.run(
        [sys.executable, "-c", script, *modules],
        cwd=str(ROOT),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stderr


def test_import_order_robustness() -> None:
    _probe_import_order("linkscope.budget.units")
    _probe_import_order("linkscope.budget._model", "linkscope.budget.units")
    _probe_import_order("linkscope.budget._estimate", "linkscope.budget.units")
    _probe_import_order("linkscope.budget._preflight", "linkscope.budget.units")
    _probe_import_order("linkscope.budget._divergences", "linkscope.budget.units")
    _probe_import_order(
        "linkscope.budget._model",
        "linkscope.budget._estimate",
        "linkscope.budget._preflight",
        "linkscope.budget._divergences",
        "linkscope.budget.units",
    )
    _probe_import_order(
        "linkscope.budget.units",
        "linkscope.budget._model",
        "linkscope.budget._estimate",
        "linkscope.budget._preflight",
        "linkscope.budget._divergences",
    )


def _module_level_budget_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    deps: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("linkscope.budget"):
            deps.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("linkscope.budget"):
                    deps.add(alias.name)
    return deps


def _function_level_budget_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for top in tree.body:
        if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(top):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("linkscope.budget"):
                    found.append(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("linkscope.budget"):
                        found.append(alias.name)
    return found


def test_budget_modules_form_a_dag() -> None:
    graph = {
        f"linkscope.budget.{path.stem}": _module_level_budget_imports(path)
        for path in sorted(BUDGET_DIR.rglob("*.py"))
        if path.name != "__init__.py"
    }
    internal = {
        "linkscope.budget._model": set(),
        "linkscope.budget._estimate": {"linkscope.budget._model"},
        "linkscope.budget._preflight": {"linkscope.budget._model", "linkscope.budget._estimate"},
        "linkscope.budget._divergences": {"linkscope.budget._model", "linkscope.budget._estimate"},
        "linkscope.budget.units": {
            "linkscope.budget._model",
            "linkscope.budget._estimate",
            "linkscope.budget._preflight",
            "linkscope.budget._divergences",
        },
    }
    for name, expected in internal.items():
        assert expected <= graph[name]
        assert graph[name] <= expected | {"linkscope.budget"}
    for path in BUDGET_DIR.rglob("*.py"):
        assert _function_level_budget_imports(path) == []
    seen: set[str] = set()

    def walk(node: str, stack: tuple[str, ...]) -> None:
        assert node not in stack, f"cycle: {' -> '.join((*stack, node))}"
        if node in seen:
            return
        seen.add(node)
        for dep in graph.get(node, ()):
            if dep in graph:
                walk(dep, (*stack, node))

    for name in graph:
        walk(name, ())


def test_preflight_resolves_facade_estimate_report(monkeypatch) -> None:
    seen: list[int] = []
    real = units.estimate_report

    def fake(n_competitors, *args, **kwargs):
        seen.append(n_competitors)
        return real(n_competitors, *args, **kwargs)

    monkeypatch.setattr(units, "estimate_report", fake)
    units.preflight_may_start(400_000, date(2026, 8, 17), 14, 3)
    assert seen == [3]


def test_sensitivity_resolves_facade_preflight_may_start(monkeypatch) -> None:
    seen: list[float] = []
    real = units.preflight_may_start

    def fake(*args, **kwargs):
        seen.append(args[4] if len(args) > 4 else kwargs.get("dept_daily_use"))
        return real(*args, **kwargs)

    monkeypatch.setattr(units, "preflight_may_start", fake)
    units.preflight_sensitivity(
        400_000, date(2026, 8, 17), 14, 3, report_units=2_330
    )
    assert len(seen) == 3


def test_split_keeps_size_targets() -> None:
    units_bytes = (BUDGET_DIR / "units.py").stat().st_size
    total_bytes = sum(path.stat().st_size for path in BUDGET_DIR.rglob("*.py"))
    assert units_bytes <= UNITS_MAX_BYTES
    assert total_bytes <= BUDGET_PY_MAX_BYTES
