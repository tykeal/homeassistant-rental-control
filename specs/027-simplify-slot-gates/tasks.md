<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Tasks: Simplify Slot Safety Gates

**Input**: [spec](spec.md), [plan](plan.md), [research](research.md),
[data model](data-model.md), [refusal catalog](contracts/refusal-catalog.md)
and [quickstart](quickstart.md), merged through #1077 and #1079. Tracking
issue #1050.

**Decisions**: the maintainer decisions in spec "Maintainer Policy" (P1 to
P7), spec "Clarifications" and research R0 are final. Tasks implement them
and do not reopen them: FR-031 issues immediately with no first-read wait;
collisions follow the three FR-031 rules; at full capacity the
latest-starting upcoming stay overflows (FR-011); a storage failure never
blocks a write (FR-032); a reservation outside every managed range on a lock
is dropped (FR-040). No task adds a refusal kind, gate, proof or fallback
(FR-004).

**Delivery**: 26 implementation PRs in the plan's merge order: 1a, 1b, 1c,
2, 3a to 3e, 4a to 4i, 5a, 5b, 5d, 5c, 5e, 6a, 6b and 7 (FR-080, SC-011).
PR 7 may land at any time. Each PR group below lists its tests first, then
its implementation, its research R2 status update (FR-062), its reno note
when users see a change (FR-081) and its validation step. Paths are
relative to the repository root and were checked against `main` at
f5f8084; the anchors of T222 to T227 and the reworded T043, T044, T177 and
T179 were checked at 2de561d, and those of T228 to T232 and the reworded
T041 to T046, T060, T062, T064, T175, T177, T178 and T222 to T227
at 79e23b8. Only the files a task creates do not exist yet. Tasks T222
to T232 were appended after analysis passes; each runs in the position
of the group section (tests or implementation) it sits in, except T228,
which runs before T046 and T224 (see "Dependencies and execution
order").
Symbols follow research R2; line numbers there go stale as PRs land,
symbol names do not.

**Organization**: groups follow the plan's PRs rather than one phase per
user story, because each story spans several PRs (see "User story
coverage"). `[USn]` marks a task's main story. Tasks without one are shared
infrastructure or delivery steps.

## Format: `[ID] [P?] [Story?] Description`

- **[P]**: parallel with the other `[P]` tasks of the same PR group
  (different files, no dependency on an incomplete task).
- **[USn]**: user story from spec.md.

## Conventions for every PR group

- **Branch and worktree**: each PR gets its own branch from fresh `main`
  after the previous PR in the order merges, in a worktree under the
  sibling `worktrees/` directory as AGENTS.md "Git Worktrees" describes. Example branch name:
  `027-1a-retry-pending-clears`.
- **Tests first**: write the group's tests before its implementation. New
  behaviour tests must fail on the branch before the implementation and
  pass after it. Tests that pin a rule as kept removed pass on both.
- **Synthetic data only**: quickstart "Fixture rules": locks `front_door`,
  `back_door` and `side_gate`; guests `Guest A` to `Guest F`; 4-digit codes
  chosen per test; slots 10 to 15 in a range of 6. Nothing is copied from
  production logs, diagnostics or issue attachments. Scenarios drive real
  coordinator refreshes through `tests/integration/helpers.py` and
  `tests/verified_route_fake.py`.
- **Removed-refusal tests** (FR-061): before the implementation, grep
  `tests/` for every kind and symbol the group removes. Delete each test
  that only asserts it, or rewrite it to assert the new behaviour, in the
  same PR.
- **Commits**: one signed (`git commit -s`) commit per logical change with
  the Copilot `Co-authored-by` trailer. The R2 status update is its own
  `Docs(spec)` commit in the same PR. `tasks.md` checkbox updates are
  separate `Docs(tasks)` commits (AGENTS.md "Atomic Commits").
- **Size** (FR-082): about 400 changed non-test lines per PR, as the plan
  estimates. Measure with
  `git diff --stat main -- custom_components/ README.md`. A PR that runs
  well over must split into further PRs of the same phase, never merge two
  phases.
- **Validation gate** (referred to as "the gate" below):
  1. `uv run pytest tests/ -q` (serial: no `-n`);
  2. `uv run ruff check custom_components/ tests/`;
  3. `uv run --extra test mypy --show-error-codes custom_components/
     scripts/ tests/` with no errors;
  4. `uv run reno lint` when the PR adds a note;
  5. `prek run --all-files`, all hooks green, with the `aislop` hook at a
     score of 100;
  6. the diff adds no refusal kind and no gate (FR-004), and the size check
     above.

  Then open the PR with "Refs #1050" and run the Copilot review loop.

---

## Setup

- [ ] T001 Record a green baseline on fresh `main` in a worktree:
  run the gate's steps 1, 2, 3 and 5. Confirm the SC-006 baseline (the 29
  kinds of `_REASONS` in
  `custom_components/rental_control/event_overrides_helpers/set_refusals.py`)
  and the SC-007 baseline (6,216 lines over the research R3 module list,
  with `wc -l`) still hold. If either moved, note the new figure in the
  PR 1a description.

---

## PR 1a: Retry unreadable and read-judged pending clears

**Phase**: 1, clears always land. **Rules**: C03, C04, P02, P05.
**Requirements**: FR-011, FR-013, FR-030 (clear part), FR-042.
**Size**: about 250 lines. **Depends on**: T001.

**Goal**: an unreadable slot pending clear keeps being retried, and a
pending clear is judged by the slot's last-read content, so a stay's only
working code is never cleared.

### Tests (PR 1a)

- [ ] T002 [US1] Create `tests/integration/test_slot_gate_incidents.py`
  (SPDX header from `REUSE.toml`) with the quickstart fixture constants, a
  helper that runs one coordinator refresh against the fake Keymaster lock,
  and `assert_slot_invariants(...)`, which every later scenario calls. It
  checks: no code in two managed slots except a handoff copy (FR-023); no
  issued code equal to a reserved read code (FR-014); no write outside the
  managed range or to an excluded slot (FR-001); no current stay's working
  code rotated or cleared (FR-042, SC-009); no refusal kind from a module
  constant `REMOVED_KINDS` in logs or diagnostics (FR-051). Each later PR
  extends `REMOVED_KINDS` with the kinds it removes.
- [ ] T003 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1066_clear_retry` (quickstart scenario 12, clear part): a
  stale slot whose clear the lock never confirms is retried with
  escalation on every refresh (SC-002), and an unreadable slot pending
  clear on the same lock is retried too instead of becoming BLOCKED.
- [ ] T004 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_unreadable_pending_clear` (quickstart scenario 13, spec
  US1 scenario 4): the clear is retried every refresh, the slot's last-read
  code stays reserved, other slots keep issuing, and after the stay is
  extended so the plan selects it for this slot, the clear is cancelled and
  the slot is updated in place once readable.
- [ ] T005 [US4] In `tests/integration/test_slot_gate_incidents.py` add
  `test_protected_state_survives` (spec US4 independent test): an active
  stay, an operator PIN override, an operator time override, a permanent
  code outside the range and an excluded slot are unchanged after several
  refreshes. Every later PR keeps it passing (SC-009).
- [ ] T006 [P] [US1] Rewrite the `protected_active_pending_clear`
  assertions in `tests/unit/test_slot_reconciliation.py` as selection
  assertions, and extend `tests/unit/test_reconciliation_desired_phases.py`:
  a `PENDING_CLEAR` slot whose last-read content is an eligible stay's code
  that no other selected slot confirms is selected for that stay (clear
  cancelled, updated in place even with outdated dates); a current stay's
  code in such a slot is kept whatever the capacity selection, and at full
  capacity the latest-starting upcoming stay overflows with
  `no_empty_slot` (P05, FR-011); a slot showing an ended guest's code, or a
  code confirmed in a different selected slot, still clears; an `UNKNOWN`
  slot with a pending clear yields `RETRY_CLEAR` (C04); an `UNKNOWN` slot
  without one is refused `slot_unreadable` for writes only (P02).
- [ ] T007 [P] [US1] Extend `tests/unit/test_coordinator_reservations.py`:
  `_observe_managed_slots` keeps `PENDING_CLEAR` for a slot whose status is
  `UNKNOWN`, and keeps the slot's recorded identity and last-read content.

### Implementation (PR 1a)

- [ ] T008 [US1] In
  `custom_components/rental_control/coordinator_helpers/coordinator_reservation_shell.py`
  make `_observe_managed_slots` keep `PENDING_CLEAR`, the recorded identity
  and the last-read content for an `UNKNOWN` slot (C04, FR-013).
- [ ] T009 [US1] In `custom_components/rental_control/reconciliation/desired.py`
  make `_classify_slot` emit `RETRY_CLEAR`, never BLOCKED, for an unknown
  slot pending clear (C04), and keep the `slot_unreadable` outcome for
  writes only (P02, FR-030).
- [ ] T010 [US1] In `custom_components/rental_control/reconciliation/desired.py`
  judge a `PENDING_CLEAR` slot by its last-read content instead of
  `persisted_identity_key`: reuse `match_code_owned_slots` (#1045) so an
  eligible stay's code, or any current stay's code, that no other selected
  slot confirms selects this slot for that stay and cancels the clear;
  delete `protected_active_pending_clear` (C03, FR-011, FR-042).
- [ ] T011 [US1] In
  `custom_components/rental_control/reconciliation/desired_capacity.py`
  (`record_capacity_overflow`) and `desired.assign_unmatched_reservations`,
  make a current stay kept by T010 take precedence at full capacity so the
  latest-starting upcoming stay overflows with `no_empty_slot` (P05, R0).
  Each stay keeps exactly one selected slot.

### Status, release note and validation (PR 1a)

- [ ] T012 Set the **Status** of C03, C04, P02 and P05 in
  `specs/027-simplify-slot-gates/research.md` R2 to `done (#PR)` (FR-062).
- [ ] T013 [P] Add a reno note (`uv run reno new retry-unreadable-pending-clears`)
  under `fixes` in `releasenotes/notes/`: a slot being cleared that becomes
  unreadable is retried every refresh, and a slot still showing a current
  or upcoming guest's code is kept for that guest instead of being cleared.
- [ ] T014 Run the gate, plus
  `uv run pytest tests/integration/test_slot_gate_incidents.py
  tests/unit/test_slot_reconciliation.py -q` first.

---

## PR 1b: One unconditional stale-clear path

**Phase**: 1. **Rules**: C02, C05 (pin), C06 (pin), C07, C08, W32 (clear
part). **Requirements**: FR-010, FR-012, FR-015, FR-016, FR-023 (handoff
copy). **Incidents**: #1042, #1049, #1059. **Size**: about 300 lines.
**Depends on**: PR 1a.

**Goal**: every stale clear takes the expired-clear path, stopped only by
grounds 1, 3 and 4; retries keep the slot's identity; confirmation needs an
independent read.

### Tests (PR 1b)

- [ ] T015 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1042_stale_persisted_identity` (scenario 5, spec US1
  scenario 2) and `test_incident_1049_stale_duplicate` (scenario 8): the
  stale slot clears on the first refresh, the current stay keeps its code
  in its own slot and is not rotated.
- [ ] T016 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1059_expired_slot_clears` (scenario 11, clear part), and
  `test_followup_stale_copy_of_live_code` (scenario 16, FR-016, spec US1
  scenario 6): the stale copy clears and the live guest's code, record and
  assignment are untouched; a handoff copy clears only once its selected
  slot confirms the code (FR-023).
- [ ] T017 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_text_only_confirmation` (scenario 17, FR-015): on a
  Keymaster without occupancy attributes a clear confirms from the text
  read-back alone, and a wrong empty echo of RC's own write does not
  confirm; the next read heals it and the clear stays pending.
- [ ] T018 [P] [US1] Update
  `tests/integration/test_stale_slot_clear_guards.py` and
  `tests/integration/test_stale_slot_clear.py`: a stale clear with code
  records, seen flags, pending markers, holds or adoption state for the
  slot still dispatches (FR-010, spec US1 scenario 1); pin C05
  (`code_owner_current` never appears) and C06 (a persisted identity of an
  unrelated booking does not pick the owner-intent path).
- [ ] T019 [P] [US1] Extend `tests/unit/test_keymaster_services.py`:
  `_clear_targets_verified` no longer skips a slot whose cached name
  differs (W32 clear part), and `_async_fire_clear_code_locked` escalation
  (reset, then name and PIN) keeps the slot's recorded identity and
  last-read content across retries (C07, FR-012).

### Implementation (PR 1b)

- [ ] T020 [US1] In
  `custom_components/rental_control/event_overrides_helpers/shell_apply_clear.py`
  make `clear_owner_arguments` route every clear without a planned owner in
  that slot through `_apply_expired_clear`, limited to grounds 1, 3 and 4
  (C02, FR-010); under ground 4 staleness is decided again against the new
  plan.
- [ ] T021 [US1] In `custom_components/rental_control/keymaster_services.py`
  drop the `verify_slot_ownership` name check from
  `_clear_targets_verified` (W32 clear part), and keep the slot's identity
  and last-read content across the `_async_fire_clear_code_locked`
  escalation steps (C07, FR-012).
- [ ] T022 [US1] In
  `custom_components/rental_control/event_overrides_helpers/shell_apply_clear.py`
  (`_still_reset`, `_apply_clear_result`) and
  `custom_components/rental_control/event_overrides_helpers/shell_compat.py`
  require an empty read that is independent of RC's own text write (reset
  read-back or a later refresh read) before a clear is confirmed; until then
  the clear stays pending and its code reserved (C08, FR-012, FR-015).
- [ ] T023 [US1] In
  `custom_components/rental_control/event_overrides_helpers/shell_apply_clear.py`
  make the expired clear of a stale copy of a live guest's code leave that
  guest's registry record, assignment and code untouched, and clear a
  handoff copy only after its selected slot confirms the code (FR-016,
  FR-023).

### Status, release note and validation (PR 1b)

- [ ] T024 Set C02, C05, C06, C07 and C08 to `done (#PR)` and note W32 "clear
  part done (#PR)" in `specs/027-simplify-slot-gates/research.md` R2
  (FR-062).
- [ ] T025 [P] Add a reno note (`uv run reno new stale-slot-clear-path`)
  under `fixes`: stale slots are cleared on the next refresh whatever RC's
  records say about them, and a clear counts as done only when the lock
  shows the slot empty.
- [ ] T026 Run the gate, plus
  `uv run pytest tests/integration/test_stale_slot_clear*.py
  tests/integration/test_slot_gate_incidents.py -q` first.

---

## PR 1c: Reserve every read code until a read shows it absent

**Phase**: 1. **Requirements**: FR-014 (#1067 item 3). **Size**: about 150
lines. **Depends on**: PR 1b.

### Tests (PR 1c)

- [ ] T027 [US1] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_reset_readback_reserved` (scenario 15) and
  `test_operator_pin_change_before_reset` (spec US1 scenario 5): a code read
  back after a reset is reserved at once, no entry is issued it until a
  read shows it gone, and the clear continues.
- [ ] T028 [P] [US1] Extend `tests/unit/test_registry_recovery.py`:
  `unrecorded_lock_codes` keeps a read code reserved until a read of the
  same lock shows the slot readable without it. Range retirement is
  tested in PR 2 (T036), once every configured entry's range is known.

### Implementation (PR 1c)

- [ ] T029 [US1] Feed the code read back after a reset from
  `custom_components/rental_control/event_overrides_helpers/shell_apply_clear.py`
  (`_apply_clear_result`) into the read evidence, and record it in
  `custom_components/rental_control/allocator/issuance_observation.py`
  (`track_read_lock`) like any read (FR-014).
- [ ] T030 [US1] In `custom_components/rental_control/allocator/recovery.py`
  make `unrecorded_lock_codes` reserve each read code until a read of the
  same lock shows it absent. Do not retire by managed range here: an entry
  that has not set up yet may still cover the slot. PR 2 (T045) adds the
  R0 range retirement over every configured entry.

### Status, release note and validation (PR 1c)

- [ ] T031 Note FR-014 "done (#PR)" under research R4 in
  `specs/027-simplify-slot-gates/research.md` (it has no R2 row) (FR-062).
- [ ] T032 [P] Add a reno note (`uv run reno new reserve-read-codes`) under
  `fixes`: a code read on the lock, including after a reset, is never
  issued to another guest until the lock shows it gone.
- [ ] T033 Run the gate.

---

## PR 2: Persist slot read evidence and pending clears

**Phase**: 2, persist read evidence. **Requirements**: FR-040, FR-041,
FR-032 (storage part), SC-008 (#1067 item 2). **Size**: about 390 lines.
**Depends on**: PR 1c.

**Goal**: reserved codes, retained codes and pending clears survive a
reload, a restart, a lock-link change, a discarded slot cache and entry
removal, stored in the new shared evidence Store
`rental_control.read_evidence`, which no entry's lifecycle removes. The
slot-mappings Store is unchanged (data-model.md, research R5).

### Tests (PR 2)

- [ ] T034 [US6] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_restart_pending_clear` (scenario 14, spec US6 scenario 1):
  reload the entry, then restart Home Assistant, while a clear is pending on
  an unreadable slot; the reserved code and the pending clear survive both
  and the clear is retried on the first refresh.
- [ ] T035 [US6] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_storage_failure_read_evidence` (scenario 19, storage part):
  the Store save raises, the write is still dispatched, and entry
  diagnostics show `storage_unavailable`.
- [ ] T036 [US4] In `tests/integration/test_lock_link_transition.py` add
  scenario 20 and spec US6 scenario 2: a switch to lockless and a later lock
  add keep the current stay's code (FR-041, #1075); a reservation for a slot
  no entry's managed range covers is dropped; a reload alone releases
  nothing; entry A switches away from a lock entry B still covers, and B's
  read showing the slot empty ends A's retained code; if A sets up before B
  at startup, A's retained code survives until B reads.
- [ ] T037 [P] [US6] Create `tests/unit/test_evidence_store.py` (SPDX
  header): build and normalise round trip (salt, per-entry sections with
  lock key, range, per-slot `code`, `unreadable`, `read_at`,
  `pending_clear` with `identity_key`, `since`, `attempts`, and
  `retained`); an absent Store loads empty; a corrupt or unreadable Store
  starts empty and is reported; a restore after registry loss decodes
  with the stored salt.
- [ ] T038 [P] [US6] Extend `tests/unit/test_coordinator_store_privacy.py`:
  no plain PIN appears in the persisted evidence Store.
- [ ] T039 [P] [US6] Extend `tests/integration/test_registry_downgrade.py`
  with a downgrade round trip: the slot-mappings payload is unchanged
  (schema version stays 2) and an older loader accepts it; the evidence
  Store is a separate file the older release never reads.
- [ ] T040 [P] Extend `tests/integration/test_verified_identity_performance.py`
  to bound the saved evidence Store size for 30 managed slots
  (Constitution VII).
- [ ] T222 [US6] In `tests/integration/test_lock_link_transition.py` (after
  T036, same file) add the evidence-survival cases: a lock switch through
  `async_rebind_slot_cache` keeps the old lock's codes reserved as
  retained; a same-lock confirm keeps the entry's slots and pending clears;
  a link change committed while the entry was unloaded
  (`cache_lock_changed`) retains its codes; a `cache_corrupt` or
  `cache_load_failed` slot cache still restores the evidence; removing
  entry A keeps A's code reserved for a slot entry B covers and drops the
  codes no entry covers; after a restart, B's codes (including one B has
  a pending clear for) stay unissuable to A when A sets up first or B
  never sets up. An entry B whose same-lock confirm committed while it
  was unloaded keeps its section's codes reserved under the verified
  Keymaster ID when sibling A sets up and reads first, and rule 2 does
  not drop them (T044, T045). After a restart, a sibling's empty read of
  a slot in the section of an entry that has not set up yet removes
  that code and pending clear from the section, and the late setup
  restores neither.
- [ ] T229 [US6] In `tests/integration/test_slot_gate_incidents.py` (after
  T034, same file) add `test_followup_range_widen_pending_clear`: an entry
  has a pending clear on an unreadable slot, and an options change widens
  its range in place (the update listener calls `async_register_entry`
  because `recovery.needs_readoption` is true, and no reload runs); the
  slot's code stays unissuable to another entry on the lock, the next
  read that still finds the slot unreadable keeps the code in the entry's
  evidence section, and the clear is retried on the next refresh (T046,
  T228). If entry B reads the slot empty between the drop and the
  re-apply, the re-apply restores neither A's code nor its pending
  clear. Repeat with a narrowed range (no `async_register_entry`): a
  pending clear on a slot the range still covers survives the rebuild,
  and one B's empty read ended is not restored.
- [ ] T230 [US6] In `tests/integration/test_slot_gate_incidents.py` (after
  T229, same file) add `test_followup_reload_window_reservation`: while
  entry A reloads with a pending clear on an unreadable slot, run entry
  B's cycle on the same lock after `async_register_entry` drops A's
  `_read_locks` item and before A's section is applied (T224); B cannot
  issue A's code, and A's evidence section and pending clear are saved
  unchanged in that window. Repeat for a lock-link commit's
  `publish_state` before the reload (T228). If B's read shows the slot
  empty in that window, A's applied section neither restores the code
  nor the pending clear, and A's next read finding the slot unreadable
  carries nothing. A protected cycle of B cloned before the drop and
  published after it leaves A's codes reserved, and A's next read of a
  narrowed range does not drop a code B's range still covers. With
  sections of A and C both awaiting apply for the same lock and slot,
  applying C's section and then B's empty read leaves neither A's code
  nor its pending clear in A's section. A protected read by B that ends
  A's retained code but whose commit is rejected leaves A's mirror
  section and pending clear unchanged (T045). Two waiting sections with
  different codes for one slot: applying one keeps the other's code
  reserved (T224). B's empty read observed before A records a new code
  but processed after A's drop ends neither that code nor A's clear.
  An immediate reload of A before its delayed save keeps A's pending
  clears, which the unload captured into the mirror (T228). When A's and
  C's waiting sections hold the same code, applying A keeps the code
  reserved for C's section with the newest `read_seq`, and a delayed
  empty read observed before C's read ends nothing in C's section. An
  empty read sampled before A's clear was planned but processed after
  it does not end the clear. After the wall clock steps backward, an
  empty read observed later in sequence still ends the code and the
  clear (T041, T042, T045).
- [ ] T231 [P] [US6] In `tests/unit/test_allocator_lifecycle_guards.py`
  add the removal cases for `_forget_removed_entry_gate`: removing entry A
  when the protected snapshot is not ready, and when the registry commit
  fails, moves A's codes to `_retained_reads` and the evidence Store's
  `retained` list, drops A's section and pending clears, keeps a code
  reserved while entry B's range covers its slot, and lets rule 2 drop it
  otherwise (T225, T228).
- [ ] T232 [P] [US6] In `tests/unit/test_registry_mutation_transitions.py`
  add the lockless-branch cases of `track_read_lock` (T228): an entry
  whose `_read_locks` item holds a carried unreadable-slot code runs a
  cycle whose observation has no lock. On a live cycle the code moves to
  `_retained_reads` at once and the evidence Store saves; on a protected
  cycle it reaches the live allocator and the save only after the commit
  is acknowledged, and a discarded cycle changes no live state. When the
  same lock is linked again and the slot is still unreadable,
  `_carried_codes` carries the retained code back into the entry's
  `_read_locks` item with its original `read_seq`. When another
  section's different code for the slot is also retained, only the
  entry's own code is carried back and the other stays reserved.

### Implementation (PR 2)

- [ ] T041 [US6] Add the shared `_retained_reads` map, keyed by
  `(lock_key, slot)` with each distinct code kept as its own item and
  its `read_at` and `read_seq`, and add the per-slot `read_at` and
  `read_seq` to `ObservedLock` and the allocator's observation counter
  (data-model.md, Observation order), to
  `custom_components/rental_control/allocator/allocator.py` and its
  declarations in
  `custom_components/rental_control/allocator/allocator_protocol.py` and
  `custom_components/rental_control/allocator/allocator_lifecycle.py`. Add
  it to `_PROJECTED_FIELDS` in
  `custom_components/rental_control/allocator/registry_mutation.py`, so
  `clone_allocator` stages it and `_publish_staged_state` publishes it only
  after an acknowledged commit; a staged change queues the evidence Store
  save with `after_commit` (data-model.md, Staged cycles).
- [ ] T042 [US6] Extend `EventOverrides._pending_clear_slots` in
  `custom_components/rental_control/event_overrides.py` with the
  `identity_key`, `since`, `attempts` and last-read content fields of
  data-model.md, and the in-memory `planned_seq` taken from the
  allocator's counter when the clear is planned (0 when restored); an
  empty read ends the clear only if observed after it.
- [ ] T043 [US6] Create
  `custom_components/rental_control/allocator/evidence_store.py` (SPDX
  header): the shared Store `rental_control.read_evidence` of data-model.md,
  with build and normalise, codes encoded with `code_codec.encode_code`
  and one Store `salt`, an in-memory mirror of the payload, and saves
  through `async_delay_save` under the allocator lock. Leave
  `custom_components/rental_control/coordinator_helpers/store_sync.py` and
  `STORE_SCHEMA_VERSION` unchanged (research R5).
- [ ] T044 [US6] Load the evidence Store once in
  `async_get_or_create_allocator` in
  `custom_components/rental_control/allocator/singleton.py`, after
  `allocator.async_load()` returns, whatever its activation outcome, and
  before the allocator is published in `hass.data`, so before any entry's
  first cycle. Restore `_retained_reads` there, and reserve every entry
  section's codes at once as retained codes under the section's lock key,
  so a late, failed or disabled entry's codes stay reserved (SC-008),
  and mark every loaded section awaiting apply until T224 applies it, so
  T045 reconciles it meanwhile.
  First re-key a section whose legacy lock slug a committed same-lock
  confirm explains (`slot_cache_confirmed` in
  `custom_components/rental_control/coordinator_helpers/lock_link.py`)
  to the confirmed Keymaster ID. A
  failed or corrupt load is logged, starts empty and never raises.
- [ ] T045 [US6] Apply the retirement rules: in
  `custom_components/rental_control/allocator/issuance_observation.py`
  (`track_read_lock`) any entry's read of the same lock ends a retained
  code the read shows absent (rule 1), only when the read's observation
  sequence is after the code's `read_seq`. Add `observed_seq` (the
  allocator's next counter value) and an `observed_at` wall-clock stamp
  to `CycleObservation` in
  `custom_components/rental_control/allocator/models.py`, taken in
  `build_cycle_observation` in
  `custom_components/rental_control/coordinator_helpers/cycle_requests.py`
  when the slot states are sampled, before any await. A read sets
  `read_seq` and `read_at` from them; an unreadable carry, drop, capture
  or save keeps the original stamp. Rule 1 and the reconciliation
  compare sequence numbers only, never wall-clock time, and restored
  evidence has sequence 0; in
  `custom_components/rental_control/allocator/recovery.py`
  (`unrecorded_lock_codes`) drop a reservation no configured entry's range
  covers, reading every entry's range from merged config data and options,
  loaded or not (rule 2, R0). Rule 2 resolves a legacy lock key through a
  committed same-lock confirm first, and skips a key it cannot resolve
  while the protected snapshot is not ready. Both rules also reconcile
  every mirror section awaiting its apply, whether or not a retained
  item remains: a readable read observed after a code's `read_seq`
  removes that code for the slot if it does not show it and, when
  observed after the clear's `planned_seq`, when it shows the slot
  empty, ends the section's pending clear; rule 2 removes slots no range
  covers. A staged cycle queues these mirror edits with `after_commit`
  (data-model.md, Staged cycles).
- [ ] T046 [US6] On a lock-link or range change in
  `custom_components/rental_control/coordinator_helpers/coordinator_config_shell.py`,
  release owner and link bookkeeping as today, and move codes for slots the
  entry no longer covers into `_retained_reads` and the evidence Store's
  `retained` list (FR-040). Never read the old lock and never wait for it.
  An in-place range change runs no setup, so T224 never runs for it:
  after `_sync_lock_config` rebuilds `EventOverrides`, re-apply the
  entry's evidence against the new range with T224's rule. Before
  `_sync_lock_config` replaces `EventOverrides`, capture the entry's
  live state into its mirror section unless the section already awaits
  apply (a narrowed range skips `async_register_entry`, so no drop ran;
  T228). Restore pending clears only from the entry's reconciled mirror
  section, never from the old `EventOverrides`, and carry the entry's codes
  (its `_read_locks` item, or the codes the drop in `async_register_entry`
  moved to `_retained_reads`) back for the slots the new range covers
  (data-model.md, In-place config change). Re-apply whenever the update
  listener dropped the `_read_locks` item or `_sync_lock_config` rebuilt
  `EventOverrides`, holding `allocator._mutation_lock` before `_lock` so a
  protected cycle cloned earlier cannot publish over it.
- [ ] T047 [US6] Log an evidence Store save failure, and a failed or
  corrupt load, and expose `storage_unavailable` (bool) in the entry
  section of
  `custom_components/rental_control/coordinator_helpers/diagnostics.py`;
  the failure never withholds a write (FR-032, R0).
- [ ] T223 [US6] In `async_rebind_slot_cache` in
  `custom_components/rental_control/coordinator_helpers/lock_link.py`, on a
  same-lock confirm re-key the entry's evidence section to the confirmed
  lock key alongside `coordinator.async_rekey_slot_store`. On a switch,
  `store.async_remove()` keeps removing only the slot-mappings Store: the
  entry's section stays in the allocator and the evidence Store, and the
  reload applies it by lock key (T224). A failed evidence save is logged
  and never delays the reload.
- [ ] T224 [US6] In `_async_load_slot_store_impl` in
  `custom_components/rental_control/coordinator_helpers/coordinator_store_shell.py`,
  apply the entry's evidence section from the evidence Store's mirror
  after the slot-cache outcome, whatever it is (`cache_missing`,
  `cache_corrupt`, `cache_load_failed` or `cache_lock_changed`), before the
  entry's first cycle. If the section's lock key is the entry's current
  lock, or `slot_cache_confirmed` explains the old key, restore it into
  `allocator._read_locks` and `_pending_clear_slots`, and move slots
  outside the current range to `_retained_reads`. Otherwise, or when the
  entry is now lockless, move every code to `_retained_reads` under the
  section's lock key and release its pending clears (FR-040, FR-070).
  Either way the section's codes leave the retained set they were seeded
  into at load (T044), or moved into when main dropped the entry's
  `_read_locks` item (T228), only when they move into `_read_locks`,
  and only the item with the section's own code leaves; another
  section's different code for the slot stays reserved.
- [ ] T225 [US6] When an entry is removed (`async_remove_entry` in
  `custom_components/rental_control/__init__.py` calling
  `async_mark_entry_removed`, which runs `_mark_entry_removed_unlocked` in
  `custom_components/rental_control/allocator/allocator_lifecycle.py`
  when the removal commits, and `_forget_removed_entry_gate` when the
  operation or snapshot is not ready or the commit fails), move its
  section's codes to `_retained_reads` and `retained`, drop the section
  and its pending clears, and save, on every one of those paths (T228).
  Rule 2 (T045) then drops any code no remaining entry covers. Unload
  (`async_unregister_entry` in
  `custom_components/rental_control/allocator/allocator.py`) changes
  nothing in the evidence Store; an unload captures the entry's live
  state in `async_unload_entry` in
  `custom_components/rental_control/__init__.py`, after the platforms
  unload and before the coordinator leaves `hass.data` (T228).
- [ ] T228 [US6] At every site that drops an entry's `_read_locks` item,
  move the item's codes (carried unreadable-slot codes included) to
  `_retained_reads` under the lock key the read covered, under `_lock`,
  instead of dropping them. Live moves also hold `_mutation_lock`:
  `async_register_entry` takes it before `_lock`, and `publish_state`
  and the protected removal paths already run with it held, so a
  protected cycle cloned before the move cannot publish the old maps
  over it; T224's apply takes it too (data-model.md, Dropping `_read_locks`):
  `async_register_entry` in
  `custom_components/rental_control/allocator/allocator.py` (called on
  every setup or reload from `async_setup_entry`, and on an in-place
  config change from the update listener in
  `custom_components/rental_control/__init__.py` when
  `recovery.needs_readoption` is true); `_Transition.publish_state` in
  `custom_components/rental_control/allocator/lock_link_transition.py`;
  `_forget_removed_entry_gate` and `_mark_entry_removed_unlocked` in
  `custom_components/rental_control/allocator/allocator_lifecycle.py`;
  and the lockless branch of `track_read_lock` in
  `custom_components/rental_control/allocator/issuance_observation.py`.
  Capture the entry's live state (its `_read_locks` item and
  `EventOverrides` pending clears) into its mirror section, under
  `_mutation_lock` and `_lock`, and mark it awaiting apply: on unload in
  `async_unload_entry` in `custom_components/rental_control/__init__.py`
  before the coordinator is disposed, at a live drop, and before a
  `_sync_lock_config` rebuild (T046). Never overwrite a section already
  awaiting apply, so a drop or save with no coordinator loaded keeps the
  mirror's clears. Otherwise leave the section unchanged until T224 or
  T046 applies it again, or removal (T225) drops it. In
  `_carried_codes`, also carry an unreadable slot's code back from
  `_retained_reads` on the same lock key, but only the entry's own code
  (the one its prior `_read_locks` item or mirror section holds for the
  slot) with its original `read_seq` and `read_at`; another retained
  code for the slot stays reserved. A live move saves the evidence
  Store at once; a staged one queues its save with `after_commit`
  (data-model.md, Staged cycles).

### Status, release note and validation (PR 2)

- [ ] T048 Note FR-040 "done (#PR)" under research R5 in
  `specs/027-simplify-slot-gates/research.md` (FR-062).
- [ ] T049 [P] Add a reno note (`uv run reno new persist-read-evidence`)
  under `fixes`: codes RC has reserved and clears still pending survive an
  entry reload or a Home Assistant restart.
- [ ] T050 Run the gate, plus
  `uv run pytest tests/integration/test_lock_link_transition.py
  tests/integration/test_registry_downgrade.py -q` first.

---

## PR 3a: Scope unreadable slots to themselves

**Phase**: 3, isolate uncertainty. **Rules**: I01, I02 (pin), I05, I21.
**Requirements**: FR-030, SC-004. **Incidents**: #1066. **Size**: about 250
lines. **Depends on**: PR 2.

### Tests (PR 3a)

- [ ] T051 [US3] In `tests/integration/test_slot_gate_incidents.py` extend
  `test_incident_1066_clear_retry` with the isolation part of scenario 12
  and spec US3 scenarios 1 and 2: two entries share a lock, one slot is
  unreadable and one clear is unconfirmed; every other slot of both entries
  gets its planned code in the same refresh, and the unreadable slot
  reserves only its own last-read code. Extend `REMOVED_KINDS` with
  `unaccounted_slots`.
- [ ] T052 [P] [US3] Rewrite the gate cases of
  `tests/integration/test_allocator_failclosed.py`,
  `tests/unit/test_code_allocation_step.py`,
  `tests/unit/test_adoption_gate_diagnostics.py` and
  `tests/unit/test_exclusion_gate.py` so allocations proceed with an
  unreadable or unaccounted slot; pin I02 (an unmatched code gates nothing).

### Implementation (PR 3a)

- [ ] T053 [US3] In
  `custom_components/rental_control/coordinator_helpers/code_allocation.py`
  make `_gated_cycle_request` always build allocation requests (I01).
- [ ] T054 [US3] Delete `blocking_slots` and `unaccounted_slots` from
  `custom_components/rental_control/allocator/issuance_observation.py`, the
  `unaccounted_slots` branch of `recovery.issuance_block` in
  `custom_components/rental_control/allocator/recovery.py`, and
  `issuance_allowed` in `custom_components/rental_control/allocator/issuance.py`
  (I05). Remove their callers: the `blocking_slots` call in
  `custom_components/rental_control/coordinator_helpers/code_allocation.py`
  and the `blocking_slots` check in `preview_request_and_result` of
  `custom_components/rental_control/allocator/reissue_preview.py` (the rest
  of R02 stays for PR 5e). Keep the unreadable slot's last-read code reserved through
  `_read_locks` (`known_slots`) (FR-030).
- [ ] T055 [US3] Reduce
  `custom_components/rental_control/coordinator_helpers/adoption_gate.py` to
  its diagnostics: delete `evaluate` as a gate and the `report` log (I01,
  I21). Delete `report_unaccounted_slots` from
  `custom_components/rental_control/coordinator_helpers/unreadable_slots.py`
  and its call in `code_allocation.py`, since its input goes with I05; keep
  `report_unreadable_slots` until PR 6b (I20).

### Status, release note and validation (PR 3a)

- [ ] T056 Set I01, I02, I05 and I21 to `done (#PR)` in research R2 (FR-062).
- [ ] T057 [P] Add a reno note (`uv run reno new unreadable-slot-isolation`)
  under `fixes`: an unreadable slot no longer stops new codes for the
  entry's other slots or for other entries on the lock.
- [ ] T058 Run the gate.

---

## PR 3b: Compare first reads with issued codes

**Phase**: 3. **Requirements**: FR-031 (comparison and the three rules),
FR-042, FR-033. **Size**: about 300 lines, purely additive; the gates still
stand. **Depends on**: PR 3a.

### Tests (PR 3b)

- [ ] T059 [US3] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_first_read_collision_regenerate`,
  `test_followup_first_read_collision_stale_copy` and
  `test_followup_first_read_collision_both_current` (scenario 18, one test
  per FR-031 rule, spec US3 scenario 5): a code not yet a current stay's
  working code is regenerated before it is written, in the same refresh;
  stale content holding a current stay's code clears and reports
  `code_reuse` cause `stale_copy_cleared` without rotating the current
  code; two current stays' codes stay unchanged and report `both_current`.
  A lockless entry is unaffected throughout (FR-033).
- [ ] T060 [P] [US3] Create `tests/unit/test_code_reuse.py` (SPDX header):
  the comparison ignores registry owners and aliases; a report is kept
  per slot and reused code, so a second collision in a slot whose
  `stale_copy_cleared` report is still open adds a second report with
  its own `report_id` and notification and replaces neither, and that
  slot's diagnostics row lists both causes in `code_reuse`; a later
  `both_current` collision on the same slot and code that involves a new
  stay, or whose `both_current` pair lost a stay to a stale copy, adds
  its own report and notification rather than reusing the open one
  (the stay sets must be equal), while an
  extended stay (new `identity_key`, old one in `fingerprint_history`)
  found again in the same cycle adds no second report or notification;
  each
  report raises one notification shown once (on a staged
  cycle only after the commit, with `notified` set then), names its slot
  and never codes or guests, and ends only when an operator re-issue resolves
  the reuse or every affected current stay ends (FR-031); clearing the
  stale copy and later reads do not end it.
- [ ] T061 [P] Extend `tests/integration/test_verified_identity_performance.py`
  with a 30-slot, three-entry comparison within the refresh budget
  (Constitution VII).
- [ ] T226 [US3] In `tests/integration/test_slot_gate_incidents.py` extend
  `test_followup_first_read_collision_stale_copy` (after T059, same file):
  the `stale_copy_cleared` report stays after the stale slot clears and
  on later reads; it survives a restart, shows again in diagnostics and
  raises no second notification; it ends on an operator re-issue of the
  affected stay, or when that stay's buffered window has passed in its
  entry's cycle, even if the stay's registry owner remains. A current
  stay with no registry owner (recovery) does not end it, and neither
  does an entry that has not set up or whose calendar refresh fails.
  Removing the entry that owns every affected stay ends the report, both
  when the removal commits (with an owner the release guard retains) and
  through
  `_forget_removed_entry_gate` (snapshot not ready, or the commit
  fails); a report that also names another entry's current stay stays
  open and still shows in that entry's `code_reuse_reports` diagnostics
  with its lock, slot and cause. An extended stay (its `identity_key`
  changes) keeps the report open past its old `ends_at`, and so does an
  extension whose old key is missing from `fingerprint_history` after a
  lost slot cache or on a lockless entry, while a listed reservation
  shares the stay's aliases or slot name and start.

### Implementation (PR 3b)

- [ ] T062 [US3] Create `custom_components/rental_control/allocator/code_reuse.py`
  (SPDX header): after each read, intersect the lock's read codes with the
  registry's issued codes, independently of owners and aliases, and apply
  the three R0 rules before any write of a colliding code is dispatched;
  keep a collision report per slot, reused code and set of affected stays
  (stays matched through `fingerprint_history`) with the fields and
  lifetime of data-model.md. It adds no refusal kind (FR-004).
- [ ] T063 [US3] Call it from `custom_components/rental_control/allocator/issuance.py`
  after `track_read_lock`, and regenerate a code that is not yet a current
  stay's working code through `select_code` with the read code excluded.
- [ ] T064 [US3] Raise one `code_reuse` notification per report while
  its `notified` flag is false, through `after_commit`, which sets
  `notified` on the live report once the commit is acknowledged (at once
  on a live cycle) and saves the evidence Store, following the
  once-per-announcement pattern of
  `custom_components/rental_control/allocator/conflict_notices.py`, and add
  the optional `code_reuse` list (one cause per open report) to the slot
  rows, and the entry-level `code_reuse_reports` list to every other
  existing entry that owns an affected stay, in
  `custom_components/rental_control/coordinator_helpers/slot_write_diagnostics.py`.
- [ ] T227 [US3] Persist the collision reports in the evidence Store's
  `collisions` list (`custom_components/rental_control/allocator/evidence_store.py`,
  code encoded with the Store salt, with `report_id`, `entry_id`,
  `stays` (with `start`, `slot_name` and `aliases`) and `notified`; one
  report per slot, reused code, rule and set of
  affected stays), restore
  them with the Store in `async_get_or_create_allocator` in
  `custom_components/rental_control/allocator/singleton.py`, and end a
  report in `end_resolved_reports` in
  `custom_components/rental_control/allocator/code_reuse.py` only when an
  affected stay's operator re-issue completed or every affected stay is
  marked `ended`, never on a clear or a read (FR-031). Do not use
  registry ownership as evidence. Mark a stay ended only from the cycle
  of its own entry with a successful calendar refresh (its buffered
  window has passed, or it is no longer listed and its `ends_at` has
  passed, matching the stay through the reservation's
  `fingerprint_history` first and updating its `identity_key` and
  `ends_at`; a stay found by neither counts as unlisted only when no
  listed reservation shares its persisted aliases, or slot name and
  start, and is otherwise unknown), run from
  `custom_components/rental_control/allocator/issuance.py` after each
  cycle's comparison (T063), or from both removal paths,
  `_mark_entry_removed_unlocked` and `_forget_removed_entry_gate` in
  `custom_components/rental_control/allocator/allocator_lifecycle.py`
  (T225), whether or not the commit succeeds. An entry that has not set up,
  or whose calendar refresh fails, leaves its stays unchanged. Stage the
  reports through `registry_mutation._PROJECTED_FIELDS`, as T041.

### Status, release note and validation (PR 3b)

- [ ] T065 Note the FR-031 comparison "done (#PR)" under research R6 in
  `specs/027-simplify-slot-gates/research.md` (FR-062).
- [ ] T066 [P] Add a reno note (`uv run reno new first-read-code-reuse`)
  under `features`: RC compares the codes it reads on a lock with the codes
  it has issued, regenerates a not-yet-used colliding code, and notifies
  when a current guest's code is reused so the operator can re-issue it.
- [ ] T067 Run the gate.

---

## PR 3c: Remove the first-read wait

**Phase**: 3. **Rules**: I03, I06, I07, I23, I24 (pin), P03, W08.
**Requirements**: FR-031, FR-033, SC-004. **Incidents**: #1038, #1054,
#1066, #1073. **Size**: about 300 lines. **Depends on**: PR 3b.

**Note**: `keymaster_owner_relocation_evidence._owner_refusal` and
`keymaster_owner_fallback_evidence._allocator_refusal` (used by
`keymaster_slot_read_truth.evaluate_slot_reads` until PR 4a) call
`recovery.adoption_blocks` and read `_pending_adoption`, so W08 (planned
for 4e) is removed here with the wait it mirrors. T079 records the PR move
in R2.

### Tests (PR 3c)

- [ ] T068 [US3] In `tests/integration/test_slot_gate_incidents.py` extend
  the scenario 18 tests: with the registry lost and the lock never read,
  codes are issued on the first refresh (no first-read wait).
  Add `test_incident_1054_issuance_continues` (scenario 9, issuance part):
  other guests get codes on the first refresh. Extend `REMOVED_KINDS` with
  `adoption_pending` and `recovery_fail_closed`.
- [ ] T069 [US3] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_lockless_unverified_registry` (scenario 21, spec US3
  scenario 4): a lockless entry publishes codes with the registry
  unverified and another lock uncertain; pin I24.
- [ ] T070 [P] [US3] Rewrite the gate tests of
  `tests/integration/test_allocator_adoption.py`,
  `tests/integration/test_registry_snapshot.py`,
  `tests/integration/test_stale_slot_clear.py`,
  `tests/unit/test_adoption_gate_scope.py`,
  `tests/unit/test_code_allocation_step.py` and
  `tests/unit/test_lockless_registry_recovery.py` as immediate-issue tests.
- [ ] T071 [P] [US3] Update `tests/unit/test_reissue_preview.py`,
  `tests/unit/test_allocator_reissue_cycle.py` and
  `tests/unit/test_exclusion_preview.py` for the removed `adoption_pending`
  preview refusal and the simplified `recovery_fail_closed`.
- [ ] T072 [P] [US3] Update `tests/unit/test_door_code_alerts.py` (no
  suppression while gated, I23) and
  `tests/unit/test_reconciliation_actions_diagnostics.py`
  (`code_unavailable` only when the code space is exhausted, P03).
- [ ] T073 [P] [US3] Update the `adoption_pending` write-path cases in
  `tests/integration/test_owner_slot_relocation.py` and
  `tests/integration/test_lock_link_transition.py` (W08).

### Implementation (PR 3c)

- [ ] T074 [US3] In `custom_components/rental_control/allocator/recovery.py`
  delete `adoption_blocks` and the gate branches of `issuance_block`
  (I03); make `published_code_unknown` never withhold (I06); make
  `recovery_fail_closed` never gate lockless entries, with continuity
  conflicts left to the FR-031 comparison (I07).
- [ ] T075 [US3] Stop using `_pending_adoption` as an issuance gate in
  `custom_components/rental_control/allocator/issuance.py`
  (`allocate_request`) and
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`
  (`_owner_refusal`, W08); drop the `adoption_blocks` and
  `_pending_adoption` terms from `_allocator_refusal` in
  `custom_components/rental_control/keymaster_owner_fallback_evidence.py`
  so it no longer emits `adoption_pending`; drop the `adoption_blocks`
  checks in `custom_components/rental_control/allocator/reissue_preview.py`;
  delete `_pending_adoption_slots`.
- [ ] T076 [US3] Remove `adoption_pending` from
  `custom_components/rental_control/allocator/reissue_preview.py` and
  `custom_components/rental_control/allocator/reissue_service.py`.
- [ ] T077 [US3] Delete `_adoption_gated` from
  `custom_components/rental_control/coordinator_helpers/door_code_alerts.py`
  (I23).
- [ ] T078 [US2] In `custom_components/rental_control/reconciliation/desired.py`
  (`assign_unmatched_reservations`) and
  `custom_components/rental_control/reconciliation/actions.py`, emit
  `code_unavailable` only when no code can be generated (P03, I08).

### Status, release note and validation (PR 3c)

- [ ] T079 Set I03, I06, I07, I23, I24, P03 and W08 to `done (#PR)` in
  research R2, and change W08's PR column from 4e to 3c (FR-062).
- [ ] T080 [P] Add a reno note (`uv run reno new no-first-read-wait`) under
  `fixes`: after a registry loss or a lock-link change, guests get codes
  at once instead of waiting for the lock's first read.
- [ ] T081 Run the gate.

---

## PR 3d: Remove lock holds for unread siblings

**Phase**: 3. **Rules**: I04. **Requirements**: FR-031. **Size**: about 300
lines. **Depends on**: PR 3c.

### Tests (PR 3d)

- [ ] T082 [US3] In `tests/integration/test_allocator_cross_entry.py` add a
  case: a sibling entry on the same lock whose setup failed before reading
  it no longer withholds the other entry's codes.
- [ ] T083 [P] [US3] Delete the lock-hold tests in
  `tests/unit/test_adoption_gate_scope.py` (`report_lock_holds`,
  `unobserved_lock_siblings`).

### Implementation (PR 3d)

- [ ] T084 [US3] Delete `custom_components/rental_control/allocator/lock_holds.py`,
  its notification and its callers, including `unobserved_lock_entries` in
  `custom_components/rental_control/allocator/recovery.py` and the
  `_observed_locks` tracking (I04).

### Status, release note and validation (PR 3d)

- [ ] T085 Set I04 to `done (#PR)` in research R2 (FR-062).
- [ ] T086 [P] Add a reno note (`uv run reno new remove-lock-holds`) under
  `fixes`: an entry whose setup failed no longer withholds codes for other
  entries on the same lock, and its notification is gone.
- [ ] T087 Run the gate.

---

## PR 3e: Remove adoption barriers

**Phase**: 3. **Rules**: A06. **Requirements**: FR-031. **Size**: about 250
lines. **Depends on**: PR 3d.

### Tests (PR 3e)

- [ ] T088 [US3] Update the link-change scenarios in
  `tests/integration/test_lock_link_transition.py` to issue immediately.
  Extend `REMOVED_KINDS` with `adoption_barrier`.
- [ ] T089 [P] [US3] Extend `tests/unit/test_registry_envelope.py`: a
  snapshot with a stored `adoption_barriers` section loads, and the next
  commit drops the section.
- [ ] T090 [P] [US3] Delete the barrier Repair cases in
  `tests/unit/test_repairs.py`.

### Implementation (PR 3e)

- [ ] T091 [US3] Delete `custom_components/rental_control/allocator/adoption_barriers.py`,
  and remove `_readoption_barriers` from
  `custom_components/rental_control/allocator/allocator.py`,
  `custom_components/rental_control/allocator/allocator_protocol.py`,
  `custom_components/rental_control/allocator/allocator_lifecycle.py`,
  `custom_components/rental_control/allocator/issuance.py`,
  `custom_components/rental_control/allocator/issuance_observation.py`,
  `custom_components/rental_control/allocator/lock_link_transition.py`,
  `custom_components/rental_control/allocator/registry_mutation.py`,
  `custom_components/rental_control/allocator/conflict_notices.py`,
  `custom_components/rental_control/coordinator_helpers/door_code_alerts.py`
  (any read left after T077) and
  `custom_components/rental_control/keymaster_owner_fallback_evidence.py`
  (`_allocator_refusal`, if PR 4a has not yet moved it); remove the
  `restore_adoption_barriers` call from
  `custom_components/rental_control/allocator/activation.py` (A06).
- [ ] T092 [US3] Delete
  `custom_components/rental_control/allocator/barrier_repairs.py` (it holds
  only the barrier Repair) and its callers: `sync_barrier_repairs`,
  `dismiss_barrier_repairs` and `unload_barrier_repairs` in
  `custom_components/rental_control/__init__.py`, and
  `sync_barrier_repairs` in `allocator/activation.py`,
  `allocator/allocator_lifecycle.py`, `allocator/issuance.py`,
  `allocator/lock_link_transition.py` and `allocator/registry_mutation.py`.
  On setup, delete any leftover `adoption_barrier_*` issues from the issue
  registry once. Remove the
  `ADOPTION_BARRIER_ISSUE_PREFIX` import, barrier lookup and fix flow from
  `custom_components/rental_control/repairs.py`, and its keys from
  `custom_components/rental_control/strings.json`,
  `custom_components/rental_control/translations/en.json` and
  `custom_components/rental_control/translations/fr.json`.
- [ ] T093 [US3] In
  `custom_components/rental_control/allocator/registry_validation.py`
  accept and ignore a stored `adoption_barriers` section (keep the section
  name as a local constant, drop the `adoption_barriers` imports), and stop
  writing it in `registry_mutation.py`, so the next commit drops it.

### Status, release note and validation (PR 3e)

- [ ] T094 Set A06 to `done (#PR)` in research R2 (FR-062).
- [ ] T095 [P] Add a reno note (`uv run reno new remove-adoption-barriers`)
  under `fixes`: a lock-link change no longer holds codes until the new lock
  is read, and its Repair is gone.
- [ ] T096 Run the gate.

---

## PR 4a: Make the fresh read the single bookkeeping correction

**Phase**: 4, fresh read decides writes. **Rules**: F01, W28 (part).
**Requirements**: FR-021. **Incidents**: #1036. **Size**: about 300 lines.
**Depends on**: PR 3e. **Release note**: none (plan).

### Tests (PR 4a)

- [ ] T097 [US2] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1036_stale_bookkeeping` (scenario 2, spec US2 scenario 2):
  an empty planned slot with a lingering fence, seen flag and claim by an
  ended record gets Guest B's code in the same refresh, and the bookkeeping
  is corrected.
- [ ] T098 [P] [US2] Extend `tests/integration/test_slot_read_truth.py`:
  the absorbed sighting and claim corrections; only ground 3 stops a
  correction; a registry commit failure is logged and retried next refresh.

### Implementation (PR 4a)

- [ ] T099 [US2] Move `StaleBookkeeping` and `_allocator_refusal` from
  `custom_components/rental_control/keymaster_owner_fallback_evidence.py`,
  and `async_commit_stale_bookkeeping` from
  `custom_components/rental_control/keymaster_owner_fallback.py`, into
  `custom_components/rental_control/keymaster_slot_read_truth.py`; point
  the fallback modules' imports at the new home.
- [ ] T100 [US2] Absorb the sighting and claim corrections of
  `_stale_sightings` and `_stale_claim` into
  `custom_components/rental_control/keymaster_slot_read_truth.py`, reduce
  its own refusals to ground 3, and log and retry registry commit failures
  (F01, W28 part).

### Status and validation (PR 4a)

- [ ] T101 Set F01 to `done (#PR)` and note W28 "4a done (#PR)" in research
  R2 (FR-062).
- [ ] T102 Run the gate.

---

## PR 4b: Remove the owner fallback write path

**Phase**: 4. **Rules**: W28 (part). **Requirements**: FR-021. **Size**:
about 200 lines. **Depends on**: PR 4a. **Release note**: none (plan).

### Tests (PR 4b)

- [ ] T103 [US2] Rewrite `tests/integration/test_owner_fallback_write.py`
  as fresh-read write tests, and update the fallback imports in
  `tests/integration/test_source_alias_relocation.py`.

### Implementation (PR 4b)

- [ ] T104 [US2] Delete `custom_components/rental_control/keymaster_owner_fallback.py`
  (`async_bind_owner_for_planned_set`, `_async_reconcile_stale_bookkeeping`),
  and make the planned set in
  `custom_components/rental_control/event_overrides_helpers/shell_apply.py`
  call `keymaster_owner_relocation.async_relocate_owner_for_set` directly.

### Status and validation (PR 4b)

- [ ] T105 Note W28 "4b done (#PR)" in research R2 (FR-062).
- [ ] T106 Run the gate.

---

## PR 4c: Delete the fallback evidence module

**Phase**: 4. **Rules**: W28. **Requirements**: FR-021, FR-061. **Size**:
about 310 lines, all deletions. **Depends on**: PR 4b. **Release note**:
none (plan).

### Tests (PR 4c)

- [ ] T107 [US2] Delete the unit tests of the removed helpers
  (`FALLBACK_REASONS`, `evaluate_stale_bookkeeping`) from
  `tests/integration/test_owner_fallback_write.py` and any other file a grep
  for `keymaster_owner_fallback_evidence` finds.

### Implementation (PR 4c)

- [ ] T108 [US2] Delete
  `custom_components/rental_control/keymaster_owner_fallback_evidence.py`.

### Status and validation (PR 4c)

- [ ] T109 Set W28 to `done (#PR)` in research R2 (FR-062).
- [ ] T110 Run the gate.

---

## PR 4d: Match code-owned slots first and drop planner blocks

**Phase**: 4. **Rules**: W18, P01, P04. **Requirements**: FR-023, FR-010.
**Incidents**: #1044. **Size**: about 200 lines. **Depends on**: PR 4c.

### Tests (PR 4d)

- [ ] T111 [US2] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1044_same_name_bookings` (scenario 6, spec US2 scenario 3
  and the same-name edge cases): slot 10 is matched to Booking 1 by the
  code it holds before any name, identity or date heuristic, Booking 2 gets
  another slot, and no code is in two slots. Extend `REMOVED_KINDS` with
  `code_observed`, `code_in_other_slot` and `desired_slot_not_matched`.
- [ ] T112 [P] [US2] Update `tests/unit/test_reconciliation_code_ownership.py`
  and `tests/unit/test_reconciliation_pairing.py`: a code observed anywhere
  in the range matches its guest; unmatched foreign content is stale, so it
  is cleared and the planned code written.

### Implementation (PR 4d)

- [ ] T113 [US2] In `custom_components/rental_control/reconciliation/desired.py`
  and `custom_components/rental_control/reconciliation/desired_ownership.py`
  (`match_code_owned_slots`, `owned_slot_claims`) extend the code-owned
  match to codes observed anywhere in the managed range (W18), remove the `code_in_other_slot` overflow from
  `assign_unmatched_reservations` (P04) and `desired_slot_not_matched` from
  `_classify_slot` (P01).
- [ ] T114 [US2] Remove the `code_observed` refusal from `_slot_refusal` in
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`
  (W18).

### Status, release note and validation (PR 4d)

- [ ] T115 Set W18, P01 and P04 to `done (#PR)` in research R2 (FR-062).
- [ ] T116 [P] Add a reno note (`uv run reno new code-owned-slot-match`)
  under `fixes`: a guest whose code is already in a managed slot keeps that
  slot, and same-name bookings no longer lose a code.
- [ ] T117 Run the gate.

---

## PR 4e: Remove relocation bookkeeping refusals

**Phase**: 4. **Rules**: W07, W09 to W14, W16, W17, W19, W20, W22, W24 to
W26. **Requirements**: FR-020, FR-021, FR-022. **Incidents**: #1034,
#1039, #1046. **Size**: about 350 lines. **Depends on**: PR 4d.

### Tests (PR 4e)

- [ ] T118 [US2] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1034_unfenced_adopted_owner` (scenario 1),
  `test_incident_1039_operator_code_old_slot` (scenario 4) and
  `test_incident_1046_record_empty_slot` (scenario 7, spec US2 scenario 1):
  the planned slot gets the code and the record follows; the old slot is a
  handoff copy or stale content and clears. Extend `REMOVED_KINDS` with
  every kind this PR removes.
- [ ] T119 [P] [US2] Rewrite `tests/integration/test_owner_slot_relocation.py`,
  `tests/integration/test_unfenced_owner_relocation.py`,
  `tests/integration/test_source_alias_relocation.py` and the
  `source_held` case in `tests/integration/test_slot_write_diagnostics.py`:
  relocation depends only on the fresh read of the planned slot and the
  permitted grounds; the state of the previous slot (held, pending clear,
  unreadable, never written) never blocks it (FR-022).

### Implementation (PR 4e)

- [ ] T120 [US2] In
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`
  reduce `evaluate_relocation` to the ground 3 checks and the target
  observation; delete the owner, claim, source, slot and safety refusals
  W07, W09 to W14, W16, W17, W19, W22 and W24 (keep W15 for PR 5e).
  Simplify W20: remove its `slots_unreadable` refusal but keep the
  unreadable slot's last-read code reserved (FR-014, FR-030).
- [ ] T121 [US2] In `custom_components/rental_control/keymaster_owner_relocation.py`
  remove `relocation_evidence_failed` (W25) and `relocation_commit_refused`
  (W26); a commit failure is logged and the write proceeds, with the
  record rebuilt from the read-back.
- [ ] T122 [US2] In
  `custom_components/rental_control/event_overrides_helpers/set_refusals.py`
  delete `ledger_refusal_reason` (W14) and remove the removed kinds from
  `_REASONS`.

### Status, release note and validation (PR 4e)

- [ ] T123 Set W07, W09 to W14, W16, W17, W19, W20, W22 and W24 to W26 to
  `done (#PR)` in research R2 (FR-062).
- [ ] T124 [P] Add a reno note (`uv run reno new relocation-fresh-read`)
  under `fixes`: moving a guest's code to its planned slot no longer waits
  on RC's records of the old slot.
- [ ] T125 Run the gate.

---

## PR 4f: Drop record checks from intent and service calls

**Phase**: 4. **Rules**: W02, W06, W32, W33, W34. **Requirements**:
FR-002, FR-021, FR-042. **Size**: about 300 lines. **Depends on**: PR 4e.

### Tests (PR 4f)

- [ ] T126 [US4] In `tests/integration/test_slot_gate_incidents.py` add
  `test_operator_override_preserved` and `test_other_change_corrected`
  (spec US4 scenarios 1 and 2, US2 scenario 4): the current stay's PIN or
  time override is kept and `target_not_free` is reported; a changed date
  or name is restored to the plan in place, never cleared first (W33);
  after the stay ends the slot clears as stale.
- [ ] T127 [P] [US4] Update `tests/unit/test_keymaster_services.py`,
  `tests/unit/test_keymaster_operation_validation.py`,
  `tests/unit/test_event_overrides.py`, `tests/unit/test_util.py` and
  `tests/unit/test_verified_service_helpers.py`: no ledger reference,
  `owner_slot == slot` or ready snapshot is required (W06), and the
  `verify_slot_ownership` cases are removed (W32).
- [ ] T128 [P] [US4] Update `tests/integration/test_date_shift_code_rotation.py`:
  a date change rotates only a code that is not a current stay's working
  code, and the replaced code stays reserved by its read (W34, FR-014).

### Implementation (PR 4f)

- [ ] T129 [US4] In `custom_components/rental_control/keymaster_operations.py`
  (`async_prepare_verified_operation_intent`) and
  `custom_components/rental_control/keymaster_operation_validation.py`
  (`_authorization_inputs`) keep the lifecycle, association and entity
  checks and drop the need for ledger references, `owner_slot == slot` and
  a ready protected snapshot or token (W06).
- [ ] T130 [US4] Delete `verify_slot_ownership` from
  `custom_components/rental_control/event_overrides_helpers/shell_compat.py`
  and its callers: the `EventOverrides.verify_slot_ownership` alias in
  `custom_components/rental_control/event_overrides.py`,
  `realign_update_times_override` in
  `custom_components/rental_control/event_overrides_helpers/apply_update.py`,
  `custom_components/rental_control/keymaster_services.py` (both calls) and
  `custom_components/rental_control/keymaster_date_services.py`; delete
  `custom_components/rental_control/keymaster_ownership_reports.py` (W32).
- [ ] T131 [US4] In
  `custom_components/rental_control/event_overrides_helpers/shell_apply.py`
  narrow `target_not_free` in `_apply_set_locked` and
  `_slot_confirmed_empty` (and `_observe` in
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`)
  to a current stay's code or an operator override (W02); make
  `_apply_overwrite_manual_change_locked` update in place without
  `shell_apply_clear._authorize_clear` (W33).
- [ ] T132 [US4] In
  `custom_components/rental_control/coordinator_helpers/rotation_guard.py`
  replace the registry-owner check of `require_owned_code_for_rotation` with
  the FR-014 reservation of the read code, and never rotate a current stay's
  code (W34, FR-042).

### Status, release note and validation (PR 4f)

- [ ] T133 Set W02, W06, W32, W33 and W34 to `done (#PR)` in research R2
  (FR-062).
- [ ] T134 [P] Add a reno note (`uv run reno new managed-slot-corrections`)
  under `fixes`: RC corrects managed slots in place, keeps only the current
  stay's PIN and time overrides, and no longer skips slots whose name
  differs.
- [ ] T135 Run the gate.

---

## PR 4g: Let the fresh read decide releases

**Phase**: 4. **Rules**: I14, A04, A05, I16 (part). **Requirements**:
FR-021, FR-014. **Incidents**: #1042, #1059. **Size**: about 300 lines.
**Depends on**: PR 4f.

### Tests (PR 4g)

- [ ] T136 [US2] In `tests/integration/test_slot_gate_incidents.py` extend
  `test_incident_1059_expired_slot_clears` with the adoption part of
  scenario 11: a protected adoption whose lock is unproven follows the
  read, and reconciliation proceeds.
- [ ] T137 [P] [US2] Update `tests/integration/test_adoption_dead_records.py`
  and `tests/unit/test_allocator_release_guard.py`: no release is refused
  for `unverifiable_original_keymaster` or `unverifiable_lock`; an
  `adoption_conflict` reserves the code for both holders and blocks nothing
  else (also the blocking cases in `tests/unit/test_conflict_rejudgement.py`
  and `tests/unit/test_allocator_services.py`).
- [ ] T138 [P] [US2] Delete or rewrite the unfenced-relocation cases that
  import `unfenced_relocation` (grep `tests/`).

### Implementation (PR 4g)

- [ ] T139 [US2] In `custom_components/rental_control/allocator/release_guard.py`
  drop `unverifiable_original_keymaster` and `unverifiable_lock` from
  `_owners_reason` (I14) and make `adoption_conflict` in
  `release_guard_reason` a reservation for both holders (A05). Keep
  `code_still_programmed` as a reservation (I15).
- [ ] T140 [US2] Delete `defer_adoption_move` from
  `custom_components/rental_control/allocator/adoption.py` (A04), and delete
  `custom_components/rental_control/allocator/unfenced_relocation.py` with
  its callers (I16 part).

### Status, release note and validation (PR 4g)

- [ ] T141 Set I14, A04 and A05 to `done (#PR)` and note I16 "4g done
  (#PR)" in research R2 (FR-062).
- [ ] T142 [P] Add a reno note (`uv run reno new release-by-fresh-read`)
  under `fixes`: RC releases and moves code records from what the lock
  shows, and a code recorded for two bookings is reserved for both instead
  of blocking them.
- [ ] T143 Run the gate.

---

## PR 4h: Remove owner release proofs

**Phase**: 4. **Rules**: I16 (part). **Requirements**: FR-021, FR-022.
**Size**: about 300 lines. **Depends on**: PR 4g. **Release note**: none
(plan).

### Tests (PR 4h)

- [ ] T144 [US2] Rewrite the proof cases in
  `tests/unit/test_registry_mutation_transitions.py` as release-by-read
  cases: an owner may leave or move when the cycle's read or plan releases
  it.

### Implementation (PR 4h)

- [ ] T145 [US2] Delete
  `custom_components/rental_control/allocator/registry_owner_release_proofs.py`
  and the proof branch of `_validate_ledger_transition` in
  `custom_components/rental_control/allocator/registry_safety_transitions.py`.

### Status and validation (PR 4h)

- [ ] T146 Note I16 "4h done (#PR)" in research R2 (FR-062).
- [ ] T147 Run the gate.

---

## PR 4i: Remove sibling fences

**Phase**: 4. **Rules**: I16. **Requirements**: FR-022. **Size**: about 290
lines. **Depends on**: PR 4h. **Release note**: none (plan).

### Tests (PR 4i)

- [ ] T148 [US2] Update `tests/integration/test_allocator_cross_entry.py`
  and `tests/integration/test_verified_clear_recovery.py` for the removed
  sibling fences.

### Implementation (PR 4i)

- [ ] T149 [US2] Move `_carriers_at` into
  `custom_components/rental_control/keymaster_slot_read_truth.py` (its
  `_stale_fences` still uses it until PR 5a), then delete
  `custom_components/rental_control/allocator/sibling_fences.py` and its use
  in `custom_components/rental_control/allocator/allocator_lifecycle.py`.

### Status and validation (PR 4i)

- [ ] T150 Set I16 to `done (#PR)` in research R2 (FR-062).
- [ ] T151 Run the gate.

---

## PR 5a: Resolve unbacked pending markers

**Phase**: 5, markers and registry scope. **Rules**: W23, W29, W30, F03.
**Requirements**: FR-024. **Incidents**: #1038. **Size**: about 300 lines.
**Depends on**: PR 4i.

### Tests (PR 5a)

- [ ] T152 [US2] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1038_unbacked_fence` (scenario 3): a pending allocation
  fence with no operation behind it is resolved from the read within the
  refresh, and Guest C gets a code. Extend `REMOVED_KINDS` with
  `fence_already_present`, `pending_clear` and `ambiguous_pending_clear`.
- [ ] T153 [P] [US2] Update `tests/integration/test_slot_concurrency.py`:
  `target_fenced` applies only while `async_slot_operation` holds the slot;
  a clear retained for retry (FR-012, FR-013) persists and never blocks the
  write that supersedes it.

### Implementation (PR 5a)

- [ ] T154 [US2] In `custom_components/rental_control/keymaster_slot_read_truth.py`
  make `_stale_fences` resolve every fence not backed by an in-flight
  `async_slot_operation` from the read in the same refresh, and in
  `custom_components/rental_control/event_overrides.py` (`_pending_fences`)
  count a fence only while it is backed (F03, W23).
- [ ] T155 [US2] In `custom_components/rental_control/keymaster_operation_fences.py`
  make `append_operation_fence` refuse only on a backed fence, reported as
  `target_fenced` (W30), and in
  `custom_components/rental_control/keymaster_operations.py` make intent
  preparation's pending-clear check refuse only while the clear is in
  flight (W29).

### Status, release note and validation (PR 5a)

- [ ] T156 Set W23, W29, W30 and F03 to `done (#PR)` in research R2
  (FR-062).
- [ ] T157 [P] Add a reno note (`uv run reno new unbacked-markers`) under
  `fixes`: a leftover "operation in progress" marker no longer blocks a
  slot for later refreshes.
- [ ] T158 Run the gate.

---

## PR 5b: Validate registry changes per record

**Phase**: 5. **Rules**: I12, I13, I17, I18. **Requirements**: FR-032,
SC-004. **Incidents**: #1056, #1059. **Size**: about 380 lines.
**Depends on**: PR 5a.

### Tests (PR 5b)

- [ ] T159 [US3] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1054_dead_record_held` (scenario 9, record part, spec US3
  scenario 3): a dead record on a cleared slot whose transition fails is the
  only change held; every other record and entry commits. Extend
  `REMOVED_KINDS` with `snapshot_transition_invalid`.
- [ ] T160 [P] [US3] Rewrite the whole-transaction rejections in
  `tests/integration/test_registry_transactions.py` and update
  `tests/integration/test_registry_concurrency.py`,
  `tests/integration/test_registry_activation.py` and
  `tests/unit/test_allocator_activation.py`: passing groups commit, a
  failing group and its dependants (both records of a forced re-issue) are
  held together, and the held group is retried from the next read.
- [ ] T161 [P] [US3] Extend `tests/unit/test_diagnostics.py` for the entry's
  `registry_change_held` count, with no code in the output.

### Implementation (PR 5b)

- [ ] T162 [US3] Run `failed_transition_check` in
  `custom_components/rental_control/allocator/registry_safety_transitions.py`
  per record group (I17), and the checks of
  `custom_components/rental_control/allocator/owner_transitions.py` (I13)
  and `custom_components/rental_control/allocator/registry_snapshot_owner_transitions.py`
  (I18) per record.
- [ ] T163 [US3] In `custom_components/rental_control/allocator/registry_commit.py`
  (`_commit_transaction_locked`) commit the passing groups and hold back
  each failing group with its dependants (I12), keeping the in-memory held
  record change of data-model.md; report it through
  `custom_components/rental_control/allocator/registry_transition_reports.py`
  and the `registry_change_held` count in
  `custom_components/rental_control/coordinator_helpers/diagnostics.py`.

### Status, release note and validation (PR 5b)

- [ ] T164 Set I12, I13, I17 and I18 to `done (#PR)` in research R2
  (FR-062).
- [ ] T165 [P] Add a reno note (`uv run reno new per-record-registry-commit`)
  under `fixes`: one code record that fails the registry check no longer
  blocks every other record.
- [ ] T166 Run the gate.

---

## PR 5c: Stop withholding whole cycles

**Phase**: 5. **Rules**: I09, I10, I11, W21. **Requirements**: FR-032,
SC-004. **Incidents**: #1038, #1054, #1056. **Size**: about 250 lines.
**Depends on**: PR 5d.

**Note**: this PR lets a write proceed while its record change is held.
FR-032 requires the shared in-flight reservation to exist before such a
write is dispatched, so PR 5d merges before this PR, as the plan's merge
order also states (FR-081 and Constitution II: additive safety lands
before the gate it replaces). PR labels and task IDs keep the plan's
numbering.

### Tests (PR 5c)

- [ ] T167 [US3] In `tests/integration/test_slot_gate_incidents.py` extend
  `test_incident_1054_dead_record_held` to the full scenario 9 with two
  entries: every other guest of both entries gets a code, and the failing
  record withholds no write FR-003 permits. Extend `REMOVED_KINDS` with
  `protective_unknown` and `safety_history_invalid`.
- [ ] T168 [P] [US3] Rewrite `tests/integration/test_registry_protective_unknown.py`,
  and update the `protective_unknown` cases in
  `tests/integration/test_adoption_dead_records.py`,
  `tests/integration/test_allocator_adoption.py`,
  `tests/integration/test_lockless_end_to_end.py`,
  `tests/integration/test_lockless_unverified_registry.py`,
  `tests/integration/test_registry_snapshot.py`,
  `tests/unit/test_protection_gate.py` and
  `tests/unit/test_allocator_lifecycle_guards.py`: results are per record,
  storage and snapshot readiness are reported and never withheld, and
  `request_not_current` retries next refresh.

### Implementation (PR 5c)

- [ ] T169 [US3] Make `resolve_cycle` and `_resolve_protected_cycle` in
  `custom_components/rental_control/allocator/issuance.py`, `async_allocate`
  and `async_adopt` in `custom_components/rental_control/allocator/allocator.py`,
  and `async_rekey` in
  `custom_components/rental_control/allocator/protection_gate.py` return
  per-record results; retire `protective_unknown_cycle_result` and the
  `protective_unknown` outcome (I09, I10).
- [ ] T170 [US3] Report `protection_not_ready`, `snapshot_not_ready` and
  `observation_preflight_failed` in diagnostics instead of withholding,
  and keep `request_not_current` as a next-refresh retry (I11).
- [ ] T171 [US3] Remove `safety_history_invalid` as a write refusal from
  `_safety_refusal` in
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`
  and from `evaluate_slot_reads` in
  `custom_components/rental_control/keymaster_slot_read_truth.py`; the
  record is held back instead (W21).

### Status, release note and validation (PR 5c)

- [ ] T172 Set I09, I10, I11 and W21 to `done (#PR)` in research R2
  (FR-062).
- [ ] T173 [P] Add a reno note (`uv run reno new no-cycle-withhold`) under
  `fixes`: a registry record RC cannot validate no longer stops every code
  in the refresh.
- [ ] T174 Run the gate.

---

## PR 5d: Reserve codes of in-flight writes

**Phase**: 5. **Requirements**: FR-032 (in-flight reservation), SC-008.
**Size**: about 250 lines. **Depends on**: PR 5b (merges before PR 5c).
**Release note**: none
(plan).

### Tests (PR 5d)

- [ ] T175 [US6] In `tests/integration/test_slot_gate_incidents.py` extend
  `test_followup_storage_failure_read_evidence` with the write part of
  scenario 19 and add `test_in_flight_reservation`: a concurrent cycle of
  another entry cannot issue a code whose write is in flight; a reload and
  a restart during an unsettled write keep the code reserved; the first
  readable read after the write settles (one that records the code or
  shows it absent) ends it, a read taken while the write is
  unsettled does not, a read after the settle that still finds the slot
  unreadable does not (T177, T178), a failed or raising dispatch settles
  it, and
  unloading or removing the dispatching entry before the read keeps the
  code reserved while another entry's range covers the slot, and removing
  the only entry that covers it drops the settled reservation; after a
  restart, the other entry's code stays reserved
  when the entries set up in either order.
- [ ] T176 [P] [US6] Extend `tests/unit/test_evidence_store.py` (T037) for
  the `in_flight` list: encoded code, `entry_id`, `lock_key`, `slot` and
  `dispatched_at` round trip, one item per code, and `settled_at` never
  persisted.

### Implementation (PR 5d)

- [ ] T177 [US6] Add `_in_flight: dict[str, InFlightWrite]` (live only,
  not in `registry_mutation._PROJECTED_FIELDS`; a staged operation ends
  an item through `after_commit`, data-model.md Staged cycles) to
  `custom_components/rental_control/allocator/allocator.py` (with its
  protocol and lifecycle declarations), exclude it in `select_code` in
  `custom_components/rental_control/allocator/issuance.py`, and end each
  item in `track_read_lock` in
  `custom_components/rental_control/allocator/issuance_observation.py` on
  the first readable read of the item's own `lock_key` and `slot`,
  observed after the item's in-memory `settled_seq` (data-model.md,
  Observation order; a restored item has 0): a read that records the
  code or shows it absent. A read that leaves the slot unreadable, a read
  of another lock or slot, or one concurrent with an unsettled write,
  never ends it.
  Unloading or removing the dispatching entry
  (`_forget_removed_entry_gate`, `_mark_entry_removed_unlocked` in
  `custom_components/rental_control/allocator/allocator_lifecycle.py`)
  drops none of its `_in_flight` items, in memory or in the evidence Store,
  which belongs to no entry. Besides that read, only rule 2 (T045) ends a
  settled item: no configured entry's managed range on its `lock_key`
  covers its `slot` (R0). A restored item is settled at restore, since no
  write survives the process.
- [ ] T178 [US6] Add the reservation under the allocator lock before
  `async_fire_set_code` is dispatched from
  `custom_components/rental_control/event_overrides_helpers/shell_apply.py`,
  whatever the state of the protected snapshot, and set its `settled_at`
  and `settled_seq` in a `finally` around the `async_fire_set_code` call, so an
  acknowledged, failed or raising dispatch settles it; the reservation
  itself stays until the next readable read of its slot (T177), so a slot
  that is still unreadable after the settle keeps the code reserved.
- [ ] T179 [US6] Persist every entry's reservations in the evidence
  Store's `in_flight` list in
  `custom_components/rental_control/allocator/evidence_store.py`, and
  restore them once in `async_get_or_create_allocator` in
  `custom_components/rental_control/allocator/singleton.py`, after
  `allocator.async_load()` returns, whatever its activation outcome (valid,
  migrated, absent, failed or protective-unknown), and before the allocator
  is published. Do not restore inside `async_activate_protected_store` in
  `custom_components/rental_control/allocator/activation.py`, whose
  outcomes return early. Every entry's reservations are then restored
  before any entry's first cycle, so setup order cannot let one entry
  issue another's unsettled code.

### Status and validation (PR 5d)

- [ ] T180 Note the FR-032 in-flight reservation "done (#PR)" under
  research R8 in `specs/027-simplify-slot-gates/research.md` (FR-062).
- [ ] T181 Run the gate.

---

## PR 5e: Never drop a re-issue

**Phase**: 5. **Rules**: R01, R02, R04, R05, W15, A02. **Requirements**:
FR-025, FR-026. **Incidents**: #1056. **Size**: about 250 lines.
**Depends on**: PR 5c.

### Tests (PR 5e)

- [ ] T182 [US2] In `tests/integration/test_slot_gate_incidents.py` add
  `test_incident_1056_forced_reissue` (scenario 10, spec US2 scenario 5):
  with one released owner failing the transition check, the forced
  re-issue applies on the next refresh with a readable lock, or is reported
  with a catalog kind; it is never dropped. Extend `REMOVED_KINDS` with
  `owner_held` and `reissue_pending`.
- [ ] T183 [P] [US2] Update `tests/unit/test_reissue_service.py`,
  `tests/unit/test_reissue_preview.py`, `tests/unit/test_allocator_reissue.py`,
  `tests/unit/test_allocator_reissue_cycle.py` and
  `tests/unit/test_reissue_suppression.py`: a re-issue into an unreadable
  slot is refused `slot_unreadable`, retained and reported (R01); the
  inherited preview and real refusals are gone (R02); a hold keeps the
  replaced code reserved until a read shows it gone and never blocks the
  replacement write (R05, FR-026).

### Implementation (PR 5e)

- [ ] T184 [US2] In `custom_components/rental_control/coordinator_helpers/reissue.py`
  retain a forced re-issue until it applies or is reported with a catalog
  kind, instead of dropping it (R04); keep the `_physical_refusal`
  refusal in `custom_components/rental_control/allocator/reissue_service.py`
  with the request retained (R01).
- [ ] T185 [US2] Remove `adoption_pending`, `unaccounted_slots`,
  `recovery_fail_closed` and `protective_unknown` from `_PREVIEW_REFUSALS`
  and `_REAL_REFUSALS` in
  `custom_components/rental_control/allocator/reissue_service.py` and from
  `custom_components/rental_control/allocator/reissue_preview.py` (R02).
- [ ] T186 [US2] Make `forced_hold_retention_reason` in
  `custom_components/rental_control/allocator/reissue_holds.py` (R05),
  `owner_held` in `_claim_refusal` of
  `custom_components/rental_control/keymaster_owner_relocation_evidence.py`
  and in `custom_components/rental_control/keymaster_slot_read_truth.py`
  (W15), and `reissue_pending` in `adopt_unlocked` of
  `custom_components/rental_control/allocator/adoption.py` (A02) reserve the
  replaced code only.

### Status, release note and validation (PR 5e)

- [ ] T187 Set R01, R02, R04, R05, W15 and A02 to `done (#PR)` in research
  R2 (FR-062).
- [ ] T188 [P] Add a reno note (`uv run reno new reissue-never-dropped`)
  under `fixes`: a forced code re-issue is applied on the next refresh the
  lock accepts it, or reported with a reason; it is never silently dropped.
- [ ] T189 Run the gate.

---

## PR 6a: Catalog, mapping and diagnostics

**Phase**: 6, refusal catalog. **Rules**: W01, W03, W04, W05, W27, W31,
A01, A03, C01. **Requirements**: FR-003, FR-050, FR-051, FR-052, FR-054,
SC-005 (log and diagnostics part), SC-006, SC-007. **Size**: about 300
lines. **Depends on**: PR 5e.

### Tests (PR 6a)

- [ ] T190 [P] [US5] Create `tests/unit/test_refusal_catalog.py` (SPDX
  header): `_REASONS` holds exactly the six contract kinds (SC-006); every
  `report_set_refusal` call site passes a catalog kind (FR-051); no removed
  kind string remains in `custom_components/` (grep test); each internal
  reason maps to one kind (W03 to W05 and W06 to `lock_unavailable`; W31
  and A01 to `owner_changed`; W30 to `target_fenced`).
- [ ] T191 [P] [US5] Add a log-once test to
  `tests/unit/test_refusal_catalog.py`: one WARNING when a (slot,
  operation, kind) starts or changes, DEBUG on repeats, INFO on resolve,
  never a guest name or code (FR-054).
- [ ] T192 [P] [US5] Update `tests/integration/test_slot_write_diagnostics.py`
  with a diagnostics snapshot: `refusal_kind`, `refusal_resolution` and
  `refusal_refreshes` per managed slot replace `last_set_refusal`,
  `last_update_times_refusal` and `last_clear_refusal` (FR-052).
- [ ] T193 [US5] In `tests/integration/test_slot_gate_incidents.py` switch
  the `REMOVED_KINDS` check of `assert_slot_invariants` to "only catalog
  kinds" (FR-051) and add `test_each_catalog_kind_in_diagnostics`
  (spec US5 independent test and scenarios 1 and 3).

### Implementation (PR 6a)

- [ ] T194 [US5] Replace `_REASONS` in
  `custom_components/rental_control/event_overrides_helpers/set_refusals.py`
  with the six kinds of `specs/027-simplify-slot-gates/contracts/refusal-catalog.md`
  (ground, resolution text, operator action), and make
  `report_set_refusal` map every internal reason to one kind: merge W03,
  W04, W05 (and W06) into `lock_unavailable`; keep `target_unmanaged` (W01,
  C01), `owner_changed` (W27, W31, A01) and the A03
  `identity_code_mismatch` report at their call sites in
  `custom_components/rental_control/event_overrides_helpers/shell_apply.py`,
  `custom_components/rental_control/event_overrides_helpers/shell_apply_clear.py`,
  `custom_components/rental_control/keymaster_owner_relocation.py` and
  `custom_components/rental_control/allocator/adoption.py`.
- [ ] T195 [US5] Replace `EventOverrides._set_refusals` in
  `custom_components/rental_control/event_overrides.py` with the per-slot
  refusal state of data-model.md (`slot`, `operation`, `kind`,
  `refreshes`, `due`, `logged`), with log-once per kind change.
- [ ] T196 [US5] In
  `custom_components/rental_control/coordinator_helpers/slot_write_diagnostics.py`
  (`annotate`) add `refusal_kind`, `refusal_resolution` and
  `refusal_refreshes`, and drop the three `last_*_refusal` fields.
- [ ] T197 Measure SC-007 with `wc -l` over the research R3 module list and
  record the result (target at most 4,351 lines) under R3 in
  `specs/027-simplify-slot-gates/research.md`.

### Status, release note and validation (PR 6a)

- [ ] T198 Set W01, W03, W04, W05, W27, W31, A01, A03 and C01 to
  `done (#PR)` in research R2 (FR-062).
- [ ] T199 [P] Add a reno note (`uv run reno new refusal-catalog`) under
  `features`: diagnostics show per slot why a write or clear was refused,
  how it resolves and for how many refreshes, from a catalog of six kinds.
- [ ] T200 Run the gate.

---

## PR 6b: Repair reasons, removed notices and docs

**Phase**: 6. **Rules**: C10, I19, I20. **Requirements**: FR-052,
FR-053, SC-005. **Size**: about 300 lines. **Depends on**: PR 6a.

### Tests (PR 6b)

- [ ] T201 [US5] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_repair` (scenario 23, spec US5 scenario 2): a due guest
  refused `slot_unreadable` for two refreshes raises one
  `door_code_missing` Repair with reason `slot_unreadable` and its
  resolution, naming the entry and slot but no guest or code, removed when
  the slot reads; a due guest whose write is dispatched but never confirmed
  still raises it (`not_confirmed`); a stale slot `clear_unconfirmed` for
  two refreshes raises the `stale_slot_not_cleared` text; a refusal for a
  guest not yet due raises it once the guest becomes due.
- [ ] T202 [P] [US5] Update `tests/unit/test_door_code_alerts.py`: Repair
  removal on resolve, on leaving the managed range and on unload; the
  streak comes from the refusal state.
- [ ] T203 [P] [US5] Delete `tests/unit/test_withheld_cycles.py`, and the
  `record_retry_failure` cases in `tests/unit/test_event_overrides.py` and
  `tests/unit/test_util.py`; update the unreadable-slot notification cases
  found by a grep for `report_unreadable_slots` and
  `report_unaccounted_slots`.
- [ ] T204 [P] [US5] Extend `tests/unit/test_translations.py`: key parity
  across the three files, the new `stale_slot_not_cleared` key present, the
  removed keys absent, and no text naming a guest or a code.

### Implementation (PR 6b)

- [ ] T205 [US5] In
  `custom_components/rental_control/coordinator_helpers/door_code_alerts.py`
  keep the `door_code_missing` issue ID and `MISSING_REFRESHES`, set the
  `reason` placeholder to the catalog kind, `clear_unconfirmed` or
  `not_confirmed`, add the `resolution` placeholder, and raise the
  `stale_slot_not_cleared` text for a refused or unconfirmed stale clear
  (FR-053).
- [ ] T206 [US5] Delete
  `custom_components/rental_control/coordinator_helpers/withheld_cycles.py`
  and its `adoption_withheld` Repair (I19), with its callers: the
  `withheld_cycles.report` call in
  `custom_components/rental_control/coordinator_helpers/code_allocation.py`,
  the `forget_entry` calls in `custom_components/rental_control/__init__.py`,
  and the `withheld_cycles` section (`_blocked_cycle_reports`) in
  `custom_components/rental_control/allocator/diagnostics.py`. Delete the
  notifications in
  `custom_components/rental_control/coordinator_helpers/unreadable_slots.py`
  and the `report_unreadable_slots` call in `code_allocation.py` (I20).
  Delete `record_retry_failure` from
  `custom_components/rental_control/event_overrides_helpers/shell_compat.py`
  (and its `EventOverrides` alias), `DEFAULT_MAX_RETRY_CYCLES` from
  `custom_components/rental_control/const.py`, their uses in
  `custom_components/rental_control/keymaster_service_helpers.py`
  and `custom_components/rental_control/keymaster_services.py` (the
  `_escalated` read), the `_retry_counts` read in
  `custom_components/rental_control/diagnostics.py` and
  `custom_components/rental_control/event_overrides_helpers/diagnostics.py`,
  and `_escalated` and `_retry_counts` in
  `custom_components/rental_control/event_overrides.py`, folded into
  `pending_clear.attempts` (C10).
- [ ] T207 [US5] Update `custom_components/rental_control/strings.json`,
  `custom_components/rental_control/translations/en.json` and
  `custom_components/rental_control/translations/fr.json`: the
  `door_code_missing` text with `reason` and `resolution`, the new
  `stale_slot_not_cleared` text, and the removed keys deleted.
- [ ] T208 [P] [US5] Add the "Why a slot was not written" section to
  `README.md`, listing the six kinds, their meaning and resolution in
  contract order; it must pass the `write-good` hook.

### Status, release note and validation (PR 6b)

- [ ] T209 Set C10, I19 and I20 to `done (#PR)` in research R2 (FR-062).
- [ ] T210 [P] Add a reno note (`uv run reno new refusal-repairs`) with
  `fixes` (the Repair names the reason and how it resolves, and also covers
  a stale slot that is not cleared) and `upgrade` (the "adoption withheld"
  Repair and the unreadable-slot, unaccounted-slot and clear-retry
  notifications are removed; dismiss any that remain).
- [ ] T211 Run the gate.

---

## PR 7: Resolve Keymaster entities only through the linked lock

**Phase**: 7, name-based cleanup. **Rules**: N01 to N04. **Requirements**:
FR-070, FR-071, FR-072, SC-010. **Size**: about 250 lines. **Depends on**:
nothing; it may land at any time. If it lands before PR 1a, it creates
`tests/integration/test_slot_gate_incidents.py` with the T002 fixture
constants, and T002 then extends it. **Release note**: none (FR-072).

### Tests (PR 7)

- [ ] T212 [US7] In `tests/integration/test_slot_gate_incidents.py` add
  `test_followup_name_based_cleanup` (scenario 22, spec US7 scenario 1):
  after renaming the Keymaster lock, listeners, startup readability and
  slot handlers still resolve through the linked lock.
- [ ] T213 [P] [US7] Update `tests/unit/test_state_handlers.py`,
  `tests/unit/test_startup_readability.py`,
  `tests/unit/test_keymaster_services.py` and `tests/unit/test_util.py` for
  the removed fallbacks, and `tests/unit/test_coordinator.py`,
  `tests/unit/test_allocator_singleton.py` and
  `tests/integration/test_verified_checkin.py` for the removed
  `async_setup_keymaster_overrides`. Add a case: an unlinked entry
  registers no slot listeners and runs no no-op setup step (spec US7
  scenario 2).
- [ ] T214 [P] [US7] Create `tests/unit/test_no_name_addressing.py` (SPDX
  header): no `_code_slot_` entity ID is built from a lock name anywhere in
  `custom_components/rental_control/` (SC-010).

### Implementation (PR 7)

- [ ] T215 [US7] Delete `_legacy_listener_entities` from
  `custom_components/rental_control/keymaster_feedback_listener.py` (N01)
  and the fallback in `_managed_slot_readability_entity_ids` of
  `custom_components/rental_control/startup_readability.py` (N02).
- [ ] T216 [US7] In `custom_components/rental_control/state_handlers.py`
  remove the name fallbacks of `_resolve_context`,
  `_read_slot_state_snapshot` and `_read_enabled_slot_states`, resolving
  through the linked lock only (N03).
- [ ] T217 [US7] Delete `_async_setup_keymaster_overrides_impl` from
  `custom_components/rental_control/coordinator_helpers/coordinator_setup_shell.py`,
  `async_setup_keymaster_overrides` from
  `custom_components/rental_control/coordinator.py`, and its callers in
  `custom_components/rental_control/__init__.py` and
  `custom_components/rental_control/coordinator_helpers/coordinator_config_shell.py`
  (N04).

### Status and validation (PR 7)

- [ ] T218 Set N01 to N04 to `done (#PR)` in research R2.8 (FR-062).
- [ ] T219 Run the gate, plus
  `uv run pytest tests/unit/test_state_handlers.py
  tests/unit/test_startup_readability.py -q` first.

---

## Final: Feature completion

- [ ] T220 Confirm every R2 row with a `planned` status now reads
  `done (#PR)`, that SC-007 recorded by T197 meets the target, and that
  `tests/integration/test_slot_gate_incidents.py` holds all 12 incident
  scenarios (SC-001) and follow-ups 13 to 23. Add any missing case in a
  separate `Test(...)` PR.
- [ ] T221 Confirm at least one merged PR per phase, each within the size
  target or split (SC-011, FR-080 to FR-082), then commit the final
  `tasks.md` checkbox updates in a separate `Docs(tasks)` commit.

## Dependencies and execution order

- Merge order: 1a → 1b → 1c → 2 → 3a → 3b → 3c → 3d → 3e → 4a → 4b → 4c →
  4d → 4e → 4f → 4g → 4h → 4i → 5a → 5b → 5d → 5c → 5e → 6a → 6b. PR 7 has
  no dependency and may land at any point.
- Each PR starts from `main` with the previous PR merged. Key reasons:
  - 1c needs 1b's single clear path to carry the reset read-back.
  - 2 persists the evidence that 1a to 1c produce.
  - 3b (the FR-031 comparison) lands before 3c to 3e remove the wait, so
    every release stays safe alone (FR-081).
  - 3c must remove W08 because it deletes `recovery.adoption_blocks`,
    which `_owner_refusal` and `_allocator_refusal` call.
  - 4i moves `_carriers_at` into `keymaster_slot_read_truth`, whose
    `_stale_fences` 5a then rewrites.
  - 4a moves helpers into `keymaster_slot_read_truth` before 4b and 4c
    delete their old modules.
  - 4e needs 4d's code-owned match, so relocation no longer needs
    `code_observed`.
  - 5d's in-flight reservation reuses 2's evidence Store persistence,
    and it merges before 5c, which lets held-record writes proceed
    (FR-032, FR-081).
  - 6a documents the final set, so it follows every removal; 6b needs 6a's
    refusal state.
- Within a group: tests first; `[P]` tasks may run together; the other
  tasks run in ID order, except that appended tasks run where their
  dependents need them: in PR 2, T228 runs before T046 and T224, which
  take back the codes it moves. The status, reno and validation tasks
  come last, and the validation task depends on all of them.

## Parallel examples

- PR 1a: T006 and T007 (after T002 to T005, which share one file).
- PR 2: T037, T038, T039, T040, T231 and T232; then T049 with the
  implementation.
- PR 3c: T070, T071, T072 and T073.
- PR 4f: T127 and T128.
- PR 6a: T190 and T192 (T191 extends T190's file, so it follows it).
- PR 6b: T202, T203, T204, and T208 with the implementation.
- PR 7: T213 and T214; PR 7 as a whole may run beside any other PR.

## Implementation strategy

1. **MVP (Phase 1, PRs 1a to 1c)**: stale slots always clear (US1), the
   top-priority policy P3. Ship and watch before going on.
2. **Phases 2 and 3**: reservations survive restarts (US6), then
   uncertainty stops stalling other slots and entries (US3). The comparison
   (3b) always precedes the wait's removal.
3. **Phase 4**: the fresh read decides writes (US2, US4).
4. **Phase 5**: markers, registry scope and re-issues (US2, US3, US6).
5. **Phase 6**: the catalog, diagnostics and Repairs document the final set
   (US5).
6. **Phase 7**: independent cleanup (US7).

## User story coverage

| Story | Tasks |
|---|---|
| US1 (stale slots always clear) | T002-T004, T006-T011, T015-T023, T027-T030 |
| US2 (every eligible guest gets a code) | T078, T097-T100, T103, T104, T107, T108, T111-T114, T118-T122, T136-T140, T144, T145, T148, T149, T152-T155, T182-T186 |
| US3 (uncertainty stays isolated) | T051-T055, T059-T064, T068-T077, T082-T084, T088-T093, T159-T163, T167-T171, T226, T227 |
| US4 (protection stays) | T005, T036, T126-T132 |
| US5 (small documented refusal set) | T190-T196, T201-T208 |
| US6 (evidence survives reload) | T034, T035, T037-T039, T041-T047, T175-T179, T222-T225, T228-T232 |
| US7 (no name-based addressing) | T212-T217 |

## Requirement coverage

| ID | Tasks |
|---|---|
| FR-001 | T002, T005, T190, T194 |
| FR-002 | T005, T126, T131 |
| FR-003 | T020, T120, T190, T194 |
| FR-004 | T062, the gate in every validation task, T190 |
| FR-010 | T015, T016, T018, T020, T112, T113 |
| FR-011 | T004, T006, T010, T011 |
| FR-012 | T003, T019, T021, T022 |
| FR-013 | T004, T007, T008, T009 |
| FR-014 | T027-T030, T128, T132 |
| FR-015 | T017, T022 |
| FR-016 | T016, T023 |
| FR-020 | T118, T120 |
| FR-021 | T097-T100, T103, T104, T107, T108, T129, T130, T139, T144, T145 |
| FR-022 | T119, T120, T144, T145, T148, T149 |
| FR-023 | T016, T023, T111-T114 |
| FR-024 | T152-T155 |
| FR-025 | T182-T185 |
| FR-026 | T183, T186 |
| FR-030 | T009, T051-T055 |
| FR-031 | T059-T064, T068, T070-T076, T082-T084, T088-T093, T226, T227 |
| FR-032 | T035, T047, T159-T163, T167-T171, T175-T179 |
| FR-033 | T059, T069, T074 |
| FR-040 | T034, T036, T041-T046, T222-T225, T228-T232 |
| FR-041 | T036 |
| FR-042 | T002, T006, T010, T015, T059, T128, T132 |
| FR-050 | T190, T194 |
| FR-051 | T190, T193 |
| FR-052 | T192, T196, T201 |
| FR-053 | T201, T202, T205, T207 |
| FR-054 | T191, T195 |
| FR-060 | Met by the plan stage (research R2); T220 confirms the statuses |
| FR-061 | The removed-refusal convention; T006, T018, T052, T070-T073, T083, T090, T107, T119, T127, T137, T138, T144, T160, T168, T183, T203, T213 |
| FR-062 | T012, T024, T031, T048, T056, T065, T079, T085, T094, T101, T105, T109, T115, T123, T133, T141, T146, T150, T156, T164, T172, T180, T187, T198, T209, T218, T220 |
| FR-070 | T212, T213, T215, T216, T224 |
| FR-071 | T213, T217 |
| FR-072 | T212, T213 (no reno note) |
| FR-080 | Delivery conventions, T221 |
| FR-081 | Every group's tests, reno and validation tasks |
| FR-082 | The size convention, T221 |
| SC-001 | T003, T015, T016, T068, T097, T111, T118, T136, T152, T159, T167, T182, T220 |
| SC-002 | T003, T016, T018 |
| SC-003 | T097, T111, T118 |
| SC-004 | T051, T159, T167 |
| SC-005 | T191, T192, T201 |
| SC-006 | T190 |
| SC-007 | T197, T220 |
| SC-008 | T034, T175, T179, T222, T228-T232 |
| SC-009 | T002, T005 |
| SC-010 | T214 |
| SC-011 | T221 |
| Constitution VII (performance) | T040, T061 |

## Inventory rule coverage (research R2)

Every rule with a simplify, remove or kept-removed decision, every kept rule
an implementation PR touches, and every R2.8 name rule maps to a task.
Rules marked `n/a` in R2 (C09, P06, I08, I15, I22, R03, F02) have no PR and
stay unchanged; tasks that rely on them name them (T078 for I08, T139 for
I15).

| Rule | Decision | PR | Tasks |
|---|---|---|---|
| W01 | Keep | 6a | T194, T198 |
| W02 | Simplify | 4f | T126, T131, T133 |
| W03, W04, W05 | Simplify | 6a | T190, T194, T198 |
| W06 | Simplify | 4f | T127, T129, T133 |
| W07 | Remove | 4e | T120, T123 |
| W08 | Remove | 3c (plan: 4e) | T073, T075, T079 |
| W09, W10, W11, W12, W13, W14 | Simplify or remove | 4e | T119, T120, T122, T123 |
| W15 | Simplify | 5e | T186, T187 |
| W16, W17, W19, W20, W22, W24 | Simplify or remove | 4e | T119, T120, T123 |
| W18 | Simplify | 4d | T111-T114, T115 |
| W21 | Simplify | 5c | T171, T172 |
| W23 | Simplify | 5a | T153, T154, T156 |
| W25, W26 | Remove | 4e | T121, T123 |
| W27 | Keep | 6a | T194, T198 |
| W28 | Remove | 4a, 4b, 4c | T099-T101, T103-T105, T107-T109 |
| W29, W30 | Simplify | 5a | T153, T155, T156 |
| W31 | Keep | 6a | T194, T198 |
| W32 | Remove | 1b (clear), 4f | T019, T021, T024, T127, T130, T133 |
| W33 | Simplify | 4f | T126, T131, T133 |
| W34 | Simplify | 4f | T128, T132, T133 |
| A01 | Keep | 6a | T194, T198 |
| A02 | Simplify | 5e | T186, T187 |
| A03 | Keep | 6a | T194, T198 |
| A04 | Remove | 4g | T140, T141 |
| A05 | Simplify | 4g | T137, T139, T141 |
| A06 | Remove | 3e | T088-T094 |
| C01 | Keep | 6a | T194, T198 |
| C02 | Simplify | 1b | T018, T020, T024 |
| C03 | Simplify | 1a | T006, T010, T012 |
| C04 | Remove | 1a | T003, T004, T006-T009, T012 |
| C05, C06 | Kept removed | 1b | T018, T024 |
| C07 | Keep | 1b | T019, T021, T024 |
| C08 | Keep | 1b | T017, T022, T024 |
| C10 | Simplify | 6b | T201, T203, T206, T209 |
| P01 | Remove | 4d | T112, T113, T115 |
| P02 | Simplify | 1a | T006, T009, T012 |
| P03 | Simplify | 3c | T072, T078, T079 |
| P04 | Remove | 4d | T111-T113, T115 |
| P05 | Keep | 1a | T006, T011, T012 |
| I01 | Simplify | 3a | T051-T053, T055, T056 |
| I02 | Kept removed | 3a | T052, T056 |
| I03 | Remove | 3c | T068, T070, T074, T079 |
| I04 | Remove | 3d | T082-T085 |
| I05 | Remove | 3a | T051, T052, T054, T056 |
| I06, I07 | Simplify | 3c | T070, T071, T074, T079 |
| I09, I10, I11 | Simplify | 5c | T167-T170, T172 |
| I12, I13, I17, I18 | Simplify | 5b | T159, T160, T162-T164 |
| I14 | Simplify | 4g | T137, T139, T141 |
| I16 | Remove | 4g, 4h, 4i | T138, T140, T141, T144-T146, T148-T150 |
| I19 | Remove | 6b | T203, T206, T209 |
| I20 | Simplify | 6b | T203, T206, T209 |
| I21 | Remove | 3a | T055, T056 |
| I23 | Remove | 3c | T072, T077, T079 |
| I24 | Kept removed | 3c | T069, T079 |
| R01 | Keep | 5e | T183, T184, T187 |
| R02 | Remove | 5e | T183, T185, T187 |
| R04 | Remove | 5e | T182, T184, T187 |
| R05 | Simplify | 5e | T183, T186, T187 |
| F01 | Simplify | 4a | T098, T100, T101 |
| F03 | Simplify | 5a | T152, T154, T156 |
| N01, N02 | Remove | 7 | T213, T215, T218 |
| N03 | Remove | 7 | T213, T216, T218 |
| N04 | Remove | 7 | T213, T217, T218 |
