# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Issuance helpers for the shared door-code allocator."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
import logging
from typing import TYPE_CHECKING

from . import adoption
from . import adoption_reports
from . import conflict_notices
from . import cycle_staging
from . import protection_gate
from . import recovery
from . import reissue
from . import services
from .barrier_repairs import sync_barrier_repairs
from .candidates import candidate_codes
from .issuance_observation import account_for_observation as _account_for_observation
from .issuance_observation import claimed_slots as claimed_slots
from .issuance_observation import unaccounted_slots as unaccounted_slots
from .models import AdoptionRequest
from .models import AllocationOrigin
from .models import AllocationRequest
from .models import AllocationResult
from .models import CycleRequest
from .models import CycleResult
from .models import ForcedReissueDirective
from .models import ProtectionLoadState
from .models import ReissueOutcome
from .registry import AllocationRegistry
from .registry import physical_slots
from .registry_mutation import async_commit_staged_registry
from .registry_mutation import lockless_preflight
from .registry_mutation import log_after_commit
from .registry_mutation import observation_preflight
from .unverified_lockless import async_resolve_unverified_lockless_cycle
from .unverified_lockless import clear_unverified_state

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)


def observed_alias_key(
    request: AdoptionRequest,
    *,
    identity_key: str | None = None,
) -> str:
    """Return the stable observed-code alias for one physical slot."""
    owner_key = request.identity_key if identity_key is None else identity_key
    return f"{owner_key}:observed:{request.entry_id}:{request.lockname}:{request.slot}"


def select_code(
    registry: AllocationRegistry,
    preferred_code: str,
    code_length: int,
    identity_key: str,
    *,
    exclude: frozenset[str] = frozenset(),
) -> tuple[str | None, AllocationOrigin | None]:
    """Select an available code without mutating the registry."""
    if preferred_code not in exclude and registry.is_available(
        preferred_code, code_length, identity_key
    ):
        return preferred_code, AllocationOrigin.PREFERRED
    for candidate in candidate_codes(identity_key, code_length):
        if candidate in exclude:
            continue
        if registry.is_available(candidate, code_length, identity_key):
            return candidate, AllocationOrigin.COLLISION_RESOLVED
    return None, None


def allocate_request(
    allocator: DoorCodeAllocator,
    request: AllocationRequest,
    *,
    lockless_cycle: bool = False,
    reissuing: frozenset[str] = frozenset(),
) -> AllocationResult:
    """Allocate a code while the allocator lock is already held.

    ``reissuing`` names identities whose code an operator deliberately
    released this cycle, which are free to receive a different one.
    """
    existing = allocator._registry.record_for_identity(request.identity_key)
    if existing is not None:
        owner = next(
            owner
            for owner in existing.owners
            if owner.identity_key == request.identity_key
        )
        return AllocationResult(code=existing.code, origin=owner.origin)
    declined, recovering = recovery.issuance_block(
        allocator, request, lockless_cycle=lockless_cycle
    )
    if declined is not None:
        return declined
    continuity = recovering or recovery.continuity_required(request, reissuing)
    if continuity and not recovery.origin_proven(request):
        return AllocationResult(code=None, reason="recovery_fail_closed")
    code, origin = select_code(
        allocator._registry,
        request.preferred_code,
        request.code_length,
        request.identity_key,
        exclude=recovery.pending_lock_codes(allocator),
    )
    if continuity and origin is not AllocationOrigin.PREFERRED:
        _LOGGER.warning(
            "Declined generator-only recovery because the preferred code "
            "is already taken"
        )
        return AllocationResult(code=None, reason="recovery_fail_closed")
    if code is None or origin is None:
        _LOGGER.warning("Exhausted shared code space for one allocation")
        return AllocationResult(code=None, reason="exhausted")
    record = allocator._registry.allocate(
        request,
        code,
        origin,
        allocator.code_ref(code),
        datetime.now(UTC).isoformat(),
    )
    kind = "preferred" if origin is AllocationOrigin.PREFERRED else "collision-resolved"
    log_after_commit(allocator, _LOGGER, "Allocated a %s shared code", kind)
    return AllocationResult(code=record.code, origin=origin)


def _apply_adoptions(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> dict[str, AllocationResult]:
    """Adopt this cycle's observed codes that no forced re-issue claims."""
    adopted: dict[str, AllocationResult] = {}
    for adoption_request in request.adoptions:
        if not allocator._registry_lost and reissue.adoption_matches_forced_reissue(
            adoption_request, request
        ):
            continue
        deferred = adoption.defer_adoption_move(
            allocator,
            adoption_request,
            request.refused_releases.get(adoption_request.identity_key),
        )
        adopted[adoption_request.identity_key] = deferred or allocator._adopt_unlocked(
            adoption_request
        )
    return adopted


async def resolve_cycle(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> CycleResult:
    """Resolve one refresh cycle atomically under the allocator lock."""
    if not await protection_gate.async_operation_ready(allocator):
        if request.observation.lockname is None:
            return await async_resolve_unverified_lockless_cycle(allocator, request)
        return protection_gate.protective_unknown_cycle_result(
            request, "protection_not_ready"
        )
    clear_unverified_state(allocator, request.observation.entry_id)
    if allocator._protection_required:
        return await _resolve_protected_cycle(allocator, request)
    async with allocator._lock:
        if not protection_gate.snapshot_ready(allocator):
            return protection_gate.protective_unknown_cycle_result(
                request, "snapshot_not_ready"
            )
        barriers = dict(allocator._readoption_barriers)
        result = _resolve_cycle_unlocked(allocator, request, persist=True)
        if allocator._readoption_barriers != barriers:
            sync_barrier_repairs(allocator)
        return result


async def _resolve_protected_cycle(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> CycleResult:
    """Stage allocator changes and acknowledge them before returning codes."""
    from ..keymaster_operations import async_refence_observed_legacy_owners

    withheld = protection_gate.protective_unknown_cycle_result
    if not _request_matches_observation(request):
        return withheld(request, "request_not_current")
    await async_refence_observed_legacy_owners(allocator.hass, request.observation)
    async with allocator._mutation_lock:
        if not _request_matches_observation(request):
            return withheld(request, "request_not_current")
        if request.observation.lockname is None:
            if (
                rejected := lockless_preflight(allocator, request.observation.entry_id)
            ) is not None:
                return withheld(request, rejected.failure_code)
        async with allocator._lock:
            if not protection_gate.snapshot_ready(allocator):
                return withheld(request, "snapshot_not_ready")
            if request.observation.lockname is not None:
                try:
                    rejected = observation_preflight(allocator, [request.observation])
                except Exception:
                    return withheld(request, "observation_preflight_failed")
                if rejected is not None:
                    return withheld(request, rejected.failure_code)
            baseline = copy.deepcopy(allocator._registry)
            staging = cycle_staging.stage_protected_cycle(
                allocator, request, _resolve_cycle_unlocked
            )

        committed = await async_commit_staged_registry(
            allocator,
            baseline,
            staging.staged,
            authorize_owner_transition=staging.authorizer,
            safety_transition=lambda candidate, data, transaction_id, generation: (
                reissue.append_rotation_fences(
                    baseline,
                    candidate,
                    staging.result.reissues,
                    data,
                    transaction_id,
                    generation,
                )
            ),
            event_loop_preflight=lambda: (
                lockless_preflight(allocator, request.observation.entry_id)
                if request.observation.lockname is None
                else observation_preflight(allocator, [request.observation])
            ),
            operation_lock_held=True,
        )
        if committed.state is not ProtectionLoadState.VALID_V2:
            return withheld(request, staging.failure_detail(committed))
        return staging.result


def _request_matches_observation(request: CycleRequest) -> bool:
    """Prevent a cycle from authorizing owners of a different observed lock."""
    items: list[AdoptionRequest | AllocationRequest] = [
        *request.adoptions,
        *request.observed_reservations,
        *request.allocations,
    ]
    return all(
        item.entry_id == request.observation.entry_id
        and item.lockname == request.observation.lockname
        for item in items
    ) and all(
        directive.entry_id == request.observation.entry_id
        and directive.lockname == request.observation.lockname
        for directive in request.forced_reissues
    )


def _resolve_cycle_unlocked(
    allocator: DoorCodeAllocator,
    request: CycleRequest,
    *,
    persist: bool,
) -> CycleResult:
    """Calculate one cycle against an isolated registry while its lock is held."""
    legacy_candidates = conflict_notices.legacy_candidates(allocator)
    reissue_outcomes, staged_reissues = _stage_forced_reissues(allocator, request)
    adopted = _apply_adoptions(allocator, request)

    for old_key, new_key in request.rekeys:
        allocator._rekey_unlocked(old_key, new_key)

    for reservation in request.observed_reservations:
        adoption.reserve_observed_code(allocator, reservation)

    unaccounted = _account_for_observation(allocator, request)
    allocator._warn_if_gate_expired()
    allocated = _allocate_cycle(
        allocator,
        request,
        adopted=adopted,
        staged_reissues=staged_reissues,
        issuance_allowed=not unaccounted,
    )
    rollbacks = reissue.rollback_blocked_reissues(allocator, staged_reissues, allocated)
    if rollbacks:
        reissue_outcomes = reissue.replace_rolled_back(reissue_outcomes, rollbacks)
    reissue_outcomes = reissue.finalize_forced_reissue_outcomes(
        allocator, reissue_outcomes, staged_reissues, allocated
    )
    released = allocator._sweep_unlocked(
        request.observation, request.active_keys, request.refused_releases
    )
    reissue_outcomes = _release_and_report_holds(allocator, request, reissue_outcomes)
    can_withdraw = not (
        allocator._registry_lost
        or allocator._registry_missing
        or allocator._pending_adoption
        or allocator._readoption_barriers
        or not request.adoption_complete
        or request.observation.unreadable_slots
        or unaccounted
    )
    adoption_reports.rejudge_conflicts(
        allocator, request.observation.entry_id, can_withdraw=can_withdraw
    )
    if can_withdraw:
        current_slots = {
            record.code_ref: physical_slots(record.owners)
            for record in allocator._registry.records.values()
        }
        live = {ref for ref, slots in current_slots.items() if len(slots) > 1}
        observation = request.observation
        witnessed = {
            ref
            for ref, (code, slots) in legacy_candidates.items()
            if code not in observation.observed_codes
            and all(
                entry == observation.entry_id
                and lock == observation.lockname
                and slot.isdecimal()
                and int(slot) in observation.managed_slots
                for entry, lock, slot in slots - current_slots.get(ref, frozenset())
            )
        }
        conflict_notices.withdraw_legacy_resolved(allocator, witnessed, live)
    recovery_declined = any(
        result.reason in ("recovery_fail_closed", "published_code_unknown")
        for result in allocated.values()
    )
    _persist_registry(
        allocator,
        request,
        unaccounted=unaccounted,
        recovery_declined=recovery_declined,
        persist=persist,
    )
    return CycleResult(
        adopted=adopted,
        allocated=allocated,
        released=released,
        unaccounted_slots=unaccounted,
        reissues=tuple(reissue_outcomes),
    )


def _stage_forced_reissues(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> tuple[list[ReissueOutcome], list[reissue.StagedReissue]]:
    """Fail forced re-issues closed if the registry is lost, else stage them."""
    if allocator._registry_lost:
        return reissue.fail_closed_forced_reissues(request), []
    applied, staged_reissues = reissue.apply_forced_reissues(allocator, request)
    return list(applied), staged_reissues


def _allocate_cycle(
    allocator: DoorCodeAllocator,
    request: CycleRequest,
    *,
    adopted: dict[str, AllocationResult],
    staged_reissues: list[reissue.StagedReissue],
    issuance_allowed: bool,
) -> dict[str, AllocationResult]:
    """Allocate every requested identity that this cycle did not adopt."""
    lockless_cycle = request.observation.lockname is None
    reissuing = frozenset(
        stage.allocation_identity_key
        for stage in staged_reissues
        if stage.allocation_identity_key is not None
    )
    allocated: dict[str, AllocationResult] = {}
    for allocation in request.allocations:
        if allocation.identity_key in adopted:
            continue
        allocation = replace(
            allocation,
            issuance_allowed=allocation.issuance_allowed and issuance_allowed,
        )
        allocated[allocation.identity_key] = allocate_request(
            allocator,
            allocation,
            lockless_cycle=lockless_cycle,
            reissuing=reissuing,
        )
    return allocated


def _persist_registry(
    allocator: DoorCodeAllocator,
    request: CycleRequest,
    *,
    unaccounted: frozenset[int],
    recovery_declined: bool,
    persist: bool = True,
) -> None:
    """Save the registry and clear recovery flags once the cycle is sound.

    The flags clear, whether the stored registry was absent or corrupt,
    once the rebuilt registry accounts for every lock (#851): clearing
    them returns the allocator to normal issuance, where a code still
    programmed in an unobserved lock would look free. A trusted
    registry is saved even when the cycle declined a recovery, so the
    codes it did issue survive a restart; the flags stay set, and a
    declined generator-only identity stays bound to its proven
    preference by ``continuity_required`` once they clear.
    """
    if not allocator._registry_lost:
        if persist:
            allocator._store.async_save(allocator._registry)
        return
    if (
        recovery.rebuilt_registry_trusted(allocator)
        and request.adoption_complete
        and not unaccounted
    ):
        if persist:
            allocator._store.async_save(allocator._registry)
        if not recovery_declined:
            allocator._registry_lost = False
            allocator._registry_missing = False


def _release_and_report_holds(
    allocator: DoorCodeAllocator,
    request: CycleRequest,
    outcomes: list[ReissueOutcome],
) -> list[ReissueOutcome]:
    """Release forced holds and reconcile their operator notification."""
    hold_releases = []
    report_directives: tuple[ForcedReissueDirective, ...] = ()
    if not allocator._registry_lost:
        hold_releases = reissue.release_forced_holds(allocator, request)
        report_directives = request.forced_reissues
        outcomes = reissue.merge_release_outcomes(outcomes, hold_releases)
    if hold_releases or services.has_forced_holds(allocator):
        services.report_forced_hold_deferrals(
            allocator, report_directives, [request.observation]
        )
    return outcomes
