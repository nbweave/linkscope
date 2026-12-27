"""Alias of linkscope.pagereads.evidence: the bounded link and DOM evidence parser and its isolated worker.

The code lives in linkscope/pagereads/ so that the pipeline can use it without importing tools/. Imported, this module
is the owner module object itself, so attribute access and monkeypatching reach the owner; run as a script it runs
the owner's main() on the same command line.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # run as a script from tools/: the repository root, so impl is importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import linkscope.pagereads.evidence as _owner  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_owner.main())
# Executed by path (runpy.run_path), this file's own namespace carries the owner's names too.
globals().update({name: value for name, value in vars(_owner).items() if not name.startswith("__")})
sys.modules[__name__] = _owner
