<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Simplify Slot Safety Gates

**Feature Branch**: `027-simplify-slot-gates`

**Created**: 2026-12-31

**Status**: Draft

**Input**: Issue #1050 ("Audit and simplify slot safety fences and gates"),
including the follow-ups deferred from #1067 and the name-based fallbacks
left after #1076. Over the 4.1.x series Rental Control (RC) gained many
fences, holds, proofs and refusal reasons around writing, clearing,
relocating and adopting door codes. In production they repeatedly stopped
normal operation: guests went without codes, and stale slots were not
cleared for days (#1034, #1036, #1038, #1039, #1042, #1044, #1046, #1054,
#1056, #1059, #1066, and the superseded #1049). This feature audits every
such rule against a binding maintainer policy, keeps only the ones the
policy allows, and makes every remaining refusal self-resolving and
visible.

## Background

Each incident above was fixed on its own, usually by adding one more
proof or fallback next to the rule that refused. The result is a stack of
overlapping checks that trust persisted bookkeeping (which slot a code
record was last bound to, whether it was "seen", which operations are
still marked pending) over a fresh read of the lock. When the two
disagree, the write is refused, and it is refused again on every refresh
because nothing in the refusal path repairs the bookkeeping. #1049 needed
twelve commits of extra proof for a single stale slot before it was
superseded.

The policy below replaces that approach: RC owns its managed slot range,
a fresh read of a managed slot is the truth about that slot, and a safety
check may only stop a write that would destroy something RC must not
touch.

## Maintainer Policy *(binding)*

These rules are decisions, not proposals. Every requirement below derives
from them, and any rule that conflicts with them is a defect.

- **P1 - Ownership**: RC fully owns its managed slot range. Permanent or
  manual codes always live outside it. Operators may override only the
  current stay's PIN and its check-in/check-out *time* (not date).
- **P2 - Every guest gets a code**: Every eligible guest must always get a
  code. A safety check may block only a write that would destroy something
  RC does not own, or overwrite an active stay's code or an operator
  override.
- **P3 - Stale slots always clear**: An RC-owned slot with no current
  reservation (expired window, or stale) is cleared unconditionally. No
  gate may block it, and a failed clear keeps retrying rather than stall.
  (A slot whose content belongs to a current or upcoming stay the plan
  selects is not stale, even with outdated dates; it is updated in place.
  See [Definitions](#definitions).)
- **P4 - Isolation**: One stale or uncertain slot never withholds codes
  for other slots or other entries. At most it reserves its own code.
- **P5 - Fail toward operation**: A refusal that repeats on every refresh
  with no way to resolve itself is a bug.
- **P6 - Lockless entries**: Entries without a lock are never gated by
  code-registry state (#1073).
- **P7 - Continuity**: A guest's code carries across lock-link switches
  (#1027, #1075). As delivered in #1075 this covers a switch to lockless
  and a later lock add; a direct switch from one lock to another is out of
  scope here.

## Clarifications

### Session 2027-01-01

- Q: Should entries on a lock not yet read since registry loss or a
  lock-link change wait for that lock's first read? → A: No. They issue
  immediately; collisions with unseen codes are found by comparing the
  first reads with issued codes and resolved as FR-031 states.
- Q: At full capacity, who yields when a current stay's working code is
  kept? → A: Confirmed: the latest-starting upcoming stay overflows until
  a slot frees (FR-011).
- Q: May a storage failure block a write? → A: Confirmed: never; the
  restart guarantee assumes writable storage (FR-032, SC-008).
- Q: When do reservations for slots no longer covered end? → A:
  Confirmed: once a read shows the code absent or no entry's managed range
  on that lock covers the slot (FR-040).

## Definitions

- **Managed slot**: a Keymaster code slot inside an entry's configured
  slot range that the operator has not excluded.
- **Current stay**: a reservation whose buffered access window includes
  now.
- **Eligible guest**: a current or upcoming stay admitted by the existing
  capacity and selection-order rules, decided before codes are generated
  and slots are paired. A stay without a code yet is still eligible; RC
  generates or obtains its code rather than overflowing it.
- **Stale slot**: a managed slot whose content (PIN, name or dates)
  belongs to no current or upcoming stay the plan selects for that slot,
  for example an ended guest's code or an unplanned leftover. Content of a
  selected stay with outdated or already-ended dates (for example after an
  extension) is not stale: it is updated in place, keeping any allowed
  time override, and never cleared first. A slot holding a current stay's
  code that no other selected slot confirms is never stale, whatever the
  capacity selection (FR-042).
- **Uncertain slot**: a managed slot whose content cannot be read, or
  whose read cannot prove whether a code is present.
- **Operator override**: a PIN or check-in/check-out time of the current
  stay changed by the operator outside RC.
- **Refusal**: any rule that refuses, delays or withholds a door-code
  write, clear, relocation (moving a guest's code record to another
  slot) or adoption (recording a code found on the lock). A whole-cycle
  or whole-entry withholding of issuance counts as a refusal.
- **Refresh**: one coordinator update cycle of an entry.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Stale slots always clear (Priority: P1)

As an operator, when a stay ends or a reservation leaves the calendar,
its managed slot is cleared on the next refresh, whatever RC's records say
about it, and a clear the lock does not confirm keeps being retried until
it lands.

**Why this priority**: Uncleared stale slots lose capacity, leave a past
guest with door access, and in #1066 stalled issuance for every entry on
the lock. Policy P3.

**Independent Test**: Reproduce the #1042, #1049, #1059 and #1066 slot
layouts (stale slot with unrelated or contradictory records, a reset that
re-imports the PIN, an unreadable slot pending clear, a reload during a
pending clear). Each slot is cleared, or its clear is retried on every
refresh until confirmed, and no other slot or entry loses a code.

**Acceptance Scenarios**:

1. **Given** a managed slot whose code belongs only to ended or removed
   reservations, **When** the next refresh runs, **Then** RC issues the
   clear, regardless of code records, seen flags, pending-operation
   markers, holds or adoption state for that slot.
2. **Given** a stale slot whose records name a different future
   reservation (#1042) or a past fingerprint of the current stay (#1049),
   **When** the refresh runs, **Then** the slot is cleared and the current
   stay keeps its code in its own slot.
3. **Given** a clear that the lock does not confirm (for example the PIN
   is re-imported after a reset, #1066), **When** later refreshes run,
   **Then** each refresh retries the clear with its fallback steps, and
   the slot's last-read code stays reserved until a read shows it empty.
4. **Given** a slot RC is clearing that becomes unreadable, **When** later
   refreshes run, **Then** the clear is still retried on every refresh, the
   slot keeps its recorded identity and last-read code reserved, and other
   slots keep issuing. If the stay it held is extended meanwhile so the
   plan selects it for this slot again, the clear is cancelled and the
   slot is updated in place, not cleared.
5. **Given** the operator changes a stale slot's PIN between RC's read and
   its reset, **When** the reset reads back that PIN, **Then** the PIN is
   reserved against re-issue at once and the clear continues.
6. **Given** a stale slot holds a code that the registry assigns to a
   live guest in another slot, **When** the refresh runs, **Then** the
   stale copy is cleared and the live guest's code and assignment are
   unchanged.

---

### User Story 2 - Every eligible guest gets a code (Priority: P1)

As an operator, every current or next guest that the plan places in a
managed slot has their code written to the lock within one refresh,
unless the lock itself rejects the write or the write would overwrite an
active stay's code or an operator override.

**Why this priority**: This is the product's core promise (P2). #1034,
#1036, #1038, #1039, #1044 and #1046 each left a guest without a code
because persisted bookkeeping disagreed with the lock.

**Independent Test**: Reproduce the slot and record layouts from those
incidents (unfenced adopted owner, stale seen flags, leftover pending
marker on an empty slot, operator code at an old slot, same-name bookings,
adopted owner claiming an empty slot). In each, the planned guest's code is
on the lock after one refresh, and nothing RC must protect is overwritten.

**Acceptance Scenarios**:

1. **Given** an empty, readable managed slot planned for a guest whose
   code record still names another slot or was never written (#1034,
   #1039), **When** the refresh runs, **Then** the code is written to the
   planned slot and the record follows it.
2. **Given** an empty planned slot that RC's records still mark as claimed,
   seen or pending an operation no one is performing (#1036, #1038,
   #1046), **When** the refresh runs, **Then** the fresh read corrects the
   records and the code is written in the same refresh.
3. **Given** a guest whose code is already present in a managed slot,
   **When** the plan runs, **Then** the guest is kept in that slot (with
   times updated if needed) and the code is not written into a second
   managed slot (#1044).
4. **Given** the planned slot holds a current stay's code or an operator
   override, **When** the refresh runs, **Then** nothing is overwritten and
   the refusal states how it resolves.
5. **Given** an operator accepts a forced re-issue for a reservation,
   **When** the next refresh with a readable lock runs, **Then** the new
   code is written, or the request is reported as refused with a reason
   (#1056). It is never dropped silently.

---

### User Story 3 - One uncertain slot or entry never stalls the rest (Priority: P1)

As an operator with several entries sharing a lock, a slot that cannot be
read or cleared, or a record the registry cannot validate, affects only
that slot or record. Every other slot and entry keeps issuing codes.

**Why this priority**: In #1054 and #1066 one entry's stale or unmatched
slot withheld new codes for the whole entry and its siblings; in #1056 and
#1059 one unprovable record withheld whole cycles. Policy P4 and P5.

**Independent Test**: Two or more entries share a lock. Make one slot of
one entry unreadable, make one slot uncleared, and inject one record change
that fails validation. Every other slot of both entries receives its
planned code in the same refresh.

**Acceptance Scenarios**:

1. **Given** one managed slot is unreadable, **When** the refresh runs,
   **Then** no code is written to that slot (a pending clear of it is
   still retried), its last-read code stays reserved, and
   every other slot of the entry and of sibling entries issues normally.
2. **Given** one entry has a stale slot whose clear has not landed,
   **When** any entry on the lock refreshes, **Then** no entry's issuance
   waits for that clear.
3. **Given** a change to one code record fails the registry's consistency
   check, **When** the cycle commits, **Then** only that record's change
   and changes that depend on it are held back (and retried from a fresh
   read or replaced by it), no permitted lock write waits for them, and all
   other records and entries commit normally (#1054, #1056, #1059).
4. **Given** an entry with no lock, **When** the registry is not ready or
   any lock on the system is uncertain, **Then** the entry still publishes
   its codes (#1073).
5. **Given** a lock not yet read after a lock-link change, **When** an
   upcoming guest's issued code is found by the first read in another
   slot, **Then** issuance was not delayed, and the upcoming guest's code
   is regenerated before it is written, in that same refresh. If both
   codes are current stays' working codes, neither changes and the
   collision is reported for an operator re-issue (FR-031).

---

### User Story 4 - What RC must protect stays protected (Priority: P2)

As an operator, simplification never costs me a guest's active code, my
PIN or time override for the current stay, a permanent code outside the
managed range, or an excluded slot.

**Why this priority**: Removing gates is only safe if the rules that
protect real things survive. Policy P1 and P2.

**Independent Test**: With an active stay, an operator PIN override, an
operator time override, a permanent code outside the range and an excluded
slot, run refreshes through every removal phase. None of them changes.

**Acceptance Scenarios**:

1. **Given** a current stay with an operator-changed PIN or check-in/out
   time, **When** refreshes run during the stay, **Then** RC keeps the
   override and does not rotate or rewrite it; after the stay ends the slot
   is cleared as stale.
2. **Given** an operator changes a managed slot other than the current
   stay's PIN or times (for example a date, or a slot's name), **When**
   the refresh runs, **Then** RC restores the planned state.
3. **Given** codes outside every managed range and excluded slots, **When**
   any refresh, clear or adoption runs, **Then** RC never writes, clears or
   adopts them.
4. **Given** an entry switches to lockless while a guest is checked in and
   later adds a lock again, **When** the lock is added, **Then** the guest's
   code carries over (#1027, #1075).

---

### User Story 5 - A small, documented refusal set (Priority: P2)

As an operator reading logs, diagnostics or Repairs, every refusal I see
comes from a short documented list, says why it happened and how it
resolves, and a refusal that persists for a due guest or a stale slot
gets a Repair instead of repeating silently.

**Why this priority**: The current catalog has 29 write and
clear refusal kinds plus whole-cycle withholding causes, most of which an
operator cannot act on. Issue #1050 deliverable 3 and policy P5.

**Independent Test**: Trigger each remaining refusal kind. Each appears in
diagnostics with its documented resolution; a refusal lasting the Repair
threshold raises a Repair that clears once the refusal resolves.

**Acceptance Scenarios**:

1. **Given** any refusal, **When** the operator downloads diagnostics,
   **Then** the affected slot shows the refusal kind, its resolution text
   and how many refreshes in a row it has applied.
2. **Given** a refusal for a due guest or a stale slot persists for the
   Repair threshold, **When** the threshold is reached, **Then** a Repair
   names the entry, the slot and the resolution, never the guest or the
   code, and it is removed once the refusal resolves.
3. **Given** a removed refusal kind, **When** any scenario runs, **Then**
   that kind never appears in logs, diagnostics or Repairs.

---

### User Story 6 - Recorded evidence survives a reload (Priority: P3)

As an operator, reloading the entry or restarting Home Assistant while a
clear is pending does not lose the codes RC has reserved or the state of
that clear.

**Why this priority**: A #1067 follow-up (item 2). Without it a reload
during a masked pending clear can briefly free a code still on the lock.

**Independent Test**: Start a clear that stays unconfirmed, reload the
entry while the slot is unreadable, and check that its last-read code stays
reserved and the clear is retried on the first refresh after the reload.

**Acceptance Scenarios**:

1. **Given** a slot pending clear with a reserved code, **When** the entry
   reloads or Home Assistant restarts, **Then** the reservation and the
   pending clear survive and the clear is retried on the next refresh.
2. **Given** persisted read evidence for a lock the entry no longer links
   to, **When** the entry loads, **Then** its owner and link bookkeeping
   is released by the lock-switch release rules, its code reservations stay
   until a read shows them absent or no entry's managed range on that lock
   covers the slot, and the reload itself releases nothing.

---

### User Story 7 - No name-based lock addressing remains (Priority: P3)

As a maintainer, every Keymaster entity RC reads or listens to is
resolved through the entry's linked Keymaster lock, never by building an
entity ID from a lock name.

**Why this priority**: Follow-up to #1076. The leftover name-based paths
are unreachable in practice but keep dead code and a second addressing
model alive. No user-visible change.

**Independent Test**: The slot-change listener, the startup readability
check and the slot state handlers work through the linked lock for a
linked entry, with no name-derived entity IDs anywhere in the integration.

**Acceptance Scenarios**:

1. **Given** a linked entry, **When** it starts, listens for slot changes
   and reads slot state, **Then** only entities resolved from the linked
   Keymaster lock are used.
2. **Given** an entry that is not linked to a lock, **When** it starts,
   **Then** it registers no slot listeners and runs no no-op setup step.

---

### Edge Cases

- **Same guest, back-to-back bookings**: an ended booking whose code the
  next booking adopted in the same slot does not compete for a second slot
  (#1044). The slot stays with the live booking.
- **Same-name bookings with swapped slots**: slot-to-booking matching
  uses the code each slot actually holds before any name, identity or date
  heuristic (#1044).
- **Code collision with a stale slot**: a new guest's generated code (for
  example last-four phone digits) equals the code in a stale slot. That
  code stays reserved (FR-014), so the guest is issued a different code
  under the existing collision rules and is not delayed; the stale slot is
  cleared (FR-010).
- **Lock offline**: writes and clears cannot land; RC retries every
  refresh, raises the Repair at the threshold, and recovers without
  operator action when the lock returns.
- **Keymaster entities missing or being reloaded**: operations for that
  lock wait and resume on their own; no record is changed because of the
  outage.
- **Lock reset or factory wipe**: all managed slots read empty; RC
  rewrites the planned guests and releases records for codes no longer on
  the lock. No gate requires operator repair.
- **Operator override on a slot being cleared**: a stay that has ended
  loses its override protection; its slot is cleared as stale.
- **Slot excluded while it holds a guest**: the guest is planned elsewhere;
  the excluded slot is never touched again.
- **Keymaster without occupancy attributes** (#1067 item 5): see FR-015.
- **Registry lost or not yet read after a lock-link change**: see FR-031.

## Requirements *(mandatory)*

### Functional Requirements

#### Ownership and permitted refusal grounds

- **FR-001**: RC MUST NOT write, clear, relocate into or adopt any slot
  outside an entry's managed range, or any excluded slot.
- **FR-002**: Inside the managed range RC MUST treat every slot as its own.
  The only operator changes it MUST preserve are the current stay's PIN and
  its check-in/check-out times on the same dates, and only until that stay
  ends. Any other change inside the range MUST be corrected to the plan.
  A PIN that RC has already adopted as a reservation's code is part of the
  plan; this feature does not change how observed codes are adopted.
- **FR-003**: A write, clear, relocation or adoption MAY be refused only on
  these grounds (the **permitted grounds**):
  1. it would act outside the managed range or on an excluded slot;
  2. it would overwrite or clear a current stay's code in the slot that
     holds it, or an operator override (FR-002);
  3. the lock or its Keymaster entities cannot accept the operation right
     now (lock not linked, entities unavailable, or lock unreachable), or,
     for a write, relocation or adoption only, the target slot cannot be
     read to confirm it is safe. An unreadable slot never stops its own
     clear from being attempted (FR-013);
  4. the plan changed between deciding and dispatching the operation, or
     another operation on the same slot is still in flight (the operation
     waits for it, then the plan and slot are checked again).

  Disagreement between RC's persisted records and a fresh read MUST NOT be
  a ground for refusal.
- **FR-004**: No new refusal kind, gate, proof or fallback MAY be added by
  this feature.

#### Clearing stale slots

- **FR-010**: A stale slot MUST be cleared on the refresh that finds it
  stale, whatever code records, seen flags, pending-operation markers,
  holds, adoption state or persisted identity exist for it. Only permitted
  grounds 1, 3 and 4 MAY stop or delay the clear; under ground 4 the slot's
  staleness is decided again against the new plan.
- **FR-011**: A slot pending clear MUST be judged by its fresh read, not
  by its recorded identity alone. If the read shows the code of an
  eligible (current or upcoming) stay, or of any current stay whatever
  the capacity selection, and no different slot is confirmed holding that
  code as the stay's selected slot, the plan MUST select this slot for
  that stay (cancelling the clear and updating it in place, even if its
  dates are outdated) instead of relocating it, so such a stay's only
  working code is never cleared. Each stay keeps exactly one selected
  slot. At full capacity, a current stay kept this way takes precedence
  over upcoming stays: the latest-starting upcoming stay overflows instead,
  and gets its slot when one frees. Otherwise, including when the read
  shows an ended guest's code or the stay's code is confirmed in a
  different selected slot, FR-010 clears the slot without waiting on any
  other slot. If the slot is unreadable, FR-013 applies.
- **FR-012**: A clear the lock does not confirm MUST be retried on every
  later refresh, escalating through the available clear steps (reset, then
  clearing name and PIN directly), until a read shows the slot empty. The
  empty read MUST be independent of RC's own text write (a reset
  read-back or a later refresh read), not the echo of that write; until
  then the clear stays pending and its code reserved. A retry MUST keep the slot's recorded identity and last-read content so
  FR-011 and FR-013 still apply.
- **FR-013**: A slot pending clear that becomes unreadable MUST keep being
  retried on every refresh (#1067 item 1); its last-read code MUST stay
  reserved and MUST NOT affect any other slot. Before each retry, the
  latest plan MUST be checked against the slot's recorded identity and
  last-read content: if the plan now selects that stay for this slot (for
  example after an extension), the clear is cancelled and the slot is
  updated in place once readable, rather than cleared. If the plan selects
  that stay in another slot, the slot is a handoff copy (FR-023).
- **FR-014**: Any code RC reads in a slot, including a code read back after
  a reset, MUST be reserved against re-issue from that moment until a read
  shows the slot without it (#1067 item 3).
- **FR-015**: On Keymaster versions that do not report slot occupancy,
  clear confirmation MUST keep working from the text read-back alone, and
  a wrong confirmation MUST heal on the next read by the rules of FR-012
  and FR-014. No version requirement or new gate is added (#1067 item 5,
  FR-004).
- **FR-016**: A stale slot holding a code that the registry also assigns to
  a live guest elsewhere MUST be cleared like any stale slot; the clear
  MUST NOT release, rotate or re-assign the live guest's code (#1067
  item 4). A copy of an eligible stay's code counts as "elsewhere" only
  when FR-011 confirms it in that stay's selected slot.

#### Writing guest codes

- **FR-020**: For each eligible guest with a planned, readable, empty
  managed slot and a code, RC MUST write the code in that refresh, except
  on a permitted ground.
- **FR-021**: Before the plan is applied, a fresh read of each managed slot
  MUST be authoritative over persisted bookkeeping for that slot (slot
  binding, seen flags, pending-operation markers, holds, aliases).
  Bookkeeping that contradicts the read MUST be corrected in the same
  refresh.
- **FR-022**: Moving a guest's code record to its planned slot MUST depend
  only on the fresh read of the planned slot and the permitted grounds. The
  state of the record's previous slot (held, pending clear, unreadable,
  never written) MUST NOT block it.
- **FR-023**: A slot already holding an eligible guest's own code (the code
  issued to, adopted for or carried by that reservation) MUST be matched to
  that guest before any name, identity or date heuristic, and that code
  MUST NOT be written into a second managed slot (#1044). The only
  exception is a handoff copy: the guest's code left in its previous slot
  (pending clear or unreadable) while the code moves to its selected slot.
  A handoff copy stays reserved, is not a second assignment, never delays
  the write to the selected slot, and is cleared by FR-012 and FR-013 only
  once the code is confirmed in the selected slot. A code reserved
  under FR-014 for another holder MUST NOT be issued to a new guest.
- **FR-024**: A pending-operation marker that no in-flight operation backs
  MUST be resolved from the fresh read within the refresh that finds it. No
  marker MAY outlive one refresh without an operation behind it (#1038).
  A clear retained for retry under FR-012 or FR-013 is not such a marker;
  it persists until a read confirms the slot empty or FR-011 cancels it.
- **FR-025**: An accepted operator request that changes a guest's code
  (such as a forced re-issue) MUST take effect on the next refresh in which
  the lock can accept it, or MUST be reported to the operator as refused
  with a reason. It MUST NOT be dropped silently (#1056).
- **FR-026**: A re-issue hold MUST keep the replaced code reserved until a
  read shows it gone, and MUST NOT block writing the replacement code.

#### Isolating uncertainty

- **FR-030**: An uncertain slot MUST affect only itself: no code is written
  to it (a pending clear is still retried, FR-013),
  its last-read code stays reserved, and it MUST NOT withhold codes for any
  other slot of the entry or for any other entry.
- **FR-031**: When a lock has never been read since the registry was lost
  or since an entry's lock link changed (or a sibling entry on that lock
  failed setup before reading it), issuance MUST NOT wait for that lock's
  first read, on that lock or any other, and lockless entries are never
  affected (P4, P6). Codes are issued immediately and FR-014 reservations
  apply as each slot is read. Once slots are read, RC MUST compare every
  code read on the lock with the codes it has issued, independently of
  registry owners or aliases, and resolve each collision in the refresh
  that finds it, before dispatching any write of the colliding code:
  - if one of the codes is not yet a current stay's working code, that
    code is regenerated before it is written (code generation, not a
    refusal; FR-020 then writes the new code);
  - if stale content holds a current stay's code, the stale slot clears
    (FR-010, FR-016), and the reuse is reported for an operator re-issue,
    because the former guest's PIN still opens the door; the current
    code is not rotated automatically (FR-042);
  - if both are current stays' working codes, neither changes; the
    collision is reported and stays until an operator re-issue (FR-025).

  Each such report MUST appear per slot in diagnostics and as one
  operator notification, shown once, and MUST stay until the reuse is
  resolved or the affected current stays end.

  This adds no exception to the FR-003 grounds
  (maintainer decision, see [Clarifications](#clarifications)).
- **FR-032**: A code-record change that fails the registry's consistency
  check MUST hold back only that record's change, together with any changes
  that depend on it (for example both records of a forced re-issue), so
  that dependent changes commit or are held back as one. Every other record
  and entry in the cycle MUST commit. A held record change is bookkeeping,
  not a refusal ground: it MUST NOT by itself delay or withhold a lock write
  or clear that FR-003 permits, and the record is rebuilt from the read-back
  of that write. Before such a write is dispatched, its code MUST be
  reserved in shared state that every entry's allocation honours, so a
  concurrent cycle cannot issue it elsewhere; the reservation ends only
  when a read taken after the write has settled (acknowledged or failed)
  records the code or shows it absent (FR-014), or, once settled, when
  no configured entry's managed range on that lock covers the slot
  (the R0 reserve-drop rule). The reservation is also persisted
  (FR-040); after a restart, the startup
  read of the lock reserves the code under FR-014. A storage failure is
  not a refusal ground: it never withholds the write and is reported in
  diagnostics. If storage failed and the slot is also unreadable after a
  restart, the code is unknown until that slot is read; a new code that
  collides with it is resolved by the FR-031 comparison, as for any code
  no read has seen. The held change MUST be retried from a fresh
  read or superseded by it on the next refresh (#1054, #1056, #1059).
- **FR-033**: Entries without a lock MUST never be gated by registry or lock
  state (P6, #1073).

#### Persistence and continuity

- **FR-040**: The last read evidence per managed slot (codes seen, which
  slots were unreadable, clears pending) MUST persist across entry reloads
  and Home Assistant restarts (#1067 item 2). When the entry's lock link or
  slot range changes, owner and link bookkeeping for slots no longer
  covered is released as the lock-switch release rules already do, but
  code reservations for those slots stay until a read of that lock shows
  the code absent, or until no entry's managed range on that lock covers
  the slot. A slot outside every managed range is the operator's (P1), and
  a new code colliding with its content is handled like any out-of-range
  code. The link change never waits for the old lock, no read of a lock
  outside the linked locks is added (FR-070), and a reload alone never
  drops a reservation.
- **FR-041**: A current protected stay's code MUST carry across a switch to
  lockless and a later lock add, as delivered in #1075. Direct lock-to-lock
  switches keep their current behaviour.
- **FR-042**: Nothing in this feature MAY rotate or re-issue a code that a
  current stay is using, or clear its working copy (the selected slot, or
  the only slot holding it), except through FR-025 at the operator's
  request. Stale and handoff copies clear once the selected slot confirms
  the code (FR-016, FR-023).

#### Refusal catalog, diagnostics and Repairs

- **FR-050**: The integration MUST keep one documented catalog of refusal
  kinds. Each entry MUST name its permitted ground (FR-003), what resolves
  it, and whether the operator must act.
- **FR-051**: No refusal kind outside the catalog MAY be emitted. Removed
  kinds MUST NOT appear in logs, diagnostics or Repairs.
- **FR-052**: Diagnostics MUST show, per managed slot, the active refusal
  kind (if any), its catalog resolution text and the number of consecutive
  refreshes it has applied.
- **FR-053**: A refusal that applies to a due guest (current, or starting
  within the next day) or to a stale slot for the Repair threshold (two
  consecutive refreshes, as today) MUST raise a Repair that names the
  entry, the slot and the resolution, and never a guest or a code. The
  Repair MUST be removed once the refusal resolves. Any other refusal MUST
  be logged as a warning (FR-054) and shown in diagnostics (FR-052), and
  MUST raise the Repair once its guest becomes due. A stale slot whose
  clear is dispatched but stays unconfirmed counts as refused for this
  rule, and its Repair is removed once a read confirms the clear.
- **FR-054**: Each refusal MUST be logged once per slot, operation and kind
  change, not on every refresh.

#### Rule inventory

- **FR-060**: The plan stage MUST produce a complete inventory of every rule
  that can refuse, delay or withhold a write, clear, relocation or adoption,
  checked against the source on main at that time. For each rule it MUST
  record: what it guards against; whether that has happened in practice or
  can only happen after a lock reset or manual repair; which production
  incidents it blocked; and a keep, simplify or remove decision justified
  by the policy. [Appendix A](#appendix-a-inventory-seed) seeds it.
- **FR-061**: A rule decided "remove" MUST be deleted together with its
  refusal kinds. A rule decided "simplify" MUST be reduced to the permitted
  grounds. Tests MUST cover the behaviour that remains; tests that only
  assert a removed refusal MUST be removed or turned into tests of the new
  behaviour.
- **FR-062**: Each implementation PR MUST update the inventory's status for
  the rules it changes.

#### Name-based lock addressing

- **FR-070**: The slot-change listener, the startup readability check and
  the slot state handlers MUST resolve Keymaster entities only through the
  entry's linked lock. Their lock-name-based fallbacks MUST be removed.
- **FR-071**: The Keymaster override setup step that does nothing without a
  linked lock MUST be removed or merged into the linked-lock setup.
- **FR-072**: FR-070 and FR-071 MUST cause no user-visible change.

#### Delivery

- **FR-080**: Implementation MUST be delivered as several small PRs, one per
  phase in [Delivery Phases](#delivery-phases), never one combined PR. A
  phase MAY split into more PRs; two phases MUST NOT share one PR.
- **FR-081**: Each implementation PR MUST be releasable on its own, keep the
  full test suite passing, add regression tests for the incidents its phase
  names, and include a release note when behaviour changes for users.
- **FR-082**: Each implementation PR SHOULD stay under about 600 changed
  lines of production code, excluding tests. A phase expected to exceed that
  MUST be split.

### Key Entities

- **Managed slot**: a slot in the entry's range and not excluded; has a
  fresh read (content or uncertain), a plan action, and at most one active
  refusal.
- **Slot read evidence**: the codes seen in each managed slot of a lock,
  which slots were uncertain, and which clears are pending; persisted per
  entry and lock (FR-040).
- **Code record**: the registry's record of a code and the reservations
  (owners) it is assigned to, with their lock and slot. Bookkeeping, never
  ground for refusal (FR-003).
- **Pending-operation marker**: a record that an operation on a slot is in
  flight; valid only while that operation is (FR-024). A clear retained
  for retry is tracked separately and persists until confirmed.
- **Operator override**: the current stay's PIN or times changed outside
  RC; protected until the stay ends (FR-002).
- **Refusal catalog entry**: kind, permitted ground, resolution, and
  whether operator action is needed (FR-050).

## Delivery Phases

Each phase is one or more small PRs (FR-080). Phases 1 to 3 are the
highest value and come first. Phase 6 comes after the removals so the
catalog documents the final set. Phase 7 is independent and may land at
any time. The plan stage MAY reorder phases where a dependency requires it
but MUST keep them separate.

| Phase | Scope | Requirements | Incidents |
|-------|-------|--------------|-----------|
| 1. Clears always land | Stale clear unconditional, retry with escalation (also when unreadable), read-back reservation, stale copy of a live code, read-back-only confirmation | FR-010 to FR-016 | #1042, #1049, #1059, #1066 |
| 2. Persist read evidence | Reserved codes and pending clears survive reload and restart | FR-040 | #1067 item 2 |
| 3. Isolate uncertainty | Unreadable and uncleared slots affect only their own scope; no first-read wait | FR-030, FR-031, FR-033 | #1054, #1066 |
| 4. Fresh read decides writes | Remove bookkeeping refusals on relocation and writes; fold the fallback path into the single decision | FR-020 to FR-023 | #1034, #1036, #1039, #1044, #1046 |
| 5. Markers and registry scope | Unbacked pending markers resolve; registry check failures scope to one record; requests never dropped | FR-024 to FR-026, FR-032 | #1038, #1054, #1056, #1059 |
| 6. Refusal catalog | Catalog, diagnostics, Repairs, docs | FR-050 to FR-054 | all |
| 7. Name-based cleanup | Remove lock-name fallbacks and the no-op setup step | FR-070 to FR-072 | #1076 follow-up |

Phases 4 and 5 are each expected to need more than one PR (for example,
relocation refusals separately from the release proofs they feed).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: For each of the 12 incidents (#1034, #1036, #1038, #1039,
  #1042, #1044, #1046, #1049, #1054, #1056, #1059, #1066), a regression
  scenario reproducing the reported layout passes: 12 of 12 reach the
  expected outcome (guest code on the lock, or stale slot cleared) within
  one refresh after the lock is readable.
- **SC-002**: In every regression scenario, a stale slot is cleared within
  one refresh when the lock accepts the clear, and its clear is retried on
  100% of refreshes until a read confirms it.
- **SC-003**: In every regression scenario, each eligible current or next
  guest has their code on the lock within one refresh, unless the lock
  rejects the write or a permitted ground applies.
- **SC-004**: With one uncertain or uncleared slot, or one failing record
  change, 0 codes are withheld from other slots or other entries, and a
  failing record change withholds no code write that FR-003 permits.
- **SC-005**: No refusal affecting a due guest or a stale slot applies for
  more than two consecutive refreshes without a Repair; every other refusal
  is visible in the log and diagnostics from its first refresh. 0 refusals
  repeat silently.
- **SC-006**: The number of distinct refusal kinds (29 write and
  clear kinds plus whole-cycle withholding causes on main at `d6a5aa4`)
  drops to at most 10, each with a documented resolution.
- **SC-007**: The rules in Appendix A shrink by at least 30% in size, and
  no new gate is added.
- **SC-008**: Across a reload or restart during a pending clear, with
  writable storage, 0 reserved codes and 0 pending clears are lost.
- **SC-009**: Across all phases' regression scenarios, 0 current stays
  lose their working code, and 0 operator overrides, out-of-range codes or
  excluded slots are overwritten or cleared.
- **SC-010**: 0 lock-name-derived Keymaster entity IDs remain in the
  integration.
- **SC-011**: The work lands as at least one PR per phase (7 or more),
  each within FR-082's size target or split.

## Appendix A: Inventory Seed

Seeded from issue #1050's list and checked against main at `d6a5aa4`. The
plan stage completes it (FR-060). "Seen" says whether the guarded
situation has happened in practice; "lock reset" means it only arises when
the lock needs a reset or manual repair anyway. Proposed decisions are
defaults the plan may revise, with justification.

### Write, relocation and adoption refusals

| Kind | Guards against | Seen | Blocked in production | Proposed |
|------|----------------|------|-----------------------|----------|
| `adoption_pending` | Issuing a code that may sit on an unread lock | After registry loss or link change | #1038, #1054, #1066 | Remove; per-slot reservation only (FR-030, FR-031) |
| `adoption_barrier` | Issuing before a re-linked lock is read | After link change | None reported | Remove (FR-031) |
| `adoption_conflict` | Two entries recording the same code | Rare, manual copying | None reported | Simplify: reserve for both, block nothing else |
| `target_fenced` | Writing over an operation in flight | Only as leftover markers | #1036, #1038 | Simplify (FR-024) |
| `target_claimed` | Writing a slot another record claims | Only as stale records | #1036, #1038, #1046 | Remove (FR-021) |
| `target_not_free` | Overwriting slot content | Yes | None (correct) | Simplify: only a current stay's code or an override (ground 2); stale content clears (FR-010) |
| `target_unmanaged` | Writing outside the range or an unreadable slot | Yes | None (correct) | Keep, grounds 1 and 3 |
| `source_held` | Moving a record whose old slot has a hold | Stale records | #1039 | Remove (FR-022) |
| `source_pending_clear` | Moving a record while its old slot clears | Yes, harmless | #1046 | Remove (FR-022) |
| `source_unreadable` | Moving a record whose old slot is unreadable | Rare | None reported | Remove (FR-022) |
| `slots_unreadable` | Duplicating a code hidden in an unreadable slot | Rare | None reported | Simplify: reserve that slot's code (FR-030) |
| `code_observed` | Writing a code already on the lock | Yes | None reported | Simplify: match guest to that slot (FR-023) |
| `owner_unfenced` | Moving a record never written by RC | Adopted records | #1034, #1036 | Remove |
| `owner_observed` | Moving a record marked seen | Stale flags | #1036 | Remove (FR-021) |
| `owner_shared` | Moving a record shared by bookings | Same-guest bookings | #1044 | Simplify (FR-023) |
| `owner_held` | Writing while a re-issue hold stands | After re-issue | None reported | Simplify (FR-026) |
| `owner_missing`, `owner_unbound`, `owner_invalid`, `owner_other_slot` | Writing for a record in the wrong place | Stale records | #1044 | Remove; record follows the plan |
| `owner_other_lock` | Writing a record of another lock | After link change | None reported | Simplify per #1075 carry |
| `owner_changed` | Owner changed mid-dispatch | Concurrency | None reported | Keep, ground 4 |
| `rebind_hold` | Losing work across a lock rebind | After link change | None reported | Remove unless plan finds a live case |
| `relocation_commit_refused`, `relocation_evidence_failed` | Side effects of gated relocation | Yes | #1036 | Remove with the relocation gates |
| `intent_unavailable` | Writing without a protected authorization | Yes | #1046 | Simplify into ground 3 |
| `slot_unreadable` | Re-issuing into a slot it cannot read | Yes | None reported | Keep, ground 3; request reported, never dropped (FR-025) |
| `capability_unavailable`, `entry_not_verified`, `observation_not_current` | Keymaster not ready or lock not linked | Yes | None (correct) | Keep, ground 3 |
| `registry_unavailable`, `safety_history_invalid` | Registry not ready or inconsistent | After storage problems | None reported | Simplify (FR-032, FR-033) |
| `desired_slot_not_matched` | Planner could not pair an occupied slot | Rare | None reported | Review in plan |

### Clear refusals

| Kind | Guards against | Seen | Blocked in production | Proposed |
|------|----------------|------|-----------------------|----------|
| `code_owner_current` | Clearing a slot a current stay owns | Stale fingerprints | #1046, #1049 | Already removed on main; keep removed |
| Persisted-identity clear owner | Clearing under an unrelated identity | Stale identity | #1042 | Fixed; keep covered by FR-010 |
| `protected_active_pending_clear` | Clearing a current stay's slot | Yes | None reported | Simplify (FR-011) |
| Unreadable pending clear not retried | Clearing a slot it cannot see | Yes | #1067 item 1 | Remove (FR-013) |
| Clear without PIN fallback | n/a (missing step) | Yes | #1066 | Fixed in #1067; keep (FR-012) |

### Cycle and issuance withholding

| Rule | Guards against | Seen | Blocked in production | Proposed |
|------|----------------|------|-----------------------|----------|
| Adoption gate on unreadable slot | Issuing a code hidden in an unreadable slot | Yes | #1066 | Simplify to that slot (FR-030) |
| Adoption gate on unmatched code | Issuing over an unknown code | Yes | #1066 | Removed in #1067; keep removed |
| Lock hold for unread sibling | Issuing while a sibling never read its lock | Setup failures | None reported | Remove (FR-031) |
| `protective_unknown` cycle withhold | Committing unprovable registry changes | Yes | #1038, #1054, #1056 | Simplify to one record (FR-032) |
| `snapshot_transition_invalid`, `owner_transition_*` | Invalid record moves in a snapshot | Yes | #1056, #1059 | Simplify to one record (FR-032) |
| Release guard: `unverifiable_original_keymaster`, `unverifiable_lock` | Releasing a record without proof of its lock | Yes | #1042, #1059 | Simplify: fresh read decides (FR-021) |
| Release guard: `code_still_programmed` | Releasing a code still on the lock | Yes | None (correct) | Keep: reservation, not refusal |
| Release proofs, sibling fences, unfenced relocation proofs | Proving a record may leave its slot | Yes | #1034 | Remove with FR-021, FR-022 |
| Lockless gating | Issuing without a ready registry | Yes | #1005 | Removed in #1073; keep removed |
| `code_unavailable` plan outcome | None; a guest has no code because issuance was withheld | Yes | #1042, #1054, #1059 | Simplify: only when no code can be generated at all |

### Source anchors for the plan stage

The plan stage starts from these areas on main: the operation fences,
owner fallback and owner relocation (with their evidence), stale clear,
ownership reports, slot read truth and operation validation; in the
allocator, adoption and adoption barriers, lock holds, re-issue holds,
sibling fences, the protection gate, release guard, owner release proofs,
snapshot owner transitions, unfenced relocation and registry safety
transitions; in the coordinator helpers, the adoption gate, unreadable
slots and withheld cycles; and the write and clear refusal catalog. The
name-based fallbacks for FR-070 are in the Keymaster feedback listener,
startup readability and state handlers; the no-op step for FR-071 is the
Keymaster override setup in the coordinator setup shell.

## Assumptions

- A refresh runs at the entry's normal update interval; "within one
  refresh" means by the end of the first refresh after the triggering
  condition, given a readable lock that accepts the operation.
- The existing two-refresh Repair threshold stays the threshold for
  FR-053.
- A copy of a guest's own code left in its previous slot while that
  slot's clear is pending is acceptable (FR-023); it opens the door only
  for the same guest and is cleared by FR-012 and FR-013.
- Baselines for SC-006 and SC-007 are measured on main at `d6a5aa4`
  (the write and clear catalog lists 29 kinds; the Appendix A modules total
  about 6,300 lines).
- Keymaster remains the only lock backend; the policy applies per entry and
  per lock.
- Release notes follow the repository's reno process.

## Out of Scope

- New operator services, options or Repairs beyond FR-053.
- Changes to code generation, slot planning order, or check-in tracking,
  except where FR-011 keeps a current stay's working code and FR-023
  requires matching by held code.
- Lock backends other than Keymaster.
- Code continuity for a direct switch from one lock to another (FR-041).
