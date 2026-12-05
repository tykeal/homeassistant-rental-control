# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Commit one RC entry's lock-link change in a single protected snapshot.

Every change of the lock an entry is linked to (switch, confirm of an
upgraded entry, adding a lock, a deferred link from setup, or a heal of
misplaced records) goes through ``async_commit_lock_link_transition``. After
the commit every lock-bound owner of the entry carries the target lock key,
or the entry has none. The old lock is never contacted: its records are
released and its fences tombstoned ``association_released`` without taking
its slot locks, so a dead lock cannot block the change. A dispatch to the old
lock that completes later fails its post-dispatch revalidation.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from enum import StrEnum
import secrets
from typing import Any

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..helpers import configured_lock_slug
from . import adoption_notices
from .adoption_barriers import hold_for_adoption
from .adoption_barriers import set_entry_barrier
from .association_commit import add_association_transaction_to_envelope
from .association_evidence import AssociationAttestation
from .association_references import association_references_for_snapshot
from .association_transactions import AssociationTransaction
from .associations import AssociationChange
from .associations import AssociationMode
from .associations import AssociationTuple
from .barrier_repairs import sync_barrier_repairs
from .models import AllocationOwner
from .models import ProtectionAuthorizationState
from .models import ProtectionLoadResult
from .models import ProtectionLoadState
from .registry import AllocationRegistry
from .registry_lock_link_rules import ASSOCIATION_RELEASED
from .registry_lock_link_rules import rekeyed_identity
from .registry_mutation import _current_exclusion_snapshot
from .registry_safety_models import resolve_fence_to_tombstone
from .registry_snapshot import SnapshotCommitHooks
from .registry_snapshot import async_commit_registry_snapshot
from .registry_snapshot_owner_transitions import ledger_owner_references


class LockLinkKind(StrEnum):
    """What a lock-link change does to the entry's records."""

    SWITCH = "switch"
    CONFIRM = "confirm"
    ADD_LOCK = "add_lock"
    LINK = "link"
    HEAL = "heal"


@dataclass(frozen=True, slots=True)
class LockLinkTarget:
    """The association an entry is linked to after the change."""

    mode: AssociationMode
    keymaster_entry_id: str | None
    lock_name: str | None

    def to_tuple(self, old: AssociationTuple, transaction_id: str) -> AssociationTuple:
        """Build the committed tuple that follows ``old``.

        A target with no lock name leaves no lock-name copy in the entry.
        """
        return AssociationTuple(
            self.lock_name is not None,
            self.lock_name,
            self.keymaster_entry_id,
            old.association_generation + 1,
            transaction_id,
            self.mode,
        )


@dataclass(frozen=True, slots=True)
class LockLinkTransitionResult:
    """Outcome of one lock-link commit."""

    result: ProtectionLoadResult
    transaction: AssociationTransaction | None
    had_lock_tracking: bool

    @property
    def committed(self) -> bool:
        """Return whether the protected store acknowledged the change."""
        return (
            self.result.state is ProtectionLoadState.VALID_V2
            and self.transaction is not None
            and self.result.transaction_id == self.transaction.transaction_id
        )


def _tuple_lock(association: AssociationTuple) -> tuple[str, str] | None:
    """Return the lock a tuple points at, or ``None`` when it has none."""
    if association.mode is AssociationMode.EXPLICIT_LOCKLESS:
        return None
    if association.verified_keymaster_entry_id is not None:
        return ("keymaster", association.verified_keymaster_entry_id)
    slug = configured_lock_slug(association.legacy_lock_selection_raw)
    return None if slug is None else ("legacy", slug)


def is_lock_switch(old: AssociationTuple, new: AssociationTuple) -> bool:
    """Return whether a change moves an entry off the lock it had.

    Decided from the tuples alone so a replay can apply the same rule: a
    different verified lock, any lock to lockless, or a legacy lock name to a
    target whose name has a different slug.
    """
    old_lock = _tuple_lock(old)
    if old_lock is None:
        return False
    if new.mode is AssociationMode.EXPLICIT_LOCKLESS:
        return True
    if old_lock[0] == "keymaster":
        return new.verified_keymaster_entry_id != old_lock[1]
    return configured_lock_slug(new.legacy_lock_selection_raw) != old_lock[1]


def lock_link_kind(old: AssociationTuple, target: LockLinkTarget) -> LockLinkKind:
    """Classify a change into the kind of record handling it needs."""
    new = target.to_tuple(old, "0" * 32)
    if is_lock_switch(old, new):
        return LockLinkKind.SWITCH
    if _tuple_lock(old) is None:
        return LockLinkKind.ADD_LOCK
    if old.mode is AssociationMode.LEGACY_UNRESOLVED:
        return LockLinkKind.CONFIRM
    return LockLinkKind.HEAL


def _protected_store(allocator: Any) -> Any | None:
    """Return the shared protected store for this allocator's hass."""
    domain_data = allocator.hass.data.get(DOMAIN)
    return (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )


def _unavailable(code: str) -> LockLinkTransitionResult:
    """Return a failed outcome with one fixed code."""
    return LockLinkTransitionResult(
        ProtectionLoadResult(ProtectionLoadState.UNAVAILABLE, failure_code=code),
        None,
        False,
    )


def _entry_lock_refs(data: dict[str, Any], rc_entry_id: str) -> frozenset[str]:
    """Return the references of an entry's lock-bound owners."""
    return frozenset(
        reference
        for reference, (entry_id, _identity, slot) in ledger_owner_references(
            data
        ).items()
        if entry_id == rc_entry_id and slot is not None
    )


def _entry_fences(data: dict[str, Any], rc_entry_id: str) -> list[dict[str, Any]]:
    """Return an entry's active fences."""
    return [
        fence
        for fence in data.get("pending_fences", [])
        if isinstance(fence, dict) and fence.get("rc_entry_id") == rc_entry_id
    ]


def _owners_except(
    registry: AllocationRegistry, rc_entry_id: str
) -> dict[str, tuple[str, AllocationOwner]]:
    """Index every other entry's owners by identity."""
    return {
        owner.identity_key: (record.code, owner)
        for record in registry.records.values()
        for owner in record.owners
        if owner.entry_id != rc_entry_id
    }


@dataclass(slots=True)
class _Transition:
    """Hooks and staged state for one lock-link commit."""

    allocator: Any
    rc_entry_id: str
    old: AssociationTuple
    target: LockLinkTarget
    kind: LockLinkKind
    predecessor: str | None
    transaction: AssociationTransaction | None = None
    state_published: bool = False

    @property
    def legacy_slug(self) -> str | None:
        """Return the slug a confirm re-keys from."""
        if self.kind is not LockLinkKind.CONFIRM:
            return None
        return configured_lock_slug(self.old.legacy_lock_selection_raw)

    def mutate(self, candidate: AllocationRegistry) -> None:
        """Release or re-key this entry's lock-bound owners in the stage."""
        target_key = (
            self.target.keymaster_entry_id
            if self.target.mode is AssociationMode.VERIFIED
            else None
        )
        legacy_slug = self.legacy_slug
        for code in list(candidate.records):
            record = candidate.records[code]
            kept: list[AllocationOwner] = []
            for owner in record.owners:
                if owner.entry_id != self.rc_entry_id or owner.lockname is None:
                    kept.append(owner)
                    continue
                if (
                    legacy_slug is not None
                    and target_key is not None
                    and owner.lockname == legacy_slug
                ):
                    owner.identity_key = rekeyed_identity(
                        owner.identity_key, legacy_slug, target_key
                    )
                    owner.lockname = target_key
                    kept.append(owner)
                    continue
                if (
                    self.kind is not LockLinkKind.HEAL
                    and target_key is not None
                    and owner.lockname == target_key
                ):
                    kept.append(owner)
            if kept:
                record.owners = kept
            else:
                del candidate.records[code]
        candidate.rebuild_index()

    def safety_transition(
        self,
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Tombstone this entry's fences and append its association change."""
        fences = _entry_fences(data, self.rc_entry_id)
        if fences and self.kind in {LockLinkKind.CONFIRM, LockLinkKind.LINK}:
            raise ValueError("association_unavailable")
        retained_at = datetime.now(UTC).isoformat()
        for fence in fences:
            data["tombstones"].append(
                resolve_fence_to_tombstone(
                    fence,
                    tombstone_id=secrets.token_hex(16),
                    resolved_transaction_id=transaction_id,
                    resolved_generation=generation,
                    resolution_kind=ASSOCIATION_RELEASED,
                    retained_at=retained_at,
                )
            )
        data["pending_fences"] = [
            fence for fence in data["pending_fences"] if fence not in fences
        ]
        new_tuple = self.target.to_tuple(self.old, transaction_id)
        references: tuple[str, ...] = ()
        attestations: tuple[AssociationAttestation, ...] = ()
        if self.kind is LockLinkKind.CONFIRM:
            found = association_references_for_snapshot(data, self.rc_entry_id)
            if found is None:
                raise ValueError("association_unavailable")
            references = found
            if references and new_tuple.verified_keymaster_entry_id is not None:
                attestations = (
                    AssociationAttestation(
                        secrets.token_hex(16),
                        self.rc_entry_id,
                        new_tuple.verified_keymaster_entry_id,
                        references,
                        transaction_id,
                    ),
                )
        transaction = AssociationTransaction(
            transaction_id,
            generation,
            self.predecessor,
            (AssociationChange(self.rc_entry_id, self.old, new_tuple, references),),
            attestations,
        )
        base = dict(data)
        base["transaction_id"] = self.predecessor
        base["generation"] = generation - 1
        target = add_association_transaction_to_envelope({"data": base}, transaction)
        if target is None:
            raise ValueError("association_unavailable")
        for section in ("associations", "attestations", "holds", "pending_config"):
            data[section] = target["data"][section]
        if self.kind is not LockLinkKind.CONFIRM:
            set_entry_barrier(data, self.rc_entry_id, self.barrier)
        self.transaction = transaction

    def authorize(self, before: AllocationRegistry, after: AllocationRegistry) -> bool:
        """Approve the commit only when no other entry's owner changed."""
        return _owners_except(before, self.rc_entry_id) == _owners_except(
            after, self.rc_entry_id
        )

    @property
    def barrier(self) -> str | None:
        """Return the lock whose codes the registry does not record, if any.

        A heal releases the records of the lock the entry stays on; a switch,
        added lock or link points the entry at a lock it has not read. A
        confirm keeps its records and a lockless target has no lock.
        """
        if (
            self.kind is LockLinkKind.CONFIRM
            or self.target.mode is not AssociationMode.VERIFIED
        ):
            return None
        return self.target.keymaster_entry_id

    def publish_state(self) -> None:
        """Reset this entry's adoption state once the commit is acknowledged.

        The entry reloads after the change and registers again, so it adopts
        the lock from scratch instead of trusting earlier progress. Under a
        barrier it stays pending, through its reload, until a cycle reads
        the barrier's lock; a confirm keeps any barrier it already had.
        """
        allocator = self.allocator
        for name in (
            "_pending_adoption_slots",
            "_adopted_locks",
            "_read_pending_locks",
        ):
            getattr(allocator, name).pop(self.rc_entry_id, None)
        barriers = allocator._readoption_barriers
        pending = allocator._pending_adoption
        if self.barrier is not None:
            hold_for_adoption(allocator, self.rc_entry_id, self.barrier)
        elif self.kind is not LockLinkKind.CONFIRM:
            barriers.pop(self.rc_entry_id, None)
            pending.discard(self.rc_entry_id)
        elif self.rc_entry_id not in barriers:
            pending.discard(self.rc_entry_id)
        if not pending:
            allocator._gate_deadline = 0.0
            allocator._gate_warning_sent = False
        sync_barrier_repairs(allocator)
        self.state_published = True


def _exclusion_provider(
    hass: Any, rc_entry_id: str, *, drop_entry: bool
) -> Callable[[], tuple[int, list[dict[str, Any]]]]:
    """Return the live exclusion snapshot, without this entry on a switch."""

    def provider() -> tuple[int, list[dict[str, Any]]]:
        """Read the live exclusions, filtering this entry when switching."""
        generation, exclusions = _current_exclusion_snapshot(hass)
        if not drop_entry:
            return generation, exclusions
        return generation, [
            item for item in exclusions if item.get("rc_entry_id") != rc_entry_id
        ]

    return provider


async def async_commit_lock_link_transition(
    allocator: Any,
    rc_entry_id: str,
    old_tuple: AssociationTuple,
    target: LockLinkTarget,
    kind: LockLinkKind,
) -> LockLinkTransitionResult:
    """Commit one entry's lock-link change; the caller holds the mutation lock."""
    store = _protected_store(allocator)
    loaded = getattr(store, "loaded_result", None)
    if (
        store is None
        or getattr(store, "authorization_state", None)
        is not ProtectionAuthorizationState.READY
        or not isinstance(loaded, ProtectionLoadResult)
        or loaded.state is not ProtectionLoadState.VALID_V2
        or not isinstance(loaded.data, dict)
    ):
        return _unavailable("association_unavailable")
    try:
        lock_refs = _entry_lock_refs(loaded.data, rc_entry_id)
    except ValueError:
        return _unavailable("association_unavailable")
    fences = _entry_fences(loaded.data, rc_entry_id)
    if fences and kind in {LockLinkKind.CONFIRM, LockLinkKind.LINK}:
        return _unavailable("association_unavailable")
    had_lock_tracking = bool(lock_refs or fences)
    transition = _Transition(
        allocator, rc_entry_id, old_tuple, target, kind, loaded.transaction_id
    )
    provider = _exclusion_provider(
        allocator.hass, rc_entry_id, drop_entry=kind is LockLinkKind.SWITCH
    )
    try:
        _generation, exclusions = provider()
    except ValueError:
        return _unavailable("snapshot_exclusions_changed")
    try:
        result = await async_commit_registry_snapshot(
            allocator,
            store,
            transition.mutate,
            copy.deepcopy(exclusions),
            provider,
            hooks=SnapshotCommitHooks(
                authorize_owner_transition=transition.authorize,
                safety_transition=transition.safety_transition,
                publish_state=transition.publish_state,
                unlocked_released_refs=lock_refs,
            ),
            operation_lock_held=True,
        )
    finally:
        if transition.state_published:
            adoption_notices.reconcile(allocator)
    return LockLinkTransitionResult(result, transition.transaction, had_lock_tracking)
