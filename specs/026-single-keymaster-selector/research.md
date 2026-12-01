<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Single Keymaster Lock Selector

All findings were checked against `main` at 21f03b7 and re-checked at
01f5c19 for the 2026-11-30 amendment (maintainer decisions, recorded in
R0). Symbols are cited by module.

## R0: Maintainer decisions (2026-11-30)

These close the open questions of the merged plan (PR #982).

1. **Stable tracking key** (was Q1): per-lock door-code records are keyed by
   the Keymaster config-entry ID, not the lock-name slug. The rename re-key
   path is removed (R1, R5). v1 data, and development-build v2 data keyed by
   lock name, are migrated as described in R5. The unreleased v2 format
   changes in place; there is no v3.
2. **Slug pre-selection**: confirmed as designed in R6. It is a default
   only; the operator still submits.
3. **Removed-entry Repair is fixable**: confirmed as designed in R8.

## R1: Key tracking by Keymaster entry ID; derive the name at load

**Decision**: Keep `RentalControlFlowHandler.VERSION = 11` and leave
`migrations.py` as it is.

- **Lock tracking key**: for an entry in VERIFIED mode with Keymaster entry K,
  every allocator field that holds a lock name today stores K instead. That
  covers `AllocationOwner.lockname`, the lock segment of observed-alias and
  forced-release identity keys (`issuance.observed_alias_key`,
  `reissue_holds.forced_release_hold_key`), `registry.physical_slot`, the
  references (`association_references.ledger_owner_reference`),
  `CycleObservation.lockname`, `ObservedLock.lockname`,
  `ForcedReissueDirective.lockname` and `AdoptionRequest.lockname`. Field
  names and the persisted v2 shape are unchanged, so no parser, payload or
  schema change is needed. Home Assistant config-entry IDs contain no `:`,
  so the five-part identity keys still split correctly.
- A new helper, `keymaster_runtime.lock_tracking_key(config)`, returns K for
  VERIFIED, `None` for EXPLICIT_LOCKLESS, and the copy's slug for
  LEGACY_UNRESOLVED (whose cycles never run, R5). The coordinator stores it at
  setup as `coordinator.lock_key`. Every allocator-facing call that passes
  `coordinator.lockname` today passes `coordinator.lock_key` instead.
- **Runtime lock name**: a new helper, `keymaster_runtime.derived_lock_name`,
  reads the linked Keymaster entry's `data["lockname"]`. Setup uses it for
  `coordinator.lockname`, which stays the name used for entity IDs
  (`coordinator_setup_shell`), child-lock discovery, event matching and
  `compute_desired_plan`. It is never used to key records.
- **The copy**: `CONF_LOCK_ENTRY` remains in config data as part of
  `AssociationTuple` (`legacy_lock_selection_raw`). For VERIFIED and
  EXPLICIT_LOCKLESS entries it is informational. A link transaction writes the
  target's lock name at commit, and nothing refreshes it afterwards. A stale,
  blank or missing copy therefore needs no commit (FR-015). For
  LEGACY_UNRESOLVED entries it still names the legacy lock that pre-selection
  (R6) and parked records (R5) use.
- Readers of the copy that decide whether an entry has a lock become
  mode-aware through the new helper: `keymaster_runtime_enabled`,
  `allocator/recovery.entry_has_lock`, `configured_lockname` (renamed
  `configured_lock_key`, used by `is_observed` and `needs_readoption`) and
  `__init__._entry_has_lock`.
- **Rename**: a Keymaster lock-name rename changes no record. The existing
  `SIGNAL_CONFIG_ENTRY_CHANGED` subscription
  (`keymaster_version_issue.KeymasterVersionIssueTracker._handle_config_entry_change`)
  schedules an RC reload when a linked, loaded entry's `coordinator.lockname`
  differs from the newly derived name. Until the reload,
  `coordinator_code_publication_allowed` withholds codes whenever
  `coordinator.lockname` differs from `derived_lock_name`, because entity
  lookups would use the old name (FR-005).

**Rationale**

- K never changes for a link, so references, fences, holds and aliases stay
  valid across any rename. That removes the rename re-key path from the
  first draft, along with its provenance checks, forced-release hold re-keying,
  re-created fences and the `association_rekeyed` kind. Only a reload
  remains, to derive the new name.
- Cross-entry grouping already uses K for verified links
  (`registry.associated_physical_slot`), so the key matches the existing
  identity rule.
- The copy is part of `AssociationTuple`, and the store and config
  comparisons check the whole tuple (`protected_associations.association_for_entry(...)
  == association` in `keymaster_runtime`, `_selected_loaded_keymaster_entry`
  in `keymaster_version_issue`, and `replay_association_chain`). Leaving the
  copy as written at commit keeps that equality without any new commit.
- A config-entry migration runs before the protected store and the Keymaster
  entries are available, so it cannot derive or migrate anything. FR-014
  forbids linking from a name match during migration anyway.

**Alternatives rejected**

- Keeping the name as tracking key and re-keying on rename (first draft):
  the largest piece of new code in the feature, with its own provenance and
  validator rules (former Q1).
- A v3 registry format with a separate lock-key field: the v2 format has not
  shipped, its lock field already holds an opaque string, and a new field
  would need a parser, payload and migration change for no benefit.
- Bumping to config VERSION 12 to drop the copy: every reader would need a
  rewrite, and the tuple comparisons would change.

## R2: One form field, form-only key

**Decision**: The single field uses the existing form-only key
`CONF_ASSOCIATION_ENTRY_CHOICE` (`association_keymaster_entry_choice`). Its
values are a Keymaster entry ID, `explicit_lockless` or `decide_later`.
`CONF_LOCK_ENTRY` leaves every form and `preserve_committed_association_tuple`
copies it only from entry data. Choices come from
`association_choices.keymaster_entry_select_options`, which already adds a
six-character ID suffix to case-insensitive title collisions (FR-002).

**Rationale**: `CONF_LOCK_ENTRY` is the stored copy. Using it as the form key
would let Options overwrite the tracking key with an entry ID. The choice key
is already stripped from saved options.

## R3: Linking without attestation: automatic audit attestation

**Decision**: Remove the checkbox, the `attest_same_lock` intent field and
the `attestation_required`, `attestation_unused`, `association_conflict` and
`invalid_candidate` errors. When an upgraded entry confirms the pre-selected
lock, or any candidate whose lock-name slug equals the legacy slug, the flow
builds the existing LEGACY_UNRESOLVED to VERIFIED `AssociationChange` through
the lock-link transition (R4). In the same snapshot, E's records under the
legacy slug are re-keyed to K (R5). The change's `affected_references` and
one automatic `AssociationAttestation` cover exactly the references
`association_references_for_snapshot` returns for E from the target
snapshot, that is after the re-key.

**Rationale**

- `registry_association_transitions._legacy_reference_evidence_is_valid`
  requires full attestation or independent proof for LEGACY to VERIFIED with
  references. It computes the expected references from the prior snapshot
  today. Because the references embed the lock key, it changes to compute
  them from the target snapshot. The result is identical whenever E's
  ledger does not change in the transaction, so existing
  development-build history still validates.
- `keymaster_operations.async_refence_observed_legacy_owners` needs attested
  references to give unfenced v4.0.3 owners their allocation fences. Without
  that, legacy codes could never be released later.
- The spec allows a non-visible audit record (Assumptions). Generating it
  keeps the validator and the re-fence path unchanged.
- `keymaster_operations._refence_evidence` matches each owner's current
  reference against `legacy_reference_ids`. Computing the attestation from
  the re-keyed snapshot makes that match succeed. The re-keyed references
  have no fence history, so `_original_entry_authorizes_refence` sees
  `ABSENT` evidence and accepts the attested reference.
- Stale v4.0.3 owners under an earlier lock's slug are released by the
  same transition (R4), so they are not in the target snapshot and are never
  attributed to K. Re-fencing still acts only on owners observed on K's slot
  (`async_refence_observed_legacy_owners`).

**Removed**: the independent-original proof path (`_independent_original_entry`,
`AssociationChange.independent_original_*` usage by the flow) and rebind-hold
creation. The record parsers stay, so development-build envelopes still
load.

## R4: Switch = release this entry's tracking in one protected commit

**Decision**: Every lock-link change uses one transition,
`allocator/lock_link_transition.async_commit_lock_link_transition`, built on
`registry_snapshot.async_commit_registry_snapshot` and
`SnapshotCommitHooks`. It serves the confirm (R3), every switch, adding a
lock, the new-entry deferred link (R7) and the development-build self-heal
(R5). Its invariant: after the commit, every lock-bound owner of E carries
the target lock key, or E has none.

A switch is any of these:

- VERIFIED(A) to VERIFIED(B) with A ≠ B
- VERIFIED(A) to EXPLICIT_LOCKLESS
- LEGACY_UNRESOLVED with a legacy lock name to any choice not covered by R3

For a switch, in the same snapshot:

- remove every lock-bound owner of E (including observed aliases and
  forced-release holds) and E's pending-adoption state
- remove E's slot exclusions. The snapshot commit only accepts an
  `exclusions` value equal to the live provider's output
  (`registry_snapshot._validated_exclusion_generation`). The transition
  therefore wraps the provider to filter out E. The same `async_update_entry`
  that projects the tuple drops E's `CONF_EXCLUDED_SLOTS`. Replay drops them
  whenever the replayed change is a switch by the tuple-only test above.

  During an interrupted projection, codes are withheld because the store
  and config tuples differ. A stray commit by another entry may re-copy E's
  stale exclusions into the snapshot. That is harmless: snapshot exclusions
  are only shape-checked (`registry_validation`), and E's next projection
  drops them.
- tombstone each of E's fences, both `allocation` and `pending_clear`, with
  the new resolution kind `association_released`
- append the association transaction with empty `affected_references` and
  no holds

Lockless owners (`lockname is None`) are kept. Lock A is never contacted.

The other changes keep exclusions and show no notice:

- **Confirm** (R3): E's owners under the legacy slug are re-keyed to K
  (R5); E's other lock-bound owners are released.
- **Adding a lock** (EXPLICIT_LOCKLESS, or LEGACY_UNRESOLVED without a legacy
  lock name, to VERIFIED(K)): any leftover lock-bound owners and fences are
  released, as in a switch, without contacting the old lock. A
  development-build EXPLICIT_LOCKLESS entry can keep them from an earlier
  VERIFIED-to-lockless change.
- **New-entry deferred link** (R7): E has no owners, so the ledger is
  unchanged.
- **Self-heal** (VERIFIED(K) to VERIFIED(K), R5): all of E's lock-bound
  owners and fences are released, as in a switch.

Confirm and link fail closed with `association_unavailable` if E has any
fence. Fences come only from verified operation intents, so a
LEGACY_UNRESOLVED or new entry has none, except in damaged data. Their
released owners are therefore unfenced and get no tombstone.

**Validator**: new `allocator/registry_lock_link_rules.py`, consulted only by
`_validate_ledger_transition`. That is where `_owner_release_is_proven` fails
today for unfenced owners. The rule applies only to the RC entry E whose
association change is newly appended in this transaction. Other entries'
owners and fences must be unchanged. For E it accepts:

- the loss of lock-bound owners and fences, when afterwards every
  lock-bound owner of E carries the change's target key (none for a lockless
  target) and every removed fence is tombstoned `association_released`
- for LEGACY_UNRESOLVED to VERIFIED(K) only, owners rewritten from the legacy
  slug to K with every other field equal (identity keys differ only in the
  lock segment). These skip the replacement-fence check and
  `same_slot_alias_transfer_is_safe`. The transaction must create no fence
  for E, and E must have had none.

A VERIFIED(K) to VERIFIED(K) change is a heal: it must leave E with no
lock-bound owner or fence, and E must have had an owner not keyed by K.

`_validate_fence_transition` needs no hook. It already accepts a fence
removal whose tombstone carries a known resolution kind, so adding
`association_released` to `_RESOLUTION_KINDS` is enough.

`association_released` is not `clear_confirmed`. Evidence from B therefore
never confirms a clear on A.

**Original-entry evidence**: `association_references._original_proven_references`
reads every tombstone, whatever its resolution kind. It feeds
`original_keymaster_entry_for_references`, which the validator still uses
for retained independent-proof history (`registry_association_transitions`)
and which runtime re-fencing relies on. The new tombstones stay compatible
because, like the existing `owner_released` ones:

- they copy the tombstoned fence's `original_km_entry_id`, `owner_ref` and
  source-fence fields verbatim
- so `_original_proven_references` derives exactly the reference-to-original
  mapping the fence already proved
- no new mapping is created, so retained proofs cannot become ambiguous or
  point at the wrong lock

After a switch, E is never LEGACY_UNRESOLVED again, so the new tombstones
never feed a new independent-proof validation. No `association_references`
code change is needed.

Regression tests load a development-build envelope that has an
independent-proof transaction in its history, run a switch and a confirm,
and check that history validation and `original_keymaster_entry_for_references`
results are unchanged.

**Transaction construction**: the snapshot commit allocates the transaction
ID and generation inside staging (`registry_snapshot.py`). An
`AssociationTransaction` requires every new tuple to carry its own ID.

- The transition therefore takes `(rc_entry_id, old_tuple, target_mode,
  target_km_id, target_copy, kind)`.
- It builds the `AssociationTransaction` inside `safety_transition` from the
  `transaction_id` and `generation` the hook receives, with the predecessor
  set to the loaded snapshot's transaction ID.
- The caller already holds `allocator._mutation_lock`, as
  `association.apply_association_selection` does today, so the commit is
  called with `operation_lock_held=True`.

**In-flight writes to A**: a switch does not take A's slot transition locks.

- `owner_transition_slots` covers only allocation-fenced owners, and a
  stalled service dispatch can hold a slot lock with no time bound (only the
  confirmation wait has a timeout). Waiting, or failing busy, would let a
  dead lock A block the switch, which FR-011 forbids.
- `lock_link_transition` therefore passes the owner-transition lock step an
  empty set for E's references released by a switch, through a new
  `SnapshotCommitHooks.unlocked_released_refs` field that
  `owner_transition_slots` subtracts from its released set (plan Phase 2). It applies to all of
  them: unfenced owners, pending-clear-only fences and allocation fences.
- Safety comes from the existing intent revalidation instead.
  `VerifiedOperationIntent.async_call` re-checks
  `async_is_current()` after dispatch. `_intent_is_current` compares the
  association tuple, the store snapshot and the owner fence, and the switch
  changes all three. So any operation for E on A that finishes after the
  switch raises `operation_invalidated_after_dispatch` and records nothing.
- Implementation must confirm that every post-dispatch registry write for a
  verified operation runs only after that re-check, inside the same
  commit. Tests:
  - a dispatch on A that stalls across the switch, then completes
  - a dispatch that completes just before the switch commit
  In both cases E must have no tracking for A afterwards, and the switch is
  never blocked.
- The self-heal passes its released references the same way; codes are
  withheld while it is pending, so no intent of E is in flight. An add-lock
  passes its released fenced references the same way. Confirm and link
  release only unfenced owners, which `owner_transition_slots` never
  locks.

**Rationale**: The current rules allow owner loss only through an
`owner_released` tombstone of an existing allocation fence
(`registry_safety_transitions._owner_release_is_proven`). v4.0.3 owners, and
owners allocated but never written, have no fence, so the existing release
path cannot drop them without contacting lock A. The `allocator_lifecycle
._mark_entry_removed_unlocked` release guard waits for physical proof, which
FR-011 forbids.

**Notice**: the transition reports whether E had any lock-bound owner or fence
before the commit. If it did, the flow creates one persistent notification,
`rental_control_previous_lock_<entry_id>`, saying codes on the previous lock
were not removed (FR-012). This is the existing pattern in
`allocator/conflict_notices.py`.

**Runtime**: the coordinator records the association tuple it was set up
with (`lock_link_at_setup`).

- `coordinator_code_publication_allowed` withholds codes whenever the current
  config tuple differs from that tuple. This closes the window between the
  commit and the reload, during which `coordinator.lockname` still names A.
- `update_listener` checks this before its `if not config_entry.options`
  early return. Repair Fix flows update only `data`. On a mismatch it drops
  the slot cache (cache-only, see
  `coordinator_store_shell._async_load_slot_store_impl`) and schedules
  `hass.config_entries.async_schedule_reload`. The reload rebuilds the
  coordinator, event overrides and listeners for B.
- A save made while the entry is not loaded just commits. The next setup
  uses the new tuple, as the spec's edge case requires.

## R5: Migrating name-keyed records

The stable key (R1) needs no rename handling. What remains is moving records
written under a lock name to K.

**v1 data (v4.0.3)**: `allocator/activation._activate_legacy_v1` carries v1
ledger owners into v2 unchanged, keyed by slug. v1 has no fences,
attestations or tombstones. Every upgraded entry is LEGACY_UNRESOLVED, so its
owners stay **parked** under the legacy slug (FR-008a):

- they keep their codes reserved, because the allocator checks codes against
  every owner
- they are never matched by a cycle, because
  `coordinator_allocation_shell._run_reconciliation` returns early for
  `protected_legacy_unresolved` entries
- nothing releases them while the entry stays unlinked

The lock-link transition then resolves them once: the confirm re-keys E's
owners under the legacy slug to K, and every other choice releases them
(R4). The re-key rewrites `lockname` and the lock segment of alias and hold
identity keys, keeps every other field, and creates no fence. The
re-fence path then works unchanged (R3).

Owners under an earlier lock's slug (v4.0.3 kept them after a lock change
through Options, see `coordinator_config_shell` and `release_guard`) are
released at confirm or when a lock is added, not attributed to K.

**Development-build v2 data**: the development builds keyed VERIFIED entries'
records by slug. Those entries break the R4 invariant. The changed v2 format
is used in place, and these entries self-heal:

- The reconcile detects the state from the allocator's ledger (a
  lock-bound owner of E not keyed by K). Until the heal commits, the
  coordinator's `lock_link_heal_pending` flag makes
  `coordinator_code_publication_allowed` withhold codes.
- The load-time reconcile (`coordinator_helpers/lock_link.py`) runs the
  lock-link transition from VERIFIED(K) to VERIFIED(K) (generation + 1). It
  releases all of E's lock-bound owners and tombstones E's fences as
  `association_released`, without contacting the lock and without a notice
  (FR-015a). Exclusions are kept. Normal adoption then reads the slots again
  under K, re-adopting any code still present.
- A failed self-heal (store not ready) is retried on the coordinator refresh
  path (R7), with codes withheld until then.

Re-keying instead of releasing would need the rename re-key's provenance
checks, which this amendment deletes. Testers with a setup that does not
self-heal reinstall, as the maintainer accepted. Development-build entries
that are LEGACY_UNRESOLVED or EXPLICIT_LOCKLESS need nothing: their records
follow the v1 path or are lockless.

**Rationale**: the registry stays one format, with no reader of two keys
for the same entry. Parking v1 records until the operator decides means the
upgrade itself writes nothing, as FR-014 requires.

## R6: Pre-selection and candidate matching

**Decision**: `legacy_keymaster_entry_id` compares `slugify(km.data["lockname"])`
with `helpers.configured_lock_slug(legacy)`. Disabled entries count toward
ambiguity, and the single match must be enabled (FR-007, unchanged).

**Rationale**: v4.0.3 runtime addressed entities by the slug, so the slug is
the existing normalization. The form helper currently uses exact string
equality, which can miss a match the runtime would accept. The same slug
test decides confirm (R3) or switch (R4) for multi-candidate cases (FR-008).

## R7: New entries link on first load

**Decision**: `async_step_user` cannot commit a protected transaction because
the RC entry ID does not exist yet.

- For a lock it stores `CONF_PENDING_KEYMASTER_ENTRY_ID` (the Keymaster
  entry ID) and the lock-name copy.
- For calendar-only it stores nothing. An entry with no tuple and no lock
  name is already calendar-only with no Repair (`lockless_allocation_allowed`
  and the issue collector's no-lock branch), so no commit is needed.
- During setup the reconcile commits LEGACY_UNRESOLVED gen 0 to VERIFIED(K)
  with no references, projects it and removes the pending key.

While the key is present:

- `coordinator_code_publication_allowed` withholds codes through an explicit
  pending-key check. `protected_legacy_unresolved` is not enough, because it
  is conditional on `_protected_registry_required`.
- `keymaster_version_issue` does not raise the association Repair.
- The reconcile retries on every setup and on each coordinator refresh. No
  "store ready" signal exists, and the check costs one dictionary lookup
  while the key is absent.

The same refresh-time retry covers a development-build self-heal that
failed (R5). A
refresh-time commit schedules the entry reload itself. It does not rely on
`update_listener`, which `async_setup_entry` registers only after the first
refresh (plan Phase 1).

Likewise, `explicit_lockless` submitted for an upgraded entry with no lock
name is treated as unchanged. Unrelated saves therefore never need the
store.

## R8: Retire the selector Repair, adjust Repair Fix flows

**Decision**

- Delete `selector_repair_entry_ids` collection. Keep
  `_SELECTOR_ISSUE_PREFIX` in `reconcile()`'s cleanup map with an empty set,
  so issues already present are deleted on the first reconcile (FR-015).
- Replace `KeymasterAssociationRepairFlow` with one flow that renders the
  single field through the Options schema helpers. It serves
  `keymaster_association_repair_*` and the now-fixable
  `keymaster_selected_entry_removed_*`. `decide_later` closes the flow without
  changes. A removed target is shown with a status label and is never
  replaced automatically (FR-016).
- Drop the `entry_not_loaded` abort. A save for an unloaded entry commits
  through the store and takes effect on the next load (spec edge case). Only
  a store that is not ready rejects, with `association_unavailable`.
- Strings: the removed-entry issue's `description` becomes a `fix_flow`
  block. Home Assistant translation validation treats the two as mutually
  exclusive. Both fixable issues get step, error and `no_longer_needed` abort
  strings.

## R8a: Replay is scoped to the reconciling entry

**Decision**: today `replay_pending_association_transactions` returns
`CONFIG_MISSING` when any entry named in the append-only chain has since been
deleted (`config_update.py`). `async_remove_entry` never prunes
`pending_config`. As soon as one RC entry is deleted, every later lock change
and the FR-013 load-time replay would therefore fail with
`association_replay_required`.

The reconcile and `apply_lock_choice` pass only the changes for the entry
being reconciled or edited. The generation-order check still runs over the
whole chain. This is a minimal fix that keeps the existing replay semantics.

## R9: Disabled, removed and not-loaded targets

**Decision**

- Submitting a newly chosen disabled entry gives `keymaster_entry_disabled`.
- Re-submitting the current target unchanged is always accepted (FR-006a).
- Enabled but not-loaded entries are selectable. FR-017 gating stays in
  `keymaster_runtime` (`_selected_keymaster_entry_removed`, lifecycle
  readiness) and does not change.

## R10: Service selector ambiguity

**Decision**: `exclusion_targets._resolve_lock` and
`reissue_targets.resolve_slot_target` refuse with `ambiguous_lock` when the
coordinators matched by lock name link to different Keymaster entry IDs.
Keypad events on verified routes are already attributed by identity
(`keymaster_topology.association_requires_verified_routing`, used in
`listeners.py`). Door-code records are keyed by Keymaster entry ID (R1).
The resolvers map the matched coordinator to its `lock_key` before calling
the allocator.

## R11: Tests to delete or rewrite

| File | Action |
|---|---|
| `tests/integration/test_association_attestation.py` | Delete; replaced by `test_lock_choice.py` |
| `tests/integration/test_association_transactions.py` | Remove the attest, conflict, independent-proof and hold-creation cases; keep the parse and replay cases |
| `tests/unit/test_config_flow.py`, `test_config_flow_schemas.py`, `test_config_flow_validation.py` | Rewrite the lock and association field cases |
| `tests/integration/test_verified_slot_lifecycle.py` | Update the selector-repair, Fix-flow, removed-entry fixability and choice-constant assertions (`test_refresh_cycle.py` needs no change) |
| `tests/integration/test_lockless_end_to_end.py` | Update the selector-repair assertion (Phase 3) and the choice-constant and attest fixtures (Phase 4a) |
| `tests/unit/test_init.py` | Set the coordinator's setup-time tuple in the `update_listener` tests (Phase 1) |
| `tests/integration/test_registry_activation.py`, `test_verified_association_migration.py`, `test_verified_exclusion_safety.py` | Drop the attest form inputs |
| `tests/unit/test_association_models.py` | Keep the model parse tests; drop flow-only proof cases |
| Verified fixtures and assertions that expect name-keyed owners, aliases, holds or observations (`test_verified_slot_lifecycle.py`, `test_verified_consumer_dispatch.py`, `test_verified_exclusion_safety.py` and similar) | Expect the Keymaster entry ID as the lock key (plan Phase 3) |
| Registry tests that mention attestations (`test_registry_*`, `test_protected_associations.py`, `test_registry_envelope.py`) | Unchanged; the record formats remain |
