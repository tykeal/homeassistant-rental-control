<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Lock Selector, Repairs and Notice

This is the user-visible contract that the implementation and tests must
satisfy. Internal module boundaries are in [../plan.md](../plan.md).

## Form field (create, Options, Repair Fix)

- Exactly one lock field, key `association_keymaster_entry_choice`. Forms
  contain no `keymaster_entry_id` selector and no
  `association_attest_same_original_lock` boolean (FR-001, SC-001).
- Options, in order:
  1. `explicit_lockless`: "No lock / calendar only"
  2. `decide_later`: "Decide later (door codes paused)". Shown only for
     entries in the *Unlinked upgrade* state.
  3. One option per Keymaster config entry, value = entry ID, sorted by title.
     Case-insensitive title collisions get a ` (<last 6 of ID>)` suffix.
  4. The current target, if it is not already listed, labelled
     `<title or ID> (removed)`. A disabled current target is labelled
     `<title> (disabled)`.
- Default:
  - Linked: the current ID.
  - Lockless or upgrade with no lock: `explicit_lockless`.
  - Unlinked upgrade: the unique slug match if it is enabled, otherwise
    `decide_later`.
  - Create: `explicit_lockless` if no Keymaster entry exists, otherwise no
    default.

## Submission outcomes

| Submission | Result | Errors |
|---|---|---|
| unchanged / `decide_later` while unlinked | Other options saved; link unchanged; no notice | none |
| `decide_later` in a Repair Fix | Flow closes; Repair stays | none |
| A newly chosen disabled entry | Rejected | `base: keymaster_entry_disabled` |
| Any lock change, store not READY | Rejected; nothing saved | `base: association_unavailable` ("try again shortly") |
| Any lock change while the RC entry is not loaded | Saved; applies on next load | none |
| Confirm, add-lock, or switch | Saved; entry reloads | none |
| Confirm of the pre-selected lock | Existing codes and pending clears kept on that lock; leftovers from an earlier v4.0.3 lock released without a notice | none |
| Switch with tracking on the previous lock | Saved + one notice | none |

The `attestation_required`, `attestation_unused`, `association_conflict` and
`invalid_candidate` errors no longer exist. `association_invalid_history`,
`association_repair_required` and `association_replay_required` remain for
damaged registry states only (spec Assumptions: no new ceremony, existing
fail-closed rules kept).

## Create flow

- For a lock, the form stores `pending_keymaster_entry_id` and the lock-name
  copy. The entry is linked during its first successful setup with no Repair
  (FR-009, SC-003). Codes are withheld until then.
- For calendar-only, nothing link-related is stored. The entry is
  calendar-only with no Repair.

## Repairs

- `keymaster_association_repair_<rc_entry_id>`: fixable. The Fix shows the
  lock field only. A submission other than `decide_later` resolves the issue.
- `keymaster_selected_entry_removed_<rc_entry_id>`: fixable. Same Fix form,
  with the removed target shown and selected. No replacement is chosen
  automatically. Its `description` string becomes a `fix_flow` block.
- `adoption_barrier_<rc_entry_id>_<lock_key>`: fixable, raised for every
  adoption barrier, even of a disabled or unloaded entry. It names the
  entry and the barrier's lock and says new door codes are paused for all
  entries until that lock is read. The Fix offers the same lock field: "No
  lock" lifts the barrier and another lock moves it there. Reading the lock,
  removing the entry or such a change closes it. The lock is part of the ID,
  so a moved barrier raises a new Repair. It is bound to no config entry,
  since Home Assistant hides the Repairs of a disabled entry. A disabled
  entry reports at once; an enabled one only if the same barrier is still
  there after a 60 second grace period, so a healthy switch or reload stays
  silent. Other updates do not restart that period.
- No Fix flow aborts because the entry is not loaded.
- `keymaster_selector_repair_<rc_entry_id>`: never raised. Any existing issue
  is deleted on the first reconcile after upgrade.

## Previous-lock notice

- Persistent notification ID `rental_control_previous_lock_<rc_entry_id>`.
- Message (hard-coded English, like the existing allocator notices): "Rental Control entry **{entry_name}** now manages
  {new_lock}. Door codes it placed on {previous_lock} were not removed;
  remove them in Keymaster if that lock is still in use."
- `{new_lock}` is "no lock" for calendar-only. `{previous_lock}` is the
  previous Keymaster entry's title, or the last known lock name if that
  entry was removed.
- Raised only when the entry tracked a code or pending clear on the previous
  lock at save time (FR-012). Never raised for a confirm, an added lock or the
  development-build heal (FR-008, FR-010, FR-015a).

## Keymaster rename

- Renaming a linked Keymaster lock needs no operator action and shows no
  Repair or notice. The entry reloads once, door codes are paused only until
  then, and no door-code record changes (FR-005, SC-007).

## Service selectors

- `set_slot_exclusion` and `force_reissue` lock-name targets refuse with
  `ambiguous_lock` when matching coordinators link to different Keymaster
  entries. The operator resolves this by renaming one lock in Keymaster.
- Service calls and responses keep using the lock name. The Keymaster entry
  ID used internally as the lock tracking key is never required as input.
