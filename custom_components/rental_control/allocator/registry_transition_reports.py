# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Pre-validate self-built registry successors and report rejections once."""

from __future__ import annotations

import logging
from typing import Any

from .models import ProtectionLoadResult
from .models import ProtectionLoadState
from .registry_safety_transitions import failed_transition_check
from .registry_safety_transitions import unproven_owner_releases
from .registry_snapshot_owner_transitions import ledger_owner_references

_LOGGER = logging.getLogger(__name__)

#: Allocator attribute holding the rejections already reported at WARNING.
_REPORTED = "_transition_rejections"

TransitionRejection = tuple[str, tuple[str, ...]]


def self_built_transition_rejection(
    allocator: Any,
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
) -> ProtectionLoadResult | None:
    """Reject an invalid successor RC built itself before any storage I/O.

    A successor staged from memory that fails the transition validator is
    an allocator defect, not evidence of damaged storage: the acknowledged
    snapshot on disk stays the authority. Rejecting it here withholds only
    this cycle and lets the next one retry, rather than latching protection
    as unknown until restart. The commit path still validates against the
    actual on-disk predecessor and fails closed on any disagreement.
    """
    check = failed_transition_check(prior_data, target_data)
    reported: set[TransitionRejection] | None = getattr(allocator, _REPORTED, None)
    if check is None:
        if reported:
            _forget_cleared(reported, prior_data)
        return None
    released = 0
    unproven: tuple[str, ...] = ()
    if check == "ledger":
        released, unproven = unproven_owner_releases(prior_data, target_data)
    rejection: TransitionRejection = (check, unproven)
    if reported is None:
        reported = set()
        setattr(allocator, _REPORTED, reported)
    log = _LOGGER.debug if rejection in reported else _LOGGER.warning
    reported.add(rejection)
    log(
        "Withheld a registry update that failed its %s safety check "
        "(%d released owner(s), %d unproven: %s); the stored registry is "
        "unchanged and the update is retried next refresh. If this repeats, "
        "download the integration diagnostics and report it",
        check,
        released,
        len(unproven),
        ", ".join(unproven) or "none",
    )
    return ProtectionLoadResult(
        ProtectionLoadState.UNAVAILABLE,
        failure_code="snapshot_transition_invalid",
    )


def _forget_cleared(
    reported: set[TransitionRejection], prior_data: dict[str, Any]
) -> None:
    """Drop reported rejections whose unproven owners are gone or resolved."""
    try:
        current = {reference[:8] for reference in ledger_owner_references(prior_data)}
    except ValueError:
        return
    for rejection in list(reported):
        _check, unproven = rejection
        if not unproven or not current.intersection(unproven):
            reported.discard(rejection)
