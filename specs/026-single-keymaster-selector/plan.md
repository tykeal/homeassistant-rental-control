<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Single Keymaster Lock Selector

**Branch**: `026-single-keymaster-selector` | **Date**: 2026-11-30 |
**Spec**: [spec.md](spec.md) | **Amends**:
[spec 025](../025-resolve-keymaster-entities/spec.md)

## Summary

Replace the legacy lock-name selector, the separate "Verified Keymaster
configuration" selector and the attestation checkbox with one lock field,
used by the create, Options and Repair **Fix** forms. Its value is a Keymaster
config-entry ID, `explicit_lockless`, or (for unlinked upgraded entries only)
`decide_later`. The existing protected association tuple stays the single
source of truth. Its legacy lock-name copy (`CONF_LOCK_ENTRY`) becomes an
internal tracking key. Every committed link transaction rewrites that key from
the linked Keymaster entry, and a load-time reconcile keeps it in step. There
is no config-entry version bump.

Most of the work deletes code. The 025 attestation, independent-proof,
conflict and rebind-hold paths go away from the user flows. The selector Repair
is retired. The flow helpers shrink to one "apply lock choice" path. The new
code is:

1. A load-time **lock-link reconcile**. It replays a pending store tuple into
   config, completes a new entry's deferred link, and re-keys tracking after a
   Keymaster lock-name change.
2. One allocator operation that commits a **lock-link transition** (switch
   release or rename re-key) together with its association transaction in one
   protected snapshot.
3. One validator rule that authorizes exactly those transitions.

See [research.md](research.md), [data-model.md](data-model.md),
[contracts/lock-selector.md](contracts/lock-selector.md) and
[quickstart.md](quickstart.md).

## Technical Context

**Language/Version**: Python >=3.14.2
**Primary Dependencies**: Home Assistant 2026.11.0; Keymaster v0.6.1+ (config
entry `data["lockname"]`, entry title)
**Storage**: HA config entries (association tuple and lock-name copy), the
protected code registry v2 envelope (ledger, fences, tombstones, associations,
pending_config, attestations, holds), and the per-entry slot cache `Store`
**Testing**: pytest with pytest-homeassistant-custom-component via `uv run
pytest tests/`; mypy, ruff and interrogate through pre-commit
**Target Platform**: Home Assistant async runtime
**Project Type**: Home Assistant custom integration (`custom_components/rental_control/`)
**Performance Goals**: No extra I/O on refresh. The reconcile runs once per
setup. A lock change is one protected commit.
**Constraints**: Fail closed when the registry is not ready. No writes to the
previous lock. No PINs in diagnostics, notices or logs. v4.0.3 and development-build
config must load unchanged.
**Scale/Scope**: A few RC entries per install. Several RC entries may share
one Keymaster lock. Several Keymaster entries may share a title or a slug.

## Constitution Check

| Principle | Before research | Post-design |
|---|---|---|
| I: quality and tests | PASS: unit and integration coverage for flows, reconcile, transition validator and issue retirement | PASS: test changes listed per phase; 100% docstring coverage kept |
| II: atomic commits | PASS: six phases (Phase 3 split into 3a-3b), each commit self-contained and passing | PASS: coupled flow and transition changes ship in the same commit where splitting would leave an unsafe state |
| III: SPDX/REUSE | PASS: headers on all new files | PASS |
| IV: hooks | PASS: no bypass | PASS: commands in quickstart |
| V: DCO/co-authorship | PASS | PASS: no code commit in this stage |
| VI: consistent UX | PASS: one field, plain labels, actionable errors | PASS: one-time notice on switch, fixable Repairs that point at the same field |
| VII: performance | PASS: no new listeners beyond reuse of the existing config-entry signal | PASS |

No constitution exception is needed.

## Project Structure

### Documentation (this feature)

```text
specs/026-single-keymaster-selector/
├── spec.md, checklists/requirements.md   (merged, PR #981)
├── plan.md, research.md, data-model.md, quickstart.md
└── contracts/lock-selector.md
```

`tasks.md` is produced by the later tasks stage.

### Source code touched (all paths exist on `main`)

```text
custom_components/rental_control/
├── const.py                       # form sentinels, pending-link key
├── config_flow.py                 # create, Options: one handler for the lock field
├── config_flow_helpers/
│   ├── schemas.py                 # single lock field; drop CONF_LOCK_ENTRY selector + attest
│   ├── association_choices.py     # labels, decide_later, removed/disabled status labels
│   ├── association.py             # apply_lock_choice (replaces apply_association_selection)
│   ├── association_transaction.py # build link/switch transactions; drop attest/conflict
│   ├── association_flow_models.py # drop attest_same_lock from AssociationIntent
│   └── validation.py              # stop normalizing CONF_LOCK_ENTRY from forms
├── repairs.py                     # one Fix flow for unlinked and removed-entry issues
├── keymaster_runtime.py           # derived name; stale-copy publication guard
├── coordinator_helpers/
│   ├── lock_link.py               # NEW: load-time reconcile (replay, deferred link, re-key)
│   ├── config_update.py           # preserve_committed_association_tuple: copy from data only
│   ├── keymaster_version_issue.py # retire selector Repair; rename detection; removed Repair fixable
│   └── diagnostics.py             # link state, linked entry, derived name
├── allocator/
│   ├── lock_link_transition.py    # NEW: switch release / rename re-key snapshot commit
│   ├── registry_lock_link_rules.py# NEW: validator rule for those two transitions
│   ├── registry_safety_models.py  # resolution kinds association_released / association_rekeyed
│   ├── registry_snapshot.py       # SnapshotCommitHooks.unlocked_released_refs field
│   ├── registry_snapshot_owner_transitions.py # drop those refs from the released lock set
│   └── registry_safety_transitions.py # call the new rule in _validate_ledger_transition
├── __init__.py                    # call reconcile in setup; reload on link change
├── strings.json, translations/en.json, translations/fr.json
releasenotes/notes/resolve-keymaster-entities.yaml
tests/unit/…, tests/integration/…  # see phases
```

**Structure Decision**: Keep the 025 module layout. Add three small modules
(`coordinator_helpers/lock_link.py`, `allocator/lock_link_transition.py`,
`allocator/registry_lock_link_rules.py`) rather than growing the already
large `association.py`, `registry_safety_transitions.py` or `allocator.py`.
Old registry record types (`AssociationAttestation`, `AssociationRebindHold`)
remain parseable but are no longer created by user actions, except the
automatic audit attestation in research decision R3.

## Implementation Phases (one PR, atomic commits)

Each phase is one commit (Phase 3 is two). Every commit leaves the suite
green.

### Phase 1: Derived lock name and load-time reconcile

- `const.py`: add `CONF_PENDING_KEYMASTER_ENTRY_ID =
  "pending_keymaster_entry_id"` (written from Phase 3a; read here).
- `keymaster_runtime.py`: add `derived_lock_name(hass, config)`. It returns
  the linked Keymaster entry's `data["lockname"]` for VERIFIED links whose
  entry exists, the stored copy otherwise, and `None` for lockless. Add a
  `lock_copy_current(hass, config)` predicate.
  `coordinator_code_publication_allowed` withholds door-code operations in
  three cases (FR-004, FR-017):
  - a VERIFIED link's copy slug differs from the derived slug
  - `CONF_PENDING_KEYMASTER_ENTRY_ID` is present
  - the config tuple differs from the coordinator's setup-time tuple
    (`lock_link_at_setup`, research R4 Runtime)
  Publication is not the only path that uses the lock name.
  `coordinator_allocation_shell._run_reconciliation` builds cycles from
  `self.lockname` and is not gated by that predicate. Two changes close the
  stale-name window (deferred re-key, or a re-key committed before the
  reload):
  - `_run_reconciliation` returns early, next to `protected_legacy_unresolved`,
    unless `coordinator_code_publication_allowed` holds.
  - `registry_mutation.observation_preflight` also rejects
    (`observation_not_current`) an observation whose lock-name slug differs
    from the entry's current copy slug or whose copy is not current
    (`lock_copy_current`). This catches a cycle captured before the re-key
    commit that reaches the allocator after it. `verified_observation_identity`
    already requires the config tuple to equal the store tuple.
  - Tests: a cycle while a re-key is deferred submits nothing, and a cycle
    captured with the old name and committed after the re-key is rejected and
    records no old-name owner.
- `coordinator_helpers/lock_link.py`: add `async_reconcile_lock_link(hass,
  entry)`, called from `async_setup_entry` before `_entry_has_lock`. The
  coordinator refresh also calls it while a pending key or a stale copy
  exists (research R7). It does the following, in order:
  1. Replay. If the store's tuple for this entry differs from config and the
     pending chain proves it, project it with
     `replay_pending_association_transactions`. Only this entry's changes are
     passed, so deleted entries in the chain cannot block replay (research
     R8a, FR-013 interruption).
  2. Deferred new-entry link (FR-009). See Phase 3. The hook is added here as
     a no-op until Phase 3.
  3. Copy refresh or re-key (FR-005, FR-015). See Phase 4. The hook is a no-op
     until Phase 4. Until then a stale copy just withholds codes.
  - Rebinding after a refresh-time commit. `async_setup_entry` registers the
    update listener only after the first refresh (`_async_start_coordinator`
    runs `async_config_entry_first_refresh`). A reconcile that commits a new
    tuple during a refresh therefore schedules the rebuild itself:
    - If the entry is already `LOADED`, it calls
      `hass.config_entries.async_schedule_reload`.
    - If not, it is the first refresh inside setup. It sets
      `coordinator.lock_link_reload_pending`, and `async_setup_entry`, right
      after `add_update_listener`, schedules the reload when the flag is set.
    - Tests cover completion during the first refresh and during a later
      refresh, and check that codes resume after the reload.
- `keymaster_version_issue.py`: stop raising `keymaster_selector_repair`. Keep
  its prefix in the stale-issue cleanup map with an empty set so existing
  issues are deleted (FR-015).
- `__init__.py` `update_listener`: before the `if not config_entry.options`
  early return, compare the config tuple with the coordinator's setup-time
  tuple. On a mismatch:
  - still merge any options into data with
    `preserve_committed_association_tuple`, and clear options in the same
    `async_update_entry`, so unrelated Options saved with a lock change are
    kept
  - skip `coordinator.update_config`
  - drop the slot cache and call `hass.config_entries.async_schedule_reload`
    (research R4 Runtime)
- Tests: new `tests/unit/test_lock_link.py` for scoped replay, the three
  publication guards, and the reload on tuple change with and without an
  unrelated option change.
  - Update the `selector_repair` assertions in
    `tests/integration/test_verified_slot_lifecycle.py` and
    `tests/integration/test_lockless_end_to_end.py` to expect deletion.
  - Set the coordinator's setup-time tuple in the `update_listener` tests in
    `tests/unit/test_init.py`. They use a `MagicMock` coordinator, so the new
    mismatch check would otherwise take the reload path.
  - Add a matching `lockname` to verified fixtures that create Keymaster
    entries without one, in `test_verified_slot_lifecycle.py` and
    `test_verified_consumer_dispatch.py`.
- A linked Keymaster entry with a missing or blank `lockname` makes
  `derived_lock_name` return `None`, and door-code operations are withheld.

### Phase 2: Lock-link transition in the allocator and validator

- `registry_safety_models.py`: add resolution kinds `association_released`
  and `association_rekeyed`.
- `allocator/registry_lock_link_rules.py`: add
  `lock_link_transition_is_authorized(prior, target)`. Within the snapshot,
  owner loss without `owner_released` proof is allowed only for an RC entry
  E whose appended association transaction contains:
  - **Switch**: a change away from E's previous lock. That is a different
    verified Keymaster ID, LEGACY_UNRESOLVED with a lock name to anything not
    attributed (research R4), or any lock to EXPLICIT_LOCKLESS. All of E's
    lock-bound owners and E's fences must be gone. Each fence must be
    tombstoned `association_released`. Other entries' owners and fences must
    be byte-identical.
  - **Re-key**: VERIFIED(K) to VERIFIED(K) with only the lock-name copy
    changed. Each re-keyed owner of E must map one-to-one to a target
    owner that differs only in lock name and in the lock-name segment of
    observed-alias and forced-release identity keys. Every other owner of E
    is unchanged. Only fences whose `owner_ref` belongs to a re-keyed owner
    are tombstoned `association_rekeyed`; all other fences of E stay
    byte-identical. Re-keyed owners' `pending_clear` fences are re-created
    with the same `slot` and `original_km_entry_id` and recomputed refs.
  - Every re-keyed non-hold owner gets a new `allocation` fence created in
    this transaction, including authorized attested v4.0.3 owners that were
    never re-fenced (Phase 4 Provenance). A re-keyed forced-release hold
    gets no fence: holds are released through `ForcedReleaseExemption`, not
    an allocation fence. The rule accepts it when only its lock name and key
    segment change.
    This satisfies the existing replacement-reference check unchanged. It
    also means a re-key never strands an owner whose attested reference no
    longer matches (`keymaster_operations._refence_evidence` would otherwise
    fail after the lock name changes).
- `registry_safety_transitions.py`: `_validate_ledger_transition` consults
  the rule above where `_owner_release_is_proven` fails. When the rule
  authorizes E's transition, it skips the `same_slot_alias_transfer_is_safe`
  check for E's observed aliases. That check would otherwise reject the
  change whenever another entry has a same-code, same-slot owner on a
  different lock.
  `_validate_fence_transition` is unchanged; the new resolution kinds suffice.
- `allocator/lock_link_transition.py`: add `async_commit_lock_link_transition(
  allocator, rc_entry_id, old_tuple, target, kind)`, where `target` is the
  mode, the Keymaster ID and the copy. It uses `async_commit_registry_snapshot`
  with `operation_lock_held=True` (the caller holds `_mutation_lock`) and
  `SnapshotCommitHooks`:
  - `mutate` releases or re-keys E's owners in the staged registry only. On
    a switch it also drops E's forced-release holds. A re-key keeps them and
    rewrites the lock-name segment of each hold under the old copy's slug
    (Phase 4 Holds).
  - E's pending-adoption fields (`_pending_adoption`,
    `_pending_adoption_slots`) live outside the staged registry. They are
    staged separately and cleared only in `publish_state` after the commit is
    acknowledged, following `registry_mutation`. A failed commit therefore
    leaves live state untouched.
  - On a switch, `exclusions` comes from a provider that wraps the live
    exclusion snapshot provider and filters out E's records. The config
    projection that writes the new tuple also drops E's `CONF_EXCLUDED_SLOTS`
    in the same `async_update_entry`. Replay does the same whenever the
    replayed change is a switch.
  - A change is a switch when the target is a different verified ID, when it
    moves from any lock to lockless, or when it moves from legacy-with-name
    to a target whose slug differs. This is decided from the old and new
    tuples alone, so replay can apply it.
  - While a projection is interrupted, codes stay withheld because the store
    and config tuples differ. A stray commit by another entry may copy E's
    stale exclusions back into the snapshot. That is harmless, because they
    are only consulted with E's config, and E's next projection drops them
    (FR-011, FR-013).
  - `safety_transition` builds the `AssociationTransaction` from the
    `transaction_id` and `generation` it receives, with the predecessor set to
    the loaded transaction (research R4). It tombstones or re-creates E's
    fences and appends the transaction (`add_association_transaction_to_envelope`
    logic).
  - `authorize_owner_transition` checks that only E's owners changed.
  - It returns the committed result and whether E tracked any lock-bound
    owner or fence before the commit (this drives the FR-012 notice).
  - A switch passes an empty owner-transition lock set for E's released
    references, so a dead or stalled lock A never blocks it. Live
    `async_commit_registry_snapshot` always locks every released fenced
    reference, so this needs one small hook: a new
    `SnapshotCommitHooks.unlocked_released_refs: frozenset[str]` (default
    empty) that `owner_transition_slots` subtracts from `released` only.
    `lock_link_transition` sets it to E's released references on a switch,
    never on a re-key. Unit tests show the default is unchanged and that
    references outside the set (including other entries') are still locked. A late
    completion is rejected by the existing post-dispatch intent revalidation
    (`operation_invalidated_after_dispatch`, research R4 In-flight writes). A
    re-key takes K's locks normally; busy defers it to the next refresh.
- Tests: new `tests/unit/test_registry_lock_link_rules.py` (accept and reject
  matrix, other-entry isolation, `clear_confirmed` never produced) and
  `tests/integration/test_lock_link_transition.py`. The integration test
  covers a switch with fenced, unfenced and forced-release owners and pending
  clears, plus a switch while a dispatch to A is stalled. That dispatch then
  completes, and E must have no tracking for A and the switch must not be
  blocked. It also covers a re-key that keeps forced-release owners, a failed
  commit that leaves pending adoption untouched, development-build
  independent-proof history surviving a switch and a re-key, and
  interruption replay.

### Phase 3: Single lock field (create, Options) without attestation

Two commits, each green with its own test updates:

- **3a** covers the shared form (create and Options use `_day_lock_fields`),
  the flow and transaction rewrite, the create-flow pending link with the
  reconcile step-2 hook, the `config_flow.py` and `repairs.py` call sites of
  the replaced `apply_association_selection`, and the switch notice. These
  must change together.
- **3b** removes the conversion helpers that no longer have callers.

- `const.py`: remove `CONF_ASSOCIATION_ATTEST_SAME_LOCK` and
  `ASSOCIATION_CHOICE_NO_CHANGE`. Add `ASSOCIATION_CHOICE_DECIDE_LATER =
  "decide_later"`. `CONF_ASSOCIATION_ENTRY_CHOICE` stays as the
  form-only field key.
- `schemas.py`: remove the `CONF_LOCK_ENTRY` selector from `_day_lock_fields`
  and the attest boolean from `_association_fields`. Show the single field on
  both create and Options. Defaults:
  - current verified ID, `explicit_lockless`, or the FR-007 pre-select
  - otherwise `decide_later` for unlinked upgraded entries
  - `explicit_lockless` for upgraded entries without a legacy name
- `association_choices.py`: labels "No lock / calendar only" and "Decide later
  (door codes paused)". The current target gets a status label when it is
  removed or disabled (FR-006a). `legacy_keymaster_entry_id` compares slugs
  (research R6).
- `association.py` and `association_transaction.py`: replace
  `apply_association_selection` with `apply_lock_choice`. Delete
  `_independent_original_entry`, the attestation checks
  (`attestation_required`, `attestation_unused`) and `association_conflict`.
  Choices are classified as:
  - **unchanged**: no-op. This includes `explicit_lockless` for an upgraded
    entry with no lock name.
  - **confirm** (pre-select or a same-slug candidate): one commit through
    `coordinator_helpers/config_update.async_commit_association_transaction`,
    as the flow does today, with an automatic audit attestation covering all
    references (research R3)
  - **add-lock** from lockless: the same commit path, with no references
  - **switch**: `async_commit_lock_link_transition`, then the notice
  - a disabled target is rejected with `keymaster_entry_disabled`
  - a store that is not ready is rejected with `association_unavailable`
  - `decide_later` while unlinked is a no-op
  The replay chain passed to the commit is scoped to this entry (research
  R8a). For a lock target, the copy is set to the target's `data["lockname"]`.
  For lockless, the committed tuple has `legacy_lock_selection_present=False`,
  so `merge_into_config` drops the copy. Not every lockless check ignores a
  copy: `allocator/recovery.entry_has_lock` reads only `CONF_LOCK_ENTRY`, and
  `gate_entries` and `unobserved_lock_entries` use it. A retained copy would
  keep E in the registry-recovery adoption gate for a lock it will never
  observe again. Test: registry recovery after a lock-to-lockless switch is
  not blocked by E.
- `association_flow_models.py`: drop `attest_same_lock`.
- `config_flow.py`: `async_step_user` stores
  `CONF_PENDING_KEYMASTER_ENTRY_ID` and the lock-name copy for a lock choice,
  and nothing for calendar-only (research R7). The reconcile hook (Phase 1,
  step 2) commits LEGACY_UNRESOLVED to VERIFIED with no references once the
  store is ready, then removes the pending key (FR-009). Options always
  routes the lock field through `apply_lock_choice`. Unrelated fields save
  when the lock is unchanged or `decide_later`.
- `config_update.py`: `preserve_committed_association_tuple` always takes
  `CONF_LOCK_ENTRY` and the pending key from entry data, never from options.
- 3a: delete the whole `CONF_LOCK_ENTRY` normalization block from
  `validation.apply_successful_conversions`: the direct `user_input[...]`
  lookups, the `configured_lock_entry` normalization, the title-to-lockname
  conversion, and the `lock_entry_convert` import. A calendar-only create
  carries no key and must not raise `KeyError`.
  `steps.start_config_flow` always calls it, and the form no longer carries
  the key. The `CONF_GENERATE` decision becomes
  `if user_input.get(CONF_LOCK_ENTRY):`, fed by the copy that
  `async_step_user` stores.
  - The create flow still sets `CONF_GENERATE` when a lock is chosen, as
    today. Tests cover a lock create, and a calendar-only create with no
    `KeyError` and no `CONF_GENERATE`. Check
    `tests/unit/test_bookings_only_feed.py` input dicts too.
  - 3a also removes every other `lock_entry_convert` use: the
    `CONF_LOCK_ENTRY` conversion in `schemas._normalize_defaults`, the
    title round-trip in `schemas._legacy_preselect` (rewritten to the R6
    slug match), and the calls in `association.py`.
- 3b: `lock_entry_convert` and `available_lock_managers`
  (`config_flow_helpers/schemas.py`) now have no callers. They are deleted
  together with their `_lock_entry_convert` and `_available_lock_managers`
  re-exports in `config_flow.py`.
- Stale pending key (3a): any committed lock choice removes
  `CONF_PENDING_KEYMASTER_ENTRY_ID` in the same projection. Reconcile step 2
  drops the key without committing when the tuple is no longer LEGACY gen 0.
  While the key is pending, Options shows the pending K as the default and
  does not offer `decide_later`. Tested in `test_lock_choice.py`.
- `keymaster_version_issue.py` (3a): `_collect_entry_issues` does not raise
  the association Repair while `CONF_PENDING_KEYMASTER_ENTRY_ID` is present
  (SC-003). It is tested in `test_lock_choice.py`.
- Previous-lock notice: `persistent_notification.async_create` with ID
  `rental_control_previous_lock_<entry_id>` and hard-coded English text,
  following the existing allocator notices (`allocator/allocator.py`). It is
  raised once per switch when the transition reports that tracking existed
  (FR-012).
- Tests:
  - Rewrite `tests/unit/test_config_flow.py`,
    `tests/unit/test_config_flow_schemas.py` and
    `tests/unit/test_config_flow_validation.py` for the single field.
  - Replace `tests/integration/test_association_attestation.py` with
    `tests/integration/test_lock_choice.py` covering the US1 to US3 scenarios.
  - Prune the attest, conflict, independent-proof and hold-creation cases from
    `tests/integration/test_association_transactions.py`. Keep the parse and
    replay cases for existing records.
  - Update `CONF_ASSOCIATION_ENTRY_CHOICE` and attest fixtures in
    `test_lockless_end_to_end.py`, `test_registry_activation.py`,
    `test_verified_association_migration.py` and
    `test_verified_exclusion_safety.py`.

### Phase 4: Rename re-key and dev-build self-heal

- `lock_link.py` step 3: for a VERIFIED link whose Keymaster entry exists,
  whose derived name is not `None`, and whose copy slug differs from the
  derived slug (research R5 Trigger). A blank Keymaster `lockname` never
  triggers a commit; codes stay withheld.
  - If E has lock-bound owners or fences under the old copy's slug, commit a
    re-key with `kind="rekey"`. Only those are re-keyed. Owners under any
    other slug are stale tracking from an earlier v4.0.3 lock and are left
    untouched.
  - If the copy is missing or blank, or nothing is under its slug, refresh
    the copy with a tuple-only commit.
  - An EXPLICIT_LOCKLESS entry that still carries a copy (saved by a v4.1.0
    development build) gets a tuple-only commit that drops it, for the
    recovery-gate reason in Phase 3a.
  - Provenance and holds (research R5 Provenance). An owner under the old
    slug is re-keyed only if it already has an `allocation` fence for K, or
    if it would pass re-fencing today: its reference is not in the retained
    (rebind hold) references and `_original_entry_authorizes_refence`
    authorizes K. Other non-hold owners are left untouched under the old
    name, as for an earlier lock's slug. Test fixture: a stale copy with
    foreign-lock provenance and a retained rebind hold; that owner gets no K
    fence, and its `pending_clear` fence stays unchanged.
  - Holds (research R5 Provenance). Every forced-release hold of E under the
    old copy's slug is re-keyed, with no fence. A hold has a fresh reference
    and no allocation fence, so the provenance checks cannot evaluate it. A
    hold only blocks reuse, so moving it to K is conservative, while leaving
    it would break `forced_hold_matches_slot` for the renamed lock and drop
    adoption's hold guard (FR-005). Test: after the re-key the hold carries
    the new name and `forced_hold_matches_slot(entry, new_name, slot)` is
    true.
  - Same-code shared owners of one slot remain valid. The validator rejects
    only an identity-key collision with an existing owner of E, or a
    conflicting allocation (a different code) on the same (K, slot).
  The new tuple has the same ID, the copy set to the Keymaster lock name and
  the generation incremented. Then project it to config. If the store is not
  ready or a slot is busy, codes stay withheld and the next refresh retries.
- `keymaster_version_issue.py` `_handle_config_entry_change`: act only when
  the changed entry's domain is `LOCK_MANAGER` and its lock-name slug differs
  from the copy of a loaded RC entry linked to it. Schedule one reload per RC
  entry per new name, which guards against reload loops (research R5).
- Tests: extend `test_lock_link.py` and `test_lock_link_transition.py` with
  rename (owners, aliases, fences and pending clears preserved) and
  missing, blank or mismatched dev-build fixtures (SC-004).

### Phase 5: Repairs, diagnostics, service selectors

- `repairs.py`: one `KeymasterLockRepairFlow` built from the Options schema
  helpers, so it shows only the lock field. It handles both:
  - `keymaster_association_repair_*` (unlinked): `decide_later` aborts
    unchanged
  - `keymaster_selected_entry_removed_*`, now fixable: it shows the removed
    target with a status label and never auto-selects a replacement (FR-016)
  The `no_longer_unresolved` abort becomes `no_longer_needed`. The
  `entry_not_loaded` abort is removed: a save for an unloaded entry commits
  and takes effect on the next load (spec edge case).
- `keymaster_version_issue.py`: raise the removed-entry issue as fixable. In
  the same commit, replace `issues.keymaster_selected_entry_removed`
  `description` with a `fix_flow` block in `strings.json`, `en.json` and
  `fr.json`, because Home Assistant's translation validation treats the two
  as mutually exclusive. Both fixable issues get step, error and
  `no_longer_needed` abort strings.
- `coordinator_helpers/diagnostics.py`: report the link state, the linked
  entry title and ID, the derived name and whether the copy is current
  (FR-019).
- `coordinator_helpers/exclusion_targets.py` (`_resolve_lock`) and
  `reissue_targets.py` (`resolve_slot_target`):
  refuse with `ambiguous_lock` when the coordinators matching a lock name
  link to different Keymaster entry IDs (spec edge case).
- Tests: new `tests/unit/test_repairs.py` for both issue kinds; update the
  Fix-flow cases in `tests/integration/test_verified_slot_lifecycle.py` and
  the issue assertions in `tests/integration/test_refresh_cycle.py`;
  `tests/unit/test_diagnostics.py`, `tests/unit/test_exclusion_targets.py`
  and `tests/unit/test_reissue_targets.py`.

### Phase 6: User-facing text and release note

- `strings.json`, `translations/en.json`, `translations/fr.json`:
  - one field label "Keymaster lock" and its description
  - selector options `explicit_lockless` and `decide_later`
  - new errors `keymaster_entry_disabled` and the existing
    `association_unavailable` reworded to "try again shortly"
  - removed: `association_attest_same_original_lock`,
    `attestation_required`, `attestation_unused`, `association_conflict`,
    `invalid_candidate` and the `keymaster_selector_repair` issue
  - remove all "Keymaster configuration to manage" and "Verified Keymaster
    configuration" text (FR-018)
- `releasenotes/notes/resolve-keymaster-entities.yaml`: replace the re-link
  and attest paragraphs with: one lock setting, one-click confirmation of the
  pre-selected lock, and that switching locks leaves codes on the old lock
  (FR-020). Validate with `uv run reno lint`.
- Tests: add `tests/unit/test_translations.py` asserting that `strings.json`,
  `en.json` and `fr.json` have the same key set and that no shipped string
  mentions the attestation, the second selector or the retired Repair
  (SC-006). No such parity test exists today.

Keys can be removed in this last phase because Home Assistant ignores unused
translation keys. Labels for new keys can also land here, since forms fall
back to the field key and the inline option labels until then.

## Complexity Tracking

| Addition | Why needed | Simpler alternative rejected because |
|---|---|---|
| `lock_link_transition.py` and the validator rule | FR-011 and FR-013 need owners, fences and the tuple to change in one protected commit. The current validator forbids owner loss without an `owner_released` fence, and unfenced legacy owners have none. | Releasing through the existing release guard would wait on lock A (FR-011 forbids waiting). Two commits would break FR-013 atomicity. |
| Rename re-key (`association_rekeyed`) | FR-005 and FR-015 require name-keyed tracking to follow the derived name without dropping pending clears | A stable per-link tracking key avoids the re-key but contradicts FR-004 ("code ownership accounting" uses the derived name). Raised as open question Q1 in research. |
| Load-time reconcile | FR-009 deferred link, FR-013 replay on next load, FR-015 self-heal | A config version migration cannot reach the protected store or the Keymaster entries (research R1) |

Net code is expected to shrink. The attestation, independent-proof, conflict
and hold-creation paths, the selector Repair, the second selector, the title
and lockname conversion and their tests are removed.
