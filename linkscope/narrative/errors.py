# -*- coding: utf-8 -*-
"""Narrative protocol errors. Invalid output is never accepted to beat the clock."""

from __future__ import annotations


class NarrativeError(Exception):
    """Base error for the narrative handoff protocol."""


class NarrativeValidationError(NarrativeError):
    """The response failed schema, fact, numeric, or scope checks."""


class NarrativeDeadlineExceeded(NarrativeError):
    """Shared narrative or global deadline reached before a valid response."""


class HostResponseMissing(NarrativeError):
    """Host-agent response.json is absent; no sockets are opened."""


class NarrativeProviderDisabled(NarrativeError):
    """External live narrative provider is disabled in offline mode."""


class StaleNarrativeError(NarrativeError):
    """Handoff identity does not match this run, evidence, prompt, or schema."""
