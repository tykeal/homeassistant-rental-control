<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Single Keymaster Lock Selector

**Feature Branch**: `026-single-keymaster-selector`

**Created**: 2026-11-30

**Status**: Draft

**Input**: Maintainer feedback on the unreleased v4.1.0 development build:
the Rental Control setup and Options forms show two separate, non-adjacent
lock settings ("Keymaster configuration to manage" and "Verified Keymaster
configuration") plus an "I attest this is the same original physical lock"
checkbox. "What's with the attestation checkbox? This is silly. Especially
if you're adding a keymaster configuration to something!" Replace them with
one lock selector everywhere, remove the attestation ceremony, and keep only
safety that protects real users. Amends
[spec 025](../025-resolve-keymaster-entities/spec.md) (issue #954, PRs #962
and #980).

**Amended**: 2026-11-30 after the plan review (PR #982); see
[Maintainer decisions](#maintainer-decisions-2026-11-30).

## Background

Spec 025 made the Keymaster **configuration entry** the authoritative identity
of the lock that a Rental Control entry manages, replacing reliance on mutable
lock names and entity IDs. That part stays. What it also left behind is a
confusing user experience:

- The original selector ("Keymaster configuration to manage") still stores a
  Keymaster lock *name*, and much of runtime still reads that name.
- A second selector ("Verified Keymaster configuration") stores the Keymaster
  entry identity. The two can disagree, and a Repair
  ("Restore the Keymaster lock selector") exists only because they can.
- An attestation checkbox is sometimes required and sometimes rejected,
  depending on internal registry evidence the operator cannot see.
- A brand-new entry that selects a lock is still treated as an unresolved
  legacy entry and is asked to link its lock again.

Real-world usage is simple: operators either upgrade from v4.0.3, where each
entry has at most one lock (the one its legacy name pointed at), or set up a
new entry, which has no door codes yet. This feature makes the lock choice a
single, obvious decision that records the Keymaster entry identity and derives
everything else from it.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Choose a lock once when creating an entry (Priority: P1)

As a new operator, I add a Rental Control calendar, pick its Keymaster lock (or
"No lock / calendar only") from one list, and the entry manages that lock with
no further prompts, Repairs, or confirmations.

**Why this priority**: New installs must work on the first try; today a new
entry is immediately flagged as needing its lock linked again.

**Independent Test**: With one or more Keymaster locks configured, create an
entry selecting a lock; restart Home Assistant; issue a reservation code.
Repeat with "No lock / calendar only".

**Acceptance Scenarios**:

1. **Given** Keymaster locks "Front Door" and "Back Door", **When** the
   operator creates an entry, **Then** the form shows exactly one lock field
   listing "No lock / calendar only", "Back Door", and "Front Door", and no
   attestation checkbox.
2. **Given** the operator selects "Front Door" and finishes setup, **When** the
   entry loads (including the first load after creation and after restart),
   **Then** the entry is linked to the Front Door Keymaster entry, no Repair
   is raised for it, and door-code management for Front Door proceeds under
   existing issuance rules.
3. **Given** the operator selects "No lock / calendar only", **When** the entry
   loads, **Then** it behaves as an explicitly lockless entry with no
   Keymaster lookups, warnings, or Repairs.
4. **Given** no Keymaster integration is installed, **When** the operator
   creates an entry, **Then** the lock field offers only "No lock / calendar
   only" and setup succeeds.

---

### User Story 2 - Upgrade from v4.0.3 by confirming the pre-selected lock (Priority: P1)

As an operator upgrading from v4.0.3, I open the Repair (or Options), see my
existing lock already selected in the single lock field, press Submit/Save,
and my entry resumes managing door codes. Nothing asks me to attest anything.

**Why this priority**: Every existing Keymaster-backed entry goes through this
once; it must be a one-click confirmation.

**Independent Test**: Load a v4.0.3 configuration with a legacy lock name (with
and without active door codes), open the Repair Fix flow and Options in turn,
accept the default, and verify code management resumes and existing codes are
kept.

**Acceptance Scenarios**:

1. **Given** an upgraded entry whose legacy lock name matches exactly one
   Keymaster entry (counting disabled ones) and that entry is enabled, **When** the entry loads, **Then** door-code
   changes are withheld (calendar tracking continues, codes already on the lock
   are left untouched) and a fixable Repair asks the operator to confirm the
   lock. Upgrading does not link the entry without an operator action.
2. **Given** that Repair, **When** the operator selects **Fix**, **Then** the
   form shows one lock field with the matching lock pre-selected and no other
   inputs; submitting it links the entry, removes the Repair, and resumes code
   management.
3. **Given** the same entry, **When** the operator instead opens Options,
   **Then** the same single lock field is pre-selected; saving (with or without
   changing unrelated options) links the entry.
4. **Given** the upgraded entry has active reservations with codes already in
   its managed slots, **When** the operator confirms the lock, **Then** those
   reservations and codes are preserved and adopted under existing adoption
   rules: no code is cleared, rotated, or reissued because of the linking.
5. **Given** the legacy lock name matches no Keymaster entry, more than one
   Keymaster entry, or only a disabled one, **When** the Repair or Options form
   opens, **Then** "Decide later (door codes paused)" is pre-selected; the
   operator can pick any listed lock (or "No lock / calendar only") and
   submit, or keep "Decide later" and still save unrelated Options (FR-006).
6. **Given** an upgraded entry with no lock configured in v4.0.3, **When** it
   loads, **Then** it keeps working as a calendar-only entry with no Repair,
   and its Options form shows "No lock / calendar only" selected.
7. **Given** an upgraded entry whose legacy name uniquely matches lock A,
   **When** the operator instead selects lock C or "No lock / calendar only",
   **Then** the choice is accepted and handled as a switch away from A
   (FR-008, FR-011, FR-012). If the legacy name matched no enabled Keymaster
   entry whose lock name matches it, any lock chosen is likewise handled as a
   switch.

---

### User Story 3 - Change or remove the lock later (Priority: P2)

As an operator, I can switch an entry to a different Keymaster lock, add a lock
to a calendar-only entry, or make an entry calendar-only, using the same single
field, and I am told plainly what happens to codes on the previous lock.

**Why this priority**: Hardware changes happen; the operator must stay in
control without hidden blockers.

**Independent Test**: For an entry linked to lock A with active codes, select
lock B and save; verify the notice, that A's codes are not touched, and that B
receives codes for current reservations. Separately add a lock to a
calendar-only entry and remove the lock from a linked entry.

**Acceptance Scenarios**:

1. **Given** an entry linked to lock A with active guest codes, **When** the
   operator selects lock B and saves, **Then** the change is accepted without
   extra confirmation; Rental Control makes no further writes or clears to A
   (even if A is offline or gone), immediately releases its tracking of A's
   slots and pending clears so nothing waits on or retries against A, begins
   managing B, and shows a brief one-time notice that codes on the previous
   lock were not removed.
2. **Given** lock A is unreachable or its Keymaster entry was already removed,
    **When** the operator switches to lock B, **Then** the switch completes
    immediately with the same outcome; no step waits for A.
3. **Given** a calendar-only entry (new, upgraded, or explicitly lockless),
   **When** the operator selects a Keymaster lock and saves, **Then** the
   change is accepted without any attestation or conflict error and the entry
   starts managing that lock.
4. **Given** a linked entry, **When** the operator selects "No lock / calendar
   only" and saves, **Then** the entry becomes calendar-only, makes no writes
   to the previous lock, and shows the same one-time notice if codes it
   placed may remain there.
5. **Given** the operator saves Options without changing the lock field,
   **Then** the lock link is unchanged and no notice is shown.

---

### User Story 4 - Existing development-build entries heal themselves (Priority: P2)

As a tester who ran a v4.1.0 development build, my entries load correctly
after this change, including entries that had the "Restore the Keymaster lock
selector" Repair, without me re-entering anything.

**Why this priority**: Development-build state must not strand testers, but it
affects few users.

**Independent Test**: Load fixtures for a linked entry with a missing,
blank, matching, or mismatched legacy lock name, a linked entry with
name-keyed door-code records, an unresolved entry, and an explicitly lockless
entry; restart; inspect Repairs and code management.

**Acceptance Scenarios**:

1. **Given** an entry linked to a Keymaster entry but with a missing or blank
   legacy lock name, **When** it loads, **Then** the lock name is derived from
   the linked Keymaster entry, code management works, and any "Restore the
   Keymaster lock selector" Repair is removed automatically.
2. **Given** an entry linked to Keymaster entry A whose stored legacy lock name
   refers to a different lock, **When** it loads, **Then** lock A (the linked
   entry) is authoritative, the name is derived from A, and no Repair asks the
   operator to reconcile the two.
3. **Given** a development-build entry already linked, unresolved, or
   explicitly lockless, **When** it loads, **Then** that state is preserved;
   unresolved entries keep their Repair until the operator confirms a lock.
4. **Given** a linked development-build entry whose door-code records were
   kept under its lock name instead of its Keymaster entry, **When** it loads,
   **Then** door-code changes are withheld until Rental Control releases those
   records (FR-015a) with no operator action; codes on the lock are not
   touched and are then adopted again under the existing adoption rules.

---

### User Story 5 - Keymaster lock renamed, removed, or ambiguous (Priority: P3)

As an operator, when I rename, delete, or duplicate a Keymaster lock, Rental
Control keeps following the lock I chose and tells me clearly when it can no
longer manage it.

**Why this priority**: Less common, but must not silently move codes to the
wrong lock.

**Independent Test**: For a linked entry, rename the Keymaster lock title and
lock name, add a second Keymaster lock with the same title, then delete the
linked Keymaster entry; inspect labels, code management, and Repairs.

**Acceptance Scenarios**:

1. **Given** a linked lock is renamed in Keymaster, **When** Rental Control
   reloads or refreshes, **Then** it continues to manage the same Keymaster
   entry, the selector shows the new name, and existing reservations and codes
   remain tracked. Rental Control's door-code records do not change, because
   they follow the Keymaster entry, not its name.
2. **Given** two Keymaster locks share a display title, **When** the selector
   is shown, **Then** each choice has a distinct label so the operator can tell
   them apart.
3. **Given** the linked Keymaster entry is deleted, **When** Rental Control
   reloads, **Then** door-code changes for that entry are withheld, calendar
   tracking continues, a Repair explains that the selected lock was removed,
   and the Options/Fix selector lets the operator pick another lock or "No
   lock / calendar only". A newly created Keymaster entry with the same name is
   never selected automatically.
4. **Given** the linked Keymaster entry is disabled or not loaded, **When**
   Rental Control evaluates it, **Then** code changes are withheld until it is
   loaded again, without requiring re-selection.

### Edge Cases

- Multiple Rental Control entries may select the same Keymaster lock; each
  entry's link and codes stay independent. Switching one entry's lock never
  releases, rewrites, or re-keys another entry's codes or tracking, and
  issuance on the new lock honors existing ownership and adoption/conflict
  rules, so another entry's tracked codes are never overwritten.
- Two Keymaster entries whose lock names normalize to the same value: the
  selector still distinguishes them by identity, but a derived name shared by
  two Keymaster entries MUST NOT be used to merge them. Keypad-event
  attribution, the `force_reissue` and `set_slot_exclusion` lock-name
  selectors MUST refuse (with an actionable message or diagnostic) rather
  than guess when the name cannot identify one entry; the operator resolves
  this by renaming one lock in Keymaster. Door-code records are kept per
  Keymaster entry (FR-004), so a shared name never merges them.
- The shared code registry is unreadable or not ready when the operator saves
  a lock change: the save is rejected with a clear "try again shortly" error
  and nothing changes. Unrelated Options remain savable while the lock field
  is left unchanged.
- The operator submits a disabled Keymaster entry: the save is rejected with
  a clear error; disabled entries may be listed but cannot be selected.
- A lock link is saved while Rental Control for that entry is not loaded: the
  link takes effect on next load with no further prompt.
- The Keymaster entry chosen at create time is removed or disabled before
  the new entry first loads: the link is still committed, and the entry
  behaves like any entry whose lock is removed or disabled (codes withheld,
  FR-017).
- A Keymaster lock is renamed while a code change is in flight: identity does
  not change, so the operation continues to target the same entry under the
  existing confirmation rules, and its records stay valid.
- An upgraded entry stays unlinked indefinitely ("Decide later"): its codes
  stay reserved under its legacy lock name, so they are never issued to
  another booking, and nothing is cleared or released (FR-008a).

## Requirements *(mandatory)*

### Functional Requirements

#### Single selector

- **FR-001**: The entry creation form, the Options form, and every Repair
  **Fix** form that concerns the lock MUST present exactly one lock field. No
  other lock-related field (legacy lock name selector, separate "verified"
  selector, or attestation checkbox) MAY appear in any of these forms.
- **FR-002**: The lock field MUST list "No lock / calendar only" and every
  Keymaster lock configured in Home Assistant, labelled by its Keymaster title.
  When labels would collide (case-insensitively), each colliding choice MUST
  carry a distinguishing suffix. Disabled Keymaster entries MAY be listed but
  MUST be rejected on submission with an actionable error.
- **FR-003**: The stored value of a lock choice MUST be the Keymaster
  configuration entry identity (spec 025 FR-001 is retained). "No lock /
  calendar only" MUST be stored as an explicit lockless choice.
- **FR-004**: The lock name used by runtime features that address Keymaster
  by name (entity lookups, event matching, name-based service selectors,
  child-lock discovery, labels, diagnostics) MUST be derived from the linked
  Keymaster entry when the entry loads, not chosen or edited separately.
  Per-lock door-code records (code ownership, observed-code and reissue-hold
  records, pending clears and other pending operations, slot fences and slot
  locks) MUST be keyed by the linked Keymaster entry identity, never by a lock
  name. Any stored copy of the name MUST NOT override the link and MUST NOT be
  used to key records of a linked entry. If the linked Keymaster entry no
  longer exists, the last known name is kept for labels and diagnostics only
  and MUST NOT be used to re-link.
- **FR-005**: A Keymaster rename (title or lock name) MUST NOT change which
  Keymaster entry is managed and MUST NOT change, orphan, duplicate, or drop
  any reservation, code ownership, or pending clear for that entry. After a
  lock-name rename, door-code changes MUST be withheld only until the runtime
  name is derived again from the linked entry, which needs no operator
  action.

#### Linking without attestation

- **FR-006**: Submitting a Keymaster lock in the lock field IS the operator's
  confirmation that this is the entry's lock. There MUST be no attestation
  checkbox and no "attestation required" or "attestation unused" error. For an
  upgraded unlinked entry that has a legacy lock name the single field MUST
  also offer a "Decide later (door codes paused)" choice, which is the default
  when no lock is pre-selected (FR-007) and lets unrelated Options be saved
  while the entry stays unlinked. Submitting "Decide later" in a Repair Fix
  form closes the flow without changes and the Repair stays open. That choice
  MUST NOT appear for entries that are already linked or explicitly lockless.
- **FR-006a**: When an entry's current link points to a Keymaster entry that
  has been removed or disabled, the field MUST show the current link as the
  selected value with a clear status label (for example "Front Door
  (removed)"), and saving it unchanged MUST be accepted so unrelated Options
  stay savable. FR-002's rejection of disabled entries applies only to newly
  selecting one. Enabled Keymaster entries that are not currently loaded (for
  example, retrying setup) are selectable; door-code operations wait for them
  per FR-017.
- **FR-007**: When an upgraded entry's legacy lock name (using the existing
  lock-name normalization) matches exactly one Keymaster entry, counting
  disabled entries, and that entry is enabled, the Repair Fix and Options
  forms MUST pre-select that lock. Otherwise no lock is pre-selected (spec 025
  US3 scenario 2: a disabled candidate still counts toward ambiguity).
  Upgrading alone MUST NOT link an entry; the operator's Submit/Save on the
  pre-selected value is sufficient.
- **FR-008**: Linking an upgraded entry to a Keymaster lock MUST succeed
  without extra evidence gating (no independent proof of an "original" entry,
  no attestation, no conflict check against other Keymaster entries). When the
  confirmed lock is the one the legacy name uniquely identified (the
  pre-selected lock), existing reservations, door codes, and pending work
  recorded for the entry under its legacy lock name MUST be kept and moved to
  the chosen Keymaster entry identity (FR-004) in the same change that records
  the link; existing adoption, observation and clear-confirmation rules then
  apply. Records the entry still holds under any other lock name (left by a
  lock change made in v4.0.3) are released as in FR-011, without a notice.
  Linking itself MUST NOT clear, rotate, or reissue any code. If the legacy name
  matched several Keymaster entries, confirming any one whose lock name
  matches the legacy name is treated the same way (the operator is choosing
  among the candidates). Any other choice for an
  upgraded entry with a legacy lock name (a different lock, or "No lock /
  calendar only") MUST be handled as a switch away from the legacy lock under
  FR-011 and FR-012, never by attributing legacy work to the chosen lock. This
  includes any lock choice when no enabled Keymaster entry's lock name matches
  the legacy name.
- **FR-008a**: Until an upgraded entry is linked or made calendar-only, its
  door-code records MUST stay under its legacy lock name: they keep their codes
  reserved against reuse, are not used for door-code operations, and are not
  released or cleared.
- **FR-009**: Creating a new entry with a Keymaster lock MUST result in a
  linked entry by its first successful load, with no Repair and no additional
  prompt. If the shared code registry is not yet ready at creation time, the
  link MUST complete automatically once it becomes ready, and code changes for
  that entry MUST be withheld until then. The selection stored with the new
  entry is the operator's confirmation for this deferred link. (This differs
  from FR-013 because a new entry has no tracking to release.)
- **FR-010**: Adding a Keymaster lock to a calendar-only entry (new, upgraded,
  or explicitly lockless) MUST be accepted without attestation or conflict
  errors. Codes previously allocated while the entry was calendar-only are not
  treated as being present on the new lock; normal issuance and adoption rules
  apply from that point. Records the entry still holds for an earlier lock are
  released as in FR-011, without a notice. Returning to a lock whose tracking was
  released by an earlier switch is handled the same way: prior codes are not assumed present
  and existing adoption and conflict rules apply.

#### Changing or removing the lock

- **FR-011**: Switching a linked entry from lock A to lock B, or to "No lock /
  calendar only", MUST be accepted without extra confirmation even when the
  entry has active codes. Rental Control MUST NOT attempt any write, clear,
  reset, or confirmation against A after the switch is saved (A may be
  offline, failed, or removed). Tracking of A's slots, codes, and pending
  clears MUST be released immediately at the switch, so nothing waits on,
  retries against, or is blocked by A. Rental Control MUST then begin
  managing B (if selected) for current reservations under normal issuance
  rules. Released tracking covers this entry's slot ownership, pending
  clears, PIN reservations, slot exclusions, and reissue holds for A; it
  MUST NOT touch another Rental Control entry's tracking. Rationale
  (maintainer): "If someone is switching which keymaster is being managed,
  the old lock is probably dead or being replaced."
- **FR-012**: A switch under FR-011 MUST produce exactly one brief notice
  that codes on the previous lock were not removed if, at save time, the entry
  tracked at least one code or pending clear on the previous lock; otherwise
  no notice is shown. Saving with the lock unchanged MUST NOT show it.
- **FR-013**: A lock change MUST be applied consistently with the shared code
  registry: either the new link and the released or moved tracking are all
  recorded,
  or nothing changes and the operator sees an actionable error. If
  interrupted between separate writes, the next load MUST reach a consistent
  state with no double attribution and no tracking left for the previous
  lock. If
  the registry is unreadable or not ready, the change MUST be rejected (fail
  closed) without blocking unrelated Options that leave the lock unchanged.
  Unlike a new entry (FR-009), an existing entry may have tracking that must
  be released or re-attributed consistently, so the change is not deferred.

#### Existing data, Repairs, and runtime safety

- **FR-014**: Configuration data and shared code registry data saved by
  v4.0.3 and by v4.1.0 development builds MUST continue to load. Any
  configuration-entry version migration MUST preserve link state (linked,
  unlinked upgrade, explicitly lockless) and MUST NOT create a link from a
  name match. Registry records saved by v4.0.3 stay under their lock name
  until the entry is linked (FR-008, FR-008a). Because the v4.1.0 registry
  format has not been released, it MAY change in place.
- **FR-015**: A linked entry whose stored legacy name is missing, blank, or
  different from its linked Keymaster entry MUST self-heal by derivation on
  load, with no operator action and no change to its door-code records. The "Restore the Keymaster lock selector"
  Repair MUST be retired, and any such issue already present MUST be removed
  automatically.
- **FR-015a**: A linked entry that holds door-code records keyed by anything
  other than its linked Keymaster entry (only possible with v4.1.0
  development-build data) MUST withhold door-code changes and MUST, without
  operator action, release those records as in FR-011 (no write, clear, or
  wait on any lock). Codes still on the lock are then handled by the existing
  adoption rules. No previous-lock notice is shown for this.
- **FR-016**: The Repair for an unlinked upgraded entry MUST remain fixable and
  use the single lock field (FR-001, FR-007). The Repair for a removed linked
  Keymaster entry MUST also be fixable through the same Fix flow and single
  field and MUST NOT auto-select a replacement.
- **FR-017**: Rental Control MUST NOT perform door-code operations for an entry
  whose linked Keymaster entry does not exist, is disabled, or is not loaded,
  or whose lock is unlinked; calendar tracking MUST continue. Existing codes
  MUST NOT be cleared because of these conditions, and operations MUST resume
  automatically when the condition clears (except removal, which needs a new
  selection).
- **FR-018**: All user-facing text MUST describe one lock setting. Labels,
  descriptions, errors, and Repair texts for the removed selector, the
  attestation checkbox, and the retired Repair MUST be removed from every
  shipped language.
- **FR-019**: Diagnostics MUST report the link state, the linked Keymaster
  entry (title and identity), and the derived lock name, and MUST NOT expose
  PINs (spec 025 FR-008 retained).
- **FR-020**: The release note for v4.1.0
  (`releasenotes/notes/resolve-keymaster-entities.yaml`) MUST be updated to
  describe one lock setting, one-click confirmation of the pre-selected lock
  after upgrade, and the codes-not-removed behavior when switching locks, and
  MUST drop the "confirm it is still the same physical lock" text.

### Key Entities

- **Lock link**: The Rental Control entry's single lock choice: a Keymaster
  entry identity, explicit "no lock", or (upgraded entries only) not yet
  linked.
- **Derived lock name**: The Keymaster lock name obtained from the linked
  entry, used wherever Keymaster is addressed by name; never independently
  editable and never used to key door-code records.
- **Lock tracking key**: The linked Keymaster entry identity, used to key all
  per-lock door-code records (FR-004). An unlinked upgraded entry's records
  keep their legacy lock name until linking (FR-008a).
- **Previous-lock notice**: A one-time, user-visible message issued when a lock
  change leaves codes on the previous lock.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In the creation, Options, and Repair Fix forms, 100% of
  configurations show exactly one lock field and zero attestation checkboxes.
- **SC-002**: An upgraded v4.0.3 entry whose lock name uniquely matches a
  Keymaster lock is fully linked with one Submit/Save and no other input, and
  keeps 100% of its existing reservations and codes on that lock.
- **SC-003**: A newly created entry with a lock raises zero Repairs and needs
  zero additional prompts before its first code can be issued.
- **SC-004**: All development-build fixtures (linked with missing, blank, or
  mismatched name; linked with name-keyed records; unlinked; lockless) load and reach their expected state
  after one restart with zero operator actions, and zero "Restore the
  Keymaster lock selector" issues remain.
- **SC-005**: Switching locks with active codes (including when the previous
  lock is offline or its Keymaster entry is removed) succeeds on the first
  save, produces exactly one previous-lock notice, results in zero write or
  clear attempts against the previous lock, and leaves zero tracking for it
  that could block, wait, or retry.
- **SC-006**: No user-facing string in any shipped language refers to the
  removed selector, the attestation, or the retired Repair.
- **SC-007**: Renaming a linked Keymaster lock changes zero door-code records,
  and door-code changes resume with zero operator actions once the name is
  derived again.

## Supersedes (spec 025 and PRs #962/#980)

This spec replaces the following 025 requirements and shipped development-build
behaviors. Everything else in spec 025 (identity by Keymaster entry, verified
capability lookup, version diagnosis, privacy, release guards for confirming
clears) remains in force.

- **US5 acceptance scenario 6** and the attestation clauses of **FR-004** and
  **FR-011**: operator attestation, its checkbox, and its errors are removed.
  Selecting a lock is the operator's confirmation (FR-006, FR-008).
- **025 FR-004** "selection or a matching name alone does not prove that old
  ownership ... belong[s] to the replacement lock" and "An unverified entry
  MUST NOT become lockless": superseded. Confirming the pre-selected legacy
  lock attributes legacy work to it (FR-008); an upgraded entry may choose "No
  lock / calendar only" (handled as a switch, FR-011).
- **025 FR-011** "Reselection ... MUST NOT release a hold" / "retain the hold",
  **025 FR-009** "MUST NOT ... orphan ... reissue and release holds", and the
  reselection clause of **025 US5 scenario 2** (selecting lock B does not
  release A's hold or code for reuse): superseded for the switching entry. An
  explicit switch releases that entry's tracking for the old lock, including
  PIN reservations and holds (FR-011). Other entries' tracking is unaffected.
- **FR-004 / FR-011 / FR-009 "never transfer work known to belong to another
  Keymaster entry"** and the related blocking `association_conflict` checks in
  user-facing flows: removed. Upgrade linking attributes existing work to the
  selected lock (FR-008); adding a lock to a calendar-only entry is accepted
  (FR-010); switching between locks is accepted and drops tracking of the old
  lock without clearing it (FR-011, FR-012). Evidence from lock B is still
  never used to confirm a clear on lock A: A's pending clears are dropped,
  not moved to B or confirmed.
- **FR-004 "independent proof of the original entry"** gating and retained
  rebind holds that keep the old lock's work reserved after a switch: removed
  (FR-008, FR-011).
- **US3 acceptance scenario 2** "explicit, distinguishable reselection":
  retained, now satisfied by the single field with distinct labels (FR-002).
- The separate "Keymaster configuration to manage" legacy selector and the
  separate "Verified Keymaster configuration" selector from PR #962: merged
  into one field (FR-001 to FR-004).
- The "Restore the Keymaster lock selector" Repair: retired (FR-015).
- New entries created in v4.1.0 development builds being treated as unlinked
  legacy entries: replaced by immediate linking (FR-009).
- The v4.1.0 release-note paragraph asking operators to confirm the same
  physical lock: replaced (FR-020).
- Door-code records keyed by lock name for linked entries (inherited from
  v4.0.3 and kept by the v4.1.0 development builds): replaced by keying on the
  Keymaster entry identity (FR-004, FR-005). The first 026 draft's
  requirement to re-key records when a lock is renamed is withdrawn.
- v4.0.3 kept an entry's records for a previous lock after a lock change.
  Linking an upgraded entry or adding a lock now releases them (FR-008,
  FR-010).

## Maintainer decisions (2026-11-30)

Recorded after the plan review (PR #982). These close the plan's open
questions.

1. **Stable tracking key**: per-lock door-code records are keyed by the
   Keymaster entry identity, not the lock name, so a rename never re-keys
   anything (FR-004, FR-005, FR-015). The unreleased registry format may
   change in place; v4.0.3 records move to the identity when the operator
   links the entry (FR-008, FR-008a). Development-build data self-heals, and
   testers with corrupted setups reinstall (FR-015a).
2. **Pre-selection by name**: upgraded entries pre-select the Keymaster entry
   whose normalized lock name matches the legacy lock name. This is only a
   default; the operator still submits (FR-007).
3. **Removed-entry Repair is fixable**: the "Selected Keymaster lock removed"
   Repair uses the same Fix flow and single field as the upgrade Repair
   (FR-016).

## Assumptions

- Keymaster v0.6.1 remains the minimum tested version; version status is
  diagnostic only, as in spec 025.
- Upgraded entries have at most one possible lock: the one their v4.0.3 lock
  name pointed at. New entries have no codes. Cross-lock ownership conflicts
  are therefore not an upgrade or new-install scenario and need no dedicated
  gating; the only way to move an entry between locks is an explicit operator
  change (FR-011).
- The simplification applies only to the association and lock-selection
  checks listed under Supersedes; this feature adds no new ceremony for
  unusual or damaged setups. Spec 025's other safety rules stay unchanged,
  including verified capability and observation guards, fail-closed behavior
  for unreadable or not-ready registry state and for missing, disabled, or
  unloaded Keymaster entries, and preservation of registry, marker, and
  quarantine evidence when history cannot be verified.
- An operator switching which Keymaster lock an entry manages is most likely
  replacing a dead or retired lock, so attempting cleanup on it would only
  fail, retry, or block. "Released tracking" in FR-011 therefore means Rental
  Control forgets slot ownership and pending clears for the previous lock
  immediately, so they are neither enforced nor acted on; it does not alter
  the physical lock. Whether the new lock reuses a guest's previous PIN
  follows the existing code-generation rules.
- Because released tracking includes PIN reservations, a PIN left on the old
  lock may later be issued again (for example, by another entry that still
  manages that lock). This is accepted: the old lock is expected to be out of
  service, and the notice (FR-012) tells the operator its codes remain.
- Records an upgraded entry still holds for a lock it no longer used in
  v4.0.3 cannot be attributed to any linked lock; releasing them when the
  entry is linked or gains a lock follows the switch rationale above.
- Previously recorded attestation records in the shared registry from
  development builds remain loadable; no new ones need to be created. Planning
  may keep an automatic audit record of the selection if the registry format
  requires it, but it MUST NOT be user-visible as a separate step.
- The previous-lock notice may be delivered as a Home Assistant persistent
  notification or equivalent; planning chooses the mechanism.
- This must ship in v4.1.0 (currently an unreleased draft; v4.0.3 is the latest
  release), so operators upgrading from v4.0.3 only ever see the single
  selector.
