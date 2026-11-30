<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Single Keymaster Lock Selector

No new persisted record types are added. One config key and two tombstone
resolution kinds are added. Existing records keep their formats.

## Lock link (config entry data plus the protected `associations` section)

The existing `allocator/associations.AssociationTuple` is reused:

| Field | Config key | Meaning in 026 |
|---|---|---|
| `mode` | `association_mode` | `verified`, `explicit_lockless`, or absent (LEGACY_UNRESOLVED) |
| `verified_keymaster_entry_id` | `verified_keymaster_entry_id` | The lock link (FR-003) |
| `legacy_lock_selection_raw` | `keymaster_entry_id` (`CONF_LOCK_ENTRY`) | **Tracking copy** of the linked entry's `data["lockname"]`. Internal only, never in a form. Rewritten by every link transaction. |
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
| Linked | VERIFIED(K), K enabled and loaded, copy current | K | Allowed |
| Linked, copy stale | VERIFIED(K), slug(copy) ≠ slug(K lockname) | K | Withheld until re-key |
| Linked, unavailable | VERIFIED(K), K disabled or not loaded | K with status label if disabled | Withheld; resumes automatically |
| Linked, removed | VERIFIED(K), K deleted | K labelled "(removed)" | Withheld; fixable Repair |

### Transitions (form or reconcile)

| From | Choice | Kind | Registry effect |
|---|---|---|---|
| any | same as current | unchanged | none |
| Unlinked upgrade | `decide_later` | unchanged | none |
| Unlinked upgrade | K with slug(K) = slug(legacy) | confirm | LEGACY to VERIFIED(K); references attributed; automatic attestation |
| Unlinked upgrade | other K, or lockless | switch | LEGACY to target; E's lock-bound tracking released |
| Upgrade no lock, Explicit lockless | `explicit_lockless` | unchanged | none (no store needed) |
| Upgrade no lock, Explicit lockless | K | add-lock | to VERIFIED(K); no references |
| Linked A | B ≠ A, or lockless | switch | VERIFIED(A) to target; release; notice if tracked |
| Linked, copy stale | (reconcile) | re-key | VERIFIED(K) to VERIFIED(K) with new copy; E's authorized owners, forced-release holds and their fences under the old copy's slug re-keyed (copy-only commit if none or copy blank) |
| New, pending | (reconcile) | link | LEGACY gen 0 to VERIFIED(K); no references |

Choosing a disabled K that is not the current link is rejected. Any lock
change with the store not READY is rejected with `association_unavailable`.
A change saved while the RC entry is not loaded commits and applies on the
next load.

## Derived lock name

`keymaster_runtime.derived_lock_name(hass, config) -> str | None`:

- VERIFIED and the Keymaster entry exists: `entry.data["lockname"]`
- VERIFIED and the entry was removed: the tracking copy (labels and
  diagnostics only; FR-004)
- LEGACY_UNRESOLVED: the tracking copy (not used for door codes while
  unlinked)
- lockless: `None`

The runtime slug is `helpers.configured_lock_slug(copy)`, and it is valid for
door codes only when it equals `slugify(derived_lock_name)`.

## Lock-link transition (protected snapshot)

`allocator/lock_link_transition.async_commit_lock_link_transition(allocator,
rc_entry_id, old_tuple, target, kind)` with `kind` in {`switch`, `rekey`}. The
`AssociationTransaction` is built inside the commit from the staged
transaction ID and generation. It produces one v2
snapshot whose differences from the prior snapshot are limited to:

| Section | switch | rekey |
|---|---|---|
| `ledger` owners of E with a lock | removed | those under the old copy's slug that are fenced for K, pass the re-fence checks (no retained hold, original entry authorizes K), or are forced-release holds: `lockname` and embedded key segment rewritten; others untouched |
| `ledger` lockless owners of E | kept | kept |
| other entries' owners | identical | identical |
| `pending_fences` of E | removed | re-keyed owners' fences tombstoned, their `pending_clear` re-created with recomputed refs, and a new `allocation` fence for each non-hold owner; other fences untouched |
| `tombstones` | appended, `resolution_kind = association_released` | appended, `association_rekeyed` |
| `exclusions` of E | removed (filtered provider; `CONF_EXCLUDED_SLOTS` dropped in the same projection) | kept (keyed by slot) |
| `pending_config` / `associations` | append one transaction; update E's tuple | same |
| `attestations`, rebind `holds` | unchanged (append-only) | unchanged |

Return value: the commit result plus `had_lock_tracking: bool`, which is
true when E had any lock-bound owner or fence before the commit.

`registry_safety_models._RESOLUTION_KINDS` gains `association_released` and
`association_rekeyed`. Older development builds reject these kinds.
Downgrading is already unsupported for the v2 envelope (release note).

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
- `lock_link.tracking_copy_current`
- `lock_link.pending_link`

They contain no PINs.
