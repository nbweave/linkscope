# -*- coding: utf-8 -*-
"""Offline narrative providers. Default path must not open sockets."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from linkscope.narrative.constants import (
    PROMPT_VERSION,
    REQUIRED_BLOCKS,
    RESPONSE_SCHEMA_VERSION,
)
from linkscope.narrative.errors import (
    HostResponseMissing,
    NarrativeError,
    NarrativeProviderDisabled,
    NarrativeValidationError,
)
from linkscope.narrative.evidence import facts_by_id
from linkscope.narrative.io import write_bytes_atomic

# Placeholder Russian templates. Quantities come only from fact clauses.
_FAKE_TEMPLATES: dict[str, str] = {
    # The offer sheet lead owns the donor headline; this block adds the search
    # traffic side and the limits of the sample instead of repeating it.
    "resume": (
        "Ниже сведено сравнение сайта с отобранными конкурентами по переходам "
        "из поиска. {domain} {client_traffic} {avg_traffic} Показатели взяты из "
        "расчёта и описывают положение внутри этой выборки."
    ),
    # Tariff totals and link counts stay in the tariff tables.
    "budget": "{currency}",
    "gap": "{donors_gap} {traffic_gap} {anomalous_count}",
    "risk": "{potential_ratio}",
    "recommendations": (
        "Сверьте рассчитанные варианты между собой и обсудите их с командой клиента. "
        "Решение по тарифу принимается после проверки состава размещений."
    ),
}

_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _listed_ids(template: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for name in _PLACEHOLDER_RE.findall(template):
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


class FakeNarrativeProvider:
    """Offline adapter. Model identity fake-v1. No sockets."""

    model = "fake-v1"

    def __init__(
        self,
        *,
        script_response: dict[str, Any] | None = None,
        refuse: bool = False,
        late: bool = False,
    ) -> None:
        self.script_response = script_response
        self.refuse = refuse
        self.late = late

    def generate(
        self,
        packet: Mapping[str, Any],
        identity: Mapping[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if self.refuse:
            raise NarrativeError("fake provider refused")
        if self.script_response is not None:
            return dict(self.script_response)
        facts = facts_by_id(packet)
        blocks: dict[str, Any] = {}
        for name in REQUIRED_BLOCKS:
            template = _FAKE_TEMPLATES[name]
            fact_ids = _listed_ids(template)
            for fact_id in fact_ids:
                fact = facts.get(fact_id)
                if fact is None or name not in (fact.get("blocks") or []):
                    raise NarrativeError(
                        f"fake template uses {fact_id!r} outside block {name}"
                    )
            blocks[name] = {"text": template, "fact_ids": fact_ids}
        return {
            "schema_version": RESPONSE_SCHEMA_VERSION,
            "prompt_version": PROMPT_VERSION,
            "run_id": identity.get("run_id"),
            "evidence_sha256": identity.get("evidence_sha256"),
            "blocks": blocks,
        }


class HostAgentProvider:
    """Reads handoff/response.json written by a host agent. No sockets."""

    model = "host-agent"

    def generate(
        self,
        packet: Mapping[str, Any],
        identity: Mapping[str, Any],
        *,
        handoff: Path | str | None = None,
        response_path: Path | str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del packet, identity
        if handoff is None:
            raise HostResponseMissing("host-agent handoff directory is missing")
        target = Path(handoff) / "response.json"
        if response_path is not None:
            source = Path(response_path)
            if not source.is_file():
                raise HostResponseMissing(f"host-agent response path is missing: {source}")
            write_bytes_atomic(target, source.read_bytes())
        if not target.is_file():
            raise HostResponseMissing("host-agent response.json is missing")
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise NarrativeValidationError(
                f"host-agent response.json is not valid JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise NarrativeValidationError("host-agent response.json must be an object")
        return payload


class DisabledLiveProvider:
    """Inactive external adapter. No HTTP client and no credential reads."""

    model = "none"

    def generate(
        self,
        packet: Mapping[str, Any],
        identity: Mapping[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del packet, identity
        raise NarrativeProviderDisabled(
            "live narrative provider is disabled in offline mode"
        )
