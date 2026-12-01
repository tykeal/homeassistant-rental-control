<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Tasks: Single Keymaster Lock Selector

**Input**: [spec](spec.md), [plan](plan.md), [research](research.md),
[data model](data-model.md), [contract](contracts/lock-selector.md) and
[quickstart](quickstart.md), merged through PRs #981, #982 and #983.

**Decisions**: All open questions are closed (spec "Maintainer decisions",
research R0). The automatic development-build heal (FR-015a, plan Phase 3,
research R5) is **kept** (maintainer decision, 2026-11-30): name-keyed
records of a linked entry are released without operator action and
without a notice.

**Delivery**: one implementation PR on branch
`026-single-keymaster-selector`. Each phase below is one atomic commit
(Phase 4 is two, and Phase 6 is preceded by a separate `Fix(i18n)` backfill
commit), and every commit leaves `uv run pytest tests/`, ruff, mypy and the
pre-commit hooks green. Tests are required (spec "User Scenarios & Testing"
is mandatory, plan lists the tests per phase). Write the behavioral tests of
a phase first and land them in that phase's commit. Commit `tasks.md`
checkbox updates separately from the work they track (AGENTS.md). All paths
are relative to the repository root and were checked against `main` at
27feb65; only the files a task creates do not exist yet. Every new file
carries the SPDX header from `REUSE.toml` (Constitution III; the `reuse`
hook enforces it).

**Organization**: phases follow the plan's implementation phases rather
than one phase per user story, because each story spans several of them
(see "User story coverage"). `[USn]` marks a task's main story; tasks
without one are shared infrastructure.

## Format: `[ID] [P?] [Story?] Description`

- **[P]**: parallel with the other `[P]` tasks of the same phase (different
  files, no dependency on an incomplete task)
- **[USn]**: user story from spec.md

## Setup

- [x] T001 Create the implementation worktree
  `/home/tykeal/repos/personal/homeassistant/worktrees/rental-control/026-single-keymaster-selector`
  on branch `026-single-keymaster-selector` from fresh `main`, then record a
  green baseline with `uv run pytest tests/ -x -q`, `uv run ruff check
  custom_components/ tests/` and `uv run --extra test mypy
  --show-error-codes custom_components/ scripts/ tests/`.

---

## Phase 1: Derived lock name and lock-key separation (commit 1)

**Goal**: the runtime lock name comes from the linked Keymaster entry, the
allocator receives a separate lock key (still the copy's slug in this
phase), a rename reloads the entry, and a load-time reconcile replays an
interrupted lock change. No registry record changes yet.

**Suggested subject**: `Feat(keymaster): Derive lock name from Keymaster`

**Independent test**: linked fixtures with a missing, blank or mismatched
copy load with the derived name and no commit; a Keymaster rename reloads
the RC entry once and codes resume.

### Tests (Phase 1)

- [x] T002 [P] [US5] Create `tests/unit/test_lock_link.py` covering: scoped
  replay where another RC entry named in the pending chain was deleted
  (research R8a, FR-013); each publication guard in
  `coordinator_code_publication_allowed` (VERIFIED link whose Keymaster
  `lockname` is blank, so codes are withheld and no allocator request is
  sent; `coordinator.lockname` differing from the slug of the derived name;
  `pending_keymaster_entry_id` present; config tuple differing from
  `coordinator.lock_link_at_setup`; `lock_link_heal_pending` set);
  `_run_reconciliation` submitting nothing after a rename and before the
  reload; `update_listener` scheduling a reload on a tuple mismatch with and
  without an unrelated option change (options merged and cleared,
  `update_config` skipped, slot cache dropped); the Keymaster rename reload
  firing once per name with no loop from the RC reload's own signal and no
  registry commit; a refresh-time reconcile commit scheduling the reload
  both during the first refresh (`lock_link_reload_pending`) and when the
  entry is `LOADED`; linked fixtures with a missing, blank or mismatched
  copy loading with the derived name and no commit (FR-015; SC-004 itself is
  met in Phase 3).
- [x] T003 [P] [US4] Extend `tests/unit/test_keymaster_runtime.py` for
  `derived_lock_name` (VERIFIED with an existing entry, missing or blank
  `data["lockname"]` gives `None`, removed entry gives the copy,
  LEGACY_UNRESOLVED gives the copy, lockless gives `None`) and
  `lock_tracking_key` returning the copy's slug for every mode with a lock
  in this phase.
- [x] T004 [P] Set the coordinator's setup-time tuple (`lock_link_at_setup`)
  in the `update_listener` tests of `tests/unit/test_init.py`, and check the
  other direct `update_listener` callers
  (`tests/unit/test_slot_exclusions.py`,
  `tests/unit/test_corrupt_registry_recovery.py`) so they do not take the
  new reload path by accident.
- [x] T005 [P] Add a matching `lockname` to the Keymaster entry fixtures
  that lack one in `tests/integration/test_verified_slot_lifecycle.py` and
  `tests/integration/test_verified_consumer_dispatch.py`.
- [x] T006 [P] [US5] Extend `tests/unit/test_verified_listener_binding.py`:
  when two Keymaster entries share a lock-name slug, a keypad event is
  attributed only to the entry linked by Keymaster entry ID once the runtime
  name is derived (spec Edge Cases).

### Implementation (Phase 1)

- [x] T007 Add `CONF_PENDING_KEYMASTER_ENTRY_ID =
  "pending_keymaster_entry_id"` to
  `custom_components/rental_control/const.py` (read in this phase, written
  from Phase 4a).
- [x] T008 [US4] In `custom_components/rental_control/keymaster_runtime.py`
  add `derived_lock_name(hass, config)` and `lock_tracking_key(config)`
  (copy's slug for every mode with a lock in this phase; `None` for
  lockless), and extend `coordinator_code_publication_allowed` with the five
  guards listed in T002 (FR-004, FR-005, FR-017). Its other callers
  (`custom_components/rental_control/coordinator.py`,
  `custom_components/rental_control/sensors/calsensor.py`,
  `custom_components/rental_control/allocator/reissue_service.py`,
  `custom_components/rental_control/coordinator_helpers/coordinator_setup_shell.py`)
  need no change.
- [x] T009 [US5] In
  `custom_components/rental_control/coordinator_helpers/coordinator_setup_shell.py`
  and
  `custom_components/rental_control/coordinator_helpers/coordinator_config_shell.py`
  (`update_config`, `_sync_lock_config`) set `coordinator.lockname` from the
  slug of `derived_lock_name` (never falling back to a stale copy) and keep
  `coordinator.lock_key` current. Only the setup shell initializes
  `coordinator.lock_link_at_setup`, `coordinator.lock_link_reload_pending =
  False` and `coordinator.lock_link_heal_pending = False`; `update_config`
  leaves those three alone, so only the reconcile can clear a pending heal
  (set for real in Phase 3).
- [x] T010 Add an entry filter to `replay_pending_association_transactions`
  in `custom_components/rental_control/coordinator_helpers/config_update.py`
  that projects only the reconciling entry's changes while still checking
  generation order over the whole chain (research R8a).
- [x] T011 Create
  `custom_components/rental_control/coordinator_helpers/lock_link.py` with
  `async_reconcile_lock_link(hass, entry)`: step 1 replays the store tuple
  into config when the pending chain proves it (scoped by T010); steps 2
  (deferred link, Phase 4a) and 3 (heal, Phase 3) are no-op hooks; a
  refresh-time commit schedules the reload itself (`LOADED`:
  `hass.config_entries.async_schedule_reload`; otherwise set
  `coordinator.lock_link_reload_pending`). It returns a small result (for
  example `LockLinkReconcileResult`) whose `heal_pending` flag lets setup,
  which runs it before the coordinator exists, carry a pending heal into the
  coordinator (always `False` until Phase 3).
- [x] T012 In
  `custom_components/rental_control/coordinator_helpers/coordinator_refresh_shell.py`
  (`_async_update_data`) keep VERIFIED entries out of the lockless `elif`
  branch, and call the reconcile on refresh while the pending key or a
  pending heal exists (research R7). In
  `custom_components/rental_control/coordinator_helpers/coordinator_allocation_shell.py`
  (`_run_reconciliation`) return early, next to
  `protected_legacy_unresolved`, unless
  `coordinator_code_publication_allowed` holds; pass `self.lock_key` as the
  `lockname` and `self.lockname` as the new `lock_label` of
  `reissue.CodeResolutionRequest`, and keep `self.lockname` for
  `compute_desired_plan`.
- [x] T013 In
  `custom_components/rental_control/coordinator_helpers/reissue.py` add
  `lock_label` to `CodeResolutionRequest` and `display_name` to
  `ReissueTarget`, and make `remove_pending_ghost_targets` compare a pending
  item's `lockname` with `coordinator.lock_key`. In
  `custom_components/rental_control/coordinator_helpers/code_allocation.py`
  pass `request.lock_label` (not the key) as the label to
  `slot_exclusions.revalidate_persisted`,
  `slot_exclusions.report_excluded_slots`,
  `unreadable_slots.report_unreadable_slots` and `adoption_gate.report`.
  Confirm that
  `custom_components/rental_control/coordinator_helpers/generator_divergence.py`,
  `custom_components/rental_control/coordinator_helpers/cycle_requests.py`
  and `RotationGuardTarget` only use `request.lockname` as a key.
- [x] T014 In
  `custom_components/rental_control/coordinator_helpers/exclusion_targets.py`
  (`_resolve_lock`, `_resolve_entity`, `ExclusionTarget.display_name`) and
  `custom_components/rental_control/coordinator_helpers/reissue_targets.py`
  (`resolve_slot_target`, `resolve_entity_target`) keep matching the user's
  lock name against `coordinator.lockname`, but put the matched
  coordinator's `lock_key` in the target and in its `target_key`, and its
  `lockname` in `display_name`.
- [x] T015 Pass the lock key to the allocator in
  `custom_components/rental_control/allocator/services.py`,
  `custom_components/rental_control/allocator/diagnostics.py`
  (`build_cycle_observation`),
  `custom_components/rental_control/allocator/exclusion_service.py`,
  `custom_components/rental_control/allocator/reissue_preview.py` and
  `custom_components/rental_control/allocator/reissue_service.py`. Service
  responses, the exclusion log line and the `slot:` audit label use the
  target's `display_name`, so callers still see the lock name (contract
  "Service selectors").
- [x] T016 In `custom_components/rental_control/__init__.py` call
  `async_reconcile_lock_link` in `async_setup_entry` before
  `_entry_has_lock`, copy its `heal_pending` result into
  `coordinator.lock_link_heal_pending` right after
  `_async_prepare_coordinator`, schedule the reload right after
  `add_update_listener` when `lock_link_reload_pending` is set, and in
  `update_listener`, before the `if not config_entry.options` early return,
  handle a config tuple that differs from `lock_link_at_setup`: merge
  options with `preserve_committed_association_tuple`, clear options in the
  same `async_update_entry`, skip `coordinator.update_config`, drop the slot
  cache and schedule a reload (research R4 Runtime).
- [x] T017 [US5] In
  `custom_components/rental_control/coordinator_helpers/keymaster_version_issue.py`
  (`_handle_config_entry_change`) schedule a reload of each loaded RC entry
  linked to a changed `LOCK_MANAGER` entry whose `data["lockname"]` slug
  differs from its `coordinator.lockname`, remembering the name each reload
  was scheduled for so RC reloads cannot loop (FR-005).
- [x] T018 Run T002-T006, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  ruff, mypy and pre-commit); commit Phase 1.

**Checkpoint**: runtime names are derived; allocator calls carry
`lock_key`; behavior for existing data is unchanged.

---

## Phase 2: Lock-link transition and validator (commit 2)

**Goal**: one protected commit can switch, confirm, add a lock, complete a
deferred link or heal, and the validator authorizes exactly those
transitions. No user flow calls it yet.

**Suggested subject**: `Feat(allocator): Add lock-link transition`

**Independent test**: the accept/reject matrix and the integration
scenarios below pass without any flow change.

### Tests (Phase 2)

- [x] T019 [P] [US3] Create `tests/unit/test_registry_lock_link_rules.py`
  with an accept/reject matrix per kind (`switch`, `confirm`, `add_lock`,
  `link`, `heal`): other entries' owners and fences byte-identical; re-key
  that changes any field other than `lockname` and the identity-key lock
  segment rejected; `clear_confirmed` never produced; confirm or link with
  an existing fence for E rejected; heal rejected unless E had a lock-bound
  owner not keyed by K and is left with none; a switch or heal that releases
  E's observed alias while another entry keeps an unchanged observed owner
  with the same code and slot number on a different lock accepted; an
  add-lock from a lockless entry that still has owners and fences accepted.
- [x] T020 [P] Extend `tests/integration/test_registry_snapshot.py`: the
  default `SnapshotCommitHooks.unlocked_released_refs` leaves
  `owner_transition_slots` unchanged, and references outside the set
  (including other entries') are still locked.
- [x] T021 [P] Extend `tests/integration/test_association_transactions.py`:
  a confirm whose attestation covers the prior (name-keyed) references is
  rejected; existing history still validates with target-snapshot evidence;
  a development-build envelope with an independent-proof transaction keeps
  history validation and `original_keymaster_entry_for_references` results
  unchanged after a switch and after a confirm (research R4).
- [x] T022 [P] [US3] Create `tests/integration/test_lock_link_transition.py`
  covering: a switch with fenced, unfenced and forced-release owners and
  pending clears (no service call to A, `association_released` tombstones,
  E's exclusions filtered, other entry on A untouched, `had_lock_tracking`
  reported); a dispatch to A stalled across the switch and one completing
  just before the commit, both leaving E with no tracking for A and never
  blocking the switch (`operation_invalidated_after_dispatch`); a confirm of
  owners activated by `allocator/activation._activate_legacy_v1` with
  observed aliases and a forced-release hold (all carry K, an owner under an
  earlier lock's slug is released, the automatic attestation covers the
  re-keyed references, and
  `keymaster_operations.async_refence_observed_legacy_owners` re-fences an
  owner observed on K's slot); a heal of name-keyed VERIFIED records; an
  add-lock; an A to B to A round trip that re-claims A cleanly with no
  leaked or duplicated slot (FR-010); a failed commit leaving pending
  adoption untouched; interruption replay dropping `CONF_EXCLUDED_SLOTS` for
  a switch (FR-011, FR-013, SC-002, SC-005).

### Implementation (Phase 2)

- [x] T023 [P] Add `association_released` to `_RESOLUTION_KINDS` in
  `custom_components/rental_control/allocator/registry_safety_models.py`.
- [x] T024 [P] Add `unlocked_released_refs: frozenset[str]` (default empty)
  to `SnapshotCommitHooks` in
  `custom_components/rental_control/allocator/registry_snapshot.py` and
  subtract it from the released set only in `owner_transition_slots` in
  `custom_components/rental_control/allocator/registry_snapshot_owner_transitions.py`.
- [x] T025 [P] In
  `custom_components/rental_control/allocator/registry_association_transitions.py`
  make `_legacy_reference_evidence_is_valid` compute expected references
  with `association_references_for_snapshot` on the target snapshot, and
  have `validate_association_history` pass the target data (research R3).
- [x] T026 Create
  `custom_components/rental_control/allocator/registry_lock_link_rules.py`
  with `lock_link_transition_is_authorized(prior, target)` implementing the
  release, confirm re-key and heal rules for the entry whose association
  change is newly appended (plan Phase 2, research R4 Validator).
- [x] T027 In
  `custom_components/rental_control/allocator/registry_safety_transitions.py`
  (`_validate_ledger_transition`) consult T026 where
  `_owner_release_is_proven` fails and for re-keyed owners that would
  otherwise need a replacement allocation fence, and skip
  `same_slot_alias_transfer_is_safe` for E's released and re-keyed observed
  aliases when the rule authorizes E's transition.
- [x] T028 Create
  `custom_components/rental_control/allocator/lock_link_transition.py` with
  `async_commit_lock_link_transition(allocator, rc_entry_id, old_tuple,
  target, kind)` and a tuple-only switch classifier usable by replay. Use
  `async_commit_registry_snapshot(..., operation_lock_held=True)` with hooks
  that: release or re-key E's owners in the staged registry (rewriting
  `issuance.observed_alias_key` and `reissue_holds.forced_release_hold_key`
  lock segments on confirm); fail closed with `association_unavailable` for
  a confirm or link when E has a fence; tombstone E's released fences
  `association_released` and pass them as `unlocked_released_refs`; wrap the
  live exclusion provider to drop E's records on a switch; stage E's
  pending-adoption fields and clear them only in `publish_state`; build the
  `AssociationTransaction` in `safety_transition` from the received
  `transaction_id` and `generation` (plus the automatic attestation and
  `affected_references` on confirm, computed from the staged snapshot);
  authorize only E's owner changes; return the result and
  `had_lock_tracking`.
- [x] T029 In
  `custom_components/rental_control/coordinator_helpers/config_update.py`
  add the lock-link projection helper that writes the committed tuple and,
  for a switch, drops `CONF_EXCLUDED_SLOTS` in the same
  `async_update_entry`; make the replay from T010 use it with the T028
  switch classifier.
- [x] T030 Run T019-T022, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  ruff, mypy and pre-commit); commit Phase 2.

**Checkpoint**: the transition and validator are complete and tested but
not yet used by any flow.

---

## Phase 3: Lock tracking key by Keymaster ID, heal, selector Repair retired (commit 3)

**Goal**: linked entries key every record by their Keymaster entry ID,
unlinked upgraded entries keep v4.0.3 records parked under the legacy
slug, the existing link commit re-keys them (confirm), development-build
name-keyed records heal, and the selector Repair is retired.

**Suggested subject**: `Feat(allocator): Key lock records by Keymaster ID`

**Independent test**: SC-004 and SC-007 fixtures reach their expected state
after one setup with no operator action.

### Tests (Phase 3)

- [x] T031 [US5] Update fixtures and assertions that expect name-keyed
  owners, aliases, holds, observations or `slot:` keys for verified entries
  to expect the Keymaster entry ID, in
  `tests/integration/test_verified_slot_lifecycle.py`,
  `tests/integration/test_verified_consumer_dispatch.py`,
  `tests/integration/test_verified_exclusion_safety.py` and any other suite
  the full run flags; update the `selector_repair` assertions in
  `tests/integration/test_verified_slot_lifecycle.py` (including
  `test_verified_association_without_legacy_selector_is_calendar_only_and_reported`,
  which becomes a linked entry with codes) and
  `tests/integration/test_lockless_end_to_end.py` to expect deletion
  (FR-015).
- [x] T032 [P] [US4] Create `tests/integration/test_lock_tracking_key.py`: a
  Keymaster rename leaves every ledger record, fence and reference unchanged
  and codes resume after the reload (SC-007); a development-build envelope
  with name-keyed VERIFIED owners, aliases and fences heals on load with one
  commit, no notice and no service call, and re-adopts codes still on the
  lock under K (SC-004, FR-015a); with the store not ready at setup, codes
  stay withheld and the heal retries on refresh until it commits, also after
  an unrelated Options save while it is pending; an unlinked upgraded
  entry's parked owners keep their codes reserved against another entry
  (FR-008a); a bare-slot `force_reissue` on a linked entry is consumed and
  its ghost removed; a lockless entry with a leftover copy and an existing
  `keymaster_selector_repair_*` issue loads with the issue deleted; a
  Keymaster rename while a set or clear is in flight neither duplicates nor
  drops the code after the reload; a linked Keymaster entry that is disabled
  or not loaded withholds codes and resumes them when it loads again
  (FR-017).
- [x] T033 [P] Extend `tests/unit/test_keymaster_runtime.py`
  (`lock_tracking_key` returns K for VERIFIED; `keymaster_runtime_enabled`
  is true for VERIFIED with an ID and no copy, false for EXPLICIT_LOCKLESS
  with a copy) and `tests/unit/test_adoption_gate_scope.py` (a lockless
  entry with a copy is not in `gate_entries`).
- [x] T034 [P] Extend `tests/integration/test_registry_activation.py`:
  `observation_preflight` rejects a VERIFIED observation whose `lockname` is
  not its `keymaster_entry_id` with `observation_not_current`.
- [x] T035 [P] Create `tests/unit/test_entry_info.py`: `describe_slot` and
  `describe_owner` show the Keymaster title for an ID key, the key itself
  when that entry was removed, and the name for a legacy slug.
- [x] T036 [P] Extend
  `tests/integration/test_verified_identity_performance.py` (Constitution
  VII): record with `record_property`, like the existing cases, the time of
  a refresh and code-generation cycle with the lock key resolved by
  Keymaster entry ID and repeated `coordinator_code_publication_allowed`
  checks; assert that a refresh with no pending key or heal does not call
  `async_reconcile_lock_link`, and that a setup reconcile with nothing
  pending makes no commit and no `Store` save (plan Performance Goals).

### Implementation (Phase 3)

- [x] T037 In `custom_components/rental_control/keymaster_runtime.py` make
  `lock_tracking_key` return K for VERIFIED and make
  `keymaster_runtime_enabled` mode-aware (VERIFIED needs only the ID,
  EXPLICIT_LOCKLESS has no lock, LEGACY_UNRESOLVED keeps the copy test);
  check its callers `custom_components/rental_control/coordinator.py`
  (`legacy_runtime_lockname`),
  `custom_components/rental_control/coordinator_helpers/cycle_requests.py`
  and `custom_components/rental_control/keymaster_lifecycle_registry.py`.
- [x] T038 [P] In `custom_components/rental_control/allocator/recovery.py`
  make `entry_has_lock` use `lock_tracking_key` and rename
  `configured_lockname` to `configured_lock_key` for `is_observed` and
  `needs_readoption` (also in `__all__`, and in its importer
  `tests/unit/test_lock_entry_sentinel.py`); give `_entry_has_lock` in
  `custom_components/rental_control/__init__.py` the same mode-aware test.
- [x] T039 [P] In
  `custom_components/rental_control/allocator/registry_mutation.py`
  (`observation_preflight`) reject a VERIFIED observation whose `lockname`
  is not its `keymaster_entry_id`; confirm that observations built by
  `custom_components/rental_control/keymaster_operations.py` carry the lock
  key.
- [x] T040 [P] In `custom_components/rental_control/allocator/entry_info.py`
  map an ID lock key to the Keymaster entry title in `describe_slot` and
  `describe_owner` (used unchanged by
  `custom_components/rental_control/allocator/conflict_notices.py` and
  `custom_components/rental_control/allocator/adoption_reports.py`).
- [x] T041 [US4] In
  `custom_components/rental_control/coordinator_helpers/keymaster_version_issue.py`
  stop collecting `selector_repair_entry_ids` and keep
  `_SELECTOR_ISSUE_PREFIX` in the `reconcile()` cleanup map with an empty
  set so existing issues are deleted (FR-015).
- [x] T042 [US2] Route the existing LEGACY_UNRESOLVED to VERIFIED commit in
  `custom_components/rental_control/config_flow_helpers/association.py`
  (`apply_association_selection`) through
  `async_commit_lock_link_transition(kind="confirm")`, so no commit leaves a
  VERIFIED entry with name-keyed records (FR-008).
- [x] T043 [US4] Implement step 3 (heal) in
  `custom_components/rental_control/coordinator_helpers/lock_link.py`: for a
  VERIFIED(K) entry with a lock-bound owner whose `lockname` is not K,
  commit `kind="heal"` and project it. When the store is not ready, return
  `heal_pending=True` for every VERIFIED entry (the ledger cannot be read,
  so the heal cannot be ruled out): at setup T016 copies it into
  `coordinator.lock_link_heal_pending`, on refresh the reconcile sets it
  directly, and the refresh retries until the heal commits or proves
  unnecessary, which clears the flag (FR-015a).
- [x] T044 Run T031-T036, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  ruff, mypy and pre-commit); commit Phase 3.

**Checkpoint**: US4 and US5 scenario 1 work; the old two-selector form is
still in place.

---

## Phase 4a: Single lock field in create and Options (commit 4)

**Goal**: create and Options show one lock field with no checkbox; every
choice goes through `apply_lock_choice`; new entries link on first load;
a switch shows the previous-lock notice.

**Suggested subject**: `Feat(config): Use one Keymaster lock field`

**Independent test**: quickstart scenarios 1-10 and 14 (Options part).

### Tests (Phase 4a)

- [x] T045 [P] [US1] Rewrite the lock and association field cases in
  `tests/unit/test_config_flow.py`, `tests/unit/test_config_flow_schemas.py`
  and `tests/unit/test_config_flow_validation.py` for the single field:
  choices and labels (collision suffix, removed and disabled status labels,
  `decide_later` only for unlinked upgrades), defaults (no default on the
  create form, FR-007 slug pre-select, `decide_later`, `explicit_lockless`,
  pending K), a lock create storing the pending key, the copy and
  `CONF_GENERATE`, and a calendar-only create with no `KeyError` and no
  `CONF_GENERATE`; check the input dicts in
  `tests/unit/test_bookings_only_feed.py`.
- [x] T046 [P] [US2] Create `tests/integration/test_lock_choice.py` covering
  US1 to US3: create with a lock is linked by first load with no Repair and
  no pending key, also after restart (FR-009, SC-003); calendar-only create
  with and without Keymaster; upgrade Options confirm with an unrelated
  option change keeps codes (SC-002); `decide_later` and ambiguous or
  no-match upgrades; choosing another lock or lockless for an upgrade is a
  switch with a notice; switch with active codes produces exactly one notice
  and B receives codes (SC-005); remove the lock; add a lock to a lockless
  entry with no notice; unchanged save makes no transaction and no notice; a
  newly chosen disabled entry gives `keymaster_entry_disabled`; an enabled
  Keymaster entry that is not loaded is still offered; a removed or disabled
  current target saves unchanged (FR-006a); store not ready gives
  `association_unavailable` while an unrelated save succeeds; an unloaded
  entry's change commits and applies on next load; stale pending key cases,
  including a chosen Keymaster entry removed or disabled before the first
  load; no association Repair while the pending key exists; registry
  recovery after a lock-to-lockless switch is not blocked by the entry.
- [x] T047 Delete `tests/integration/test_association_attestation.py`
  (replaced by T046) and prune the attest, conflict, independent-proof and
  hold-creation flow cases from
  `tests/integration/test_association_transactions.py`, keeping the parse
  and replay cases (research R11).
- [x] T048 [P] Replace `CONF_ASSOCIATION_ENTRY_CHOICE` and attest form
  inputs in `tests/integration/test_lockless_end_to_end.py`,
  `tests/integration/test_registry_activation.py`,
  `tests/integration/test_verified_association_migration.py` and
  `tests/integration/test_verified_exclusion_safety.py`, and drop any
  flow-only proof cases from `tests/unit/test_association_models.py` while
  keeping the model parse tests. Move the direct
  `apply_association_selection` callers in those four files to
  `apply_lock_choice`, and rewrite
  `test_same_name_recreated_entry_requires_explicit_same_lock_claim` in
  `tests/integration/test_verified_association_migration.py` to expect a
  recreated same-name Keymaster entry to be offered as a new lock with no
  attestation (FR-006, FR-009).

### Implementation (Phase 4a)

- [x] T049 In `custom_components/rental_control/const.py` remove
  `CONF_ASSOCIATION_ATTEST_SAME_LOCK` and `ASSOCIATION_CHOICE_NO_CHANGE`,
  and add `ASSOCIATION_CHOICE_DECIDE_LATER = "decide_later"`.
- [x] T050 [US1] In
  `custom_components/rental_control/config_flow_helpers/association_choices.py`
  add the "No lock / calendar only" and "Decide later (door codes paused)"
  options, status labels for a removed or disabled current target (FR-006a),
  and a slug comparison in `legacy_keymaster_entry_id` (research R6).
- [x] T051 [US1] In
  `custom_components/rental_control/config_flow_helpers/schemas.py` remove
  the `CONF_LOCK_ENTRY` selector from `_day_lock_fields` and the attest
  boolean from `_association_fields`, show the single field on create and
  Options with the contract defaults, drop the `CONF_LOCK_ENTRY` conversion
  in `_normalize_defaults`, and rewrite `_legacy_preselect` to the slug
  match.
- [x] T052 [P] Drop `attest_same_lock` from `AssociationIntent` in
  `custom_components/rental_control/config_flow_helpers/association_flow_models.py`.
- [x] T053 [US3] Replace `apply_association_selection` with
  `apply_lock_choice` in
  `custom_components/rental_control/config_flow_helpers/association.py` and
  `custom_components/rental_control/config_flow_helpers/association_transaction.py`:
  delete `_independent_original_entry`, the attestation checks and
  `association_conflict`; classify unchanged, confirm, add-lock and switch
  (data-model transitions); reject a newly chosen disabled entry with
  `keymaster_entry_disabled` and a not-ready store with
  `association_unavailable`; pass a replay chain scoped to the entry; set
  the copy from the target's `data["lockname"]` or, for lockless, commit
  `legacy_lock_selection_present=False`; remove `lock_entry_convert` calls;
  on a switch with `had_lock_tracking`, create the persistent notification
  `rental_control_previous_lock_<entry_id>` with the contract text (FR-012).
- [x] T054 In
  `custom_components/rental_control/config_flow_helpers/validation.py`
  (`apply_successful_conversions`) delete the whole `CONF_LOCK_ENTRY`
  normalization block and the `lock_entry_convert` import, and decide
  `CONF_GENERATE` with `if user_input.get(CONF_LOCK_ENTRY):`
  (`custom_components/rental_control/config_flow_helpers/steps.py`
  `start_config_flow` keeps calling it).
- [x] T055 [US1] In `custom_components/rental_control/config_flow.py` make
  `async_step_user` store `CONF_PENDING_KEYMASTER_ENTRY_ID` and the copy for
  a lock choice and nothing for calendar-only (research R7), route the
  Options lock field through `apply_lock_choice`, and save unrelated fields
  when the lock is unchanged or `decide_later`. In
  `custom_components/rental_control/repairs.py` remove every use of
  `CONF_ASSOCIATION_ATTEST_SAME_LOCK` (the import, `_FORM_FIELDS`, the
  submitted payload and the `_association_schema` field) and call
  `apply_lock_choice`, so the module still imports after T049 (full rework
  in Phase 5).
- [x] T056 In
  `custom_components/rental_control/coordinator_helpers/config_update.py`
  make `preserve_committed_association_tuple` take `CONF_LOCK_ENTRY` and the
  pending key only from entry data, and make the T029 projection remove
  `CONF_PENDING_KEYMASTER_ENTRY_ID` for any committed lock choice.
- [x] T057 [US1] Implement step 2 (deferred link) in
  `custom_components/rental_control/coordinator_helpers/lock_link.py`:
  commit LEGACY gen 0 to VERIFIED(K) with `kind="link"` once the store is
  ready and remove the pending key; drop the key without committing when the
  tuple is no longer LEGACY gen 0 (FR-009). If the chosen Keymaster entry
  was removed or disabled before the first load, still commit the link: the
  entry then behaves like any entry whose lock is removed or disabled (codes
  withheld, removed-entry Repair; spec Edge Cases, FR-017).
- [x] T058 [US1] In
  `custom_components/rental_control/coordinator_helpers/keymaster_version_issue.py`
  (`_collect_entry_issues`) do not raise the association Repair while
  `CONF_PENDING_KEYMASTER_ENTRY_ID` is present (SC-003).
- [x] T059 Run T045-T048, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  ruff, mypy and pre-commit); commit Phase 4a.

## Phase 4b: Remove unused lock-name conversion (commit 5)

**Suggested subject**: `Refactor(config): Drop lock-name conversion`

- [x] T060 Delete `lock_entry_convert` and `available_lock_managers` from
  `custom_components/rental_control/config_flow_helpers/schemas.py` and
  their `_lock_entry_convert` and `_available_lock_managers` re-exports from
  `custom_components/rental_control/config_flow.py` (no test references them
  today).
- [x] T061 Run the `specs/026-single-keymaster-selector/quickstart.md`
  checks (full suite, ruff, mypy and pre-commit); commit Phase 4b.

**Checkpoint**: US1, US2 (Options path) and US3 complete (MVP).

---

## Phase 5: Repairs, diagnostics and service selectors (commit 6)

**Goal**: both lock Repairs use one Fix flow with the single field,
diagnostics report the link, and lock-name service selectors refuse
ambiguous names.

**Suggested subject**: `Feat(repairs): Use lock field in Repair Fix flows`

### Tests (Phase 5)

- [x] T062 [P] [US2] Create `tests/unit/test_repairs.py`: the
  unlinked-upgrade Fix shows only the lock field with the pre-selected lock,
  links on submit and clears the Repair; `decide_later` aborts unchanged and
  the Repair stays; the removed-entry Fix shows "(removed)", never
  auto-selects a same-name replacement and accepts another lock or lockless
  (FR-016); `no_longer_needed` abort; a save for an unloaded entry commits.
- [x] T063 [P] Update `tests/integration/test_verified_slot_lifecycle.py`
  for the removed-entry issue becoming fixable: the parametrized
  `test_entry_repairs_identify_each_entry_and_follow_renames` assertions
  (`is_fixable`, `issue.data`, `description` versus `fix_flow`, and the Fix
  step name if T066 renames `associate`) and the later `not
  issue.is_fixable` assertion for `keymaster_selected_entry_removed`; check
  the `keymaster_association_repair_*` assertions in
  `tests/integration/test_refresh_cycle.py` still hold.
- [x] T064 [P] Extend `tests/unit/test_diagnostics.py` for the `lock_link`
  fields (FR-019) with no PIN in the output.
- [x] T065 [P] [US5] Extend `tests/unit/test_exclusion_targets.py` and
  `tests/unit/test_reissue_targets.py`: a lock name matched by coordinators
  linked to different Keymaster entry IDs is refused with `ambiguous_lock`.

### Implementation (Phase 5)

- [x] T066 [US2] Replace `KeymasterAssociationRepairFlow` in
  `custom_components/rental_control/repairs.py` with one
  `KeymasterLockRepairFlow` built from the Options schema helpers for
  `keymaster_association_repair_*` and `keymaster_selected_entry_removed_*`
  issues (`async_create_fix_flow` dispatch for both prefixes); rename the
  `no_longer_unresolved` abort to `no_longer_needed` and remove the
  `entry_not_loaded` abort.
- [x] T067 [US5] In
  `custom_components/rental_control/coordinator_helpers/keymaster_version_issue.py`
  raise the removed-entry issue as fixable and, in this commit, replace
  `issues.keymaster_selected_entry_removed.description` with a `fix_flow`
  block (step, error and `no_longer_needed` abort strings) in
  `custom_components/rental_control/strings.json`,
  `custom_components/rental_control/translations/en.json` and
  `custom_components/rental_control/translations/fr.json`; give
  `keymaster_association_repair` the same abort string.
- [x] T068 [P] Add the `lock_link` diagnostics (state, Keymaster entry ID
  and title, derived name, lock key, runtime name current, heal pending,
  pending link) in
  `custom_components/rental_control/coordinator_helpers/diagnostics.py`
  (`_association_status_diagnostics` or a sibling) (FR-019).
- [x] T069 [P] [US5] In
  `custom_components/rental_control/coordinator_helpers/exclusion_targets.py`
  (`_resolve_lock`) and
  `custom_components/rental_control/coordinator_helpers/reissue_targets.py`
  (`resolve_slot_target`) return `ambiguous_lock` when the coordinators
  matching a lock name link to different Keymaster entry IDs (spec edge
  case, research R10).
- [x] T070 Run T062-T065, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  ruff, mypy and pre-commit); commit Phase 5.

**Checkpoint**: US2 (Repair path) and US5 scenarios 2-4 complete.

---

## Translation backfill (commit 7)

**Goal**: the translation files already on `main` have the same key set
before the Phase 6 parity test lands (Constitution II: a fix kept out of
the feature commit).

**Suggested subject**: `Fix(i18n): Add missing translation keys`

- [x] T071 Add the translation keys that are already missing on `main`, so
  the T072 parity test can pass: `config.step.user.data.code_buffer_after`
  and `code_buffer_before` in
  `custom_components/rental_control/translations/en.json` and
  `custom_components/rental_control/translations/fr.json`, and the four
  `date_only` keys (`config.step.user.data`,
  `config.step.user.data_description`, `options.step.init.data`,
  `options.step.init.data_description`) in `fr.json`. Run `uv run pytest
  tests/`, ruff, mypy and pre-commit, then commit it alone as `Fix(i18n):
  Add missing translation keys` (Constitution II).

---

## Phase 6: User-facing text, translations and release note (commit 8)

**Goal**: every shipped string describes one lock setting (FR-018,
SC-006), and the release note matches (FR-020).

**Suggested subject**: `Feat(i18n): Describe one Keymaster lock setting`

- [x] T072 [P] Create `tests/unit/test_translations.py`:
  `custom_components/rental_control/strings.json`,
  `custom_components/rental_control/translations/en.json` and
  `custom_components/rental_control/translations/fr.json` have the same key
  set, and no shipped string mentions the attestation, "Verified Keymaster
  configuration", "Keymaster configuration to manage" or the
  `keymaster_selector_repair` issue (SC-006).
- [x] T073 Update `custom_components/rental_control/strings.json` and
  `custom_components/rental_control/translations/en.json`: one field label
  "Keymaster lock" with its description on the create, Options and Repair
  steps; selector options `explicit_lockless` ("No lock / calendar only")
  and `decide_later` ("Decide later (door codes paused)"), dropping
  `no_change`; error `keymaster_entry_disabled`; `association_unavailable`
  reworded to "try again shortly"; remove
  `association_attest_same_original_lock`, `attestation_required`,
  `attestation_unused`, `association_conflict`, `invalid_candidate`, the
  `keymaster_entry_id` form labels and the `keymaster_selector_repair`
  issue; reword the association Repair text to the single field and the Fix
  button.
- [x] T074 Mirror T073 in
  `custom_components/rental_control/translations/fr.json` with French text.
- [x] T075 [P] Rewrite the re-link and attest paragraphs of
  `releasenotes/notes/resolve-keymaster-entities.yaml` (FR-020), concise and
  user-facing: existing Keymaster-backed entries are confirmed once by
  selecting **Fix** on the Repair (or saving Options) with their lock
  already selected; one "Keymaster lock" field replaces the two lock
  settings and there is no attestation checkbox; switching an entry to
  another lock (or to no lock) leaves the codes it placed on the old lock in
  place, with a notice to remove them in Keymaster. Keep the Keymaster
  version and downgrade paragraphs. Validate with `uv run reno lint`.
- [x] T076 Run T072, then the
  `specs/026-single-keymaster-selector/quickstart.md` checks (full suite,
  `uv run reno lint`, ruff, mypy and pre-commit); commit Phase 6.

---

## Final: Verification and delivery

- [x] T077 Walk every scenario in [quickstart.md](quickstart.md) against the
  automated tests; add any missing case in a separate `Test(...)` commit
  rather than amending a phase commit.
- [x] T078 Run `uv run pre-commit run --all-files` and `uv run pytest tests/
  -q`; confirm `git log` shows the seven signed phase commits and the
  `Fix(i18n)` backfill (plus any `Test(...)` follow-ups) with DCO and
  Copilot co-author trailers.
- [x] T079 Commit the `tasks.md` checkbox updates in a separate
  `Docs(tasks): ...` commit, open the PR, run the Copilot review loop, get
  CI green and merge.

## Dependencies and execution order

- Setup → Phase 1 → Phase 2 → Phase 3 → Phase 4a → Phase 4b → Phase 5 →
  translation backfill → Phase 6 → Final. Each phase depends on the
  previous commit.
- Phase 3 needs Phase 1 (`lock_key` plumbing) and Phase 2 (the `confirm` and
  `heal` transitions).
- Phase 4a needs Phase 3 (ID keys, mode-aware recovery gate) and the
  reconcile hooks from Phase 1.
- Phase 5 needs Phase 4a (`apply_lock_choice`, Options schema helpers).
- Phase 6 can only remove strings once Phases 4a and 5 no longer reference
  them; the parity test lands with the text, after the T071 backfill
  commit.
- Within a phase, tests come first; `[P]` tasks may run together.
  Implementation tasks without `[P]` follow their order (T007 to T017 in
  sequence, since T012 and T016 call the reconcile that T011 creates; T026
  before T027 before T028 before T029; T049 before T050-T058).

## Parallel examples

- Phase 1: T002, T003, T004, T005 and T006 (five different test files).
- Phase 2: T019-T022 (tests), then T023, T024 and T025.
- Phase 3: T032-T036 (tests), then T038, T039 and T040.
- Phase 5: T062-T065 (tests), then T068 and T069.
- Phase 6: T072 and T075.

## Implementation strategy

1. Phases 1-3 change no form. They make the runtime and the registry ready
   (MVP foundation) and fix development-build data (US4) and renames (US5.1).
2. Phases 4a-4b deliver the MVP: one field in create and Options (US1, US2
   via Options, US3).
3. Phase 5 completes the Repair path (US2), diagnostics and service
   ambiguity (US5).
4. Phase 6 finishes user-facing text and the release note.

## User story coverage

| Story | Tasks |
|---|---|
| US1 (create with one field) | T045, T046, T050, T051, T055, T057, T058 |
| US2 (upgrade one-click confirm) | T022, T042, T046, T062, T066 |
| US3 (change or remove the lock) | T019, T022, T028, T046, T053 |
| US4 (development-build heal) | T003, T008, T032, T041, T043 |
| US5 (rename, remove, ambiguous) | T002, T006, T009, T017, T031, T065, T067, T069 |

## Requirement coverage

| ID | Tasks |
|---|---|
| FR-001 | T045, T051, T062, T066 |
| FR-002 | T045, T050, T053 |
| FR-003 | T053, T055 |
| FR-004 | T008, T009, T012-T015, T031, T037-T040 |
| FR-005 | T002, T008, T017, T032 |
| FR-006 | T045, T046, T050, T062 |
| FR-006a | T046, T050, T062 |
| FR-007 | T045, T050, T051 |
| FR-008 | T022, T028, T042, T053 |
| FR-008a | T032, T053 |
| FR-009 | T046, T055, T057, T058 |
| FR-010 | T019, T022, T028, T046, T053 |
| FR-011 | T019, T022, T024, T028, T029, T046 |
| FR-012 | T046, T053 |
| FR-013 | T002, T010, T011, T016, T022, T028, T029 |
| FR-014 | T002, T031, T032 |
| FR-015 | T002, T031, T032, T041 |
| FR-015a | T032, T043 |
| FR-016 | T062, T066, T067 |
| FR-017 | T002, T008, T012, T032, T057 |
| FR-018 | T071, T072, T073, T074 |
| FR-019 | T064, T068 |
| FR-020 | T075 |
| SC-001 | T045, T062 |
| SC-002 | T022, T046 |
| SC-003 | T046, T058 |
| SC-004 | T031, T032 |
| SC-005 | T022, T046 |
| SC-006 | T072 |
| SC-007 | T032 |
| Constitution VII (performance) | T036 |
