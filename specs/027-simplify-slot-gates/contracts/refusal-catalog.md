<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Refusal Catalog, Diagnostics and Repairs

This is the user-visible contract for FR-050 to FR-054 and the FR-031
report. PR 6a makes `event_overrides_helpers/set_refusals.py` the single
source of this catalog. PR 6b updates the Repair and its translations.

## Catalog (FR-050, FR-051)

The integration emits only these six refusal kinds. All six exist on
`main`, so none is added (FR-004). Each one holds
only its own slot (P4).

<!-- markdownlint-disable MD013 -->

| Kind | Ground (FR-003) | Applies to | Meaning | Resolves when | Operator action |
|------|-----------------|------------|---------|---------------|-----------------|
| `target_unmanaged` | 1 | set, update_times, clear, relocate, adopt | The slot is outside the entry's managed range or excluded | Never, by design. The slot belongs to the operator. | None. Change the range or exclusions if this is wrong. |
| `target_not_free` | 2 | set, relocate | The slot holds a current stay's code or an operator override | That stay ends, or the operator reverts the override | None |
| `lock_unavailable` | 3 | all | The lock is not linked or verified, or its Keymaster entities are unavailable or stale | Keymaster and the lock come back | Check the lock and Keymaster if this persists |
| `slot_unreadable` | 3 | set, relocate, adopt, reissue | RC cannot read the target slot to confirm it is safe. This is never raised for a clear (FR-013). | A read of the slot succeeds | Check the lock's connection if this persists |
| `target_fenced` | 4 | set, update_times, clear, relocate | Another RC operation on the slot is in flight | That operation settles, usually within the same refresh | None |
| `owner_changed` | 4 | set, update_times, clear, relocate, adopt | The plan changed between deciding and dispatching | The next refresh re-plans | None |

<!-- markdownlint-enable MD013 -->

Every other refusal string on `main` is removed or mapped to one of
these kinds (see [research.md R3](../research.md#r3-counts-and-target-catalog)).
A test asserts that every `report_set_refusal` call site passes a
catalog kind (FR-051).

### Reports that are not refusals

These never block a write or clear. They appear in diagnostics. The
ones marked "notification" also raise one notification.

| Report | Where | Meaning |
|--------|-------|---------|
| `code_reuse` | slot diagnostics; notification | The FR-031 comparison found a current stay's code reused in a second slot. Cause `stale_copy_cleared`: the stale copy is cleared, and an operator re-issue is advised because the former guest's PIN still opens the door. Cause `both_current`: neither code changes until an operator re-issue. |
| `registry_change_held` | entry diagnostics | One record group failed the registry consistency check and is retried from the next read (FR-032) |
| `clear_unconfirmed` | slot diagnostics; Repair (FR-053) | A stale slot's clear was dispatched, but no independent read confirms it yet. It is retried with escalation every refresh. It resolves when a read shows the slot empty. |
| `storage_unavailable` | entry diagnostics | Saving or loading the read evidence Store (evidence, reservations and collision reports) failed. Writes continue (R0). |
| `no_empty_slot` | plan diagnostics | Over capacity. The latest-starting upcoming stay waits for a slot. |
| `code_unavailable` | plan diagnostics; existing exhausted notification | The code space is exhausted, so no code can be generated |
| `identity_code_mismatch` | log (existing) | A different code was adopted for a known stay (an operator override) |

## Diagnostics (FR-052)

`coordinator_helpers/slot_write_diagnostics.annotate` adds three fields
to each managed-slot row of the config entry diagnostics:

| Field | Type | Value |
|-------|------|-------|
| `refusal_kind` | str or null | The active catalog kind |
| `refusal_resolution` | str or null | The "Resolves when" text for the kind |
| `refusal_refreshes` | int | Consecutive refreshes the kind has applied (0 when none) |

It also adds one optional field, `code_reuse`: a list of str holding
the cause of each open FR-031 report on the slot, one entry per report
(no code), absent when the slot has no open report.

The existing `last_set_refusal`, `last_update_times_refusal` and
`last_clear_refusal` fields are replaced by these fields. The entry
section adds `registry_change_held` (a count), `storage_unavailable`
(a bool) and, when present, `code_reuse_reports`: a list with the lock,
slot and cause of each open report on another entry's slot that names
one of this entry's current stays (no code).

## Logging (FR-054)

- RC logs one `WARNING` when a (slot, operation, kind) starts applying
  or changes kind. Repeats log at `DEBUG`.
- RC logs one `INFO` when the refusal resolves.
- Messages name the entry, lock, slot, operation, kind and resolution.
  They never name a guest or a code.

## Repair (FR-053)

The existing per-slot `door_code_missing` Repair in
`coordinator_helpers/door_code_alerts.py` is kept, with its issue ID and
its two-refresh streak (`MISSING_REFRESHES`). No new Repair is added.

<!-- markdownlint-disable MD013 -->

| Property | Value |
|----------|-------|
| Issue ID | `door_code_missing_<entry_id>_<slot>` (unchanged) |
| Translation keys | `door_code_missing` (unchanged) for a due guest. `stale_slot_not_cleared` (new text) for a stale slot. |
| Severity | warning. It is not fixable. |
| Raised for a due guest | The guest is current or starts within one day, and its code has not been confirmed in the slot for two refreshes. This holds whether a catalog kind refused the write or the write was dispatched and never confirmed (the lock is offline). |
| Raised for a stale slot | A catalog kind has refused the slot's clear, or the clear has been `clear_unconfirmed`, for two refreshes |
| Not raised | While a refusal applies to a guest that is not due. That refusal is logged and in diagnostics, and raises the Repair once the guest becomes due. |
| Placeholders | `entry_name`, `slot`, `reason` (the catalog kind, `clear_unconfirmed`, or `not_confirmed`), `resolution` (the catalog "Resolves when" text) |
| Removed when | The code or the clear is confirmed, the refusal resolves, the slot leaves the managed range, or the entry unloads |

<!-- markdownlint-enable MD013 -->

The stale-slot case replaces the clear-retry escalation notification.
The `adoption_withheld` Repair is removed, because the cycle-wide
withhold it reports no longer exists.

Strings change in `strings.json`, `translations/en.json` and
`translations/fr.json`. The removed translation keys are deleted in the
same PR. Neither text names a guest or a code.

## Documentation

The README gains a "Why a slot was not written" section listing the
six kinds, their meaning and resolution, in the same order as this
contract.
