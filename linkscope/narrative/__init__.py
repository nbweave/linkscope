# -*- coding: utf-8 -*-
"""Narrative evidence packet, validator, and host-agent handoff protocol."""

from linkscope.narrative.errors import (
    HostResponseMissing,
    NarrativeDeadlineExceeded,
    NarrativeError,
    NarrativeProviderDisabled,
    NarrativeValidationError,
    StaleNarrativeError,
)
from linkscope.narrative.evidence import build_evidence_packet
from linkscope.narrative.protocol import (
    finalize_handoff,
    generate_handoff,
    prepare_handoff,
    remaining_deadline,
)
from linkscope.narrative.providers import (
    DisabledLiveProvider,
    FakeNarrativeProvider,
    HostAgentProvider,
)
from linkscope.narrative.validate import validate_narrative_response

__all__ = [
    "DisabledLiveProvider",
    "FakeNarrativeProvider",
    "HostAgentProvider",
    "HostResponseMissing",
    "NarrativeDeadlineExceeded",
    "NarrativeError",
    "NarrativeProviderDisabled",
    "NarrativeValidationError",
    "StaleNarrativeError",
    "build_evidence_packet",
    "finalize_handoff",
    "generate_handoff",
    "prepare_handoff",
    "remaining_deadline",
    "validate_narrative_response",
]
