<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Simplify Slot Gates

This feature bumps no existing schema. It adds:

- one shared Store file, `rental_control.read_evidence`, owned by the
  allocator (research R5);
- three in-memory structures on the shared allocator:
  `_retained_reads`, `_in_flight` and the collision reports.

The per-entry slot-mappings Store (`rental_control.slot_mappings.<entry_id>`)
is unchanged. The feature also removes several structures (see
[Removed state](#removed-state)).

## Slot read evidence (FR-040, FR-014, FR-013)

The evidence lives in two places:

- **Memory**: `DoorCodeAllocator._read_locks[entry_id]`, which already
  exists (`ObservedLock`, codes per slot, unknown slots) and gains a
  per-slot read stamp (`read_at` and `read_seq`, see
  [Observation order](#observation-order)), plus
  `EventOverrides._pending_clear_slots`, extended as shown below. A new
  shared map, `DoorCodeAllocator._retained_reads`, keyed by `(lock_key,
  slot)` and not by entry, with each distinct code kept as its own item
  (with its `read_at` and `read_seq`), holds the evidence kept for slots no
  entry's current link and range cover any more. It also holds an entry's
  codes from the moment main drops its `_read_locks` item until its section
  is applied again (see [Dropping `_read_locks`](#dropping-_read_locks)).
  The evidence Store keeps an in-memory mirror of the payload it saves.
- **Persisted**: the shared evidence Store `rental_control.read_evidence`
  (one file for all entries, Store version 1), which is new.

### Why a shared Store

The evidence must outlive the structures that main deletes:

- A lock-link switch runs `__init__._async_rebind_lock_link`, which
  calls `lock_link.async_rebind_slot_cache`, which calls
  `store.async_remove()` on the entry's slot-mappings Store.
- `coordinator_store_shell._async_load_slot_store_impl` replaces the
  loaded slot cache with an empty one on `cache_lock_changed`,
  `cache_corrupt` and `cache_load_failed`.
- Removing an entry ends its slot-mappings lifecycle, and no other entry
  loads that Store.

Each of these would drop what FR-040 and SC-008 keep. The evidence is
therefore split off into one Store that no entry's lifecycle, link
change or slot-cache outcome removes or replaces. Only the allocator
writes it, under the allocator lock. It adds no gate: its failures are
only reported (R0).

<!-- markdownlint-disable MD013 -->

| Field | Type | Meaning |
|-------|------|---------|
| `salt` | str | Random salt generated when the Store is first written and kept for the Store's lifetime. Every persisted code is encoded with `code_codec.encode_code(code, salt)`. The salt is stored here, so evidence decodes without the protected registry, even after registry loss. |
| `entries` | map entry ID → object | One section per entry with a lock, holding the evidence of its current link and range |
| `entries[e].lock_key` | str | Keymaster config entry ID of the linked lock the read covered |
| `entries[e].start_slot`, `entries[e].max_slots` | int | Managed range the read covered |
| `entries[e].slots` | map slot → object | One entry per managed, non-excluded slot that was read or is pending clear |
| `slots[n].code` | str or null | Last code read in the slot, encoded with `salt`. Null means read empty. |
| `slots[n].unreadable` | bool | The latest read could not prove the slot's content |
| `slots[n].read_at` | ISO time | When `code` was last read: the `observed_at` stamp of the `CycleObservation` that read it, taken when the slot states were sampled |
| `slots[n].pending_clear` | object or absent | Present while a clear is retained for retry (FR-012, FR-013) |
| `pending_clear.identity_key` | str or null | Reservation identity the slot held when the clear was planned |
| `pending_clear.since` | ISO time | First refresh that planned the clear. In memory the clear also holds `planned_seq` (see [Observation order](#observation-order)); it is not persisted. |
| `pending_clear.attempts` | int | Dispatches so far. This drives escalation (reset, then name and PIN) and the FR-053 count. |
| `retained` | list of objects | Evidence kept for slots no entry's current link and range cover (FR-040). Each item has `lock_key`, `slot`, `code` (encoded with `salt`) and `read_at`; a slot can hold several items with different codes. It belongs to no entry. |
| `in_flight` | list of objects | In-flight write reservations of every entry (FR-032), see below |
| `collisions` | list of objects | Open collision reports (FR-031), see below |

<!-- markdownlint-enable MD013 -->

### Rules

- **Writing the evidence.** `issuance_observation.track_read_lock` writes
  the evidence from every cycle's observation. A read-back after a reset
  counts as a read (FR-014). An unreadable slot keeps its prior `code`
  and gets `unreadable: true`. The allocator saves the Store with
  `async_delay_save` after a cycle changes it.
- **When a reservation ends.** Each `code` (and each handoff copy) stays
  in `recovery.unrecorded_lock_codes`, reserved against issuance, until
  one of these happens:
  1. any entry's read of the same `lock_key` shows that slot readable
     and without the code, in a read observed after the code's read
     (see [Observation order](#observation-order)). The end does not
     depend on which entry made the read. The observation order, not
     the time a cycle publishes, is compared, so an older observation
     processed late never ends newer evidence;
  2. no entry's managed range on that `lock_key` covers the slot any
     more. This is R0: a reservation outside every managed range is
     dropped. "Every entry" means every configured RC config entry
     linked to that lock, read from its merged config entry data and
     options, whether or
     not it has set up yet. Load order at startup therefore cannot
     drop a reservation (SC-008).
- **Observation order.** <a id="observation-order"></a>The allocator
  keeps a process-wide counter. `build_cycle_observation` takes the
  next value as `CycleObservation.observed_seq`, with an
  `observed_at` wall-clock stamp, when the slot states are sampled and
  before any await. Each recorded code keeps the `read_seq` and
  `read_at` of the last readable read that showed it, in
  `_read_locks`, `_retained_reads` and the mirror; an unreadable carry,
  a drop, a capture and a save keep the original stamp and never take
  the carrying cycle's. A pending clear takes the next value as
  `planned_seq` when it is planned, and an in-flight item takes one as
  `settled_seq` when it settles. "Observed after" compares these
  sequence numbers only, so a wall-clock adjustment never reorders
  reads. The counter restarts each process, so evidence, clears and
  in-flight items restored from the Store get sequence 0 and count as
  older than every read of the new process. `read_at` is kept for
  diagnostics and persistence only.
- **Restoring.** The Store is loaded once per process, in
  `allocator/singleton.async_get_or_create_allocator`, after
  `allocator.async_load()` returns, whatever its activation outcome, and
  before the allocator is published. Every entry's first cycle runs after
  that. `_retained_reads`, `_in_flight` and the collision reports are
  restored there. Every entry section's codes are also reserved there at
  once, as retained codes under the section's `lock_key`, so an entry
  that sets up late, fails setup or is disabled never leaves its codes
  unreserved during another entry's cycles; rules 1 and 2 apply to them
  meanwhile. Every loaded section is marked awaiting apply there, and
  keeps the mark until its entry's setup applies it, so rules 1 and 2
  reconcile it (see [Dropping `_read_locks`](#dropping-_read_locks))
  and a late setup never restores a code or clear a sibling's read has
  already ended. A section still keyed by a legacy lock slug, because a
  same-lock confirm committed while its entry was unloaded
  (`lock_link.slot_cache_confirmed`), is re-keyed there to the
  confirmed Keymaster ID before its codes are reserved. Rule 2 resolves
  a retained code's or waiting section's `lock_key` the same way before
  its range check, and never drops a code whose key it cannot resolve
  yet because the protected snapshot is not ready, so a sibling that
  sets up first cannot retire an unloaded entry's code under its old
  key. Each entry's section is applied when the entry sets up
  (including a reload), from the Store's in-memory mirror, and takes its
  codes back from `_retained_reads`:
  - if the section's `lock_key` is the entry's current lock, or a
    same-lock confirm explains the old key (`lock_link.slot_cache_confirmed`),
    it is restored into `_read_locks` and the pending clears, and slots
    outside the current range move to `_retained_reads`;
  - otherwise (the link changed, or the entry is now lockless) every
    code in it moves to `_retained_reads` under the section's
    `lock_key`, and its pending clears are released, because RC never
    reads or clears a lock that is no longer linked (FR-070).

  Setup applies the section only once. Main also drops the entry's
  `_read_locks` item on a reload before setup, on an in-place config
  change and on removal; each of those sites moves the codes to
  `_retained_reads` instead, and an in-place config change re-applies
  the section (see
  [Dropping `_read_locks`](#dropping-_read_locks)). A code is therefore
  reserved throughout a reload, including the window between the drop
  and the section's apply.
- **Slot-cache outcomes never touch evidence.** The slot cache's
  `cache_missing`, `cache_corrupt`, `cache_load_failed` and
  `cache_lock_changed` outcomes, and the `store.async_remove()` in
  `async_rebind_slot_cache`, replace or delete only the slot-mappings
  Store. A same-lock confirm re-keys the entry's section to the
  confirmed lock key, as `async_rekey_slot_store` does for the cache.
- **Reloads, link changes and removal.** A reload or restart never drops
  evidence (SC-008). A lock-link or range change releases owner and link
  bookkeeping as it does today. Codes for slots the entry no longer
  covers move to `_retained_reads` (persisted in `retained`) until rule
  1 or 2 ends them. RC never reads a lock that is no longer linked
  (FR-070), so after a switch only another entry linked to the old lock
  can end a retained code by rule 1. If no entry covers the slot, rule 2
  drops it at once. `track_read_lock` applies rule 1 to
  `_retained_reads` on every read, and the range check in
  `unrecorded_lock_codes` applies rule 2, so a retained code cannot
  outlive every reader of its lock. Unloading an entry captures its
  live state into its mirror section (see
  [Dropping `_read_locks`](#dropping-_read_locks)) and otherwise
  changes nothing in the Store. Removing an entry moves its section's
  codes to `retained` and drops the section and its pending clears, on every
  removal path, whether or not the registry commit succeeds; rule 2
  then drops any code no remaining entry covers. Neither unload nor
  removal ends an `in_flight` item (see below).
- **In-place config change.** The options listener changes an entry's
  range without a reload. `coordinator_config_shell._sync_lock_config`
  then rebuilds `EventOverrides`, which drops its pending clears, and
  `__init__`'s update listener calls `async_register_entry` when
  `recovery.needs_readoption` is true (a widened range). Setup, and
  with it the section's apply, does not run. So after
  `_sync_lock_config` the entry's evidence is re-applied with the setup
  rule above, against the new range. The first of the drop and the
  `EventOverrides` rebuild captures the entry's live state into its
  mirror section, whether or not the listener drops the item (a
  narrowed range skips `async_register_entry`), so from then on rules 1
  and 2 reconcile that section. The re-apply restores pending clears only
  from the reconciled mirror section, never from the old
  `EventOverrides`, so a clear a sibling's empty read ended in between
  does not come back. The entry's codes (its `_read_locks` item, or the
  codes the drop moved to `_retained_reads`) return to `_read_locks`
  for slots the new range covers.
  The re-apply runs whenever the listener dropped the `_read_locks`
  item or `_sync_lock_config` rebuilt `EventOverrides`.
  Codes of slots outside it move to `_retained_reads`, and their
  pending clears are released. An unreadable slot with a pending clear
  therefore keeps its code reserved and its clear retried across a
  range widen (US6).
- **Ending a pending clear.** `pending_clear` is removed in either case:
  - a read independent of RC's own write, observed after the clear's
    `planned_seq`, shows the slot empty (FR-012);
  - the plan selects the stay whose code the slot shows, so the slot
    is updated in place (FR-011, FR-013).
- **Storage failure.** A save failure is logged and shown in diagnostics
  (`storage_unavailable`). A load that fails or finds the Store corrupt
  is logged and shown the same way, and the Store starts empty; the next
  save writes the evidence then in memory. Neither ever withholds a
  write (R0). After a restart with lost evidence, the startup read
  reserves codes again (FR-014). Codes that no read has seen are handled
  by the FR-031 comparison.
- **Staged cycles.** `_retained_reads` and the collision reports join
  `_read_locks` in `registry_mutation._PROJECTED_FIELDS`. Like
  `_read_locks`, they change in a read, a re-issue or entry removal,
  which run on a staged allocator when the registry is protected. They
  also change on the live allocator at the three live drop sites, the
  setup apply and the in-place re-apply (see
  [Dropping `_read_locks`](#dropping-_read_locks)). Each of those holds
  `_mutation_lock`, which a protected cycle holds from its clone to its
  publish, so no staged publish can restore maps cloned before a live
  change. `clone_allocator` deep-copies them and `_publish_staged_state`
  copies them back only once the commit is acknowledged; a discarded
  staged allocator leaves them unchanged. `_in_flight` is not projected: a
  dispatch adds an item and a settle sets `settled_at` on the live
  allocator under `_lock`, outside any staged operation, and a wholesale
  publish would overwrite those. The staged clone shares the live
  `_in_flight` map, so a staged `select_code` honours every live
  reservation, but a staged operation never changes it: it queues the
  end of an item (a read or rule 2) with `after_commit`, and that
  action removes the live item only if it is still there and settled
  before that read. The Store is saved only from live state: a staged
  change queues its save with `after_commit`, and a live change saves
  at once. The delayed save serialises live state when it fires.
  `clone_allocator` copies the allocator shallowly, so a staged
  allocator shares the live evidence Store and its mirror. A staged
  operation therefore never edits the mirror directly: it queues its
  mirror edits (the reconciliation of waiting sections below, and a
  removal's section drop) with `after_commit`, ahead of its save.
  `_publish_after_commit_actions` runs them only after
  `_publish_staged_state`, so a rejected or discarded commit leaves
  the mirror unchanged.
- **Downgrade.** An older release never reads the new Store and leaves
  the file in place. The slot-mappings Store is unchanged, so it loads
  as before. After a later upgrade the file may be stale, so every
  restored item is ended or re-judged by the next read (rules 1 and 2,
  FR-011), and stale content never clears an eligible stay's code.

### Dropping `_read_locks`

Main drops an entry's `_read_locks` item at these sites. Each must move
the item's codes, including those carried for unreadable slots, to
`_retained_reads` under the lock key the read covered (the section's
`lock_key`) instead of dropping them:

<!-- markdownlint-disable MD013 -->

| Site | When it runs |
|------|--------------|
| `allocator.DoorCodeAllocator.async_register_entry` (`allocator.py`) | Every setup or reload (`__init__.async_setup_entry`, before the coordinator loads its slot store), and an in-place config change when `recovery.needs_readoption` is true (the update listener in `__init__.py`) |
| `lock_link_transition._Transition.publish_state` | Once a lock-link commit is acknowledged, before the entry reloads |
| `allocator_lifecycle._forget_removed_entry_gate` | Entry removal when the operation or snapshot is not ready, or the registry commit fails |
| `allocator_lifecycle._mark_entry_removed_unlocked` | Entry removal that commits |
| `issuance_observation.track_read_lock` | A cycle whose observation has no lock |

<!-- markdownlint-enable MD013 -->

Rules:

- The move runs where the drop runs today. `async_register_entry`,
  `publish_state` and `_forget_removed_entry_gate` change the live
  allocator under `_lock`, so their move is a live change and saves at
  once. It must also hold `_mutation_lock`, taken before `_lock`, as
  `issuance` does around a protected cycle's clone, commit and
  publish. `publish_state` runs inside a commit that already holds it
  (`operation_lock_held`), and so does a protected removal;
  `async_register_entry` takes it. The setup apply and the in-place
  re-apply, which move codes back, take it too. Otherwise a cycle
  cloned before the move could publish the old maps over it, and the
  entry's next read of a smaller range would drop a code a sibling
  still covers. `_mark_entry_removed_unlocked` in a protected removal and
  `track_read_lock` in a protected cycle run on a staged allocator, so
  their move follows the staged-cycle rule above: it is published with
  the projected fields, and its save is queued with `after_commit`.
- Capture: whenever an entry's live evidence leaves memory (unload,
  before the coordinator and its `EventOverrides` are disposed; a live
  drop; or a `_sync_lock_config` rebuild of `EventOverrides`), its live
  state (its `_read_locks` item and pending clears) is written, under
  `_mutation_lock` and `_lock`, into its mirror section, which is then
  marked awaiting apply. A section already awaiting apply is never
  overwritten, so a later drop with no coordinator loaded, or a rebuild
  after a drop, keeps the mirror's reconciled copy and its clears.
  Until the section is applied again, a save writes the mirror's copy
  of it, with its pending clears, not the emptied `_read_locks` item:
  for an entry with no `_read_locks` item the mirror's section is its
  live state. A removal then drops the section (see Reloads, link
  changes and removal).
- The codes return to `_read_locks` when the section is applied at
  setup or re-applied after an in-place config change. A read that
  finds one of the entry's slots unreadable on the same lock also
  takes the slot's code back: `_carried_codes` carries the entry's own
  code, the one its prior `_read_locks` item or its mirror section
  holds for the slot, with its original stamp, from `_retained_reads`
  as it does from a prior `_read_locks` item. It never takes another
  retained code for the slot, which stays reserved, so the section
  never loses an unreadable slot's code and never adopts another
  section's.
- Rules 1 and 2 keep ending these codes while they are retained. They
  also reconcile every entry section in the mirror that awaits its
  apply, whether or not a retained item for the slot remains (two
  entries' sections can hold the same lock and slot, and applying one
  removes the shared retained item). Applying a section moves into
  `_read_locks` only the retained item with that section's code, so a
  different code another waiting section holds for the slot stays
  reserved. A retained item another waiting section also holds stays
  until that section is applied or reconciled too, and keeps the newest
  `read_seq` and `read_at` any holder contributed. A readable read of a
  `lock_key` observed after a section's code's `read_seq` removes that
  code for the slot from the section if the read does not show it, and
  when the read shows the slot empty and was observed after the
  clear's `planned_seq` it also ends the section's pending clear, since the
  read is independent of RC's write (FR-012). Rule 2 removes from such a
  section any slot no configured entry's range covers. The apply therefore
  never restores a code or a clear that another entry's read or a range
  retirement has already ended.

## In-flight write reservation (FR-032)

In memory the reservations live in a new field,
`DoorCodeAllocator._in_flight: dict[str, InFlightWrite]`, keyed by the
plain code, because the reservation is global across entries. They are
persisted in the shared evidence Store's `in_flight` list, with each code
encoded with the Store's `salt`. Because that Store belongs to no entry,
unloading or removing the entry that dispatched a write never deletes its
reservation.

| Field | Type | Meaning |
|-------|------|---------|
| `entry_id` | str | Entry that dispatched the write |
| `lock_key` | str | Linked lock |
| `slot` | int | Target slot |
| `code` | str | Encoded code (persisted form) |
| `dispatched_at` | ISO time | When the write was dispatched |
| `settled_at` | time or null | In memory only, never persisted. When the dispatch settled (acknowledged, failed or raised), with its `settled_seq`. Null while the write is unsettled. |

Rules:

- The reservation is added under the allocator lock before
  `async_fire_set_code` is dispatched. `issuance.select_code` excludes
  it for every entry.
- `settled_at` is set in a `finally` around the `async_fire_set_code`
  call, so an acknowledged, failed or raising dispatch all settle it.
  The settle also takes `settled_seq`, and "taken after `settled_at`"
  below compares the read's `observed_seq` with it (see
  [Observation order](#observation-order)).
- It ends at the first readable read of its own `lock_key` and `slot`
  taken after `settled_at`: a read that either records the code (the
  evidence rule takes over) or shows it absent. A read that leaves the
  slot unreadable never ends it, however long after the settle it is
  taken, and neither does a read of another lock or slot, or a read
  taken while the write is unsettled.
- It is added whatever the state of the protected registry snapshot. A
  record change held back by FR-032 never removes it.
- Unloading or removing the entry that dispatched it does not end it.
- Rule 2 of the evidence applies once it is settled: it is dropped when
  no configured entry's managed range on its `lock_key` covers its
  `slot` (R0), using the same range check over merged config data and
  options. RC never reads a lock no entry links (FR-070), so without
  this an item whose writer was removed or switched away could never
  end. Nothing else ends it.
- A restart restores every reservation in the Store, whichever entry
  wrote it, in `async_get_or_create_allocator` after
  `allocator.async_load()` returns, whatever its activation outcome. This
  runs before any entry's first cycle, so setup order cannot let one
  entry issue another's unsettled code (SC-008). A restored item counts
  as settled at restore, with `settled_seq` 0, because no write
  survives the process. A reload
  keeps the item in memory.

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

A read creates the report. It is kept in memory on the allocator and
persisted in the shared evidence Store's `collisions` list, so it is not
rebuilt from reads and outlives the read that found it. One report is
kept per slot, reused code and set of affected stays, so a slot can
hold more than one open report: a `stale_copy_cleared` report stays
open after the slot clears, and a later collision in that slot adds a
second report. A collision matches an open report only when the slot,
the code, the rule and the complete set of affected current stays
equal the report's, each stay matched through its reservation's
`fingerprint_history` so an extension or shortening is the same stay
(the match also updates the stored `identity_key`). One whose stay set
differs, because it involves a new stay (for example after a PIN
override gives a new stay the same code) or one of the report's stays
has ended (a `both_current` pair becoming a stale copy), adds its own
report and notification.

<!-- markdownlint-disable MD013 -->

| Field | Type | Meaning |
|-------|------|---------|
| `report_id` | str | Stable random ID, generated when the report is created and persisted with it. It keys the report's notification. |
| `entry_id` | str | Entry whose managed slot the report names |
| `lock_key` | str | Lock |
| `slot` | int | Slot whose content reuses a current stay's code |
| `rule` | `stale_copy_cleared` or `both_current` | Which R0 rule applied |
| `stays` | list of objects | The affected current stays: the stay whose code the stale slot held, or both current stays. Each has `identity_key`, the `entry_id` whose calendar lists it, `ends_at` (the buffered end, its end plus `code_buffer_after`, that the entry's calendar last showed), its `start`, `slot_name` and booking `aliases` for rematching, and `ended` (bool). |
| `code` | str | The reused code, encoded with the Store's `salt`. It is never shown. |
| `since` | ISO time | First refresh that found it |
| `notified` | bool | The notification for this report was shown |

<!-- markdownlint-enable MD013 -->

Rules:

- Each open report appears in its slot's diagnostics (one `code_reuse`
  cause per report). It also appears in the entry diagnostics of every
  other existing entry that owns one of its stays, with its lock, slot
  and cause, so removing the reported slot's entry never hides a report
  another entry's current stay keeps open.
- Each report raises one persistent notification of its own (FR-031:
  one notification per report), keyed by its `report_id`, so a second
  report on the same slot never replaces the first. The notification
  names the slot and never codes or guests. It is shown
  once: it is raised only while `notified` is false, and `notified` is
  set true when it is raised. On a staged cycle the report is new on
  the staged allocator, so the notification and the `notified` flag
  are queued together with `after_commit`: the action raises the
  notification and sets `notified` on the live report only once the
  commit is acknowledged. A live cycle does both at once. Either way
  setting `notified` saves the evidence Store.
- It ends only when the reuse is resolved by an operator re-issue (an
  affected stay no longer holds the reported `code` because it was
  re-issued) or when every affected current stay has ended (FR-031).
  Clearing the stale slot does not end a `stale_copy_cleared` report,
  because the former guest's PIN still opens the door, and no later read
  ends it.
- A restart restores it in `async_get_or_create_allocator` with the rest
  of the Store. Diagnostics show it again, and `notified` keeps the
  notification from being shown twice. Its end is checked by
  `code_reuse.end_resolved_reports`. Registry ownership is not used as
  evidence, because an ended stay can keep an owner and a current stay
  can lack one during recovery. Only these mark a stay ended or the
  reuse resolved:
  - the cycle of the stay's own `entry_id`, built from a successful
    calendar refresh, finds the stay's buffered window has passed, or
    no longer lists the stay and its `ends_at` has passed. The stay is
    first matched through the reservation's `fingerprint_history`, as
    the existing rematch does, because an extension or shortening
    changes `identity_key`; a match updates `identity_key` to the
    current fingerprint. That cycle also updates `ends_at` while it
    lists the stay. Each stay in a report also persists its start,
    slot name and booking aliases (`extract_booking_aliases`), so it
    can be rematched without the slot cache. A stay the cycle finds
    neither by key nor through `fingerprint_history` counts as no
    longer listed only when no listed reservation shares its aliases,
    or its slot name and start; otherwise its status is unknown (as
    after a lost slot cache, or in a lockless cycle) and the report
    stays open.
    `allocator/issuance` runs the check in each entry's cycle after the
    comparison, for that entry's stays in every open report;
  - entry removal (`_mark_entry_removed_unlocked` and
    `_forget_removed_entry_gate`, whether or not the commit succeeds)
    marks every stay of the removed entry ended;
  - an operator re-issue of an affected stay completes
    (`allocator/reissue`), which resolves the reuse.

  While a stay's entry has not set up, or its calendar refresh fails,
  the stay's status is unknown and `ended` stays unchanged, so the
  report stays open. The report ends when every stay is `ended` or the
  reuse is resolved.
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
