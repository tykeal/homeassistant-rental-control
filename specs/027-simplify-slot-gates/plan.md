<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Simplify Slot Gates

**Branch**: `027-simplify-slot-gates-plan` | **Date**: 2027-01-01 |
**Spec**: [spec.md](spec.md) | **Tracking**: #1050

## Summary

RC has grown 29 write and clear refusal kinds, plus several whole-cycle
and whole-entry withholding causes. Most of them refuse because RC's own
records disagree with what the lock shows. Twelve production incidents
left stale slots uncleared or guests without codes. This plan removes
or reduces every such rule to the four permitted grounds (FR-003):

1. outside the managed range;
2. a current stay's code or an operator override;
3. the lock or the target slot is unavailable;
4. the plan changed, or another operation is in flight.

It also makes a fresh read of each slot authoritative over bookkeeping.

No gate is added. The work deletes nine modules and cuts the Appendix A
code by at least 30% (SC-007). It shrinks the refusal catalog from 29
kinds to **6** existing kinds (SC-006). It ships as **26 small PRs**,
each under about 400 changed non-test lines, in the seven spec phases
(FR-080 to FR-082).

See these artifacts:

- [research.md](research.md): the full rule inventory (R2), counts and
  target catalog (R3), and the per-phase decisions (R4 to R10);
- [data-model.md](data-model.md): persisted read evidence, in-flight
  reservations and refusal state;
- [contracts/refusal-catalog.md](contracts/refusal-catalog.md): kinds,
  diagnostics and the Repair;
- [quickstart.md](quickstart.md): commands and the incident replay
  scenarios.

## Technical Context

- **Language/Version**: Python >=3.14.2.
- **Primary Dependencies**: Home Assistant 2026.11 and Keymaster
  (unchanged).
- **Storage**: one new shared `Store`, `rental_control.read_evidence`,
  owned by the allocator and independent of every entry's slot-mappings
  Store and lifecycle, holds the read evidence, retained codes, in-flight
  reservations and collision reports (research R5). The slot-mappings
  Store is unchanged, with no schema version bump. The protected code
  registry v2 snapshot keeps its format. Its `adoption_barriers` section
  is ignored, then dropped.
- **Testing**: pytest with pytest-homeassistant-custom-component
  (`uv run pytest tests/`), mypy, ruff and interrogate through `prek`.
- **Target Platform**: the Home Assistant async runtime.
- **Project Type**: Home Assistant custom integration
  (`custom_components/rental_control/`).
- **Performance Goals**: no extra lock reads. The evidence Store is
  saved with `async_delay_save`, so the refreshes of every entry
  coalesce into at most one small write per save delay. The FR-031
  comparison is one set intersection per lock per refresh.
- **Constraints**:
  - No PINs or guest names in logs, diagnostics, Repairs or
    notifications.
  - A storage failure never blocks a write (R0).
  - Lockless entries are never gated (P6).
  - v4.x Store payloads load unchanged.
- **Scale/Scope**: a few RC entries per install, up to about 30 managed
  slots per lock, and several entries per lock.

## Constitution Check

*Gate: checked before Phase 0 research and again after Phase 1 design.*

<!-- markdownlint-disable MD013 -->

| Principle | Before research | Post-design |
|---|---|---|
| I: quality and tests | PASS: every PR adds regression tests for its incidents (quickstart scenarios 1 to 23). Tests that only assert a removed refusal are rewritten to assert the new behaviour (FR-061). | PASS: test strategy listed per PR. 100% docstring coverage kept. mypy is clean. |
| II: atomic commits | PASS: one phase per PR, never two phases in one PR (FR-080). Inventory status updates go in the same PR, as FR-062 requires. They are spec data, not a tasks list. | PASS: additive safety (the FR-031 comparison, FR-014 reservations) lands before the gate it replaces, so each PR is releasable alone (FR-081). |
| III: SPDX/REUSE | PASS: headers on every new file | PASS |
| IV: hooks | PASS: no bypass | PASS: `prek run --all-files` is in the quickstart |
| V: DCO and co-authorship | PASS | PASS: this stage makes one signed docs commit |
| VI: consistent UX | PASS: one catalog and one Repair pattern, with actionable resolution text | PASS: the Repair names the entry, slot and resolution only. Diagnostics fields are documented in the contract. |
| VII: performance | PASS: nothing new on the event loop. The Store save already happens. | PASS: PR 3b extends `tests/integration/test_verified_identity_performance.py` for the comparison. PR 2 measures the save size. |

<!-- markdownlint-enable MD013 -->

No constitution exception is needed.

## Project Structure

### Documentation (this feature)

```text
specs/027-simplify-slot-gates/
├── spec.md
├── checklists/requirements.md
├── plan.md                    # this file
├── research.md                # R0–R12, inventory in R2
├── data-model.md
├── contracts/refusal-catalog.md
└── quickstart.md
```

### Source code touched (all paths exist on `main` unless marked new)

```text
custom_components/rental_control/
├── coordinator_helpers/
│   ├── coordinator_reservation_shell.py   # 1a: unreadable pending clear
│   ├── coordinator_store_shell.py         # 2: apply evidence by lock key
│   ├── lock_link.py                       # 2: rebind keeps evidence
│   ├── code_allocation.py                 # 3a: no cycle gate
│   ├── adoption_gate.py                   # 3a: reduced to diagnostics
│   ├── unreadable_slots.py                # 3a, 6b
│   ├── rotation_guard.py                  # 4f
│   ├── reissue.py                         # 5e
│   ├── door_code_alerts.py                # 3c, 6b: Repair reasons
│   ├── withheld_cycles.py                 # 6b: removed
│   ├── slot_write_diagnostics.py          # 6a
│   └── coordinator_setup_shell.py         # 7
├── reconciliation/desired.py              # 1a, 4d
├── event_overrides.py                     # 1a, 2, 5a
├── event_overrides_helpers/
│   ├── shell_apply.py                     # 4f
│   ├── shell_apply_clear.py               # 1b
│   ├── shell_compat.py                    # 1b, 4f, 6b
│   └── set_refusals.py                    # 4e, 6a: catalog
├── keymaster_services.py                  # 1b, 4f
├── keymaster_date_services.py             # 4f
├── keymaster_ownership_reports.py         # 4f: removed
├── keymaster_operations.py                # 4f, 5a
├── keymaster_operation_validation.py      # 4f
├── keymaster_operation_fences.py          # 5a
├── keymaster_slot_read_truth.py           # 4a, 5a
├── keymaster_owner_fallback.py            # 4a, 4b: removed
├── keymaster_owner_fallback_evidence.py   # 4a, 4c: removed
├── keymaster_owner_relocation.py          # 4e
├── keymaster_owner_relocation_evidence.py # 4e
├── keymaster_feedback_listener.py         # 7
├── startup_readability.py                 # 7
├── state_handlers.py                      # 7
├── __init__.py                            # 2: removal retains codes
├── strings.json, translations/*.json      # 6b
└── allocator/
    ├── evidence_store.py                  # 2: new, shared evidence Store
    ├── singleton.py                       # 2, 3b, 5d: restore at creation
    ├── issuance.py, issuance_observation.py  # 1c, 3a, 3b, 5d
    ├── recovery.py                        # 3a, 3c
    ├── lock_holds.py                      # 3d: removed
    ├── adoption_barriers.py, barrier_repairs.py  # 3e: removed
    ├── adoption.py                        # 4g, 5e
    ├── release_guard.py                   # 4g
    ├── unfenced_relocation.py             # 4g: removed
    ├── registry_owner_release_proofs.py   # 4h: removed
    ├── sibling_fences.py                  # 4i: removed
    ├── registry_safety_transitions.py     # 4h, 5b
    ├── registry_snapshot_owner_transitions.py, owner_transitions.py  # 5b
    ├── registry_commit.py, protection_gate.py  # 5b, 5c
    ├── allocator.py                       # 5c, 5d
    ├── reissue_holds.py, reissue_service.py, reissue_preview.py  # 3c, 5e
README.md                                  # 6b: catalog section
releasenotes/notes/                        # one note per behaviour PR
tests/integration/test_slot_gate_incidents.py  # new; grows per PR
```

## Implementation PRs

Size counts changed non-test lines (added plus deleted) and is an
estimate. Every PR does five things:

- updates the **Status** column of [research.md R2](research.md#r2-rule-inventory)
  for the rules it changes (FR-062);
- adds its quickstart scenarios;
- rewrites or deletes tests that assert a removed kind (FR-061);
- adds a reno note when users see a change (FR-081);
- keeps `uv run pytest tests/` green.

Each PR is releasable on its own. The order below is also the merge
order, except that Phase 7 may land at any time: 1a → 1b → 1c → 2 →
3a → 3b → 3c → 3d → 3e → 4a → 4b → 4c → 4d → 4e → 4f → 4g → 4h → 4i →
5a → 5b → 5d → 5c → 5e → 6a → 6b. PR 5d merges before 5c, because 5c
lets a write proceed while its record change is held, and FR-032 needs
the in-flight reservation to exist before such a write is dispatched.

### Phase 1: Clears always land (FR-010 to FR-016)

**PR 1a: Retry unreadable and read-judged pending clears**, about 250
lines.

- Scope:
  - `_observe_managed_slots` keeps `PENDING_CLEAR` for an `UNKNOWN`
    slot.
  - `_classify_slot` emits `RETRY_CLEAR`, never BLOCKED, for such a
    slot (C04, P02).
  - A pending clear is judged by its last-read content. If the content
    is an eligible stay's code that no other selected slot confirms,
    the slot is matched to that stay and the clear is cancelled. This
    removes `protected_active_pending_clear` (C03).
  - At full capacity, a kept current stay makes the latest-starting
    upcoming stay overflow (P05).
- Dependencies: none.
- Tests: scenarios 12 (clear part) and 13. Rewrite the
  `protected_active_pending_clear` assertions in
  `tests/unit/test_reconciliation*.py` as selection assertions.

**PR 1b: One unconditional stale-clear path**, about 300 lines.

- Scope:
  - `clear_owner_arguments` sends every clear without a planned owner
    through `_apply_expired_clear` (C02).
  - The name check in `_clear_targets_verified` is dropped (W32, clear
    part).
  - Escalation retries keep the slot's identity and last-read content
    (C07).
  - Confirmation requires a read independent of RC's own text write.
    A wrong empty echo heals on the next read (C08, FR-015).
  - A stale copy of a live code is cleared without touching the live
    record (FR-016).
- Dependencies: 1a.
- Tests: scenarios 5, 8, 11 (clear part), 16 and 17. Pin C05 and C06
  as kept removed. Update `test_stale_slot_clear_guards.py`.

**PR 1c: Reserve every read code until a read shows it absent**, about
150 lines.

- Scope: `track_read_lock` records reset read-backs as read evidence.
  `unrecorded_lock_codes` reserves them until a read of the same lock
  shows them gone, or no managed range covers the slot (FR-014, R0).
- Dependencies: 1b.
- Tests: scenario 15, plus a unit test in `tests/unit/test_registry_recovery.py`.

### Phase 2: Persist read evidence (FR-040)

**PR 2: Persist slot read evidence and pending clears**, about 390
lines. If the evidence Store and its survival paths run well over, the
PR splits into further Phase 2 PRs (FR-082).

- Scope:
  - Add the shared evidence Store `rental_control.read_evidence`
    (new `allocator/evidence_store.py`: build, normalise, delayed save)
    per [data-model.md](data-model.md). The slot-mappings Store is
    unchanged.
  - Persist codes encoded with the Store's `salt`.
  - Load it once in `singleton.async_get_or_create_allocator`, after
    `allocator.async_load()` returns whatever its outcome and before any
    entry's first cycle, restoring `_retained_reads` and reserving every
    entry section's codes at once, so an entry that sets up late, fails
    or is disabled never leaves its codes unreserved.
  - Apply each entry's section on setup in `coordinator_store_shell`, by
    lock key and independently of the slot-cache outcome
    (`cache_lock_changed`, `cache_corrupt`, `cache_load_failed`): the
    current lock restores `_read_locks` and the pending clears; another
    lock moves the codes to `_retained_reads`.
  - `lock_link.async_rebind_slot_cache` keeps removing only the slot
    cache, and a same-lock confirm re-keys the entry's section with it.
  - Removing an entry moves its section's codes to `retained` and drops
    its pending clears, on every removal path, including a failed
    commit or a snapshot that is not ready.
  - Every site that drops an entry's `_read_locks` item moves its codes
    to `_retained_reads` instead (data-model.md, Dropping
    `_read_locks`): `allocator.async_register_entry` (every setup or
    reload, and an in-place config change when
    `recovery.needs_readoption` is true),
    `lock_link_transition._Transition.publish_state`,
    `allocator_lifecycle._forget_removed_entry_gate`,
    `_mark_entry_removed_unlocked` and the lockless branch of
    `track_read_lock`. Unload, a live drop and an `EventOverrides`
    rebuild capture the entry's live state (codes and pending clears)
    into its mirror section once; startup marks every loaded section
    the same way. The section is then left unchanged except by rules 1
    and 2 (ordered by an observation sequence, per distinct code) until
    it is applied again, and `_carried_codes` takes an
    unreadable slot's code back from `_retained_reads`. This closes the
    reload window between the drop and the section's apply. Live moves,
    the setup apply and the in-place re-apply hold `_mutation_lock`, so
    no staged cycle publishes older maps over them, and a retained code
    that another entry's read ends is also ended in the mirror's
    section. Rules 1 and 2 reconcile every waiting mirror section even
    when no retained item remains; a staged cycle queues those mirror
    edits with `after_commit`, since `clone_allocator` shares the Store.
    A section keyed by a legacy slug that a committed same-lock confirm
    explains is re-keyed at load, and rule 2 resolves keys the same way.
  - An in-place range change runs no setup, so after
    `coordinator_config_shell._sync_lock_config` rebuilds
    `EventOverrides` the entry's evidence is re-applied against the new
    range by the setup rule, with pending clears taken only from the
    reconciled mirror section.
  - Add `_retained_reads` and the collision reports to
    `registry_mutation._PROJECTED_FIELDS`, so staged cycles clone them
    and publish them only after an acknowledged commit; a staged change
    queues the Store save with `after_commit`, and the save serialises
    only live state. `_in_flight` (PR 5d) stays live-only (data-model.md,
    Staged cycles).
  - Apply the retirement rules: a read of the same lock by any entry
    ends a retained code, and a reservation outside every managed range
    is dropped (R0). The range check reads every configured entry's
    range from merged config data and options, loaded or not.
  - A save failure, or a failed or corrupt load, is logged and recorded
    as `storage_unavailable`. It never withholds a write.
- Dependencies: 1c.
- Tests: scenarios 14, 19 (storage part) and 20. Entry A switches away
  from a lock that entry B still covers. B's read showing the slot empty
  ends A's retained code. If A sets up before B at startup, A's retained
  code survives until B reads. A link switch through the rebind, a link
  change found at load, and a corrupt or unreadable slot cache each keep
  the evidence, and a same-lock confirm keeps slots and pending clears.
  An in-place range widen keeps an unreadable slot's reserved code and
  pending clear. During a reload another entry's cycle cannot issue
  the reloading entry's codes before its section is applied. Removing
  an entry whose registry commit fails still keeps its codes reserved.
  After a restart, B's persisted codes stay unissuable to A when A sets up
  first or B never sets up. Removing an entry keeps its codes reserved
  where another entry covers the slot. A restore after registry loss
  decodes with the stored salt. Add a downgrade round trip in
  `test_registry_downgrade.py`: the slot-mappings payload loads unchanged.

### Phase 3: Isolate uncertainty (FR-030, FR-031, FR-033)

**PR 3a: Scope unreadable slots to themselves**, about 250 lines.

- Scope:
  - `_gated_cycle_request` always builds allocations.
  - `blocking_slots`, `unaccounted_slots`, `issuance_allowed` and the
    `adoption_gate` gate and log are deleted (I01, I05, I21).
  - The unreadable slot's last code stays reserved through
    `_read_locks`.
  - `report_unreadable_slots` stays until PR 6b.
- Dependencies: 2.
- Tests: scenario 12 (isolation part). Pin I02 as kept removed.
  Rewrite `test_allocator_failclosed.py` cases that expect the gate.

**PR 3b: Compare first reads with issued codes**, about 300 lines and
purely additive.

- Scope:
  - After each read, the allocator intersects the lock's read codes
    with the registry's issued codes, independently of owners and
    aliases.
  - It applies the three R0 rules before any write of that code. Where
    a code is not yet a current stay's working code, it is regenerated
    through `select_code` with the read code excluded.
  - It emits the `code_reuse` report, one per slot, reused code and
    set of affected stays, with its own `report_id` (diagnostics, also
    on every other affected entry, and one notification per
    report, raised once; a staged cycle raises it and
    sets the report's `notified` in `after_commit`).
    `code_reuse.end_resolved_reports` ends a report on an operator
    re-issue, or once its stays are confirmed ended by their own
    entry's cycle (buffered window passed, matched through
    `fingerprint_history` so an extension keeps it open) or by entry
    removal; unknown
    status keeps it open, and registry ownership is not evidence. The report is
    persisted in the evidence Store and
    restored with it, so it survives a restart. It ends only on an
    operator re-issue or when every affected current stay ends (FR-031);
    clearing the stale copy does not end it.
  - The gates still stand, so this is safe alone.
- Dependencies: 3a.
- Tests: scenario 18, with one test per rule and a lockless entry
  unaffected. A report survives the stale slot's clear and a restart,
  without a second notification. Extend the performance test.

**PR 3c: Remove the first-read wait**, about 300 lines.

- Scope:
  - Delete `recovery.adoption_blocks` and the gate branches of
    `issuance_block` (I03).
  - Simplify `published_code_unknown` and `recovery_fail_closed` (I06,
    I07).
  - Remove `adoption_pending` from `reissue_preview` and
    `reissue_service`.
  - Delete `door_code_alerts._adoption_gated` (I23).
  - `code_unavailable` now means only that the code space is exhausted
    (P03).
- Dependencies: 3b.
- Tests: scenarios 9 (issuance part), 18 and 21. Pin I24 as kept
  removed. Rewrite
  `test_allocator_adoption.py` gate tests as immediate-issue tests.

**PR 3d: Remove lock holds for unread siblings**, about 300 lines.

- Scope: delete `allocator/lock_holds.py`, its notification and its
  callers (I04).
- Dependencies: 3c.
- Tests: a sibling entry whose setup failed no longer withholds the
  other entry. Delete the lock-hold tests.

**PR 3e: Remove adoption barriers**, about 250 lines.

- Scope:
  - Delete `adoption_barriers.py`, the barrier Repair in
    `barrier_repairs.py` and `_readoption_barriers` (A06).
  - The snapshot loader ignores a stored `adoption_barriers` section,
    and the next commit drops it.
- Dependencies: 3d.
- Tests: link-change scenarios in `test_lock_link_transition.py` issue
  immediately. A stored barrier section loads and is then dropped.

### Phase 4: Fresh read decides writes (FR-020 to FR-023)

**PR 4a: Make the fresh read the single bookkeeping correction**,
about 300 lines.

- Scope:
  - `keymaster_slot_read_truth` takes over what it imports today from
    the fallback modules. That is `StaleBookkeeping` and
    `_allocator_refusal` from `keymaster_owner_fallback_evidence`, and
    `async_commit_stale_bookkeeping` from `keymaster_owner_fallback`.
  - It also absorbs the sighting and claim corrections that
    `_stale_sightings` and `_stale_claim` make today.
  - Its own refusals reduce to ground 3. Registry commit failures are
    logged and retried next refresh (F01, W28 part).
- Dependencies: 3e.
- Tests: scenario 2. Extend `test_slot_read_truth.py`.

**PR 4b: Remove the owner fallback write path**, about 200 lines.

- Scope: delete `keymaster_owner_fallback.py`, which is now only
  `async_bind_owner_for_planned_set` and
  `_async_reconcile_stale_bookkeeping`. The planned set in
  `shell_apply` calls relocation directly (W28 part).
- Dependencies: 4a.
- Tests: rewrite `test_owner_fallback_write.py` as fresh-read write
  tests.

**PR 4c: Delete the fallback evidence module**, about 310 lines, all
deletions.

- Scope: delete `keymaster_owner_fallback_evidence.py`, including
  `FALLBACK_REASONS` and `evaluate_stale_bookkeeping`. Nothing imports
  it after 4b (W28).
- Dependencies: 4b.
- Tests: delete the unit tests of the removed helpers.

**PR 4d: Match code-owned slots first and drop planner blocks**, about
200 lines.

- Scope:
  - The code-owned match covers codes observed anywhere in the range
    (W18).
  - `code_in_other_slot` and `desired_slot_not_matched` are removed.
    Unmatched foreign content is stale, so it is cleared and written
    (P01, P04).
- Dependencies: 4c.
- Tests: scenario 6. Update `tests/unit/test_reconciliation*.py`.

**PR 4e: Remove relocation bookkeeping refusals**, about 350 lines.

- Scope:
  - `evaluate_relocation` keeps only the ground 3 checks and the target
    observation.
  - The owner, claim, source, slot and safety refusals are deleted
    (W07 to W14, W16, W17, W19, W20, W22, W24 to W26), and so is
    `ledger_refusal_reason`.
  - Their kinds leave `_REASONS`.
- Dependencies: 4d.
- Tests: scenarios 1, 4 and 7. Rewrite
  `test_owner_slot_relocation.py`, `test_unfenced_owner_relocation.py`
  and `test_source_alias_relocation.py`.

**PR 4f: Drop record checks from intent and service calls**, about 300
lines.

- Scope:
  - `async_prepare_verified_operation_intent` stops requiring ledger
    references, `owner_slot == slot` and a ready snapshot (W06).
  - `verify_slot_ownership` and `keymaster_ownership_reports` are
    removed (W32).
  - `target_not_free` narrows to ground 2 (W02).
  - Overwrite updates in place (W33).
  - The rotation guard relies on FR-014 reservations (W34).
- Dependencies: 4e.
- Tests: an operator override is preserved, and other content is
  corrected. Update `test_keymaster_services.py` and
  `test_date_shift_code_rotation.py`.

**PR 4g: Let the fresh read decide releases**, about 300 lines.

- Scope:
  - `release_guard` drops `unverifiable_original_keymaster` and
    `unverifiable_lock` (I14).
  - `defer_adoption_move` is deleted (A04).
  - `adoption_conflict` becomes a dual reservation (A05).
  - `unfenced_relocation.py` is deleted (I16 part).
- Dependencies: 4f.
- Tests: scenario 11 (adoption part). Update
  `test_adoption_dead_records.py`.

**PR 4h: Remove owner release proofs**, about 300 lines.

- Scope: delete `registry_owner_release_proofs.py` and the proof
  branch of `_validate_ledger_transition`. An owner may leave when the
  cycle's read or plan releases it (I16 part).
- Dependencies: 4g.
- Tests: rewrite the proof cases in
  `tests/unit/test_registry_mutation_transitions.py`
  as release-by-read cases.

**PR 4i: Remove sibling fences**, about 290 lines.

- Scope: delete `sibling_fences.py` and its use in
  `allocator_lifecycle` (I16 part).
- Dependencies: 4h.
- Tests: update `test_allocator_cross_entry.py`.

### Phase 5: Markers and registry scope (FR-024 to FR-026, FR-032)

**PR 5a: Resolve unbacked pending markers**, about 300 lines.

- Scope:
  - A fence counts only while `async_slot_operation` holds its slot.
    `_stale_fences` resolves any other fence from the read in the same
    refresh.
  - `append_operation_fence` and intent preparation refuse only on a
    backed fence (W23, W29, W30, F03).
- Dependencies: 4i.
- Tests: scenario 3. Update `test_slot_concurrency.py`.

**PR 5b: Validate registry changes per record**, about 380 lines.

- Scope:
  - `failed_transition_check` and the owner-transition checks run per
    record group.
  - `registry_commit` commits the passing groups and holds back the
    failing ones (I12, I13, I17, I18).
  - Held groups show as `registry_change_held`.
- Dependencies: 5a.
- Tests: scenario 9 (record part). Rewrite
  `test_registry_transactions.py` whole-transaction rejections.

**PR 5d: Reserve codes of in-flight writes**, about 250 lines. It
merges before 5c; the labels keep their numbering.

- Scope:
  - Add the shared `_in_flight` reservation under the allocator lock
    before `async_fire_set_code` is dispatched, whatever the protected
    snapshot's state.
  - Set the item's in-memory `settled_at` in a `finally` around the
    dispatch, so an acknowledged, failed or raising write settles it.
  - End the item at the first readable read of its own lock and slot
    observed after the settle (`observed_seq` after `settled_seq`, never
    wall-clock time), one that records the code or shows it
    absent. A read that leaves the slot unreadable does not end it, and
    no other read ends it. Once settled, it is also
    dropped when no managed range on its lock covers its slot (R0).
  - Keep `_in_flight` live only, outside `_PROJECTED_FIELDS`, so a
    staged publish never overwrites a dispatch or settle; a staged
    cycle ends an item through `after_commit`.
  - Persist it in the evidence Store's `in_flight` list. Unloading or
    removing the entry that wrote it keeps it, because that Store
    belongs to no entry.
  - Restore every entry's items once, in
    `singleton.async_get_or_create_allocator` after
    `allocator.async_load()` returns whatever its activation outcome
    (not inside `async_activate_protected_store`), so all are restored
    before any entry's first cycle. A restored item counts as settled
    at restore (FR-032, SC-008).
- Dependencies: 5b.
- Tests: scenario 19 (write part). A concurrent cycle of another entry
  cannot issue the code. A reload and a restart during an unsettled
  write keep the code reserved, in either setup order. A read during
  the unsettled write keeps it, and a raising dispatch settles it. A
  read after the settle that still finds the slot unreadable keeps it.
  Unloading or removing the writer keeps it while another entry covers
  the slot, and drops it once no managed range does.

**PR 5c: Stop withholding whole cycles**, about 250 lines.

- Scope:
  - `resolve_cycle`, `async_allocate`, `async_adopt` and `async_rekey`
    return per-record results.
  - Storage and snapshot readiness are reported, not withheld, and
    `protective_unknown` is retired (I09 to I11, W21).
- Dependencies: 5d. It lets a write proceed while its record change is
  held, so the in-flight reservation (5d) must exist first (FR-032,
  FR-081).
- Tests: scenario 9. Rewrite `test_registry_protective_unknown.py`.

**PR 5e: Never drop a re-issue**, about 250 lines.

- Scope:
  - The refusal of a re-issue into an unreadable slot stays (R01). The
    request is retained and reported.
  - Forced re-issues are retained until they apply or are reported with
    a catalog kind (R04).
  - Holds and `reissue_pending` reserve the code only (W15, A02, R05).
  - The preview refusals inherited from the removed gates are dropped
    (R02).
- Dependencies: 5c.
- Tests: scenario 10. Update the `test_reissue_*.py` modules.

### Phase 6: Refusal catalog (FR-050 to FR-054)

**PR 6a: Catalog, mapping and diagnostics**, about 300 lines.

- Scope:
  - `set_refusals` holds exactly the six kinds and maps each internal
    reason to one of them. W03 to W05 merge into `lock_unavailable`.
    W01, W27, W31, A01, A03 and C01 keep their kinds, and their call
    sites adopt the catalog.
  - The per-slot state and count are added, with log-once per kind
    change.
  - `slot_write_diagnostics` gains three fields: `refusal_kind`,
    `refusal_resolution` and `refusal_refreshes`.
  - Measure SC-007 against the R3 baseline.
- Dependencies: 5e.
- Tests: a test that every call site uses a catalog kind, a
  diagnostics snapshot test and a log-once test. Update
  `test_slot_write_diagnostics.py`.

**PR 6b: Repair reasons, removed notices and docs**, about 300 lines.

- Scope:
  - Update the existing `door_code_missing` Repair per the contract.
    Its reason becomes the catalog kind with the resolution text. It
    keeps covering dispatched but unconfirmed writes, and it gains the
    `stale_slot_not_cleared` text for refused or `clear_unconfirmed`
    clears.
  - Remove the `adoption_withheld` Repair, the unreadable and
    unaccounted notifications, and the clear-escalation notification
    (C10, I19, I20).
  - Update strings and translations, and add the README catalog
    section.
- Dependencies: 6a.
- Tests: scenario 23, plus Repair removal on resolve and unload.

### Phase 7: Name-based cleanup (FR-070 to FR-072)

**PR 7: Resolve Keymaster entities only through the linked lock**,
about 250 lines.

- Scope: delete N01 to N03, and delete N04 with its two callers.
- Dependencies: none. It can land at any time.
- Tests: scenario 22. Update `tests/unit/test_state_handlers.py`,
  `test_startup_readability.py`, `test_keymaster_services.py` and
  `test_util.py`. Add a grep-style test that no `_code_slot_` ID is
  built from the lock name (SC-010).

### Release notes

Each behaviour PR adds one reno note under `fixes` or `features`. These
PRs change behaviour: 1a, 1b, 1c, 2, 3a, 3b, 3c, 3d, 3e, 4d, 4e, 4f,
4g, 5a, 5b, 5c, 5e, 6a and 6b. PR 6b also adds an `upgrade` section for the removed
Repairs and notifications. No PR is a breaking change.

## Test Strategy

- **Incident replay**: `tests/integration/test_slot_gate_incidents.py`
  holds the 12 incident scenarios and the follow-up checks listed in
  [quickstart.md](quickstart.md). All data in them is synthetic. Each
  scenario drives real coordinator refreshes against a fake Keymaster
  lock, and asserts the outcome, isolation, continuity and catalog
  invariants.
- **Removed-refusal tests**: a test that only asserts a removed kind is
  deleted or turned into an assertion of the new behaviour in the same
  PR (FR-061). A grep test in PR 6a fails if any removed kind string
  remains in `custom_components/`.
- **Safety invariants** that every phase re-runs:
  - no code in two managed slots except a handoff copy;
  - no issued code equal to a reserved read code;
  - no write outside the range or to an excluded slot;
  - no rotation of a current stay's code.
- **Performance**: PR 3b extends
  `tests/integration/test_verified_identity_performance.py` with a
  30-slot, three-entry comparison.

## Complexity Tracking

No constitution violation needs justifying. The plan adds one shared
evidence Store and two allocator maps. Each replaces larger structures that
are removed, as listed in
[data-model.md](data-model.md#removed-state).
