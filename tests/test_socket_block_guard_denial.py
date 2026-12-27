# -*- coding: utf-8 -*-
"""The offline Ahrefs socket guard's denial is a NetworkGuardDenied and must stay cold-importable.

O1.1  SocketBlockedError subclasses the one linkscope.network_guard.NetworkGuardDenied class.
O1.2  Under block_sockets() a fetch raises the denial instead of recording an outcome.
O1.3  The cold-import precondition admits only impl and linkscope.network_guard, and the guard is active while
      every project module of an order is imported.
O1.4  The cold-import orders and the record-path / alias assertions are kept.

No test opens a socket: the pinned address is 192.0.2.1 (TEST-NET-1), the guard fails before any connect,
and every child interpreter has a timeout.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import tools.content_fetch as cf
from linkscope.network_guard import NetworkGuardDenied
from tests.offline_ahrefs.socket_block import SocketBlockedError, block_sockets
from tools.content_fetch import FetchLimits, Fetcher, run_pilot

ROOT = Path(__file__).resolve().parents[1]
COLD_TEST = ROOT / "tests" / "test_source_cold_imports.py"
GUARD_FILE = ROOT / "tests" / "offline_ahrefs" / "socket_block.py"
PINNED = "192.0.2.1"  # TEST-NET-1 (RFC 5737): never routed
TARGET = "https://client.example/services"
MESSAGE = ("Network access is forbidden in the offline Ahrefs harness. "
           "Inject FakeTransport; do not open sockets.")
_PROXIES = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")
ALLOWED_IMPL = {"linkscope", "linkscope.network_guard"}


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _PROXIES}


def _child(code: str, *args: str, cwd: Path = ROOT, flags: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, *flags, "-c", code, *args], cwd=cwd, env=_env(),
                          capture_output=True, text=True, timeout=60, check=False)


# ---- the cold test's own text, read as data ---------------------------------

def _cold_tree() -> ast.Module:
    return ast.parse(COLD_TEST.read_text(encoding="utf-8"))


def _cold_function(tree: ast.Module) -> ast.FunctionDef:
    found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_fresh_import_orders")]
    assert len(found) == 1
    return found[0]


def _cold_script() -> str:
    """The `script` string the cold test runs, exactly as it is written there."""
    for node in ast.walk(_cold_function(_cold_tree())):
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "script" for t in node.targets)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            return node.value.value
    raise AssertionError("the cold test has no `script` string")


def _cold_orders() -> list[tuple[str, ...]]:
    for deco in _cold_function(_cold_tree()).decorator_list:
        if isinstance(deco, ast.Call) and ast.unparse(deco.func).endswith("parametrize"):
            return [tuple(order) for order in ast.literal_eval(deco.args[1])]
    raise AssertionError("the cold test has no parametrize decorator")


ORDERS = [
    ("linkscope.preflight_evidence", "linkscope.sources.fixture", "linkscope.collect.enrichment", "linkscope.modules.collect"),
    ("linkscope.sources.base", "linkscope.preflight_evidence", "linkscope.modules.collect"),
    ("linkscope.collect._projection", "linkscope.collect.enrichment", "linkscope.sources.fixture", "linkscope.preflight_evidence"),
    ("linkscope.modules.collect", "linkscope.preflight_evidence", "linkscope.sources.fixture"),
]
DONE = "cold-import-contract-complete"


# ---- O1.1 -------------------------------------------------------------------

def test_o11_socket_blocked_error_subclasses_the_one_network_guard_denied() -> None:
    assert issubclass(SocketBlockedError, NetworkGuardDenied)
    assert issubclass(SocketBlockedError, RuntimeError)
    assert NetworkGuardDenied in SocketBlockedError.__mro__
    assert sys.modules["linkscope.network_guard"].NetworkGuardDenied is NetworkGuardDenied


def test_o11_message_is_exact_and_denial_is_catchable_as_the_guard_type() -> None:
    assert str(SocketBlockedError()) == MESSAGE
    with block_sockets():
        with pytest.raises(NetworkGuardDenied) as caught:
            socket.create_connection((PINNED, 9))
    assert type(caught.value) is SocketBlockedError
    assert str(caught.value) == MESSAGE


def test_o11_a_copy_loaded_by_file_path_in_process_still_subclasses_the_one_class() -> None:
    spec = importlib.util.spec_from_file_location("_o11_by_path_copy", GUARD_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.SocketBlockedError is not SocketBlockedError  # a second load is a second class ...
    assert issubclass(module.SocketBlockedError, NetworkGuardDenied)  # ... on the one shared base
    assert NetworkGuardDenied in module.SocketBlockedError.__mro__


def test_o11_cold_by_path_load_subclasses_the_one_impl_network_guard_class() -> None:
    code = r'''
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("_cold_socket_guard", Path("tests/offline_ahrefs/socket_block.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
base = sys.modules["linkscope.network_guard"].NetworkGuardDenied
assert issubclass(guard.SocketBlockedError, base)
assert base in guard.SocketBlockedError.__mro__
assert issubclass(guard.SocketBlockedError, RuntimeError)
assert str(guard.SocketBlockedError()) == sys.argv[1]
import linkscope.network_guard
assert linkscope.network_guard.NetworkGuardDenied is base
print("by-path-ok")
'''
    result = _child(code, MESSAGE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "by-path-ok"


_GUARDED = ("socket", "create_connection", "create_server")


def test_o11_block_sockets_patches_and_restores_exactly_those_three_names() -> None:
    originals = {name: getattr(socket, name) for name in _GUARDED}
    others = {k: v for k, v in vars(socket).items() if k not in _GUARDED}
    with block_sockets():
        inside = {name: getattr(socket, name) for name in _GUARDED}
        assert len({id(v) for v in inside.values()}) == 1  # one failing function for all three
        assert not isinstance(inside["socket"], type)  # it must stay a function, never a class
        assert all(v is not originals[n] for n, v in inside.items())
        assert {k: v for k, v in vars(socket).items() if k not in _GUARDED} == others
        for call, args in ((socket.socket, ()), (socket.create_connection, ((PINNED, 9),)),
                           (socket.create_server, (("127.0.0.1", 0),))):
            with pytest.raises(SocketBlockedError):
                call(*args)
    assert {name: getattr(socket, name) for name in _GUARDED} == originals
    assert all(getattr(socket, name) is originals[name] for name in _GUARDED)
    assert isinstance(socket.socket, type)


def test_o11_block_sockets_restores_after_an_exception() -> None:
    original = socket.create_connection
    with pytest.raises(ZeroDivisionError):
        with block_sockets():
            raise ZeroDivisionError
    assert socket.create_connection is original


# ---- O1.2 -------------------------------------------------------------------

def _fetcher(resolver: Any, log: Path | None = None) -> Fetcher:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=3.0, read_gap_s=1.0,
                         connect_timeout_s=1.0, dns_timeout_s=3.0)
    fetcher = Fetcher(limits, resolver=resolver, address_allowed=lambda address: True)
    fetcher.log_path = log
    return fetcher


def _pinned(_host: str, _port: int) -> list[str]:
    return [PINNED]


def _no_outcome_in(journal: Path) -> None:
    lines = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    recorded = [json.loads(line) for line in lines if "outcome" in json.loads(line)]
    assert recorded == [], f"the guard denial was recorded: {recorded}"


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_o12_a_denied_page_request_escapes_and_records_no_outcome(tmp_path: Path, scheme: str) -> None:
    url = f"{scheme}://donor.test/post"
    fetcher = _fetcher(_pinned, tmp_path / "requests.jsonl")
    fetcher._robots[cf._origin(url)] = "allowed_all"
    with block_sockets():
        with pytest.raises(NetworkGuardDenied) as caught:
            fetcher.fetch_page(url)
    assert type(caught.value) is SocketBlockedError
    assert [r for r in fetcher.requests if "outcome" in r] == []
    _no_outcome_in(tmp_path / "requests.jsonl")


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_o12_a_denied_robots_request_escapes_and_records_no_outcome(tmp_path: Path, scheme: str) -> None:
    fetcher = _fetcher(_pinned, tmp_path / "requests.jsonl")
    with block_sockets():
        with pytest.raises(NetworkGuardDenied) as caught:
            fetcher.fetch_page(f"{scheme}://donor.test/post")
    assert type(caught.value) is SocketBlockedError
    assert fetcher.requests == []
    assert fetcher._robots == {}  # no verdict was cached from the denial
    _no_outcome_in(tmp_path / "requests.jsonl")


def test_o12_a_denied_page_propagates_out_of_run_pilot_without_a_results_row(tmp_path: Path) -> None:
    url = "http://donor.test/post"
    fetcher = _fetcher(_pinned)
    fetcher._robots[cf._origin(url)] = "allowed_all"
    outdir = tmp_path / "out"
    with block_sockets():
        with pytest.raises(NetworkGuardDenied):
            run_pilot([{"id": "g1", "url_from": url, "targets": [TARGET]}], outdir, fetcher)
    assert not (outdir / "results.json").exists()
    _no_outcome_in(outdir / "requests.jsonl")


def test_o12_a_denied_robots_request_propagates_out_of_run_pilot(tmp_path: Path) -> None:
    fetcher = _fetcher(_pinned)
    outdir = tmp_path / "out"
    with block_sockets():
        with pytest.raises(NetworkGuardDenied):
            run_pilot([{"id": "g1", "url_from": "http://donor.test/post", "targets": [TARGET]}], outdir, fetcher)
    assert not (outdir / "results.json").exists()
    _no_outcome_in(outdir / "requests.jsonl")


def test_o12_legitimate_failures_are_still_recorded_with_no_guard(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    def gone(_host: str, _port: int) -> list[str]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    fetcher = _fetcher(gone, tmp_path / "dns.jsonl")
    assert fetcher.fetch_page("http://gone.test/post") == {"outcome": "dns_unresolved", "hops": 0}

    def refuse(*_args: Any, **_kwargs: Any) -> socket.socket:
        raise OSError("unreachable")

    monkeypatch.setattr(cf.socket, "create_connection", refuse)
    url = "http://donor.test/post"
    fetcher = _fetcher(_pinned, tmp_path / "net.jsonl")
    fetcher._robots[cf._origin(url)] = "allowed_all"
    assert fetcher.fetch_page(url) == {"outcome": "network_error", "hops": 0}
    assert fetcher.requests[-1]["outcome"] == "network_error"


def test_o12_a_failure_after_the_guard_exits_is_recorded_again(monkeypatch: pytest.MonkeyPatch) -> None:
    with block_sockets():
        pass

    def refuse(*_args: Any, **_kwargs: Any) -> socket.socket:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(cf.socket, "create_connection", refuse)
    url = "http://donor.test/post"
    fetcher = _fetcher(_pinned)
    fetcher._robots[cf._origin(url)] = "allowed_all"
    assert fetcher.fetch_page(url) == {"outcome": "network_error", "hops": 0}


# ---- O1.3 -------------------------------------------------------------------

def _impl_modules(code_after: str) -> subprocess.CompletedProcess[str]:
    return _child("import sys\n" + code_after + "\nprint(sorted(n for n in sys.modules "
                  "if n == 'linkscope' or n.startswith('linkscope.')))")


def test_o13a_network_guard_has_no_import_statement_at_all() -> None:
    tree = ast.parse((ROOT / "linkscope" / "network_guard.py").read_text(encoding="utf-8"))
    assert [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))] == []
    assert [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "__import__"] == []


def test_o13a_loading_network_guard_alone_adds_only_impl_and_itself() -> None:
    code = r'''
import sys
before = set(sys.modules)
import linkscope.network_guard
print(json_added := sorted(set(sys.modules) - before))
'''
    result = _child(code)
    assert result.returncode == 0, result.stdout + result.stderr
    added = set(ast.literal_eval(result.stdout.strip()))
    assert added == ALLOWED_IMPL, added


def test_o13b_loading_socket_block_by_path_leaves_exactly_impl_and_network_guard() -> None:
    load = r'''
import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("_cold_socket_guard", Path("tests/offline_ahrefs/socket_block.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
'''
    result = _impl_modules(load)
    assert result.returncode == 0, result.stdout + result.stderr
    loaded = set(ast.literal_eval(result.stdout.strip()))
    assert loaded == ALLOWED_IMPL, loaded
    for prefix in ("linkscope.sources", "linkscope.collect", "linkscope.modules", "linkscope.preflight_evidence", "linkscope.pipeline"):
        assert not any(name == prefix or name.startswith(prefix + ".") for name in loaded), loaded


@pytest.fixture(scope="module")
def layout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A temporary copy of the repository's package tree, so a guard variant never touches the real file."""
    root = tmp_path_factory.mktemp("cold_layout")
    shutil.copytree(ROOT / "linkscope", root / "linkscope", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "tests" / "offline_ahrefs", root / "tests" / "offline_ahrefs", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "tests" / "fixtures", root / "tests" / "fixtures", ignore=shutil.ignore_patterns("__pycache__"))
    return root


def _fresh_layout_child(layout: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """Run python in a rewritten copy with no bytecode read or written: a .pyc is keyed by whole-second mtime
    and size, so two same-length rewrites in one second could otherwise load the previous variant."""
    for cache in layout.rglob("__pycache__"):
        shutil.rmtree(cache)
    env = {**_env(), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-B", *argv], cwd=layout, env=env,
                          capture_output=True, text=True, timeout=60, check=False)


def _variant_run(layout: Path, extra_import: str | None, order: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    original = GUARD_FILE.read_text(encoding="utf-8")
    assert "import socket\n" in original
    variant = original if extra_import is None else original.replace(
        "import socket\n", f"import socket\nimport {extra_import}\n", 1)
    (layout / "tests" / "offline_ahrefs" / "socket_block.py").write_text(variant, encoding="utf-8")
    script = _cold_script()  # the cold test's own script, not a reimplementation of its checks
    return _fresh_layout_child(layout, "-c", script, *order)


def test_o13c_the_unchanged_script_passes_in_the_copied_layout(layout: Path) -> None:
    result = _variant_run(layout, None, ORDERS[1])
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == DONE


def test_o13c_the_precondition_admits_a_guard_that_imports_impl_network_guard(layout: Path) -> None:
    result = _variant_run(layout, "linkscope.network_guard", ORDERS[1])
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == DONE


@pytest.mark.parametrize("extra", ["linkscope.sources.base", "linkscope.preflight_evidence", "linkscope.collect.enrichment",
                                   "linkscope.modules.collect", "linkscope.pipeline.historical_import"])
def test_o13c_the_precondition_rejects_a_guard_that_imports_another_impl_module(layout: Path, extra: str) -> None:
    result = _variant_run(layout, extra, ORDERS[1])
    last = [line for line in result.stderr.splitlines() if line.strip()][-1:]
    assert result.returncode != 0, result.stdout
    assert DONE not in result.stdout
    assert last and last[0].startswith("AssertionError"), result.stderr
    assert "ModuleNotFoundError" not in result.stderr and "ImportError" not in result.stderr, result.stderr


_STATE_WRAPPER = r'''
import atexit, json, socket, sys
original = (socket.socket, socket.create_connection)
events = []
class Recorder:
    # find_spec runs for every module that is not yet cached, whichever way it is imported
    # (the "import" audit event is not raised for importlib.import_module).
    def find_spec(self, name, path=None, target=None):
        if name == "linkscope" or name.startswith("linkscope."):
            events.append([name, socket.socket is not original[0] and socket.create_connection is not original[1]])
        return None
sys.meta_path.insert(0, Recorder())
atexit.register(lambda: print("STATE " + json.dumps(events), flush=True))
script = open(sys.argv[1], encoding="utf-8").read()
sys.argv = ["-c", *sys.argv[2:]]
exec(compile(script, "<cold-script>", "exec"), {"__name__": "__main__"})
'''


@pytest.mark.parametrize("order", ORDERS)
def test_o13d_the_guard_is_active_while_every_project_module_of_the_order_is_imported(
        tmp_path: Path, order: tuple[str, ...]) -> None:
    script_file = tmp_path / "cold_script.py"
    script_file.write_text(_cold_script(), encoding="utf-8")
    result = _child(_STATE_WRAPPER, str(script_file), *order)
    assert result.returncode == 0, result.stdout + result.stderr
    assert DONE in result.stdout
    state = [json.loads(line[len("STATE "):]) for line in result.stdout.splitlines() if line.startswith("STATE ")]
    assert len(state) == 1
    seen = {name: [] for name, _active in state[0]}
    for name, active in state[0]:
        seen[name].append(active)
    for module in order:
        assert module in seen, (module, sorted(seen))
    inactive = [name for name, flags in seen.items() if name not in ALLOWED_IMPL and not all(flags)]
    assert inactive == [], f"imported with the socket guard off: {inactive}"
    assert set(seen) - ALLOWED_IMPL, "no project module was observed"


# ---- O1.4 -------------------------------------------------------------------

def test_o14_the_four_parametrized_orders_are_kept() -> None:
    assert _cold_orders() == ORDERS


# Every check the cold script makes today after its precondition, as source lines (compared as ASTs).
_KEPT_ASSERTS = [
    "assert DomainRating is base.DomainRating",
    "assert MetricSource is base.MetricSource",
    'assert DomainRating.__module__ == "linkscope.sources.base"',
    'assert FixtureSource.__module__ == "linkscope.sources.fixture"',
    "assert FacadeResult is CollectResult",
    "assert engine._parse_count_val is enrichment.parse_count_val",
    "assert engine._parse_numeric_age is enrichment.parse_numeric_age",
    'assert enrichment.AuxSession.__module__ == "linkscope.collect.enrichment"',
    'assert source.domain_rating("client.example").domain_rating == 42.0',
    'assert type(manual.domain_rating("client-gaming.example")) is DomainRating',
    'assert engine._normalize_domain_age(0, date(2026, 9, 12))["age_years"] == 0.0',
    "assert engine._parse_count_val(False) is None",
    "assert socket.socket is guard._blocked",
]
_KEPT_STATEMENTS = [
    "from linkscope.sources import DomainRating, FixtureSource, MetricSource",
    "from linkscope.sources import base",
    "from linkscope.collect import engine, enrichment",
    "from linkscope.collect.models import CollectResult",
    "from linkscope.modules.collect import CollectResult as FacadeResult",
    "source = FixtureSource(today=date(2026, 9, 12))",
    "manual = FixtureSource.from_manual_example(today=date(2026, 9, 12))",
    "importlib.import_module(name)",
    'socket.create_connection(("192.0.2.1", 9))',
    "with guard.block_sockets(): pass",
    'print("cold-import-contract-complete")',
]


def _normal(source: str) -> str:
    return ast.unparse(ast.parse(source))


def test_o14_every_record_path_and_alias_assertion_is_still_in_the_script() -> None:
    script = ast.parse(_cold_script())
    present = {ast.unparse(n) for n in ast.walk(script) if isinstance(n, ast.Assert)}
    missing = [line for line in _KEPT_ASSERTS if _normal(line) not in present]
    assert missing == []


def test_o14_the_imports_probe_and_final_print_are_still_in_the_script() -> None:
    script = ast.parse(_cold_script())
    present = {ast.unparse(n) for n in ast.walk(script) if isinstance(n, ast.stmt)}
    missing = [line for line in _KEPT_STATEMENTS[:-2] + _KEPT_STATEMENTS[-1:] if _normal(line) not in present]
    assert missing == []
    assert "guard.SocketBlockedError" in _cold_script()  # the probe still expects the guard's own error
    assert "socket guard not active before project imports" in _cold_script()


def test_o14_the_test_function_still_runs_the_script_per_order_and_checks_its_output() -> None:
    body = ast.unparse(_cold_function(_cold_tree()))
    assert "*order" in body and "timeout=" in body
    assert "result.returncode == 0" in body
    assert "result.stdout.strip() == 'cold-import-contract-complete'" in body
    assert "cwd=ROOT" in body


def test_o14_the_precondition_still_inspects_sys_modules_for_impl_after_the_guard_load() -> None:
    """The check may be narrowed to admit linkscope.network_guard, but not removed or moved after the imports."""
    script = _cold_script()
    load = script.index("exec_module(guard)")
    first_import = script.index("importlib.import_module(name)")
    between = script[load:first_import]
    assert "sys.modules" in between and "assert" in between and "linkscope" in between


# ---- O1.3 hardening: the allowed set may not be widened ------------------------

@pytest.fixture(scope="module")
def stub_layout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A minimal layout in which every extra module is an import-free stub, so a guard variant loads exactly
    the modules it names and nothing else."""
    root = tmp_path_factory.mktemp("stub_layout")
    (root / "tests" / "offline_ahrefs").mkdir(parents=True)
    (root / "linkscope").mkdir(parents=True)
    (root / "linkscope" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy(ROOT / "linkscope" / "network_guard.py", root / "linkscope" / "network_guard.py")
    (root / "linkscope" / "sources").mkdir()
    (root / "linkscope" / "sources" / "__init__.py").write_text("", encoding="utf-8")
    (root / "linkscope" / "sources" / "base.py").write_text("", encoding="utf-8")
    (root / "linkscope" / "_probe_leaf.py").write_text("", encoding="utf-8")
    return root


_STUB_LOAD = r'''
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("_cold_socket_guard", Path("tests/offline_ahrefs/socket_block.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
print(sorted(n for n in sys.modules if n == "linkscope" or n.startswith("linkscope.")))
'''

_STUB_VARIANTS = {
    "package_and_module": (["linkscope.sources.base"], {"linkscope", "linkscope.network_guard", "linkscope.sources", "linkscope.sources.base"}),
    "package_only": (["linkscope.sources"], {"linkscope", "linkscope.network_guard", "linkscope.sources"}),
    "top_level_leaf": (["linkscope._probe_leaf"], {"linkscope", "linkscope.network_guard", "linkscope._probe_leaf"}),
}


@pytest.mark.parametrize("variant", sorted(_STUB_VARIANTS))
def test_o13e_the_precondition_rejects_any_widening_even_by_import_free_stubs(stub_layout: Path,
                                                                              variant: str) -> None:
    extra, expected = _STUB_VARIANTS[variant]
    original = GUARD_FILE.read_text(encoding="utf-8")
    text = original.replace("import socket\n", "import socket\n" + "".join(f"import {m}\n" for m in extra), 1)
    (stub_layout / "tests" / "offline_ahrefs" / "socket_block.py").write_text(text, encoding="utf-8")
    loaded = _fresh_layout_child(stub_layout, "-c", _STUB_LOAD)  # the stubs load exactly the intended modules, no more
    assert loaded.returncode == 0, loaded.stdout + loaded.stderr
    assert set(ast.literal_eval(loaded.stdout.strip())) == expected
    result = _fresh_layout_child(stub_layout, "-c", _cold_script(), *ORDERS[1])
    assert result.returncode != 0 and DONE not in result.stdout
    last = [line for line in result.stderr.splitlines() if line.strip()][-1]
    assert last.startswith("AssertionError"), result.stderr
    assert "sys.modules" in result.stderr  # the traceback names the precondition line, not a later failure


def _precondition_asserts(tree: ast.Module | None = None) -> list[ast.Assert]:
    tree = tree or ast.parse(_cold_script())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Assert) and "sys.modules" in ast.unparse(n.test)]


def test_o13f_the_precondition_compares_against_exactly_impl_and_network_guard() -> None:
    (assertion,) = _precondition_asserts()
    test = assertion.test
    assert isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.LtE)
    (allowed,) = test.comparators
    assert isinstance(allowed, ast.Set)
    assert sorted(ast.literal_eval(ast.unparse(allowed))) == ["linkscope", "linkscope.network_guard"]
    assert len(allowed.elts) == 2
    comp = test.left
    assert isinstance(comp, ast.SetComp) and len(comp.generators) == 1
    generator = comp.generators[0]
    assert ast.unparse(generator.iter) == "sys.modules"
    assert [ast.unparse(c) for c in generator.ifs] == ["name == 'linkscope' or name.startswith('linkscope.')"]
    assert ast.unparse(comp.elt) == "name"


def test_o13f_nothing_else_in_the_script_loosens_the_precondition() -> None:
    script = _cold_script()
    tree = ast.parse(script)
    (assertion,) = _precondition_asserts(tree)
    assert assertion in tree.body  # top level: not inside a try, an if or a function
    assert len([n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and ast.unparse(n) == "sys.modules"]) == 1
    assert [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "linkscope.network_guard"] == [
        "linkscope.network_guard"]  # the allowed set is the only place the script names it
    assert [n for n in ast.walk(tree) if isinstance(n, ast.Try) and assertion in ast.walk(n)] == []
    assert tree.body.index(assertion) > max(
        i for i, n in enumerate(tree.body) if "exec_module(guard)" in ast.unparse(n))
    assert tree.body.index(assertion) < min(
        i for i, n in enumerate(tree.body) if isinstance(n, ast.With))
