<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Single Keymaster Lock Selector

**Branch**: `026-single-keymaster-selector` | **Date**: 2026-11-30 |
**Spec**: [spec.md](spec.md) | **Amends**:
[spec 025](../025-resolve-keymaster-entities/spec.md) | **Amended**:
2026-11-30 for the maintainer decisions in research R0 (stable tracking key)

## Summary

Replace the legacy lock-name selector, the separate "Verified Keymaster
configuration" selector and the attestation checkbox with one lock field,
used by the create, Options and Repair **Fix** forms. Its value is a Keymaster
config-entry ID, `explicit_lockless`, or (for unlinked upgraded entries only)
`decide_later`. The existing protected association tuple stays the single
source of truth.

Per-lock door-code records in the shared registry are keyed by the linked
Keymaster config-entry ID (the **lock tracking key**) instead of the
lock-name slug. The v2 registry format has not shipped, so it changes in
place: the same fields now hold the ID. A Keymaster rename therefore
changes no record. The runtime lock name, still needed to address Keymaster
entities, is derived from the linked Keymaster entry when the RC entry loads,
and a rename reloads the entry. The legacy lock-name copy (`CONF_LOCK_ENTRY`)
stays in config data. It is informational for linked entries and keys only
the parked v4.0.3 records of unlinked upgraded entries. There is no
config-entry version bump and no registry version bump.

Most of the work deletes code. The 025 attestation, independent-proof,
conflict and rebind-hold paths go away from the user flows. The selector Repair
is retired. The flow helpers shrink to one "apply lock choice" path. The new
code is:

1. A load-time **lock-link reconcile**. It replays a pending store tuple into
   config, completes a new entry's deferred link, and heals
   development-build records that are keyed by name.
2. One allocator operation that commits a **lock-link transition** (switch,
   confirm, add-lock, deferred link or heal) together with its association
   transaction in one protected snapshot. A confirm moves the upgraded
   entry's v4.0.3 records from the legacy name to the Keymaster entry ID.
3. One validator rule that authorizes exactly those transitions.
4. The **lock tracking key** threaded through the coordinator's
   allocator-facing calls, with a label helper for user-facing text.

See [research.md](research.md), [data-model.md](data-model.md),
[contracts/lock-selector.md](contracts/lock-selector.md) and
[quickstart.md](quickstart.md).

## Technical Context

**Language/Version**: Python >=3.14.2
**Primary Dependencies**: Home Assistant 2026.11.0; Keymaster v0.6.1+ (config
entry `data["lockname"]`, entry title)
**Storage**: HA config entries (association tuple and lock-name copy), the
protected code registry v2 envelope (ledger, fences, tombstones, associations,
pending_config, attestations, holds; lock fields hold the Keymaster entry ID
for linked entries), and the per-entry slot cache `Store`
**Testing**: pytest with pytest-homeassistant-custom-component via `uv run
pytest tests/`; mypy, ruff and interrogate through pre-commit
**Target Platform**: Home Assistant async runtime
**Project Type**: Home Assistant custom integration (`custom_components/rental_control/`)
**Performance Goals**: No extra I/O on refresh. The reconcile runs once per
setup, and on refresh only while a link or heal is pending. A lock change is
one protected commit.
**Constraints**: Fail closed when the registry is not ready. No writes to the
previous lock. No PINs in diagnostics, notices or logs. v4.0.3 and development-build
config must load unchanged.
**Scale/Scope**: A few RC entries per install. Several RC entries may share
one Keymaster lock. Several Keymaster entries may share a title or a slug.

## Constitution Check

| Principle | Before research | Post-design |
|---|---|---|
| I: quality and tests | PASS: unit and integration coverage for flows, reconcile, transition validator, lock tracking key and issue retirement | PASS: test changes listed per phase; 100% docstring coverage kept |
| II: atomic commits | PASS: six phases (Phase 4 split into 4a-4b), each commit self-contained and passing | PASS: coupled flow and transition changes ship in the same commit where splitting would leave an unsafe state |
| III: SPDX/REUSE | PASS: headers on all new files | PASS |
| IV: hooks | PASS: no bypass | PASS: commands in quickstart |
| V: DCO/co-authorship | PASS | PASS: no code commit in this stage |
| VI: consistent UX | PASS: one field, plain labels, actionable errors | PASS: one-time notice on switch, fixable Repairs that point at the same field |
| VII: performance | PASS: no new listeners beyond reuse of the existing config-entry signal | PASS: Phase 3 extends `test_verified_identity_performance.py` for the lock-code path |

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
├── __init__.py                    # call reconcile in setup; reload on link change; _entry_has_lock mode-aware
├── config_flow.py                 # create, Options: one handler for the lock field
├── config_flow_helpers/
│   ├── schemas.py                 # single lock field; drop CONF_LOCK_ENTRY selector + attest
│   ├── association_choices.py     # labels, decide_later, removed/disabled status labels
│   ├── association.py             # apply_lock_choice (replaces apply_association_selection)
│   ├── association_transaction.py # build link transactions; drop attest/conflict
│   ├── association_flow_models.py # drop attest_same_lock from AssociationIntent
│   └── validation.py              # stop normalizing CONF_LOCK_ENTRY from forms
├── repairs.py                     # one Fix flow for unlinked and removed-entry issues
├── keymaster_runtime.py           # derived_lock_name, lock_tracking_key, mode-aware lock checks, guards
├── coordinator_helpers/
│   ├── lock_link.py               # NEW: load-time reconcile (replay, deferred link, heal)
│   ├── coordinator_setup_shell.py # lockname = derived name; new lock_key
│   ├── coordinator_config_shell.py# update_config keeps the derived name and lock_key
│   ├── coordinator_allocation_shell.py # pass lock_key to the allocator
│   ├── coordinator_refresh_shell.py # VERIFIED never takes the lockless branch
│   ├── exclusion_targets.py, reissue_targets.py # target lock key; ambiguous_lock
│   ├── reissue.py                 # pass lock_key; ghost removal by lock_key
│   ├── config_update.py           # preserve_committed_association_tuple: copy from data only
│   ├── keymaster_version_issue.py # retire selector Repair; rename reload; removed Repair fixable
│   └── diagnostics.py             # link state, linked entry, derived name, lock key
├── allocator/
│   ├── lock_link_transition.py    # NEW: switch/confirm/add-lock/link/heal snapshot commit
│   ├── registry_lock_link_rules.py# NEW: validator rule for those transitions
│   ├── registry_safety_models.py  # resolution kind association_released
│   ├── registry_snapshot.py       # SnapshotCommitHooks.unlocked_released_refs field
│   ├── registry_snapshot_owner_transitions.py # drop those refs from the released lock set
│   ├── registry_safety_transitions.py # call the new rule in _validate_ledger_transition
│   ├── registry_association_transitions.py # legacy reference evidence from the target snapshot
│   ├── registry_mutation.py       # observation_preflight: lock key must be the Keymaster ID
│   ├── recovery.py                # entry_has_lock / configured_lock_key mode-aware
│   ├── entry_info.py              # describe_slot labels an ID key with the Keymaster title
│   └── services.py, diagnostics.py, exclusion_service.py, reissue_preview.py # pass lock_key
├── strings.json, translations/en.json, translations/fr.json
releasenotes/notes/resolve-keymaster-entities.yaml
tests/unit/…, tests/integration/…  # see phases
```

**Structure Decision**: Keep the 025 module layout. Add three small modules
(`coordinator_helpers/lock_link.py`, `allocator/lock_link_transition.py`,
`allocator/registry_lock_link_rules.py`) rather than growing the already
large `association.py`, `registry_safety_transitions.py` or `allocator.py`.
Keep the allocator's `lockname` field names: renaming them would touch
every allocator module and test for no behavior change. Old registry record
types (`AssociationAttestation`, `AssociationRebindHold`) remain parseable
but are no longer created by user actions, except the automatic audit
attestation in research decision R3.

## Implementation Phases (one PR, atomic commits)

Each phase is one commit (Phase 4 is two, and a separate `Fix(i18n)` backfill
commit precedes Phase 6). Every commit leaves the suite green. The amendment
of 2026-11-30 (research R0) removed the former Phase 4 (rename re-key) and
added the lock tracking key as Phase 3, before the form rewrite that relies on
it.

### Phase 1: Derived lock name and load-time reconcile

- `const.py`: add `CONF_PENDING_KEYMASTER_ENTRY_ID =
  "pending_keymaster_entry_id"` (written from Phase 4a; read here).
- `keymaster_runtime.py`: add `derived_lock_name(hass, config)` (data-model
  "Lock tracking key and derived lock name"). It returns the linked Keymaster
  entry's `data["lockname"]` for VERIFIED links whose entry exists (`None`
  when that is missing or blank), the stored copy otherwise, and `None` for
  lockless.
  `coordinator_code_publication_allowed` withholds door-code operations in
  these cases (FR-004, FR-005, FR-017):
  - a VERIFIED link whose `derived_lock_name` is `None` (the Keymaster
    entry's `lockname` is missing or blank). With no name, setup and
    `_sync_lock_config` leave `event_overrides` unset, so
    `coordinator_refresh_shell._async_update_data` would fall into its
    lockless `elif` branch. That branch must exclude VERIFIED entries, so
    no lockless request is ever sent for one. Test: a blank Keymaster name
    withholds codes and sends no allocator request.
  - a VERIFIED link whose `coordinator.lockname` differs from the slug of
    `derived_lock_name` (rename not yet reloaded)
  - `CONF_PENDING_KEYMASTER_ENTRY_ID` is present
  - the config tuple differs from the coordinator's setup-time tuple
    (`lock_link_at_setup`, research R4 Runtime)
  - `coordinator.lock_link_heal_pending` is set (field added in Phase 1,
    first set in Phase 3)
  Publication is not the only path that uses the lock name.
  `coordinator_allocation_shell._run_reconciliation` builds cycles from the
  coordinator and is not gated by that predicate, so it returns early, next
  to `protected_legacy_unresolved`, unless
  `coordinator_code_publication_allowed` holds. Test: a cycle after a rename
  and before the reload submits nothing.
- `coordinator_setup_shell.py` and `coordinator_config_shell.py`
  (`update_config`): set `coordinator.lockname` from the slug of
  `derived_lock_name` instead of the copy. `update_config` runs on unrelated
  Options saves, so it must not fall back to a stale copy. Only the setup
  shell initializes `lock_link_at_setup` and the two pending flags;
  `update_config` never resets them.
- Split the allocator's lock key from the runtime name without changing
  records yet: add `keymaster_runtime.lock_tracking_key(config)`, which in
  this phase returns the copy's slug for every mode with a lock (today's
  key), and store it as `coordinator.lock_key` in both shells.
  `coordinator_allocation_shell.py` passes it as the `lockname` of
  `reissue.CodeResolutionRequest`; `compute_desired_plan` keeps
  `coordinator.lockname`, because it addresses entities. The other
  allocator-facing call sites pass it too: `allocator/services.py` and
  `allocator/diagnostics.py` (`build_cycle_observation`),
  `allocator/exclusion_service.py`, `allocator/reissue_preview.py`,
  `allocator/reissue_service.py` and `coordinator_helpers/reissue.py`.
  `exclusion_targets._resolve_lock` and `reissue_targets.resolve_slot_target`
  keep matching the user's lock name against `coordinator.lockname` and put
  the matched coordinator's `lock_key` in the target they pass to the
  allocator; `resolve_slot_target` builds its `target_key` from that
  `lock_key` too, so a bare-slot reissue's key matches the directive's
  `consumed_target_keys`. `reissue.remove_pending_ghost_targets` compares a
  pending item's `lockname` with `coordinator.lock_key`. The entity-targeted resolvers
  (`exclusion_targets._resolve_entity`, `reissue_targets.resolve_entity_target`)
  put `coordinator.lock_key` in the target and in its `target_key` too.
  `ExclusionTarget` and `reissue.ReissueTarget` gain a `display_name` (the
  coordinator's `lockname`), which `allocator/exclusion_service.py` (log line
  and `"lockname"` response field) and `allocator/reissue_service.py`
  (`"lockname"` response fields and the `slot:` audit label) use instead of
  the key, so service responses keep reporting the lock name.
- User-facing notices format the runtime name, never the key:
  `reissue.CodeResolutionRequest` gains a `lock_label` (the coordinator's
  `lockname`), and `coordinator_helpers/code_allocation.py` passes it, not
  the key, as the label to `slot_exclusions.revalidate_persisted`,
  `slot_exclusions.report_excluded_slots`,
  `unreadable_slots.report_unreadable_slots` and `adoption_gate.report`. `allocator/entry_info.describe_owner` and `describe_slot` (used by
  `conflict_notices` and adoption reports) map an ID key to a name in
  Phase 3.
- `coordinator_helpers/lock_link.py`: add `async_reconcile_lock_link(hass,
  entry)`, called from `async_setup_entry` before `_entry_has_lock`. The
  coordinator refresh also calls it while a pending key or a pending heal
  exists (research R7). It does the following, in order:
  1. Replay. If the store's tuple for this entry differs from config and the
     pending chain proves it, project it with
     `replay_pending_association_transactions`. Only this entry's changes are
     passed, so deleted entries in the chain cannot block replay (research
     R8a, FR-013 interruption).
  2. Deferred new-entry link (FR-009). See Phase 4a. The hook is a no-op
     until then.
  3. Development-build heal (FR-015a). See Phase 3. The hook is a no-op
     until then.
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
  A stale, blank or missing copy on a VERIFIED entry is not reconciled: the
  name is derived, and the copy is never used as a key (FR-015).
- `keymaster_version_issue.py`:
  - `_handle_config_entry_change`: when the changed entry's domain is
    `LOCK_MANAGER` and the slug of its `data["lockname"]` differs from the
    `coordinator.lockname` of a loaded RC entry linked to it, schedule
    `hass.config_entries.async_schedule_reload` for that RC entry. Remember
    the name each reload was scheduled for, per RC entry, so RC reloads (which
    fire the same signal) cannot loop (FR-005).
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
- Tests: new `tests/unit/test_lock_link.py` for scoped replay, the
  publication guards, the reload on tuple change with and without an
  unrelated option change, and the rename reload with its loop guard
  (rename a linked Keymaster entry; the RC entry reloads once, derives the
  new name, and resumes codes with no commit).
  - Set the coordinator's setup-time tuple in the `update_listener` tests in
    `tests/unit/test_init.py`. They use a `MagicMock` coordinator, so the new
    mismatch check would otherwise take the reload path.
  - Add a matching `lockname` to verified fixtures that create Keymaster
    entries without one, in `test_verified_slot_lifecycle.py` and
    `test_verified_consumer_dispatch.py`.
  - Linked fixtures with a missing, blank or mismatched copy load with the
    derived name and no commit (FR-015; SC-004 is met in Phase 3).

### Phase 2: Lock-link transition in the allocator and validator

- `registry_safety_models.py`: add resolution kind `association_released`.
- `allocator/registry_lock_link_rules.py`: add
  `lock_link_transition_is_authorized(prior, target)` (research R4
  Validator). It applies only to an RC entry E whose association change is
  newly appended in the transaction; other entries' owners and fences must
  be byte-identical. For E it allows:
  - **Release** (switch, add-lock, heal, and the non-legacy part of a
    confirm): the loss of lock-bound owners and fences without
    `owner_released` proof, when afterwards every lock-bound owner of E
    carries the change's target key (none for a lockless target) and each
    removed fence is tombstoned `association_released`.
  - **Confirm re-key** (LEGACY_UNRESOLVED to VERIFIED(K) only): owners whose
    `lockname` changes from the slug of the old tuple's copy to K, and whose
    identity key differs only in the lock segment of an observed-alias or
    forced-release key, with every other field equal. E must have had no
    fence, and the transaction must create none for E.
  - **Heal** (VERIFIED(K) to VERIFIED(K)): accepted only when E had a
    lock-bound owner not keyed by K and is left with no lock-bound owner or
    fence.
- `registry_safety_transitions.py`: `_validate_ledger_transition` consults
  the rule above where `_owner_release_is_proven` fails, and for re-keyed
  owners where the replacement-reference check would require a new
  allocation fence. When the rule authorizes E's transition, it skips the
  `same_slot_alias_transfer_is_safe` check for E's released and re-keyed
  observed aliases. Otherwise a switch or heal would be rejected whenever
  another entry keeps an unchanged observed owner with the same code and
  slot number on a different Keymaster lock, because that check finds a
  "replacement" with no matching Keymaster association.
  `_validate_fence_transition` is unchanged; the new resolution kind
  suffices.
- `registry_association_transitions.py`: `_legacy_reference_evidence_is_valid`
  computes the expected references with `association_references_for_snapshot`
  on the target snapshot instead of the prior one (research R3).
  `validate_association_history` passes the target data. The result is
  unchanged whenever E's ledger is unchanged, so existing history still
  validates. Test: a confirm whose attestation covers the prior
  (name-keyed) references is rejected.
- `allocator/lock_link_transition.py`: add `async_commit_lock_link_transition(
  allocator, rc_entry_id, old_tuple, target, kind)`, where `target` is the
  mode, the Keymaster ID and the copy, and `kind` is one of `switch`,
  `confirm`, `add_lock`, `link` or `heal` (data-model table). It uses
  `async_commit_registry_snapshot` with `operation_lock_held=True` (the caller
  holds `_mutation_lock`) and `SnapshotCommitHooks`:
  - `mutate` releases or re-keys E's owners in the staged registry only.
    The confirm re-key rewrites `lockname` and the lock segment of E's
    observed-alias and forced-release identity keys
    (`issuance.observed_alias_key`, `reissue_holds.forced_release_hold_key`)
    from the legacy slug to K.
  - Confirm and link fail closed with `association_unavailable` when E has
    a fence (research R4). An add-lock releases E's leftover lock-bound
    owners and tombstones E's fences `association_released`, like a switch,
    and passes them as `unlocked_released_refs`, so the old lock is never
    contacted. A development-build EXPLICIT_LOCKLESS entry can still hold
    owners and fences from an earlier VERIFIED-to-lockless change.
  - E's pending-adoption fields (`_pending_adoption`,
    `_pending_adoption_slots`, `_adopted_locks`) live outside the staged
    registry. They are staged separately and cleared only in
    `publish_state` after the commit is acknowledged, following
    `registry_mutation`. A failed commit therefore leaves live state
    untouched.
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
    the loaded transaction (research R4). For a confirm it attaches the
    automatic `AssociationAttestation` and sets `affected_references`, both
    computed with `association_references_for_snapshot` on the staged
    (re-keyed) snapshot (research R3). It tombstones E's released fences and
    appends the transaction (`add_association_transaction_to_envelope`
    logic).
  - `authorize_owner_transition` checks that only E's owners changed.
  - It returns the committed result and whether E tracked any lock-bound
    owner or fence before the commit (this drives the FR-012 notice).
  - A switch, heal or add-lock passes an empty owner-transition lock set for E's
    released references, so a dead or stalled lock A never blocks it. Live
    `async_commit_registry_snapshot` always locks every released fenced
    reference, so this needs one small hook: a new
    `SnapshotCommitHooks.unlocked_released_refs: frozenset[str]` (default
    empty) that `owner_transition_slots` subtracts from `released` only.
    Unit tests show the default is unchanged and that references outside
    the set (including other entries') are still locked. A late completion
    is rejected by the existing post-dispatch intent revalidation
    (`operation_invalidated_after_dispatch`, research R4 In-flight writes).
- Tests: new `tests/unit/test_registry_lock_link_rules.py` (accept and reject
  matrix per kind, other-entry isolation, a re-key that changes any other
  field rejected, `clear_confirmed` never produced, a switch or heal that
  releases E's observed alias while another entry keeps an unchanged
  observed owner with the same code and slot number on a different lock,
  an add-lock from a lockless entry that still has owners and fences) and
  `tests/integration/test_lock_link_transition.py`. The integration test
  covers:
  - a switch with fenced, unfenced and forced-release owners and pending
    clears, plus a switch while a dispatch to A is stalled. That dispatch
    then completes, and E must have no tracking for A and the switch must
    not be blocked.
  - a confirm of v1-activated owners (`allocator/activation._activate_legacy_v1`)
    with observed aliases and a forced-release hold: they carry K afterwards,
    an owner under an earlier lock's slug is released, and
    `keymaster_operations.async_refence_observed_legacy_owners` re-fences an
    owner observed on K's slot
  - a heal of name-keyed VERIFIED records
  - a failed commit that leaves pending adoption untouched,
    development-build independent-proof history surviving a switch, and
    interruption replay

### Phase 3: Lock tracking key

This phase changes the key's value for linked entries and makes everything
that depends on it consistent in one commit.

- `keymaster_runtime.py`: `lock_tracking_key(config)` returns K for VERIFIED
  (data-model). Make `keymaster_runtime_enabled` mode-aware: VERIFIED has a
  lock when it has a Keymaster ID (no copy needed), EXPLICIT_LOCKLESS has
  none, and LEGACY_UNRESOLVED keeps today's copy test.
- `allocator/recovery.py`: `entry_has_lock` uses `lock_tracking_key`;
  `configured_lockname` becomes `configured_lock_key` for `is_observed` and
  `needs_readoption`, because `ObservedLock.lockname` now holds K.
  `__init__._entry_has_lock` gets the same mode-aware test. This also keeps a
  lockless entry with a leftover copy out of the recovery adoption gate.
  Update `tests/unit/test_lock_entry_sentinel.py`, which imports
  `configured_lockname`.
- `allocator/registry_mutation.observation_preflight`: also reject
  (`observation_not_current`) a VERIFIED observation whose `lockname` is not
  its `keymaster_entry_id`.
- `allocator/entry_info.describe_slot` and `describe_owner`: when the lock
  key is a Keymaster entry ID, show that entry's title (the key itself if it
  was removed). `conflict_notices` and adoption reports use them unchanged.
- `keymaster_version_issue.py`: stop raising `keymaster_selector_repair`. Keep
  its prefix in the stale-issue cleanup map with an empty set so existing
  issues are deleted (FR-015). It is retired here, not in Phase 1, because
  until `keymaster_runtime_enabled` stops needing the copy, a VERIFIED entry
  with a missing copy would otherwise lose its runtime with no Repair.
- The flow's existing LEGACY_UNRESOLVED to VERIFIED commit in
  `association.apply_association_selection` goes through
  `async_commit_lock_link_transition` with `kind="confirm"`, so no commit can
  leave a VERIFIED entry with name-keyed records. Phase 4a replaces the
  caller. The flow's other existing commits (rebind with a retained hold,
  adding a lock) are also replaced in Phase 4a; until then the heal releases
  any owners they leave under another key.
- `lock_link.py` step 3 (heal, FR-015a): for a VERIFIED(K) entry with a
  lock-bound owner in the allocator's ledger whose `lockname` is not K,
  commit `kind="heal"` and project it. If the store is not ready, the
  reconcile returns `heal_pending=True` for a VERIFIED entry (the coordinator
  does not exist yet at setup). `async_setup_entry` copies it to
  `coordinator.lock_link_heal_pending` right after
  `_async_prepare_coordinator`, which withholds codes, and the refresh
  retries until the heal commits or proves unnecessary.
- Tests: update fixtures and assertions that expect name-keyed owners,
  aliases, holds or observations for verified entries (for example
  `tests/integration/test_verified_slot_lifecycle.py`,
  `test_verified_consumer_dispatch.py`,
  `test_verified_exclusion_safety.py`). New cases: a Keymaster rename leaves
  every ledger record, fence and reference unchanged (SC-007); a lockless
  entry with a copy is not in `gate_entries`; `describe_slot` labels an ID
  key with the Keymaster title; a development-build envelope with name-keyed
  VERIFIED records heals on load and re-adopts the codes still on the lock
  (SC-004); an unlinked upgraded entry's parked owners keep their codes
  reserved (FR-008a); a bare-slot `force_reissue` on a linked entry is
  consumed and its ghost removed. Update the `selector_repair` assertions in
  `tests/integration/test_verified_slot_lifecycle.py` and
  `tests/integration/test_lockless_end_to_end.py` to expect deletion.

### Phase 4: Single lock field (create, Options) without attestation

Two commits, each green with its own test updates:

- **4a** covers the shared form (create and Options use `_day_lock_fields`),
  the flow and transaction rewrite, the create-flow pending link with the
  reconcile step-2 hook, the `config_flow.py` and `repairs.py` call sites of
  the replaced `apply_association_selection`, and the switch notice. These
  must change together.
- **4b** removes the conversion helpers that no longer have callers.

- `const.py`: remove `CONF_ASSOCIATION_ATTEST_SAME_LOCK` and
  `ASSOCIATION_CHOICE_NO_CHANGE`, with the `repairs.py` uses of the former
  (import, `_FORM_FIELDS`, payload, schema) in the same commit. Add
  `ASSOCIATION_CHOICE_DECIDE_LATER = "decide_later"`.
  `CONF_ASSOCIATION_ENTRY_CHOICE` stays as the form-only field key.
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
  - **confirm** (pre-select or a same-slug candidate):
    `async_commit_lock_link_transition` with `kind="confirm"` (re-key and
    automatic attestation, research R3)
  - **add-lock** from lockless: `kind="add_lock"`, with no references
  - **switch**: `kind="switch"`, then the notice
  - a disabled target is rejected with `keymaster_entry_disabled`
  - a store that is not ready is rejected with `association_unavailable`
  - `decide_later` while unlinked is a no-op
  The replay chain passed to the commit is scoped to this entry (research
  R8a). For a lock target, the copy is set to the target's `data["lockname"]`.
  For lockless, the committed tuple has `legacy_lock_selection_present=False`,
  so `merge_into_config` drops the copy. Phase 3 made the recovery gate
  mode-aware, so a retained copy would be harmless anyway. Test: registry
  recovery after a lock-to-lockless switch is not blocked by E.
- `association_flow_models.py`: drop `attest_same_lock`.
- `config_flow.py`: `async_step_user` stores `CONF_PENDING_KEYMASTER_ENTRY_ID`
  and the lock-name copy for a lock choice, and nothing for calendar-only
  (research R7). The reconcile hook (Phase 1, step 2) commits
  LEGACY_UNRESOLVED to VERIFIED with `kind="link"` once the store is ready,
  then removes the pending key (FR-009). It commits even if K was removed or
  disabled after creation; the entry then withholds codes like any entry whose
  lock is removed or disabled (FR-017). Options always routes the lock field
  through `apply_lock_choice`. Unrelated fields save when the lock is
  unchanged or `decide_later`.
- `config_update.py`: `preserve_committed_association_tuple` always takes
  `CONF_LOCK_ENTRY` and the pending key from entry data, never from options.
- 4a: delete the whole `CONF_LOCK_ENTRY` normalization block from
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
  - 4a also removes every other `lock_entry_convert` use: the
    `CONF_LOCK_ENTRY` conversion in `schemas._normalize_defaults`, the
    title round-trip in `schemas._legacy_preselect` (rewritten to the R6
    slug match), and the calls in `association.py`.
- 4b: `lock_entry_convert` and `available_lock_managers`
  (`config_flow_helpers/schemas.py`) now have no callers. They are deleted
  together with their `_lock_entry_convert` and `_available_lock_managers`
  re-exports in `config_flow.py`.
- Stale pending key (4a): any committed lock choice removes
  `CONF_PENDING_KEYMASTER_ENTRY_ID` in the same projection. Reconcile step 2
  drops the key without committing when the tuple is no longer LEGACY gen 0.
  While the key is pending, Options shows the pending K as the default and
  does not offer `decide_later`. Tested in `test_lock_choice.py`.
- `keymaster_version_issue.py` (4a): `_collect_entry_issues` does not raise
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
  entry title and ID, the derived name, the lock key, whether the runtime
  name is current and whether a heal is pending (FR-019).
- `coordinator_helpers/exclusion_targets.py` (`_resolve_lock`) and
  `reissue_targets.py` (`resolve_slot_target`):
  refuse with `ambiguous_lock` when the coordinators matching a lock name
  link to different Keymaster entry IDs (spec edge case).
- Tests: new `tests/unit/test_repairs.py` for both issue kinds; update the
  Fix-flow cases and the removed-entry issue fixability assertions in
  `tests/integration/test_verified_slot_lifecycle.py`
  (`tests/integration/test_refresh_cycle.py` needs no change);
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
  (SC-006). No such parity test exists today. `main` already lacks
  `config.step.user.data.code_buffer_after` and `code_buffer_before` in
  `en.json` and `fr.json`, and four `date_only` keys in `fr.json`; add them
  in a separate `Fix(i18n)` commit before the parity test lands.

Keys can be removed in this last phase because Home Assistant ignores unused
translation keys. Labels for new keys can also land here, since forms fall
back to the field key and the inline option labels until then.

## Complexity Tracking

| Addition | Why needed | Simpler alternative rejected because |
|---|---|---|
| `lock_link_transition.py` and the validator rule | FR-011 and FR-013 need owners, fences and the tuple to change in one protected commit. The current validator forbids owner loss without an `owner_released` fence, and unfenced legacy owners have none. | Releasing through the existing release guard would wait on lock A (FR-011 forbids waiting). Two commits would break FR-013 atomicity. |
| Lock tracking key (Keymaster entry ID in the existing lock fields) | FR-004 and FR-005: records must survive a rename unchanged | The first draft's rename re-key (new fences, provenance checks, hold re-keying, `association_rekeyed`) was larger and is deleted (maintainer decision, research R0). A v3 format with a new field needs parser and migration changes for no benefit. |
| Confirm re-key and heal in the transition | FR-008 keeps v4.0.3 records on the confirmed lock; FR-015a heals development-build data | Releasing v4.0.3 records at confirm would drop pending clears (SC-002). Re-keying development-build records would need the deleted provenance checks; testers reinstall if the heal is not enough. |
| Load-time reconcile | FR-009 deferred link, FR-013 replay on next load, FR-015a heal | A config version migration cannot reach the protected store or the Keymaster entries (research R1) |

Net code is expected to shrink. The attestation, independent-proof, conflict
and hold-creation paths, the selector Repair, the second selector, the title
and lockname conversion and their tests are removed.
