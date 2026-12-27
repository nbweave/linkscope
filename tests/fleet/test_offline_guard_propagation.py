# -*- coding: utf-8 -*-
"""The offline guards' denial must escape the fetch and capture paths, never become an outcome.

tools/offline_tests.py and linkscope/pipeline/historical_import.py each install an audit hook that
raises NetworkGuardDenied (owned by linkscope/network_guard.py) on every network event. The fetcher
and the capture session record ordinary failures (DNS, connect, network) as outcomes, so a guard
denial caught the same way would turn an accidental live fetch into a passing "unreachable site".

Guard cases run in a child interpreter that installs the hook before it imports or builds
anything, so they hold with or without the gate's wrapper; the hook denies before any syscall,
and every pinned address is the documentation address 192.0.2.1 (TEST-NET-1), so even a broken
guard opens no real connection. Legitimate failures run in-process with injected resolvers and a
patched connect, and touch no socket at all.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

import tools.content_fetch as cf
import tools.offline_tests as offline_tests
from linkscope.network_guard import NetworkGuardDenied
from tools.content_fetch import FetchLimits, Fetcher, run_pilot

ROOT = Path(__file__).resolve().parents[2]
TARGET = "https://client.example/services"
PINNED = "192.0.2.1"  # TEST-NET-1 (RFC 5737): never routed, so a guard failure cannot reach a real host
_PROXIES = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")

# The hooks go in first; only then is the fetcher imported, built and asked to fetch.
_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
import atexit
import json

cfg = json.loads(sys.argv[2])
if cfg["guard"] == "linkscope":
    from linkscope.pipeline.historical_import import _deny_network
else:
    from tools.offline_tests import _deny_network
NETWORK = {"socket.bind", "socket.connect", "socket.getaddrinfo", "socket.gethostbyaddr", "socket.gethostbyname",
           "socket.getnameinfo", "socket.sendmsg", "socket.sendto"}
seen = []
def _record(event, args):
    if event in NETWORK:
        seen.append([event, [a if isinstance(a, (str, int)) else repr(a) for a in args]])
# The recorder goes first so the denied event is recorded too; it is printed even on a crash.
sys.addaudithook(_record)
sys.addaudithook(_deny_network)
atexit.register(lambda: print("AUDIT " + json.dumps(seen), flush=True))

from pathlib import Path
from tools.content_fetch import FetchLimits, Fetcher, _origin, run_pilot

limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=3.0, read_gap_s=1.0,
                     connect_timeout_s=1.0, dns_timeout_s=3.0)
if cfg["resolver"] == "pinned":
    fetcher = Fetcher(limits, resolver=lambda host, port: [cfg["address"]], address_allowed=lambda address: True)
else:
    fetcher = Fetcher(limits)
if cfg.get("seed_robots"):
    fetcher._robots[_origin(cfg["url"])] = "allowed_all"
if cfg["mode"] == "fetch_page":
    fetcher.log_path = Path(cfg["log"])
    result = fetcher.fetch_page(cfg["url"])
else:
    result = run_pilot([{"id": "g1", "url_from": cfg["url"], "targets": [cfg["target"]]}], Path(cfg["outdir"]),
                       fetcher)
print("OUTCOME " + json.dumps(result, default=str))
"""


def _run_child(cfg: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    # -I ignores PYTHONPATH (and every PYTHON* variable): the child puts ROOT on sys.path itself.
    env = {k: v for k, v in os.environ.items() if k not in _PROXIES}
    return subprocess.run([sys.executable, "-I", "-c", _CHILD, str(ROOT), json.dumps({"guard": "tools", **cfg})],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)


def _assert_guard_escaped(child: subprocess.CompletedProcess[str], *events: str) -> None:
    assert "OUTCOME" not in child.stdout, f"the guard denial became an outcome: {child.stdout.strip()}"
    assert child.returncode != 0, child.stdout + child.stderr
    last = [line for line in child.stderr.splitlines() if line.strip()][-1]
    named = "|".join(map(re.escape, events))
    assert re.search(rf"NetworkGuardDenied: Offline test guard blocked (?:{named})$", last), child.stderr


def _assert_connect_path_used_the_pin(child: subprocess.CompletedProcess[str]) -> None:
    """The denial on the connect path is either the pinned literal's getaddrinfo (CPython's
    create_connection resolves even a literal) or the connect itself; neither ever names the host."""
    audit = [json.loads(line[len("AUDIT "):]) for line in child.stdout.splitlines() if line.startswith("AUDIT ")]
    assert len(audit) == 1 and audit[0], child.stdout + child.stderr
    events = audit[0]
    assert events[-1][0] in ("socket.getaddrinfo", "socket.connect"), events
    for event, args in events:
        assert "guard-probe" not in json.dumps(args), events
        if event == "socket.getaddrinfo":
            assert args[0] == PINNED, events
        if event == "socket.connect":
            assert PINNED in str(args[1]), events


def _assert_no_recorded_outcome(journal: Path) -> None:
    lines = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    recorded = [json.loads(line) for line in lines if "outcome" in json.loads(line)]
    assert recorded == [], f"the guard denial was recorded: {recorded}"


# ---- guard: the denial escapes fetch_page, run_pilot and the capture route ----

def test_guard_denied_dns_in_the_resolver_thread_escapes_fetch_page(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    child = _run_child({"mode": "fetch_page", "resolver": "system", "url": "http://guard-probe.invalid/page",
                        "log": str(log)})
    _assert_guard_escaped(child, "socket.getaddrinfo")
    _assert_no_recorded_outcome(log)


def test_guard_denied_connect_on_the_page_request_escapes_fetch_page(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    child = _run_child({"mode": "fetch_page", "resolver": "pinned", "address": PINNED, "seed_robots": True,
                        "url": "http://guard-probe.invalid/page", "log": str(log)})
    _assert_guard_escaped(child, "socket.getaddrinfo", "socket.connect")
    _assert_connect_path_used_the_pin(child)
    _assert_no_recorded_outcome(log)


def test_guard_denied_connect_on_the_robots_request_escapes_fetch_page(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    child = _run_child({"mode": "fetch_page", "resolver": "pinned", "address": PINNED,
                        "url": "https://guard-probe.invalid/page", "log": str(log)})
    _assert_guard_escaped(child, "socket.getaddrinfo", "socket.connect")
    _assert_connect_path_used_the_pin(child)
    _assert_no_recorded_outcome(log)


def test_guard_denied_page_escapes_run_pilot(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    child = _run_child({"mode": "run_pilot", "resolver": "pinned", "address": PINNED, "seed_robots": True,
                        "url": "http://guard-probe.invalid/page", "target": TARGET, "outdir": str(outdir)})
    _assert_guard_escaped(child, "socket.getaddrinfo", "socket.connect")
    _assert_connect_path_used_the_pin(child)
    _assert_no_recorded_outcome(outdir / "requests.jsonl")


def test_impl_guard_denied_dns_escapes_fetch_page(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    child = _run_child({"guard": "linkscope", "mode": "fetch_page", "resolver": "system",
                        "url": "http://guard-probe.invalid/page", "log": str(log)})
    _assert_guard_escaped(child, "socket.getaddrinfo")
    _assert_no_recorded_outcome(log)


def _fetcher(resolver: Any) -> Fetcher:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=3.0, read_gap_s=1.0,
                         connect_timeout_s=1.0, dns_timeout_s=3.0)
    return Fetcher(limits, resolver=resolver, address_allowed=lambda _address: True)


@pytest.mark.parametrize(("error", "dns_error"), [
    (socket.gaierror(socket.EAI_NONAME, "Name or service not known"), f"gai:{socket.EAI_NONAME}"),
    (socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"), f"gai:{socket.EAI_AGAIN}"),
    (OSError("resolver down"), "OSError"),
    (ConnectionRefusedError("resolver refused"), "ConnectionRefusedError"),
    (ValueError("bad answer"), "ValueError"),
    (RuntimeError("an ordinary resolver bug"), "RuntimeError"),
])
def test_a_failing_resolver_is_still_dns_unresolved(tmp_path: Path, error: BaseException, dns_error: str) -> None:
    def resolver(_host: str, _port: int) -> list[str]:
        raise error

    fetcher = _fetcher(resolver)
    fetcher.log_path = tmp_path / "requests.jsonl"
    assert fetcher.fetch_page("http://gone.test/post") == {"outcome": "dns_unresolved", "hops": 0}
    assert fetcher.budget.used == 0
    line = json.loads(fetcher.log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert line["outcome"] == "dns_unresolved" and line["dns_error"] == dns_error and line["kind"] == "robots"


@pytest.mark.parametrize(("error", "outcome", "error_type"), [
    (ConnectionRefusedError("refused"), "network_error", None),
    (OSError("unreachable"), "network_error", None),
    (TimeoutError("connect timed out"), "timeout", None),
    (RuntimeError("an ordinary connect bug"), "client_error", "RuntimeError"),
    (ValueError("an ordinary connect bug"), "client_error", "ValueError"),
])
def test_a_failing_connect_keeps_its_outcome(monkeypatch: pytest.MonkeyPatch, error: BaseException, outcome: str,
                                             error_type: str | None) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> socket.socket:
        raise error

    monkeypatch.setattr(cf.socket, "create_connection", refuse)
    url = "http://donor.test/post"
    fetcher = _fetcher(lambda _host, _port: [PINNED])
    fetcher._robots[cf._origin(url)] = "allowed_all"
    assert fetcher.fetch_page(url) == {"outcome": outcome, "hops": 0}
    assert fetcher.requests[-1]["outcome"] == outcome
    assert fetcher.requests[-1].get("error_type") == error_type


def test_a_failing_robots_connect_is_still_robots_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> socket.socket:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(cf.socket, "create_connection", refuse)
    fetcher = _fetcher(lambda _host, _port: [PINNED])
    assert fetcher.fetch_page("http://donor.test/post") == {"outcome": "robots_unreachable", "hops": 0}
    assert [r["outcome"] for r in fetcher.requests] == ["network_error"]


def test_an_ordinary_page_failure_is_still_an_error_row_in_run_pilot(monkeypatch: pytest.MonkeyPatch,
                                                                     tmp_path: Path) -> None:
    def broken(_self: Fetcher, _url: str) -> dict[str, Any]:
        raise RuntimeError("an ordinary page bug")

    monkeypatch.setattr(Fetcher, "fetch_page", broken)
    summary = run_pilot([{"id": "p1", "url_from": "http://donor.test/post", "targets": [TARGET]}],
                        tmp_path / "out", _fetcher(lambda _host, _port: [PINNED]))
    assert summary["outcomes"] == {"error": 1}
    rows = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))["pages"]
    assert rows == [{"id": "p1", "outcome": "error", "error_type": "RuntimeError"}]


# ---- the guard's own type -----------------------------------------------------

def test_network_guard_denied_is_a_runtime_error() -> None:
    denied = importlib.import_module("tools.network_guard").NetworkGuardDenied
    assert issubclass(denied, RuntimeError)
    assert denied is not RuntimeError


@pytest.mark.parametrize("event", ["socket.getaddrinfo", "socket.connect", "socket.sendto"])
def test_the_offline_guard_raises_network_guard_denied_with_the_same_message(event: str) -> None:
    denied = importlib.import_module("tools.network_guard").NetworkGuardDenied
    with pytest.raises(denied) as caught:
        offline_tests._deny_network(event, ())
    assert type(caught.value) is denied
    assert str(caught.value) == f"Offline test guard blocked {event}"


def test_impl_network_guard_owns_the_class_and_tools_reexports_it() -> None:
    owner = importlib.import_module("linkscope.network_guard").NetworkGuardDenied
    assert importlib.import_module("tools.network_guard").NetworkGuardDenied is owner
    assert issubclass(owner, RuntimeError) and owner is not RuntimeError


def test_impl_network_guard_imports_nothing() -> None:
    tree = ast.parse((ROOT / "linkscope" / "network_guard.py").read_text(encoding="utf-8"))
    imports = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
               and not (isinstance(node, ast.ImportFrom) and node.module == "__future__")]
    assert imports == []
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == "__import__"]
    assert calls == []


@pytest.mark.parametrize("event", ["socket.getaddrinfo", "socket.connect", "socket.sendto"])
def test_the_impl_guard_raises_network_guard_denied_with_the_same_message(event: str) -> None:
    denied = importlib.import_module("linkscope.network_guard").NetworkGuardDenied
    historical_import = importlib.import_module("linkscope.pipeline.historical_import")
    with pytest.raises(denied) as caught:
        historical_import._deny_network(event, ())
    assert type(caught.value) is denied
    assert str(caught.value) == f"Offline test guard blocked {event}"
    assert historical_import._deny_network("open", ("x", "r", 0)) is None


def test_the_offline_guard_still_ignores_other_events() -> None:
    assert offline_tests._deny_network("open", ("x", "r", 0)) is None




class _AliveThread:
    """Runs the target synchronously in start(), yet reports itself alive after the join."""

    def __init__(self, target: Any = None, daemon: bool = False, **_kwargs: Any) -> None:
        self.target = target

    def start(self) -> None:
        self.target()

    def join(self, _timeout: float | None = None) -> None:
        pass

    def is_alive(self) -> bool:
        return True


class _StuckThread(_AliveThread):
    """A resolver that never answers: the target is not run, and the thread is alive after the join."""

    def start(self) -> None:
        pass


def _patch_threading(monkeypatch: pytest.MonkeyPatch, thread: type) -> None:
    # only content_fetch's view of threading changes; the process-wide module is left alone
    monkeypatch.setattr(cf, "threading", types.SimpleNamespace(Thread=thread, Event=threading.Event,
                                                              Timer=threading.Timer))


def test_a_stored_denial_is_raised_though_the_resolver_thread_is_still_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    denial = NetworkGuardDenied("Offline test guard blocked socket.getaddrinfo")

    def resolver(_host: str, _port: int) -> list[str]:
        raise denial

    _patch_threading(monkeypatch, _AliveThread)
    with pytest.raises(NetworkGuardDenied) as caught:
        _fetcher(resolver)._resolve("donor.test", 80)
    assert caught.value is denial


def test_a_stored_denial_alive_at_the_join_is_never_a_dns_timeout_outcome(monkeypatch: pytest.MonkeyPatch,
                                                                           tmp_path: Path) -> None:
    denial = NetworkGuardDenied("Offline test guard blocked socket.getaddrinfo")

    def resolver(_host: str, _port: int) -> list[str]:
        raise denial

    _patch_threading(monkeypatch, _AliveThread)
    fetcher = _fetcher(resolver)
    fetcher.log_path = tmp_path / "requests.jsonl"
    with pytest.raises(NetworkGuardDenied) as caught:
        fetcher.fetch_page("http://donor.test/post")
    assert caught.value is denial
    assert fetcher.requests == []
    _assert_no_recorded_outcome(fetcher.log_path)


def test_a_resolver_that_never_answers_is_still_a_dns_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_threading(monkeypatch, _StuckThread)
    answer, info = _fetcher(lambda _host, _port: [PINNED])._resolve("donor.test", 80)
    assert answer is None and info["dns_error"] == "timeout"


# ---- C11: the tools/ scripts import when run as scripts, and share the one class ----------------------

_SCRIPT_DRIVER = r"""
import importlib.util
import json
import runpy
import sys

root, tools_dir = sys.argv[1], sys.argv[2]
sys.path.insert(0, tools_dir)  # what running a script in tools/ does; the repository root is not on the path
before = importlib.util.find_spec("tools") is None
import content_fetch
import offline_tests

scripts = {name: runpy.run_path(tools_dir + "/" + name + ".py", run_name="script_probe")
           for name in ("content_fetch", "offline_tests")}
sys.path.append(root)
from linkscope.network_guard import NetworkGuardDenied as Owner

raised = {}
for name, module in (("content_fetch", content_fetch), ("offline_tests", offline_tests)):
    raised[name] = module.NetworkGuardDenied is Owner
for name, namespace in scripts.items():
    raised["script_" + name] = namespace["NetworkGuardDenied"] is Owner
try:
    offline_tests._deny_network("socket.connect", ())
except BaseException as error:
    raised["guard_raises_owner"] = type(error) is Owner
print("RESULT " + json.dumps({"tools_importable_before": not before, **raised}))
"""


# -I would also drop the script's own directory from sys.path, which is what a script run puts first; -E -s keep
# every PYTHON* variable and the user site out, and cwd is a scratch directory.
_SCRIPT_FLAGS = ("-E", "-s")


def test_the_tools_scripts_import_as_scripts_and_share_the_one_denial_class(tmp_path: Path) -> None:
    child = subprocess.run([sys.executable, "-I", "-c", _SCRIPT_DRIVER, str(ROOT), str(ROOT / "tools")],
                           cwd=tmp_path, env={}, capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout.split("RESULT ", 1)[1])
    assert result == {"tools_importable_before": False, "content_fetch": True, "offline_tests": True,
                      "script_content_fetch": True, "script_offline_tests": True, "guard_raises_owner": True}


def test_content_fetch_run_as_a_script_reaches_its_cli(tmp_path: Path) -> None:
    child = subprocess.run([sys.executable, *_SCRIPT_FLAGS, str(ROOT / "tools" / "content_fetch.py")], cwd=tmp_path, env={},
                           capture_output=True, text=True, timeout=60)
    assert "Error" not in child.stderr and "Traceback" not in child.stderr, child.stderr
    assert child.returncode == 1 and "Plan only" in child.stderr  # no arguments: its usage text, exit 1
    assert child.stdout == ""


def test_offline_tests_run_as_a_script_reaches_pytest(tmp_path: Path) -> None:
    child = subprocess.run([sys.executable, *_SCRIPT_FLAGS, str(ROOT / "tools" / "offline_tests.py"), "--version"],
                           cwd=tmp_path, env={}, capture_output=True, text=True, timeout=60)
    assert "Traceback" not in child.stderr, child.stderr
    assert child.returncode == 0 and "pytest" in child.stdout + child.stderr


# ---- C8: a denial raised while _captured reads the page, after goto and the settle wait returned ----------
# replay() registers its own route, which answers from memory and never uses the transport or the capture
# session's route, so a guard denial cannot arise in the replay step: no replay test applies.
