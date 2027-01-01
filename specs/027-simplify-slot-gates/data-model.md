<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Simplify Slot Gates

This feature adds no new Store file and no schema version bump. It adds
two things:

- one optional section to each entry's existing slot-mappings Store;
- two in-memory structures on the shared allocator.

It also removes several structures (see
[Removed state](#removed-state)).

## Slot read evidence (FR-040, FR-014, FR-013)

The evidence lives in two places:

- **Memory**: `DoorCodeAllocator._read_locks[entry_id]`, which already
  exists and keeps its shape (`ObservedLock`, codes per slot, unknown
  slots), plus `EventOverrides._pending_clear_slots`, extended as shown
  below. A new shared map, `DoorCodeAllocator._retained_reads`, keyed
  by `(lock_key, slot)` and not by entry, holds the evidence an entry
  keeps for slots it no longer covers after a link or range change.
- **Persisted**: the `read_evidence` key of
  `rental_control.slot_mappings.<entry_id>`, which is new.

<!-- markdownlint-disable MD013 -->

| Field | Type | Meaning |
|-------|------|---------|
| `salt` | str | Random salt generated when the key is first written and kept for the entry's lifetime. Every persisted code is encoded with `code_codec.encode_code(code, salt)`. The salt is stored here, so evidence decodes without the protected registry, even after registry loss. |
| `lock_key` | str | Keymaster config entry ID of the linked lock the read covered |
| `start_slot`, `max_slots` | int | Managed range the read covered |
| `slots` | map slot → object | One entry per managed, non-excluded slot that was read or is pending clear |
| `slots[n].code` | str or null | Last code read in the slot, encoded with `salt`. Null means read empty. |
| `slots[n].unreadable` | bool | The latest read could not prove the slot's content |
| `slots[n].read_at` | ISO time | When `code` was last read |
| `slots[n].pending_clear` | object or absent | Present while a clear is retained for retry (FR-012, FR-013) |
| `pending_clear.identity_key` | str or null | Reservation identity the slot held when the clear was planned |
| `pending_clear.since` | ISO time | First refresh that planned the clear |
| `pending_clear.attempts` | int | Dispatches so far. This drives escalation (reset, then name and PIN) and the FR-053 count. |
| `retained` | list of objects | Evidence kept for slots the entry no longer covers (FR-040). Each item has `lock_key`, `slot`, `code` (encoded with `salt`) and `read_at`. |
| `in_flight` | list of objects | In-flight write reservations this entry dispatched (FR-032), see below |

<!-- markdownlint-enable MD013 -->

### Rules

- **Writing the evidence.** `issuance_observation.track_read_lock` writes
  the evidence from every cycle's observation. A read-back after a reset
  counts as a read (FR-014). An unreadable slot keeps its prior `code`
  and gets `unreadable: true`.
- **When a reservation ends.** Each `code` (and each handoff copy) stays
  in `recovery.unrecorded_lock_codes`, reserved against issuance, until
  one of these happens:
  1. any entry's read of the same `lock_key` shows that slot readable
     and without the code. The end does not depend on which entry made
     the read;
  2. no entry's managed range on that `lock_key` covers the slot any
     more. This is R0: a reservation outside every managed range is
     dropped. "Every entry" means every configured RC config entry
     linked to that lock, read from its merged config entry data and
     options, whether or
     not it has set up yet. Load order at startup therefore cannot
     drop a reservation (SC-008).
- **Reloads and link changes.** A reload or restart never drops evidence
  (SC-008). A lock-link or range change releases owner and link
  bookkeeping as it does today. Codes for slots the entry no longer
  covers move from its `slots` to `_retained_reads` (persisted in its
  `retained`) until rule 1 or 2 ends them. RC never reads a lock that
  is no longer linked (FR-070), so after a switch only another entry
  linked to the old lock can end a retained code by rule 1. If no entry
  covers the slot, rule 2 drops it at once. `track_read_lock` applies
  rule 1 to `_retained_reads` on every read, and the range check in
  `unrecorded_lock_codes` applies rule 2, so a retained code cannot
  outlive every reader of its lock. When an entry is removed, its
  retained items go with its Store. Any entry that still covers the
  slot holds the code in its own evidence.
- **Ending a pending clear.** `pending_clear` is removed in either case:
  - a read independent of RC's own write shows the slot empty (FR-012);
  - the plan selects the stay whose code the slot shows, so the slot
    is updated in place (FR-011, FR-013).
- **Storage failure.** A save failure is logged and shown in diagnostics
  (`storage_unavailable`). It never withholds a write (R0). After a
  restart with lost evidence, the startup read reserves codes again
  (FR-014). Codes that no read has seen are handled by the FR-031
  comparison.
- **Downgrade.** An older release ignores the key and drops it on its
  next save. The slot-mappings schema stays at `STORE_SCHEMA_VERSION`
  2, so `normalize_loaded_store` still accepts the payload.

## In-flight write reservation (FR-032)

In memory the reservations live in a new field,
`DoorCodeAllocator._in_flight: dict[str, InFlightWrite]`, keyed by the
plain code, because the reservation is global across entries. Each entry
persists the reservations it dispatched as a list in its
`read_evidence.in_flight`, with each code encoded with that entry's
`salt`. On setup each item is decoded and inserted by code. If two
entries restore the same code, the later `dispatched_at` wins. The code
stays reserved either way.

| Field | Type | Meaning |
|-------|------|---------|
| `entry_id` | str | Entry that dispatched the write |
| `lock_key` | str | Linked lock |
| `slot` | int | Target slot |
| `code` | str | Encoded code (persisted form) |
| `dispatched_at` | ISO time | When the write was dispatched |

Rules:

- The reservation is added under the allocator lock before
  `async_fire_set_code` is dispatched. `issuance.select_code` excludes
  it for every entry.
- It ends on the first read taken after the write settles (acknowledged
  or failed). By then, that read has either recorded the code (the
  evidence rule takes over) or shown it absent.
- It is added whatever the state of the protected registry snapshot. A
  record change held back by FR-032 never removes it.
- A reload or restart restores it from the Store before the entry's
  first cycle, so an unsettled write's code stays reserved (SC-008).

## Held record change (FR-032)

This is in memory only and rebuilt every cycle.

| Field | Type | Meaning |
|-------|------|---------|
| `code_ref` | str | Salted record reference (never the code) |
| `group` | str | Dependency group, for example one forced re-issue's old and new record |
| `check` | str | Failing sub-check name from `failed_transition_check` |
| `refreshes` | int | Consecutive refreshes this group was held |

Rules:

- A held group commits nothing.
- Every other group in the transaction commits.
- The next cycle rebuilds the group from its fresh read, which either
  commits it or supersedes it.

Diagnostics report the group as `registry_change_held`, which is not a
refusal.

## Per-slot refusal state (FR-052 to FR-054)

This is in memory and replaces `EventOverrides._set_refusals`. The
streak counts in `door_code_alerts` move here.

| Field | Type | Meaning |
|-------|------|---------|
| `slot` | int | Managed slot |
| `operation` | `set`, `update_times`, `clear`, `relocate`, `adopt` or `reissue` | Refused operation |
| `kind` | catalog kind | One of the six kinds in the [refusal catalog](contracts/refusal-catalog.md) |
| `refreshes` | int | Consecutive refreshes this kind applied. It resets when the kind changes or clears. |
| `due` | bool | The slot's guest is current or starts within one day, or the slot is stale |
| `logged` | bool | A warning was logged for this (slot, operation, kind) |

Rules:

- A refresh that no longer refuses the slot deletes its state, and with
  it the Repair.
- A refresh that changes `kind` restarts the count and logs again.

## Collision report (FR-031)

This is in memory and rebuilt from reads. One report is kept per slot.

| Field | Type | Meaning |
|-------|------|---------|
| `lock_key` | str | Lock |
| `slot` | int | Slot whose content reuses a current stay's code |
| `rule` | `stale_copy_cleared` or `both_current` | Which R0 rule applied |
| `since` | ISO time | First refresh that found it |

Rules:

- The report appears in that slot's diagnostics.
- It raises one persistent notification per entry, shown once, that
  names slots and never codes or guests.
- It ends when the reuse is resolved (re-issue or clear) or the affected
  current stays end.
- The regenerate rule is not reported. It is ordinary code generation.

## Removed state

| Structure | Location | Removed in |
|-----------|----------|------------|
| `_pending_adoption` (as an issuance gate), `_pending_adoption_slots` | allocator | PR 3c |
| `_observed_locks` lock-hold tracking | `allocator/lock_holds` | PR 3d |
| `_readoption_barriers` and the snapshot section `adoption_barriers` | `allocator/adoption_barriers` | PR 3e. The loader ignores the section and the next commit drops it. |
| Fallback stale-bookkeeping results | `keymaster_owner_fallback`, `keymaster_owner_fallback_evidence` | PR 4b, 4c |
| Release-proof and sibling-fence derivations | `allocator/registry_owner_release_proofs`, `allocator/sibling_fences` | PR 4h, 4i |
| `_blocked_cycle_reports` | `coordinator_helpers/withheld_cycles` | PR 6b |
| `_escalated`, `_retry_counts` for clears | `event_overrides` | PR 6b. Folded into `pending_clear.attempts`. |

## State transitions: managed slot

| From | Event | To |
|------|-------|----|
| Empty | Plan selects a stay; write dispatched (FR-020) | Selected |
| Selected | Stay's dates or times change | Selected (updated in place, never cleared first) |
| Selected | Stay ends or plan drops it | Stale |
| Stale | Refresh finds it (FR-010) | Pending clear |
| Pending clear | Read shows an eligible stay's code, not confirmed elsewhere (FR-011) | Selected (clear cancelled) |
| Pending clear | Lock does not confirm, or slot unreadable | Pending clear (retried and escalated every refresh, FR-012, FR-013) |
| Pending clear | Read independent of RC's write shows it empty | Empty |

A slot's refusal state is independent of these states. Only the six
catalog kinds can hold a transition, and each holds only its own slot.
