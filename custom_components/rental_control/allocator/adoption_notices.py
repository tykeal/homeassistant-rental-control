# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile the shared adoption notice after committed gate changes."""

from __future__ import annotations

from ..const import DOMAIN
from ..const import NAME
from ..coordinator_helpers import slot_notifications
from .allocator_protocol import AllocatorState

GATE_NOTIFICATION_ID = f"{DOMAIN}_code_registry_adoption_pending"
_REGISTRY_LOST_NOTICE = (
    " The door code registry was lost or found corrupt, so codes resume "
    "only once every entry with a lock has read its whole slot range "
    "again. A lock that cannot be reached keeps codes withheld until it "
    "is back online; exclude a permanently dead slot with the "
    "rental_control.set_slot_exclusion action. Enable disabled entries so "
    "their locks can be read, or clear their codes from the lock before "
    "deleting an entry."
)


def reconcile(allocator: AllocatorState) -> None:
    """Queue reconciliation using the transaction's final gate, not a snapshot."""
    from .registry_mutation import after_commit

    after_commit(allocator, lambda: _publish(allocator))


def finish_gate_change(allocator: AllocatorState) -> None:
    """Reset an empty gate and reconcile its committed notification lifecycle."""
    if not allocator._pending_adoption:
        allocator._gate_deadline = 0.0
        allocator._gate_warning_sent = False
    reconcile(allocator)


def _publish(allocator: AllocatorState) -> None:
    """Update an issued notice, or clear even a notice from an earlier process."""
    from .allocator import async_create

    if not allocator._pending_adoption:
        if slot_notifications.can_notify(allocator.hass):
            slot_notifications.async_dismiss(allocator.hass, GATE_NOTIFICATION_ID)
        return
    if not allocator._gate_warning_sent:
        return
    pending_count = len(allocator._pending_adoption)
    message = (
        "Rental Control is still waiting to read the door codes "
        f"already programmed in {pending_count} entries. Those entries "
        "issue no new door codes until that finishes. While any of their "
        "locks still has a slot that has not been read, no other "
        "entry issues new door codes either, because every entry "
        "shares one door code space. Review the Keymaster readiness "
        "status for affected entries."
        + (_REGISTRY_LOST_NOTICE if allocator._registry_lost else "")
    )
    async_create(
        allocator.hass,
        message,
        title=f"{NAME} code adoption pending",
        notification_id=GATE_NOTIFICATION_ID,
    )
