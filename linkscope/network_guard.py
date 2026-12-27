"""The one exception an offline network guard raises: the guard of tools/offline_tests.py and the saved-route guard
of linkscope/pipeline/historical_import.py.

A guard denial is never a site being unreachable. Code on a fetch path must let NetworkGuardDenied propagate out
unchanged, and never record it as a DNS, HTTP, network or transport outcome. It subclasses RuntimeError, so code and
tests that already expect a guard's RuntimeError keep working. This module imports nothing, so that linkscope/ owns the
class without importing tools/ (tools/network_guard.py re-exports it).
"""


class NetworkGuardDenied(RuntimeError):
    """A network audit event that an offline guard refused."""
