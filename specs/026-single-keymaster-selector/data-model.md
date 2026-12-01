<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Single Keymaster Lock Selector

No new persisted record types are added. One config key and one tombstone
resolution kind are added. Existing records keep their formats. For linked
entries, the value stored in the registry's lock fields changes from the lock
name to the Keymaster entry ID (the lock tracking key, research R1); the v2
format is otherwise unchanged.

## Lock link (config entry data plus the protected `associations` section)

The existing `allocator/associations.AssociationTuple` is reused:

| Field | Config key | Meaning in 026 |
|---|---|---|
| `mode` | `association_mode` | `verified`, `explicit_lockless`, or absent (LEGACY_UNRESOLVED) |
| `verified_keymaster_entry_id` | `verified_keymaster_entry_id` | The lock link (FR-003) |
| `legacy_lock_selection_raw` | `keymaster_entry_id` (`CONF_LOCK_ENTRY`) | **Name copy**. For LEGACY_UNRESOLVED, the v4.0.3 lock name that pre-selection and parked records use. For VERIFIED, informational: written by the link transaction from the target's `data["lockname"]`, never refreshed, never used as a key. Never in a form. |
| `association_generation`, `association_transaction_id` | same | Unchanged chain fields |

New config key `pending_keymaster_entry_id` (`CONF_PENDING_KEYMASTER_ENTRY_ID`):

- set only by the create flow, to the chosen Keymaster entry ID (calendar-only
  creation stores nothing and is already lockless)
- removed when the reconcile commits the link
- never read from options

### States

| State | Condition | Form default | Door codes |
|---|---|---|---|
| New, pending | pending key present, no tuple fields | pending K (no `decide_later`); any committed choice removes the key | Withheld until linked |
| Unlinked upgrade | LEGACY_UNRESOLVED with a lock name | Pre-selected match (FR-007) or `decide_later` | Withheld; fixable Repair |
| Upgrade, no lock | LEGACY_UNRESOLVED, name absent or `(none)` | `explicit_lockless` | n/a (calendar only) |
| Explicit lockless | EXPLICIT_LOCKLESS | `explicit_lockless` | n/a |
| Linked | VERIFIED(K), K enabled and loaded, runtime name current, every lock-bound owner keyed by K | K | Allowed |
| Linked, renamed | VERIFIED(K), `coordinator.lockname` ≠ slug of K's current `data["lockname"]` | K | Withheld until the RC entry reloads (automatic) |
| Linked, name-keyed records | VERIFIED(K), E has a lock-bound owner not keyed by K (development-build data only) | K | Withheld until the self-heal commits |
| Linked, unavailable | VERIFIED(K), K disabled or not loaded | K with status label if disabled | Withheld; resumes automatically |
| Linked, removed | VERIFIED(K), K deleted | K labelled "(removed)" | Withheld; fixable Repair |

### Transitions (form or reconcile)

| From | Choice | Kind | Registry effect |
|---|---|---|---|
| any | same as current | unchanged | none |
| Unlinked upgrade | `decide_later` | unchanged | none |
| Unlinked upgrade | K with slug(K) = slug(legacy) | confirm | LEGACY to VERIFIED(K); E's owners under the legacy slug re-keyed to K; E's other lock-bound owners released; automatic attestation over the re-keyed references |
| Unlinked upgrade | other K, or lockless | switch | LEGACY to target; E's lock-bound tracking released |
| Upgrade no lock, Explicit lockless | `explicit_lockless` | unchanged | none (no store needed) |
| Upgrade no lock, Explicit lockless | K | add-lock | to VERIFIED(K); no references; leftover lock-bound owners and fences released |
| Linked A | B ≠ A, or lockless | switch | VERIFIED(A) to target; release; notice if tracked |
| Linked, renamed | (Keymaster rename) | none | no commit; the RC entry reloads and derives the new name |
| Linked, name-keyed records | (reconcile) | heal | VERIFIED(K) to VERIFIED(K); all of E's lock-bound tracking released; no notice |
| New, pending | (reconcile) | link | LEGACY gen 0 to VERIFIED(K); no references |

Choosing a disabled K that is not the current link is rejected. Any lock
change with the store not READY is rejected with `association_unavailable`.
A change saved while the RC entry is not loaded commits and applies on the
next load.

## Lock tracking key and derived lock name

`keymaster_runtime.lock_tracking_key(config) -> str | None`, stored at setup
as `coordinator.lock_key` and passed wherever the allocator takes a lock:

- VERIFIED: K, the linked Keymaster entry ID (whether or not K still exists)
- LEGACY_UNRESOLVED: `helpers.configured_lock_slug(copy)`, the key of parked
  v4.0.3 records (no cycle runs while unlinked)
- lockless: `None`

It is stored in `AllocationOwner.lockname`, the lock segment of
`issuance.observed_alias_key` and `reissue_holds.forced_release_hold_key`,
`registry.physical_slot`, the references, `CycleObservation.lockname`,
`ObservedLock.lockname`, `ForcedReissueDirective.lockname` and
`AdoptionRequest.lockname`. Field names are unchanged. Keymaster entry IDs
contain no `:`, so identity keys keep five parts.

`keymaster_runtime.derived_lock_name(hass, config) -> str | None`, stored at
setup as `coordinator.lockname` and used only to address Keymaster by name
(entity IDs, child-lock discovery, event matching, labels):

- VERIFIED and the Keymaster entry exists: `entry.data["lockname"]`; `None`
  when that is missing or blank (codes withheld)
- VERIFIED and the entry was removed: the name copy (labels and diagnostics
  only; FR-004)
- LEGACY_UNRESOLVED: the name copy (not used for door codes while unlinked)
- lockless: `None`

User-facing text maps a lock key back to a name through
`allocator/entry_info.describe_slot` and `describe_owner`, which show the
Keymaster entry title for an ID key.

### Record states by link mode

| Link mode | Lock-bound owners of E are keyed by | Who changes them |
|---|---|---|
| LEGACY_UNRESOLVED | the legacy slug (parked, FR-008a); possibly an earlier v4.0.3 lock's slug | the lock-link transition when the operator decides |
| VERIFIED(K) | K only (invariant) | cycles under K; the transition on a switch; the self-heal for development-build data |
| EXPLICIT_LOCKLESS | none (only lockless owners) | the transition when a lock is added |

## Lock-link transition (protected snapshot)

`allocator/lock_link_transition.async_commit_lock_link_transition(allocator,
rc_entry_id, old_tuple, target, kind)` with `kind` in {`switch`, `confirm`,
`add_lock`, `link`, `heal`}. The `AssociationTransaction` is built inside the
commit from the staged transaction ID and generation. It produces one v2
snapshot whose differences from the prior snapshot are limited to:

| Section | switch, heal | confirm | add_lock | link |
|---|---|---|---|---|
| `ledger` lock-bound owners of E | removed | under the legacy slug: `lockname` and the identity-key lock segment set to K, all else equal; under any other slug: removed | removed (v4.0.3 or development-build leftovers) | none exist |
| `ledger` lockless owners of E | kept | kept | kept | kept |
| other entries' owners | identical | identical | identical | identical |
| `pending_fences` of E | removed | none exist (fails closed otherwise) | removed (development-build leftovers) | none exist (fails closed otherwise) |
| `tombstones` | appended, `resolution_kind = association_released` | none | appended for removed fences | none |
| `exclusions` of E | switch: removed (filtered provider; `CONF_EXCLUDED_SLOTS` dropped in the same projection); heal: kept | kept | kept | kept |
| `pending_config` / `associations` | append one transaction; update E's tuple | same, plus an automatic attestation over E's references in the target snapshot | same as switch | same as switch |
| `attestations`, rebind `holds` | unchanged (append-only) | one attestation appended | unchanged | unchanged |
| `adoption_barriers` of E | set to the target lock; removed for a lockless target | kept | set to the target lock | set to the target lock |

A heal is VERIFIED(K) to VERIFIED(K) and runs only when E has a lock-bound
owner not keyed by K, which only development-build data has. Like a switch
it releases all of E's lock-bound tracking, but it shows no notice and keeps
exclusions (FR-015a).

The codes a heal releases are still programmed on K, so the heal also
records an adoption barrier (`adoption_barriers`, an optional v2 section of
`{rc_entry_id, lock_key}` items sorted by entry). Startup restores it into
the adoption gate even when E is disabled, so neither an unload nor a
restart lets another entry be issued one of those codes. Only a complete
cycle that reads K, E's removal, or a later lock-link change of E clears
it, in the same protected commit.

A switch, an added lock and a link record the same barrier for the target
lock B: codes already programmed on B are recorded nowhere until a cycle
reads B (FR-010, FR-011). A is still released immediately and never
contacted. A switch to "No lock" removes the barrier. Each barrier raises a
fixable `adoption_barrier` Repair (see the lock-selector contract).

Return value: the commit result plus `had_lock_tracking: bool`, which is
true when E had any lock-bound owner or fence before the commit. Only a
switch uses it.

`registry_safety_models._RESOLUTION_KINDS` gains `association_released`.
Older development builds reject this kind. Downgrading is already
unsupported for the v2 envelope (release note).

## Previous-lock notice

A persistent notification with ID `rental_control_previous_lock_<rc_entry_id>`
and hard-coded English text, like the existing allocator notices. It contains no PINs or slot numbers. It is
created once per committed switch when `had_lock_tracking` is true. A later
switch replaces it, and the operator dismisses it.

## Repairs

| Issue prefix | Raised when | Fixable | 026 change |
|---|---|---|---|
| `keymaster_association_repair_` | Unlinked upgrade with a lock name, store active, no pending key | yes | Fix shows only the lock field |
| `keymaster_selected_entry_removed_` | VERIFIED target deleted | **yes** (was no) | Fix shows only the lock field; no auto-select |
| `keymaster_selector_repair_` | never | n/a | Retired; existing issues deleted by reconcile |
| `keymaster_association_invalid_` | Tuple malformed | no | Unchanged |

## Diagnostics (FR-019)

Per entry, add or keep these fields:

- `lock_link.state`
- `lock_link.keymaster_entry_id`
- `lock_link.keymaster_title`
- `lock_link.derived_lock_name`
- `lock_link.lock_key`
- `lock_link.runtime_name_current`
- `lock_link.heal_pending`
- `lock_link.pending_link`

They contain no PINs.
