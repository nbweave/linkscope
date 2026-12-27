"""Re-export of linkscope.network_guard.NetworkGuardDenied for tools/: one class object for every guard and fetch path.

The class lives in linkscope/ so that the saved-route guard (linkscope/pipeline/historical_import.py) can raise it without
linkscope/ ever importing tools/.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # imported from a tools/ script: the repository root, so impl is importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from linkscope.network_guard import NetworkGuardDenied  # noqa: E402

__all__ = ["NetworkGuardDenied"]
