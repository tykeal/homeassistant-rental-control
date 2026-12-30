# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Pure data models for the shared door-code allocator."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum

from .registry_storage_models import AtomicWriteResult as AtomicWriteResult
from .registry_storage_models import CleanupResult as CleanupResult
from .registry_storage_models import CleanupState as CleanupState
from .registry_storage_models import EvidenceScanResult as EvidenceScanResult
from .registry_storage_models import IOLockAttempt as IOLockAttempt
from .registry_storage_models import PreparedJsonBytes as PreparedJsonBytes
from .registry_storage_models import (
    ProtectionAuthorizationState as ProtectionAuthorizationState,
)
from .registry_storage_models import ProtectionCommitToken as ProtectionCommitToken
from .registry_storage_models import ProtectionLoadResult as ProtectionLoadResult
from .registry_storage_models import ProtectionLoadState as ProtectionLoadState
from .registry_storage_models import ProtectionRecoveryPlan as ProtectionRecoveryPlan
from .registry_storage_models import RawFileRead as RawFileRead
from .registry_storage_models import RawFileState as RawFileState
from .registry_storage_models import RecoveryAction as RecoveryAction
from .registry_storage_models import StorageRunResult as StorageRunResult
from .registry_storage_models import StorageRunState as StorageRunState
from .registry_storage_models import (
    protection_result_from_storage as protection_result_from_storage,
)


class AllocationOrigin(StrEnum):
    """Describe how an allocation owner obtained a code."""

    PREFERRED = "preferred"
    COLLISION_RESOLVED = "collision_resolved"
    ADOPTED = "adopted"


@dataclass(slots=True)
class AllocationOwner:
    """One reservation identity that owns an allocation record."""

    entry_id: str
    identity_key: str
    origin: AllocationOrigin
    lockname: str | None = None
    slot: int | None = None
    lock_observed: bool = False
    first_seen: str = ""
    last_seen: str = ""

    def __post_init__(self) -> None:
        """Validate owner identity and physical slot metadata."""
        if not self.entry_id:
            raise ValueError("entry_id must be non-empty")
        if not self.identity_key:
            raise ValueError("identity_key must be non-empty")
        if not isinstance(self.origin, AllocationOrigin):
            self.origin = AllocationOrigin(self.origin)
        if self.slot is not None and (
            not isinstance(self.slot, int) or isinstance(self.slot, bool)
        ):
            raise ValueError("slot must be a positive integer or None")
        if self.slot is not None and self.slot < 1:
            raise ValueError("slot must be a positive integer or None")
        if (self.lockname is None) != (self.slot is None):
            raise ValueError("lockname and slot must both be set or both be None")


@dataclass(slots=True)
class AllocationRecord:
    """One plain in-memory code and the reservations that own it."""

    code: str = field(repr=False)
    code_ref: str
    encoding_salt_value: str
    encoding_salt_source: str = "entry_id"
    code_length: int = 4
    owners: list[AllocationOwner] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        """Validate code shape and required ownership metadata."""
        if not isinstance(self.code_length, int) or isinstance(self.code_length, bool):
            raise ValueError("code_length must be a positive integer")
        if self.code_length < 1:
            raise ValueError("code_length must be positive")
        if not self.code.isdecimal() or len(self.code) != self.code_length:
            raise ValueError("code must be decimal digits matching code_length")
        if not self.code_ref:
            raise ValueError("code_ref must be non-empty")
        if self.encoding_salt_source != "entry_id":
            raise ValueError("encoding_salt_source must be 'entry_id'")
        if not self.encoding_salt_value:
            raise ValueError("encoding_salt_value must be non-empty")
        if not self.owners:
            raise ValueError("allocation records must have at least one owner")


@dataclass(frozen=True, slots=True)
class AllocationRequest:
    """Request a code for one reservation identity.

    ``preferred_code_known`` is False when the caller had no real code to
    prefer and ``preferred_code`` is only a placeholder, as happens for a
    ghost reservation retained through a feed miss. Normal issuance
    ignores the distinction, but recovery after a registry loss must not
    treat a placeholder as the code a guest already holds.

    ``issued_origin`` is how the code last published for the identity
    was chosen, as the per-entry store recorded it, or ``None`` when
    nothing was recorded. Recovery uses it to restore only a code the
    guest provably held: a regenerated preference is the guest's code
    only if the guest was originally issued that preference.
    """

    entry_id: str
    identity_key: str
    preferred_code: str
    code_length: int
    fingerprint_history: frozenset[str] = frozenset()
    previously_published: bool = False
    lockname: str | None = None
    slot: int | None = None
    issuance_allowed: bool = True
    preferred_code_known: bool = True
    issued_origin: AllocationOrigin | None = None


@dataclass(frozen=True, slots=True)
class AllocationResult:
    """Result of allocation or adoption."""

    code: str | None = field(default=None, repr=False)
    origin: AllocationOrigin | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ForcedReleaseExemption:
    """Name the single forced-release hold owner exempted from conflict."""

    code: str
    entry_id: str
    identity_key: str


@dataclass(frozen=True, slots=True)
class ForcedReissueDirective:
    """Request one cycle to re-home a target owner onto a release hold."""

    entry_id: str
    identity_key: str | None
    lockname: str | None
    slot: int | None


@dataclass(frozen=True, slots=True)
class ReissueOutcome:
    """Report one forced re-issue step without exposing raw codes."""

    entry_id: str
    identity_key: str | None
    lockname: str | None
    slot: int | None
    replaced_code_ref: str | None
    replacement_code_ref: str | None
    origin: AllocationOrigin | None
    disposition: str
    retention_reason: str | None


@dataclass(frozen=True, slots=True)
class ReissuePreview:
    """Preview one forced re-issue without mutating allocator state."""

    replacement_code: str | None = field(default=None, repr=False)
    replacement_code_ref: str | None = None
    origin: AllocationOrigin | None = None
    reason: str | None = None
    replaced_code_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ReissuePreviewRequest:
    """Request a read-only preview of one forced re-issue."""

    entry_id: str
    identity_key: str | None
    preferred_code: str | None
    code_length: int
    lockname: str | None
    slot: int | None
    observed_code: str | None = None
    lock_codes: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class AdoptionRequest:
    """Record an observed lock code as owned by a reservation."""

    entry_id: str
    identity_key: str
    code: str
    code_length: int
    lockname: str
    slot: int
    fingerprint_history: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ObservedLock:
    """The lock and managed slots a complete adoption cycle read.

    Adoption vouches only for the slots that cycle actually read, so a
    range later widened or moved past them is unobserved (#856).
    """

    lockname: str
    slots: frozenset[int]


@dataclass(frozen=True, slots=True)
class CycleObservation:
    """Physical slot state observed for one entry refresh cycle.

    ``unreadable_slots`` is all managed slots the lock could not report,
    including unreadable slots planned as pending-clear.  ``blocked_reason`` is diagnostic only and
    ``SlotStatus.FREE`` is known-empty, not unreadable. ``observed_codes``
    names one slot per code, while ``slot_codes`` holds the code each
    readable slot presents, even when several slots present one code.
    ``pending_clear_slots`` are slots RC is still clearing.
    """

    entry_id: str
    lockname: str | None
    managed_slots: frozenset[int]
    observed_codes: dict[str, int]
    unreadable_slots: frozenset[int]
    keymaster_entry_id: str | None = None
    keymaster_generation: int | None = None
    slot_codes: dict[int, str] = field(default_factory=dict)
    pending_clear_slots: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class CycleRequest:
    """Batch allocator request for one entry refresh cycle."""

    observation: CycleObservation
    adoptions: list[AdoptionRequest]
    rekeys: list[tuple[str, str]]
    allocations: list[AllocationRequest]
    active_keys: set[str]
    adoption_complete: bool = True
    forced_reissues: tuple[ForcedReissueDirective, ...] = ()
    excluded_slots: frozenset[int] = frozenset()
    observed_reservations: tuple[AdoptionRequest, ...] = ()
    #: Owners whose release the protected commit refused, by guard reason.
    refused_releases: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OrphanOutcome:
    """Report one released or retained owner without exposing a code."""

    code_ref: str
    entry_id: str
    identity_key: str
    reason: str | None = None
    lockname: str | None = None
    slot: int | None = None


@dataclass(frozen=True, slots=True)
class ReleaseReport:
    """Report owners released or retained by a sweep-like operation."""

    released: list[OrphanOutcome] = field(default_factory=list)
    retained: list[OrphanOutcome] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CycleResult:
    """Batch allocator result for one entry refresh cycle."""

    adopted: dict[str, AllocationResult]
    allocated: dict[str, AllocationResult]
    released: ReleaseReport
    unaccounted_slots: frozenset[int]
    reissues: tuple[ReissueOutcome, ...] = ()
    blocked_reason: str | None = None
    blocked_detail: str | None = None


@dataclass(frozen=True, slots=True)
class OrphanCleanupReport:
    """Report operator cleanup of orphaned allocation owners."""

    dry_run: bool
    cleared: list[OrphanOutcome] = field(default_factory=list)
    retained: list[OrphanOutcome] = field(default_factory=list)
