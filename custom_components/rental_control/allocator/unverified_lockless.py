# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Publish lockless codes while the protected registry is not verified.

The protected registry gate keeps physical lock slots safe: while its
history cannot be verified, no entry may change what a lock holds. A
lockless entry programs no lock, so withholding its codes protects
nothing, and an installation whose storage can never be verified (for
example a mount that does not keep private file modes) would otherwise
publish no code at all, without a word (#1005).

Such cycles are resolved against a session copy of the allocator that
is shared by every lockless entry and never committed, so codes stay
unique and stable for as long as Home Assistant runs while the registry
and its safety latch are left unchanged. This applies whatever keeps
the registry from being ready (never verified, failed verification or a
missing store): nothing is saved, so no lockless code can later
conflict with a lock-backed entry's records. The lost-registry recovery
rules still apply: while any lock-backed entry has not read its lock,
the codes there are unknown, so lockless codes stay withheld as before.
"""

from __future__ import annotations

from dataclasses import replace
import logging
from typing import TYPE_CHECKING
from typing import Any

from . import entry_info
from . import protection_gate
from . import recovery
from .issuance_observation import request_matches_observation
from .models import CycleRequest
from .models import CycleResult
from .models import ReleaseReport
from .registry_mutation import clone_allocator
from .registry_mutation import lockless_preflight

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)
_PUBLISHED = "published"
_READY = "ready"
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


def _session(allocator: DoorCodeAllocator) -> Any:
    """Return the uncommitted allocator shared by lockless entries."""
    session = getattr(allocator, "_unverified_session", None)
    if session is None:
        session = clone_allocator(allocator)
        allocator._unverified_session = session
    return session


def _warn_once(
    allocator: DoorCodeAllocator, entry_id: str, outcome: str, detail: str = ""
) -> None:
    """Log one WARNING per entry and outcome while the registry is unverified."""
    reported = _reports(allocator)
    key = f"{outcome}:{detail}"
    if reported.get(entry_id) == key:
        _LOGGER.debug("Unverified-registry lockless %s already reported", outcome)
        return
    reported[entry_id] = key
    state, failure = _protection_state(allocator)
    name = entry_info.entry_name(allocator.hass, entry_id)
    if outcome == _PUBLISHED and not detail:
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
    if outcome == _PUBLISHED:
        _LOGGER.warning(
            "The shared door code registry could not be verified (state %s, "
            "failure %s). %s (entry_id %s) has no lock and publishes its "
            "other codes, but withholds some whose earlier code cannot be "
            "recovered without the registry (%s).",
            state,
            failure,
            name,
            entry_id,
            detail,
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


def clear_unverified_state(allocator: DoorCodeAllocator, entry_id: str) -> None:
    """Forget unverified-registry state once a cycle runs against a ready one."""
    _reports(allocator).pop(entry_id, None)
    if getattr(allocator, "_unverified_session", None) is not None:
        allocator._unverified_session = None


def forget_removed_entry(allocator: Any, entry_id: str) -> None:
    """Release a removed entry's session codes; the allocator lock is held."""
    _reports(allocator).pop(entry_id, None)
    session = getattr(allocator, "_unverified_session", None)
    if session is not None:
        session._mark_entry_removed_unlocked(entry_id)


async def async_resolve_unverified_lockless_cycle(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> CycleResult:
    """Resolve a lockless cycle without committing to the unverified registry."""
    from .issuance import _resolve_cycle_unlocked

    entry_id = request.observation.entry_id
    if (
        _protection_state(allocator)[0] == _READY
        or request.observation.lockname is not None
        or not request_matches_observation(request)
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
        session = _session(allocator)
        result = _resolve_cycle_unlocked(
            session, replace(request, forced_reissues=()), persist=False
        )
        # Notices queued for a commit that never happens are dropped.
        session._after_commit_actions = []
    declined = sorted(
        {
            allocation.reason or "unknown"
            for allocation in result.allocated.values()
            if allocation.code is None
        }
    )
    _warn_once(allocator, entry_id, _PUBLISHED, ", ".join(declined))
    return replace(
        result,
        adopted={},
        released=ReleaseReport(),
        reissues=tuple(reissues),
    )


__all__ = [
    "async_resolve_unverified_lockless_cycle",
    "clear_unverified_state",
    "forget_removed_entry",
]
