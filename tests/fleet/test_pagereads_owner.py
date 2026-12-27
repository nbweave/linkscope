# -*- coding: utf-8 -*-
"""Falsifiers for contract section 2 (C1): the shared page-read owner linkscope/pagereads and its tools aliases.

Written from the contract only (docs/agent-runs/LIVE-DONOR-READS-20261004/contract.md, 2.1-2.5 and 2.7), before the
code exists. Nothing here opens a socket: children are bounded interpreters that run the aliases' CLI paths or import
the pipeline, and the guard case uses an injected resolver that raises. Tests marked CONTROL already pass on the base
and must keep passing; every other test fails until C1 lands. The owner is always loaded through importlib so one
missing module fails its own test, not the whole file at collection.
"""

from __future__ import annotations

import ast
import configparser
import importlib
import json
import os
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied

ROOT = Path(__file__).resolve().parents[2]
PAGEREADS = ROOT / "linkscope" / "pagereads"
CHILD_TIMEOUT_S = 90
PINS = ["html5lib==1.1", "six==1.17.0", "webencodings==0.5.1"]
PIN_VERSIONS = {"html5lib": "1.1", "six": "1.17.0", "webencodings": "0.5.1"}
FORBIDDEN_FOR_LEAF = ("linkscope.pipeline", "linkscope.collect", "linkscope.modules", "linkscope.sources", "linkscope.launch",
                      "linkscope.narrative", "linkscope.reporting", "tools")


def _owner(name: str) -> Any:
    return importlib.import_module(f"linkscope.pagereads.{name}")


def _child_env() -> dict[str, str]:
    """A clean environment: no proxy, no PYTHONPATH, no inherited startup hooks."""
    keep = {k: v for k, v in os.environ.items()
            if k in {"PATH", "HOME", "LANG", "LC_ALL", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}}
    return keep


def _run(args: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, *args], cwd=cwd, env=_child_env() if env is None else env,
                          capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, check=False)


def _py_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.py") if ".venv" not in p.parts and "__pycache__" not in p.parts)


def _imports(tree: ast.AST) -> list[tuple[ast.stmt, str]]:
    """Every import statement with each absolute module name it names (relative imports have level > 0)."""
    found: list[tuple[ast.stmt, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node, node.module))
            found.extend((node, f"{node.module}.{alias.name}") for alias in node.names)
    return found


def _is_under(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


# ---- 2.4 aliases are the owner module objects -------------------------------------------------------------------

def test_content_fetch_alias_is_the_owner_module_object() -> None:
    import tools.content_fetch as alias

    assert alias is _owner("fetch")
    assert sys.modules["tools.content_fetch"] is sys.modules["linkscope.pagereads.fetch"]


def test_content_evidence_alias_is_the_owner_module_object() -> None:
    import tools.content_evidence as alias

    assert alias is _owner("evidence")
    assert sys.modules["tools.content_evidence"] is sys.modules["linkscope.pagereads.evidence"]


def test_a_monkeypatch_through_the_tools_name_is_seen_by_the_owner_evidence_function(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import tools.content_evidence as alias

    owner = _owner("evidence")
    monkeypatch.setattr(alias, "_canonical_host", lambda _subject: None)
    with pytest.raises(ValueError, match="IDNA"):  # extract_dom_provenance's refusal, reached through the patch
        owner.extract_dom_provenance(b"<a href='https://s.example/'>x</a>", "https://d.example/p",
                                     ["https://s.example/"], subject="s.example")


def test_a_monkeypatch_through_the_tools_name_is_seen_by_the_owner_fetch_main(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import tools.content_fetch as alias

    owner = _owner("fetch")
    seen: list[Any] = []
    monkeypatch.setattr(alias, "plan", lambda sample, targets: seen.append((sample, targets)) or {"patched": True})
    (tmp_path / "s.json").write_text("[]", encoding="utf-8")
    (tmp_path / "t.json").write_text("{}", encoding="utf-8")
    assert owner.main(["plan", str(tmp_path / "s.json"), str(tmp_path / "t.json")]) == 0
    assert seen == [([], {})]
    assert json.loads(capsys.readouterr().out) == {"patched": True}


@pytest.mark.parametrize(("tools_name", "owner_name", "private"), [
    ("content_fetch", "fetch", "_origin"),
    ("content_fetch", "fetch", "_system_resolver"),
    ("content_evidence", "evidence", "_parse_isolated"),
    ("content_evidence", "evidence", "_canonical_host"),
    ("content_evidence", "evidence", "_MODULE"),
])
def test_private_names_are_reachable_through_the_alias_and_are_the_owners(tools_name: str, owner_name: str,
                                                                         private: str) -> None:
    alias = importlib.import_module(f"tools.{tools_name}")
    owner = _owner(owner_name)
    assert getattr(alias, private) is getattr(owner, private)


def test_the_public_surface_of_the_aliases_is_the_owners() -> None:
    import tools.content_evidence as ev
    import tools.content_fetch as cf

    for name in ("Fetcher", "FetchLimits", "run_pilot", "BudgetExhausted", "DeadlineReached"):
        assert getattr(cf, name) is getattr(_owner("fetch"), name)
    for name in ("extract_link_evidence", "categorize", "exact_key", "target_safety"):
        assert getattr(ev, name) is getattr(_owner("evidence"), name)


# ---- 2.4 / 2.2 script mode --------------------------------------------------------------------------------------

def test_content_fetch_script_mode_reaches_its_cli_from_a_bare_interpreter(tmp_path: Path) -> None:
    """CONTROL on the base (the script already works); it must keep working once it is an alias."""
    done = _run([str(ROOT / "tools" / "content_fetch.py")], cwd=tmp_path)
    assert done.returncode == 1, done.stderr
    assert "python tools/content_fetch.py plan" in done.stderr
    assert "Error" not in done.stderr.split("Plan only")[0], done.stderr


def test_content_fetch_script_mode_runs_the_owner_not_a_copy(tmp_path: Path) -> None:
    """Under the alias the script is a thin entry: it runs the owner's main (the owner file is what loads)."""
    code = ("import runpy, sys\n"
            f"sys.argv = [{str(ROOT / 'tools' / 'content_fetch.py')!r}]\n"
            "try:\n"
            f"    runpy.run_path({str(ROOT / 'tools' / 'content_fetch.py')!r}, run_name='__main__')\n"
            "except SystemExit as stop:\n"
            "    code = stop.code\n"
            "else:\n"
            "    code = None\n"
            "owner = sys.modules.get('linkscope.pagereads.fetch')\n"
            "print('OWNER', owner is not None, 'CODE', code)\n")
    done = _run(["-c", code], cwd=tmp_path)
    assert "OWNER True CODE 1" in done.stdout, (done.stdout, done.stderr)


def test_content_evidence_script_mode_reaches_its_cli_from_a_bare_interpreter(tmp_path: Path) -> None:
    done = _run([str(ROOT / "tools" / "content_evidence.py")], cwd=tmp_path)
    assert done.returncode == 1, done.stderr
    assert "python tools/content_evidence.py" in done.stderr
    assert "Traceback" not in done.stderr


def test_script_mode_owner_module_is_the_file_under_impl_pagereads(tmp_path: Path) -> None:
    code = ("import runpy, sys\n"
            f"sys.argv = [{str(ROOT / 'tools' / 'content_evidence.py')!r}]\n"
            "try:\n"
            f"    runpy.run_path({str(ROOT / 'tools' / 'content_evidence.py')!r}, run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "print('FILE', sys.modules['linkscope.pagereads.evidence'].__file__)\n")
    done = _run(["-c", code], cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert f"FILE {PAGEREADS / 'evidence.py'}" in done.stdout


def test_the_parser_child_script_path_is_the_owner_file() -> None:
    evidence = _owner("evidence")
    assert Path(evidence._MODULE).resolve() == (PAGEREADS / "evidence.py").resolve()
    assert Path(evidence._MODULE).parent.name == "pagereads"


def test_the_isolated_parser_child_finds_a_subject_link_and_records_provenance() -> None:
    evidence = _owner("evidence")
    document = (b"<html><head><title>t</title></head><body><article><p>See "
                b"<a href='https://subject.example/page'>the subject</a> here.</p></article></body></html>")
    result = evidence.extract_dom_provenance(document, "https://donor.example/post",
                                             ["https://subject.example/page"], subject="subject.example")
    assert result["status"] == "found", result
    assert result["matches"] >= 1
    assert result["dom_provenance"] is not None


def test_the_parser_child_runs_through_the_tools_alias_too() -> None:
    import tools.content_evidence as alias

    document = b"<html><body><div><a href='https://subject.example/x'>x</a></div></body></html>"
    result = alias.extract_dom_provenance(document, "https://donor.example/p", ["https://subject.example/x"],
                                          subject="subject.example")
    assert result["status"] == "found"


def test_the_owner_file_runs_isolated_with_stdlib_only_and_reaches_its_usage(tmp_path: Path) -> None:
    """`python -I <owner file>` (the parser child's interpreter mode) imports nothing outside stdlib/html5lib."""
    assert (PAGEREADS / "evidence.py").is_file()
    done = _run(["-I", str(PAGEREADS / "evidence.py")], cwd=tmp_path)
    assert done.returncode == 1, done.stderr
    assert "Traceback" not in done.stderr
    assert "python tools/content_evidence.py" in done.stderr


# ---- 2.3 SharedRequestBudget ------------------------------------------------------------------------------------

def test_shared_request_budget_cap_holds_across_threads_and_numbers_are_unique() -> None:
    fetch = _owner("fetch")
    cap, workers, tries = 50, 8, 20
    budget = fetch.SharedRequestBudget(cap)
    assert budget.cap == cap and budget.used == 0
    numbers: list[int] = []
    refused: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(workers)

    def work() -> None:
        barrier.wait()
        for _ in range(tries):
            try:
                number = budget.take()
            except fetch.BudgetExhausted:
                with lock:
                    refused.append(1)
            else:
                with lock:
                    numbers.append(number)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert len(numbers) == cap and len(set(numbers)) == cap
    assert sorted(numbers) == list(range(1, cap + 1))
    assert len(refused) == workers * tries - cap
    assert budget.used == cap


def test_shared_request_budget_raises_the_fetch_modules_budget_exhausted_at_the_cap() -> None:
    fetch = _owner("fetch")
    budget = fetch.SharedRequestBudget(2)
    assert (budget.take(), budget.take()) == (1, 2)
    with pytest.raises(fetch.BudgetExhausted):
        budget.take()
    assert budget.used == 2
    assert fetch.BudgetExhausted is importlib.import_module("tools.content_fetch").BudgetExhausted


def test_shared_request_budget_add_adjusts_used_and_numbers_stay_unique() -> None:
    fetch = _owner("fetch")
    budget = fetch.SharedRequestBudget(2)
    assert (budget.take(), budget.take()) == (1, 2)
    budget.add(-1)  # a request never sent is given back
    assert budget.used == 1
    assert budget.take() == 3  # numbers are never reused
    assert budget.used == 2
    with pytest.raises(fetch.BudgetExhausted):
        budget.take()
    budget.add(-2)
    assert budget.used == 0 and budget.cap == 2


def test_shared_request_budget_cap_zero_refuses_at_once() -> None:
    fetch = _owner("fetch")
    with pytest.raises(fetch.BudgetExhausted):
        fetch.SharedRequestBudget(0).take()


# ---- 2.2 decide_encoding ----------------------------------------------------------------------------------------

def test_prescan_bytes_is_1024() -> None:
    assert _owner("evidence").PRESCAN_BYTES == 1024


@pytest.mark.parametrize(("prefix", "transport", "default", "expected"), [
    (b"\xef\xbb\xbf<html><body>x", None, "windows-1252", ("utf-8", "bom", 3)),
    (b"\xef\xbb\xbf<html>", "windows-1251", "windows-1252", ("utf-8", "bom", 3)),
    (b"\xff\xfe<\x00h\x00", None, "utf-8", ("utf-16le", "bom", 2)),
    (b"<html><body>x", "windows-1251", "utf-8", ("windows-1251", "transport", 0)),
    (b"<meta charset='windows-1251'><body>", "windows-1250", "utf-8", ("windows-1250", "transport", 0)),
    (b"<html><head><meta charset='windows-1251'></head>", None, "utf-8", ("windows-1251", "meta", 0)),
    (b"<html><body>plain", None, "utf-8", ("utf-8", "default", 0)),
    (b"<html><body>plain", None, "windows-1252", ("windows-1252", "default", 0)),
    (b"<html><body>plain", "no-such-charset", "windows-1252", ("windows-1252", "default", 0)),
    (b"<html>" + b" " * 1100 + b"<meta charset='windows-1251'>", None, "utf-8", ("utf-8", "default", 0)),
])
def test_decide_encoding_returns_name_source_and_bom_length(prefix: bytes, transport: str | None, default: str,
                                                            expected: tuple[str, str, int]) -> None:
    assert _owner("evidence").decide_encoding(prefix, transport, default) == expected


# ---- 2.1 leaf package -------------------------------------------------------------------------------------------

def test_the_package_exists_with_the_owner_modules() -> None:
    for name in ("__init__.py", "fetch.py", "evidence.py"):
        assert (PAGEREADS / name).is_file(), name


def test_pagereads_init_has_no_imports() -> None:
    init = PAGEREADS / "__init__.py"
    assert init.is_file()
    assert _imports(ast.parse(init.read_text(encoding="utf-8"))) == []
    assert not any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(ast.parse(init.read_text("utf-8"))))


def test_no_pagereads_module_imports_the_pipeline_or_tools_or_other_forbidden_layers() -> None:
    files = _py_files(PAGEREADS)
    assert files, "linkscope/pagereads has no modules"
    offenders = []
    for path in files:
        for node, name in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            if any(_is_under(name, forbidden) for forbidden in FORBIDDEN_FOR_LEAF):
                offenders.append(f"{path.name}:{node.lineno}:{name}")
    assert offenders == []


def test_pagereads_fetch_and_evidence_import_the_owner_and_the_guard_directly() -> None:
    names = {name for _, name in _imports(ast.parse((PAGEREADS / "fetch.py").read_text(encoding="utf-8")))}
    assert "linkscope.pagereads.evidence" in names or "linkscope.pagereads" in names or any(
        isinstance(n, ast.ImportFrom) and n.level > 0 and (n.module or "") == "evidence"
        for n in ast.walk(ast.parse((PAGEREADS / "fetch.py").read_text(encoding="utf-8"))))
    assert "linkscope.network_guard" in names
    source = (PAGEREADS / "fetch.py").read_text(encoding="utf-8")
    assert "ModuleNotFoundError" not in source  # no script-mode fallback inside the owner


def test_importlinter_has_a_leaf_contract_for_pagereads() -> None:
    config = configparser.ConfigParser()
    config.read(ROOT / ".importlinter", encoding="utf-8")
    contracts = [config[s] for s in config.sections() if s.startswith("importlinter:contract:")]
    leaf = []
    for contract in contracts:
        sources = contract.get("source_modules", "").split()
        if "linkscope.pagereads" in sources and contract.get("type") == "forbidden":
            leaf.append(contract)
    assert leaf, "no forbidden contract with source linkscope.pagereads"
    forbidden = set()
    for contract in leaf:
        forbidden |= set(contract.get("forbidden_modules", "").split())
    required = {"linkscope.pipeline", "linkscope.collect", "linkscope.modules", "linkscope.sources", "linkscope.launch", "linkscope.narrative",
                "linkscope.reporting"}
    assert required <= forbidden, sorted(required - forbidden)
    assert "linkscope.network_guard" not in forbidden  # the leaf may import the guard


# ---- 2.5 html5lib confinement -----------------------------------------------------------------------------------

def _production_modules() -> list[Path]:
    paths = [p for p in _py_files(ROOT / "linkscope") if "tests" not in p.relative_to(ROOT).parts]
    return paths + _py_files(ROOT / "tools")


def _function_depth_flags(tree: ast.AST) -> list[tuple[ast.stmt, bool]]:
    """(html5lib import node, inside a function body) for every html5lib import in the tree."""
    out: list[tuple[ast.stmt, bool]] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            if any(_is_under(name, "html5lib") for name in names if name):
                out.append((node, in_function))
        inner = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, False)
    return out


def test_only_the_owner_evidence_module_imports_html5lib_and_only_inside_functions() -> None:
    owner = (PAGEREADS / "evidence.py").resolve()
    outside: list[str] = []
    owner_flags: list[bool] = []
    for path in _production_modules():
        for node, in_function in _function_depth_flags(ast.parse(path.read_text(encoding="utf-8"))):
            if path.resolve() == owner:
                owner_flags.append(in_function)
            else:
                outside.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert outside == []
    assert owner_flags, "linkscope/pagereads/evidence.py imports no html5lib"
    assert all(owner_flags), "a module-level html5lib import in the owner"


def test_no_production_impl_module_imports_tools() -> None:
    """CONTROL on the base."""
    offenders = []
    for path in _py_files(ROOT / "linkscope"):
        if "tests" in path.relative_to(ROOT).parts:
            continue
        for node, name in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            if _is_under(name, "tools"):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_importing_the_pipeline_and_classify_loads_no_html5lib_in_a_clean_child(tmp_path: Path) -> None:
    code = ("import sys\n"
            "import linkscope.pipeline.runner, linkscope.pipeline, linkscope.modules.classify\n"
            "print('LOADED', sorted(m for m in sys.modules if m == 'html5lib' or m.startswith('html5lib.')))\n")
    env = {**_child_env(), "PYTHONPATH": str(ROOT)}
    done = _run(["-c", code], cwd=tmp_path, env=env)
    assert done.returncode == 0, done.stderr
    assert "LOADED []" in done.stdout, done.stdout


def test_importing_the_owner_fetch_module_loads_no_html5lib_in_a_clean_child(tmp_path: Path) -> None:
    code = ("import sys\n"
            "import linkscope.pagereads.fetch, linkscope.pagereads.evidence\n"
            "print('LOADED', sorted(m for m in sys.modules if m == 'html5lib' or m.startswith('html5lib.')))\n")
    env = {**_child_env(), "PYTHONPATH": str(ROOT)}
    done = _run(["-c", code], cwd=tmp_path, env=env)
    assert done.returncode == 0, done.stderr
    assert "LOADED []" in done.stdout, done.stdout


# ---- 2.5 pins ---------------------------------------------------------------------------------------------------

def _pyproject() -> dict[str, Any]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_the_three_pins_are_exact_runtime_dependencies() -> None:
    dependencies = _pyproject()["project"]["dependencies"]
    for pin in PINS:
        assert dependencies.count(pin) == 1, (pin, dependencies)


def test_the_content_evidence_group_keeps_the_same_exact_pins() -> None:
    assert _pyproject()["dependency-groups"]["content-evidence"] == PINS


def test_runtime_and_group_pins_are_identical() -> None:
    data = _pyproject()
    runtime = sorted(d for d in data["project"]["dependencies"] if d.split("==")[0] in PIN_VERSIONS)
    assert runtime == sorted(data["dependency-groups"]["content-evidence"]) == sorted(PINS)


def test_the_lock_holds_the_same_versions_and_the_runtime_requirement() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p for p in lock["package"]}
    for name, version in PIN_VERSIONS.items():
        assert packages[name]["version"] == version
    project = packages["linkscope"]
    assert {d["name"] for d in project["dependencies"]} >= set(PIN_VERSIONS)
    specifiers = {r["name"]: r.get("specifier") for r in project["metadata"]["requires-dist"]}
    for name, version in PIN_VERSIONS.items():
        assert specifiers.get(name) == f"=={version}"
    group = {r["name"]: r.get("specifier") for r in project["metadata"]["requires-dev"]["content-evidence"]}
    assert group == {name: f"=={version}" for name, version in PIN_VERSIONS.items()}


# ---- P0 guard survives the move ---------------------------------------------------------------------------------

def _owner_fetcher(resolver: Any) -> Any:
    fetch = _owner("fetch")
    limits = fetch.FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=3.0, read_gap_s=1.0,
                               connect_timeout_s=1.0, dns_timeout_s=3.0)
    return fetch.Fetcher(limits, resolver=resolver, address_allowed=lambda address: True)


def test_a_guard_denial_from_the_resolver_escapes_the_owner_fetcher(tmp_path: Path) -> None:
    denial = NetworkGuardDenied("Offline test guard blocked socket.getaddrinfo")

    def resolver(_host: str, _port: int) -> list[str]:
        raise denial

    fetcher = _owner_fetcher(resolver)
    fetcher.log_path = tmp_path / "requests.jsonl"
    with pytest.raises(NetworkGuardDenied) as caught:
        fetcher.fetch_page("http://donor.test/post")
    assert caught.value is denial
    assert fetcher.requests == []


def test_a_guard_denial_from_the_resolver_escapes_the_owner_run_pilot(tmp_path: Path) -> None:
    denial = NetworkGuardDenied("Offline test guard blocked socket.getaddrinfo")

    def resolver(_host: str, _port: int) -> list[str]:
        raise denial

    fetch = _owner("fetch")
    with pytest.raises(NetworkGuardDenied) as caught:
        fetch.run_pilot([{"id": "g1", "url_from": "http://donor.test/post", "targets": ["http://client.test/x"]}],
                        tmp_path / "run", _owner_fetcher(resolver))  # fresh outdir: an existing one is refused first
    assert caught.value is denial


def test_the_owner_uses_the_one_guard_exception_class() -> None:
    assert _owner("fetch").NetworkGuardDenied is NetworkGuardDenied


# (2) the owner fetcher stays fetch-only with a stdlib transport (mirrors test_content_fetch_rules.py:68-73).

def test_the_owner_fetcher_has_no_run_command_and_no_third_party_client() -> None:
    source = (PAGEREADS / "fetch.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    names |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
              and node.module}
    assert not names & {"httpx", "requests", "urllib3", "aiohttp"}
    assert '"run"' not in source and "--execute" not in source


# (3) SharedBudgetView, verbatim from known_source_read._BudgetView at f3ec21b.

def test_a_budget_view_counts_its_own_takes_over_the_shared_budget() -> None:
    fetch = _owner("fetch")
    shared = fetch.SharedRequestBudget(5)
    first, second = fetch.SharedBudgetView(shared), fetch.SharedBudgetView(shared)
    assert first.cap == second.cap == 5
    assert (first.take(), second.take(), first.take()) == (1, 2, 3)
    assert (first.used, second.used, shared.used) == (2, 1, 3)


def test_a_budget_view_assignment_applies_the_delta_to_the_shared_budget() -> None:
    fetch = _owner("fetch")
    shared = fetch.SharedRequestBudget(3)
    view, other = fetch.SharedBudgetView(shared), fetch.SharedBudgetView(shared)
    view.take()
    other.take()
    view.used -= 1  # a Fetcher's request that was never sent
    assert (view.used, other.used, shared.used) == (0, 1, 1)
    assert view.take() == 3  # numbers are not reused
    view.used = 3
    assert shared.used == 4 and view.used == 3


def test_a_budget_view_at_the_shared_cap_raises_the_fetch_budget_exhausted() -> None:
    fetch = _owner("fetch")
    shared = fetch.SharedRequestBudget(1)
    view = fetch.SharedBudgetView(shared)
    view.take()
    with pytest.raises(fetch.BudgetExhausted):
        fetch.SharedBudgetView(shared).take()
    assert view.used == 1


def test_the_shared_cap_holds_across_threads_each_with_its_own_view() -> None:
    fetch = _owner("fetch")
    cap, workers, tries = 40, 8, 20
    shared = fetch.SharedRequestBudget(cap)
    numbers: list[int] = []
    counts: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(workers)

    def work() -> None:
        view = fetch.SharedBudgetView(shared)
        barrier.wait()
        for _ in range(tries):
            try:
                number = view.take()
            except fetch.BudgetExhausted:
                break
            with lock:
                numbers.append(number)
        with lock:
            counts.append(view.used)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert sorted(numbers) == list(range(1, cap + 1))
    assert sum(counts) == shared.used == cap


def test_the_shared_budget_used_stays_read_only() -> None:
    fetch = _owner("fetch")
    shared = fetch.SharedRequestBudget(3)
    with pytest.raises(AttributeError):
        shared.used = 1  # type: ignore[misc]
    with pytest.raises(AttributeError):
        shared.used -= 1  # type: ignore[misc]
    assert shared.used == 0
