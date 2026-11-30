<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Single Keymaster Lock Selector

All findings were checked against `main` at 21f03b7. Symbols are cited by
module.

## R1: Derive the lock name at load time; no config version bump

**Decision**: Keep `RentalControlFlowHandler.VERSION = 11` and leave
`migrations.py` as it is. The lock-name copy in `CONF_LOCK_ENTRY` stays in
config data. It becomes an internal tracking key. Three things refresh it:

- every committed link transaction, which sets
  `AssociationTuple.legacy_lock_selection_raw` to the target Keymaster entry's
  `data["lockname"]`
- the load-time reconcile (`coordinator_helpers/lock_link.py`)
- the rename re-key (R5)

`keymaster_runtime.derived_lock_name` reads the linked entry. While the copy
is stale, `coordinator_code_publication_allowed` withholds door-code
operations.

**Rationale**

- The copy is part of `AssociationTuple`. The store and config comparisons
  check the whole tuple (`protected_associations.association_for_entry(...) ==
  association` in `keymaster_runtime`, `_selected_loaded_keymaster_entry`
  in `keymaster_version_issue`, and `replay_association_chain`). Rewriting
  `CONF_LOCK_ENTRY` outside a registry transaction would break that equality
  and fail closed. So the copy can change only through a transaction.
- A config-entry migration runs before the protected store and the Keymaster
  entries are available, so it cannot derive or re-key anything. FR-014 forbids
  linking from a name match during migration anyway.
- Ownership rows, observed-alias keys, forced-release keys and fence refs all
  embed the lock name (`allocator/registry.py physical_slot`,
  `issuance.observed_alias_key`, `reissue_holds.forced_release_hold_key`,
  `association_references.ledger_owner_reference`). Keeping one tracking key
  that always equals the derived name lets every existing reader of
  `CONF_LOCK_ENTRY` stay unchanged. Those readers are `coordinator_setup_shell`,
  `coordinator_config_shell`, `allocator/recovery.py`, `__init__._entry_has_lock`
  and `keymaster_runtime`.

**Alternatives rejected**

- Bumping to VERSION 12 to drop the copy. That needs every reader rewritten
  and still needs a store-side re-key.
- Re-deriving the name independently at each reader. That risks two names
  for one entry inside a cycle.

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
builds the existing LEGACY_UNRESOLVED to VERIFIED `AssociationChange`. Its
`affected_references` come from `association_references_for_entry`. It
attaches one automatic `AssociationAttestation` covering exactly those
references.

**Rationale**

- `registry_association_transitions._legacy_reference_evidence_is_valid`
  requires full attestation or independent proof for LEGACY to VERIFIED with
  references.
- `keymaster_operations.async_refence_observed_legacy_owners` needs attested
  references to give unfenced v4.0.3 owners their allocation fences. Without
  that, legacy codes could never be released later.
- The spec allows a non-visible audit record (Assumptions). Generating it
  keeps the validator and the re-fence path unchanged.
- Like the 025 attestation, it covers every reference
  `association_references_for_snapshot` returns, because the validator
  requires full coverage. That set can include stale v4.0.3 owners under an
  earlier lock's slug. They are still never attributed to K without
  physical evidence: re-fencing only acts on owners observed on K's slot
  (`async_refence_observed_legacy_owners`).

**Removed**: the independent-original proof path (`_independent_original_entry`,
`AssociationChange.independent_original_*` usage by the flow) and rebind-hold
creation. The record parsers stay, so development-build envelopes still
load.

## R4: Switch = release this entry's tracking in one protected commit

**Decision**: A switch is any of these:

- VERIFIED(A) to VERIFIED(B) with A ≠ B
- VERIFIED(A) to EXPLICIT_LOCKLESS
- LEGACY_UNRESOLVED with a legacy lock name to any choice not covered by R3

It commits through `allocator/lock_link_transition.async_commit_lock_link_transition`,
built on `registry_snapshot.async_commit_registry_snapshot` and
`SnapshotCommitHooks`. In the same snapshot:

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

**Validator**: new `allocator/registry_lock_link_rules.py`, consulted only by
`_validate_ledger_transition`. That is where `_owner_release_is_proven` fails
today for unfenced owners. The rule allows the loss only for the RC entry
whose newly appended change moves away from its prior lock, and only when E
is left with no lock-bound owner or fence. Other entries' owners and fences
must be unchanged.

`_validate_fence_transition` needs no hook. It already accepts a fence
removal whose tombstone carries a known resolution kind, so adding the two
kinds to `_RESOLUTION_KINDS` is enough.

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

Re-created re-key fences carry K, the entry's verified lock, and new
references that no historical proof names. After a switch, E is never
LEGACY_UNRESOLVED again, so the new tombstones never feed a new
independent-proof validation. No `association_references` code change is
needed.

Regression tests load a development-build envelope that has an
independent-proof transaction in its history, run a switch and a re-key,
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
- A re-key still takes K's slot locks normally. K is live, and a busy result
  only defers the re-key to the next refresh, with codes withheld until
  then.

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

## R5: Keymaster lock-name rename: scoped re-key

**Decision**: On setup, and on a Keymaster config-entry change (the existing
`SIGNAL_CONFIG_ENTRY_CHANGED` subscription in
`keymaster_version_issue.KeymasterVersionIssueTracker`), the reconcile looks
at each VERIFIED entry whose copy slug differs from the derived slug. It runs
a re-key transition, VERIFIED(K) to VERIFIED(K) with the new copy, that
rewrites only E's authorized lock-bound owners (Provenance below):

- the `lockname`
- the lock-name segment of observed-alias and forced-release identity keys

It re-creates those owners' fences with recomputed refs and tombstones the
old ones as `association_rekeyed`. Other fences of E are untouched. Pending clears and ownership are preserved. Door-code
operations are withheld until the re-key commits. A title-only rename changes
labels only.

**Validator and re-fencing**: `_validate_ledger_transition` rejects an
owner that keeps `(entry_id, identity_key)` under a new reference unless a
new allocation fence was created in the same transaction. The reference
embeds the lock name, so every re-keyed owner whose identity key has no
lock-name segment hits this branch. Alias and hold keys contain the lock
name, so their identity changes and the validator treats them as a release
plus a new owner.

Attested but unfenced v4.0.3 owners have a second problem.
`keymaster_operations._refence_evidence` matches the owner's current
reference against the immutable `legacy_reference_ids` of attestations.
After a rename that match would never succeed, so those owners could never
be released.

The re-key therefore gives every re-keyed non-hold owner (aliases included,
conservatively) a new `allocation` fence in the same transaction. Holds are
the exception described under Provenance. That is the state re-fencing would have produced, and
it is conservative, since release still needs clear proof. This satisfies
the existing check unchanged. The lock-link rule only covers the unproven
release of the old references, and it skips the alias-transfer check for E.

**Trigger**: the reconcile re-keys only when the copy is present, the
derived name is not `None` (blank Keymaster `lockname` withholds without
committing), and the copy's slug differs from the derived slug. Even then
it re-keys only E's owners and fences recorded under the copy's slug.

**Provenance**: a new allocation fence is an authorization claim for K.
`keymaster_operations.async_refence_observed_legacy_owners` refuses it for
references held by a rebind hold (retained references) and for owners whose
original entry does not authorize K (`_original_entry_authorizes_refence`).
The re-key applies the same two checks before rewriting an owner. Owners
that already have an allocation fence for K pass. Owners that fail are not
re-keyed or fenced: they stay under the old name, like an earlier lock's
tracking, and rebind holds are unchanged. Their release still needs clear proof, as today.

Forced-release holds are the exception. A hold's identity key and reference
are new when it is created, and its allocation fence is tombstoned then, so
the two checks would never select it. A hold grants nothing; it blocks
reuse of a slot and is released through `ForcedReleaseExemption`. Every
hold of E under the old slug is therefore re-keyed, without a fence.
Leaving it would break `forced_hold_matches_slot` for the renamed lock.

v4.0.3 lock changes through Options kept the old owners
(`coordinator_config_shell`, `release_guard`), so E may also hold tracking
under an earlier lock's slug. Renaming that tracking to K would attribute
another lock's codes to K. It is left as-is, exactly as today.

A missing or blank copy means the runtime lock name was `None`, so any
owners are lockless. Only the copy is refreshed.

Shared ownership of one code and slot by several owners is valid
(`allocator/registry.py`) and is preserved. The validator rejects only a
re-key whose rewritten identity key collides with an existing owner identity
of E. It also rejects one that would give a (K, slot) conflicting
allocations with different codes.

**Reload loop guard**: `_handle_config_entry_change` fires for every
config-entry change, including RC reloads.

- The rename hook acts only when the changed entry's domain is
  `LOCK_MANAGER` and its `data["lockname"]` slug differs from a linked loaded
  RC entry's copy.
- The tracker remembers the last name it scheduled a reload for, per RC
  entry. A failed re-key (store not ready, busy slot) does not reschedule a
  reload for the same name.
- The retry happens on the coordinator refresh path instead (R7).

**Open question Q1 (maintainer)**: This is the largest piece of new code in
the feature. A simpler design would keep the tracking key fixed at link time,
use the live derived name only for event matching, service selectors and
child discovery, and never re-key on a rename. That would need FR-004 to
drop "code ownership accounting" and FR-005/FR-015 to stop requiring the
re-key. Cross-entry safety for VERIFIED links already groups by Keymaster ID
(`allocator/registry.associated_physical_slot`), so a fixed per-entry key is
safe. The plan follows the spec as merged, unless the maintainer amends it.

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

The same refresh-time retry covers a re-key that failed (R5). A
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
`listeners.py`). Ownership grouping
across entries already uses the Keymaster ID.

## R11: Tests to delete or rewrite

| File | Action |
|---|---|
| `tests/integration/test_association_attestation.py` | Delete; replaced by `test_lock_choice.py` |
| `tests/integration/test_association_transactions.py` | Remove the attest, conflict, independent-proof and hold-creation cases; keep the parse and replay cases |
| `tests/unit/test_config_flow.py`, `test_config_flow_schemas.py`, `test_config_flow_validation.py` | Rewrite the lock and association field cases |
| `tests/integration/test_verified_slot_lifecycle.py`, `test_refresh_cycle.py` | Update the selector-repair, Fix-flow and choice-constant assertions |
| `tests/integration/test_lockless_end_to_end.py` | Update the selector-repair assertion (Phase 1) and the choice-constant and attest fixtures (Phase 3a) |
| `tests/unit/test_init.py` | Set the coordinator's setup-time tuple in the `update_listener` tests (Phase 1) |
| `tests/integration/test_registry_activation.py`, `test_verified_association_migration.py`, `test_verified_exclusion_safety.py` | Drop the attest form inputs |
| `tests/unit/test_association_models.py` | Keep the model parse tests; drop flow-only proof cases |
| Registry tests that mention attestations (`test_registry_*`, `test_protected_associations.py`, `test_registry_envelope.py`) | Unchanged; the record formats remain |
