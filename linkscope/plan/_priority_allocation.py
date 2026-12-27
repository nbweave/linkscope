"""Repair feasible priority coverage using same-type eligible relocations."""

from __future__ import annotations

from collections import Counter, deque
from typing import Collection, MutableMapping, Sequence

Allocation = MutableMapping[tuple[str, str], int]
Transfer = tuple[str, str, str]


def _restore_priority_coverage(
    assigned: Allocation,
    targets: Sequence[str],
    *,
    required: Collection[str],
    article_eligible: Collection[str],
    homepage: str | None,
) -> None:
    """Relocate occupied flexible priorities only when a complete path exists.

    A constrained priority may need a non-article unit held by a flexible page.
    Replacing that page's unit first can free the needed type while preserving
    each required page's last placement, the homepage article and type totals.
    An unsuccessful search leaves the existing allocation untouched.
    """
    for target in targets:
        if any(url == target and quantity > 0 for (_kind, url), quantity in assigned.items()):
            continue
        transfers = _augmenting_path(assigned, target, required, article_eligible, homepage)
        for kind, source, destination in reversed(transfers):
            assigned[(kind, source)] -= 1
            key = (kind, destination)
            assigned[key] = assigned.get(key, 0) + 1


def _augmenting_path(
    assigned: Allocation,
    target: str,
    required: Collection[str],
    article_eligible: Collection[str],
    homepage: str | None,
) -> tuple[Transfer, ...]:
    counts: Counter[str] = Counter()
    for (_kind, url), quantity in assigned.items():
        counts[url] += quantity
    resources = sorted(assigned.items(), key=lambda item: item[1], reverse=True)
    pending = deque([(target, ())])
    visited = {target}
    while pending:
        destination, path = pending.popleft()
        for (kind, source), quantity in resources:
            if not _can_relocate(kind, source, quantity, destination, article_eligible, homepage):
                continue
            if source in visited:
                continue
            next_path = (*path, (kind, source, destination))
            if source not in required or counts[source] > 1:
                return next_path
            visited.add(source)
            pending.append((source, next_path))
    return ()


def _can_relocate(
    kind: str,
    source: str,
    quantity: int,
    destination: str,
    article_eligible: Collection[str],
    homepage: str | None,
) -> bool:
    if quantity <= 0 or source == destination:
        return False
    if kind != "articles":
        return True
    return destination in article_eligible and not (source == homepage and quantity == 1)
