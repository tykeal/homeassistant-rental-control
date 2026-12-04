# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Publish lockless codes while the protected registry is not verified.

The protected registry gate keeps physical lock slots safe: while its
history cannot be verified, no entry may change what a lock holds. A
lockless entry programs no lock, so withholding its codes protects
nothing, and an installation whose storage can never be verified (for
example a mount that does not keep private file modes) would otherwise
publish no code at all, without a word (#1005).

Such a cycle is resolved against a throwaway copy of the allocator and
never committed, so the registry and its safety state are unchanged.
Only a registry that was never verified is bypassed: one that failed a
verification (protective unknown) may have diverged, and stays closed.
It still obeys the lost-registry recovery rules: while any lock-backed
entry has not read its lock, the codes there are unknown, so lockless
codes stay withheld as before.
"""

from __future__ import annotations

from dataclasses import replace
import logging
from typing import TYPE_CHECKING

from . import entry_info
from . import protection_gate
from . import recovery
from .models import CycleRequest
from .models import CycleResult
from .models import ReleaseReport
from .registry_mutation import clone_allocator
from .registry_mutation import lockless_preflight

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)
_PUBLISHED = "published"
_UNVERIFIED = "unverified"
_WITHHELD = "withheld"


def _protection_state(allocator: DoorCodeAllocator) -> tuple[str, str]:
    """Return the protected store's state and last failure code for logs."""
    store = protection_gate._protected_store(allocator)
    state = getattr(getattr(store, "authorization_state", None), "value", None)
    last = getattr(store, "last_result", None)
    failure = getattr(last, "failure_code", None)
    return (
        state if isinstance(state, str) else "unavailable",
        failure if isinstance(failure, str) else "none",
    )


def _reports(allocator: DoorCodeAllocator) -> dict[str, str]:
    """Return the allocator's per-entry report state, creating it if absent."""
    reports = getattr(allocator, "_unverified_lockless_reports", None)
    if not isinstance(reports, dict):
        reports = {}
        allocator._unverified_lockless_reports = reports
    return reports


def _warn_once(allocator: DoorCodeAllocator, entry_id: str, outcome: str) -> None:
    """Log one WARNING per entry and outcome while the registry is unverified."""
    reported = _reports(allocator)
    if reported.get(entry_id) == outcome:
        _LOGGER.debug("Unverified-registry lockless %s already reported", outcome)
        return
    reported[entry_id] = outcome
    state, failure = _protection_state(allocator)
    name = entry_info.entry_name(allocator.hass, entry_id)
    if outcome == _PUBLISHED:
        _LOGGER.warning(
            "The shared door code registry could not be verified (state %s, "
            "failure %s). %s (entry_id %s) has no lock, so its codes are "
            "still published, but they are not saved to the registry until "
            "it can be verified. Lock-backed entries stay blocked.",
            state,
            failure,
            name,
            entry_id,
        )
        return
    _LOGGER.warning(
        "The shared door code registry could not be verified (state %s, "
        "failure %s), so codes for %s (entry_id %s) are withheld: an entry "
        "with a lock has not read it, and a new code could match one "
        "programmed there.",
        state,
        failure,
        name,
        entry_id,
    )


def clear_report(allocator: DoorCodeAllocator, entry_id: str) -> None:
    """Forget an entry's report once its cycle runs against a verified registry."""
    _reports(allocator).pop(entry_id, None)


async def async_resolve_unverified_lockless_cycle(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> CycleResult:
    """Resolve a lockless cycle without committing to the unverified registry."""
    from .issuance import _request_matches_observation
    from .issuance import _resolve_cycle_unlocked

    entry_id = request.observation.entry_id
    if (
        _protection_state(allocator)[0] != _UNVERIFIED
        or request.observation.lockname is not None
        or not _request_matches_observation(request)
        or lockless_preflight(allocator, entry_id) is not None
    ):
        return protection_gate.protective_unknown_cycle_result(request)
    # A deliberate re-issue must not be consumed by a code that is never
    # saved, so it waits for the registry exactly as before.
    reissues = protection_gate.protective_unknown_cycle_result(request).reissues
    async with allocator._lock:
        if not recovery.rebuilt_registry_trusted(allocator):
            _warn_once(allocator, entry_id, _WITHHELD)
            # The warning above already says why; the generic notice is spared.
            return replace(
                protection_gate.protective_unknown_cycle_result(request),
                blocked_reason=None,
            )
        staged = clone_allocator(allocator)
        result = _resolve_cycle_unlocked(
            staged, replace(request, forced_reissues=()), persist=False
        )
    _warn_once(allocator, entry_id, _PUBLISHED)
    return replace(
        result,
        adopted={},
        released=ReleaseReport(),
        reissues=tuple(reissues),
    )


__all__ = ["async_resolve_unverified_lockless_cycle", "clear_report"]
