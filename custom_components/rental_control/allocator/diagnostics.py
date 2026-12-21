# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Diagnostic projections for the shared door-code allocator."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

from ..const import CONF_EXCLUDED_SLOTS
from ..const import COORDINATOR
from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from . import recovery
from . import reissue
from .exclusions import parse_excluded_slots
from .models import ProtectionLoadState
from .registry import is_observed_alias
from .registry_safety_models import tombstone_pressure

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator


def allocator_diagnostics(allocator: DoorCodeAllocator) -> dict[str, Any]:
    """Return allocator diagnostics without exposing door codes."""
    conflicts = allocator._registry.conflicts()
    known_entry_ids = {
        entry.entry_id for entry in allocator.hass.config_entries.async_entries(DOMAIN)
    }
    forced_holds = _forced_release_holds(allocator)
    return {
        "record_count": len(allocator._registry.records),
        "retained_resolution_pressure": _retained_resolution_pressure(allocator),
        "owner_count": sum(
            len(record.owners) for record in allocator._registry.records.values()
        ),
        "conflict_count": len(conflicts),
        "forced_release_hold_count": len(forced_holds),
        "forced_release_holds": forced_holds,
        "conflicts": [
            {
                "code_ref": record.code_ref,
                "owners": [_owner_diagnostics(owner) for owner in record.owners],
            }
            for record in conflicts
        ],
        "orphans": sorted(
            owner.entry_id
            for record in allocator._registry.records.values()
            for owner in record.owners
            if owner.entry_id not in known_entry_ids
        ),
        "records": [
            {
                "code_ref": record.code_ref,
                "code_length": record.code_length,
                "owner_count": len(record.owners),
                "owners": [_owner_diagnostics(owner) for owner in record.owners],
            }
            for record in allocator._registry.records.values()
        ],
        "reported_conflicts": sorted(allocator._registry.announced_conflicts),
        "pending_adoption": sorted(allocator._pending_adoption),
        "pending_adoption_read": sorted(
            entry_id
            for entry_id in allocator._pending_adoption
            if recovery.read_lock_codes(allocator, entry_id) is not None
        ),
        "withheld_cycles": {
            entry_id: {"reason": report[0], "detail": report[1]}
            for entry_id, report in sorted(
                (getattr(allocator, "_blocked_cycle_reports", None) or {}).items()
            )
        },
        "adopted_locks": {
            entry_id: {"lockname": observed.lockname, "slots": sorted(observed.slots)}
            for entry_id, observed in sorted(allocator._adopted_locks.items())
        },
        "excluded_slots": _excluded_slots(allocator),
        "gate_deadline": allocator._gate_deadline,
        "registry_lost": allocator._registry_lost,
        "registry_missing": allocator._registry_missing,
        "unobserved_lock_entries": sorted(recovery.unobserved_lock_entries(allocator)),
    }


def _retained_resolution_pressure(
    allocator: DoorCodeAllocator,
) -> dict[str, int] | None:
    """Return only retained tombstone count and age from a validated v2 load."""
    domain_data = allocator.hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    store = domain_data.get(PROTECTED_REGISTRY_STORE)
    loaded = getattr(store, "loaded_result", None)
    if (
        loaded is None
        or getattr(loaded, "state", None) is not ProtectionLoadState.VALID_V2
        or not isinstance(getattr(loaded, "data", None), dict)
    ):
        return None
    tombstones = loaded.data.get("tombstones")
    if not isinstance(tombstones, list):
        return None
    pressure = tombstone_pressure(tombstones, now=datetime.now(UTC))
    if pressure.oldest_age_seconds is None:
        return {"count": pressure.count}
    return {
        "count": pressure.count,
        "oldest_age_seconds": pressure.oldest_age_seconds,
    }


def _excluded_slots(allocator: DoorCodeAllocator) -> dict[str, list[dict[str, Any]]]:
    """Return each entry's standing slot exclusions, omitting empty sets."""
    found: dict[str, list[dict[str, Any]]] = {}
    config_entries = getattr(allocator.hass, "config_entries", None)
    lookup = getattr(config_entries, "async_entries", None)
    if lookup is None:
        return found
    for entry in lookup(DOMAIN):
        exclusions = parse_excluded_slots(
            dict(getattr(entry, "data", None) or {}).get(CONF_EXCLUDED_SLOTS)
        )
        if exclusions:
            found[entry.entry_id] = [
                {"slot": slot, "reason": exclusions[slot]}
                for slot in sorted(exclusions)
            ]
    return found


def _owner_diagnostics(owner: Any) -> dict[str, Any]:
    """Return diagnostics for one owner without door code material."""
    return {
        "entry_id": owner.entry_id,
        "identity_key": owner.identity_key,
        "origin": owner.origin.value,
        "lockname": owner.lockname,
        "slot": owner.slot,
        "lock_observed": owner.lock_observed,
        "observed_alias": is_observed_alias(owner.identity_key),
        "forced_release_hold": reissue.is_forced_release_hold(owner.identity_key),
    }


def _forced_release_holds(allocator: DoorCodeAllocator) -> list[dict[str, Any]]:
    """Return outstanding forced-release holds with masked code refs."""
    observations = _collect_observations(allocator)
    rows: list[dict[str, Any]] = []
    for record in allocator._registry.records.values():
        for owner in record.owners:
            if not reissue.is_forced_release_hold(owner.identity_key):
                continue
            reason = reissue.forced_hold_retention_reason(
                allocator, record, owner, observations
            )
            rows.append(
                {
                    "code_ref": record.code_ref,
                    "entry_id": owner.entry_id,
                    "identity_key": owner.identity_key,
                    "lockname": owner.lockname,
                    "slot": owner.slot,
                    "retention_reason": reason,
                }
            )
    return rows


def _collect_observations(allocator: DoorCodeAllocator) -> list[Any]:
    """Return current coordinator observations for diagnostics."""
    from ..coordinator_helpers.cycle_requests import build_cycle_observation
    from ..keymaster_runtime import coordinator_lock_key

    observations = []
    for entry_id, entry_data in allocator.hass.data.get(DOMAIN, {}).items():
        if not isinstance(entry_id, str) or not isinstance(entry_data, dict):
            continue
        coordinator = entry_data.get(COORDINATOR)
        lock_key = coordinator_lock_key(coordinator)
        if coordinator is None or lock_key is None:
            continue
        observe = getattr(coordinator, "_observe_managed_slots", None)
        if not callable(observe):
            continue
        observations.append(build_cycle_observation(entry_id, lock_key, observe()))
    return observations
