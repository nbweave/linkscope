"""Fresh-interpreter import-order contracts for the collection/source graph.

Each order is imported in a clean subprocess behind the existing socket guard,
so a reordered import cannot quietly warm the graph, move a record class path
or rebind the engine parser aliases.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "order",
    [("linkscope.preflight_evidence", "linkscope.sources.fixture", "linkscope.collect.enrichment", "linkscope.modules.collect"),
     ("linkscope.sources.base", "linkscope.preflight_evidence", "linkscope.modules.collect"),
     ("linkscope.collect._projection", "linkscope.collect.enrichment", "linkscope.sources.fixture", "linkscope.preflight_evidence"),
     ("linkscope.modules.collect", "linkscope.preflight_evidence", "linkscope.sources.fixture")],
)
def test_fresh_import_orders_keep_the_guard_and_public_record_paths(order):
    script = r'''
import importlib
import importlib.util
import socket
import ssl
import sys
from datetime import date
from pathlib import Path

# Load the existing guard by file, not through offline_ahrefs.__init__:
# that package imports the source catalog and would warm the import graph.
# ssl is stdlib-only and must define its socket subclass before the existing
# guard replaces socket.socket with a failing function. No guard is weakened.
path = Path("tests/offline_ahrefs/socket_block.py")
spec = importlib.util.spec_from_file_location("_cold_socket_guard", path)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
# The guard's SocketBlockedError subclasses linkscope.network_guard.NetworkGuardDenied, a module without
# imports; no other project module may be loaded before the guard is active.
assert {name for name in sys.modules if name == "linkscope" or name.startswith("linkscope.")} <= {"linkscope", "linkscope.network_guard"}
with guard.block_sockets():
    try:
        socket.create_connection(("192.0.2.1", 9))
    except guard.SocketBlockedError:
        pass
    else:
        raise AssertionError("socket guard not active before project imports")
    for name in sys.argv[1:]:
        importlib.import_module(name)
    from linkscope.sources import DomainRating, FixtureSource, MetricSource
    from linkscope.sources import base
    from linkscope.collect import engine, enrichment
    from linkscope.collect.models import CollectResult
    from linkscope.modules.collect import CollectResult as FacadeResult
    assert DomainRating is base.DomainRating
    assert MetricSource is base.MetricSource
    assert DomainRating.__module__ == "linkscope.sources.base"
    assert FixtureSource.__module__ == "linkscope.sources.fixture"
    assert FacadeResult is CollectResult
    assert engine._parse_count_val is enrichment.parse_count_val
    assert engine._parse_numeric_age is enrichment.parse_numeric_age
    assert enrichment.AuxSession.__module__ == "linkscope.collect.enrichment"
    source = FixtureSource(today=date(2026, 9, 12))
    assert source.domain_rating("client.example").domain_rating == 42.0
    manual = FixtureSource.from_manual_example(today=date(2026, 9, 12))
    assert type(manual.domain_rating("client-gaming.example")) is DomainRating
    assert engine._normalize_domain_age(0, date(2026, 9, 12))["age_years"] == 0.0
    assert engine._parse_count_val(False) is None
    assert socket.socket is guard._blocked
print("cold-import-contract-complete")
'''
    result = subprocess.run(
        [sys.executable, "-c", script, *order], cwd=ROOT,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "cold-import-contract-complete"
