<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Validating Slot Gate Simplification

## Commands

Run from the repository root:

```bash
uv run pytest tests/ -x -q
uv run ruff check custom_components/ tests/
uv run --extra test mypy --show-error-codes custom_components/ scripts/ tests/
uv run reno lint
prek run --all-files
```

Targeted runs while working on a phase:

```bash
uv run pytest tests/integration/test_slot_gate_incidents.py -q
uv run pytest tests/integration/test_stale_slot_clear*.py tests/integration/test_slot_read_truth.py -q
uv run pytest tests/integration/test_owner_slot_relocation.py tests/integration/test_registry_protective_unknown.py -q
uv run pytest tests/unit/test_state_handlers.py tests/unit/test_startup_readability.py -q
```

## Fixture rules

- Use only synthetic data:
  - lock names `front_door`, `back_door` and `side_gate`;
  - guests named `Guest A` to `Guest F`;
  - 4-digit codes from `1111` to `9999` that are chosen per test;
  - slots 10 to 15 in a range of 6.
- Copy nothing from production logs, diagnostics or issue attachments.
  Each scenario rebuilds the reported *layout* (which slot holds what,
  and which records exist) from the issue's description only.
- Build the Keymaster lock with the shared helpers in
  `tests/integration/helpers.py` and `tests/verified_route_fake.py`.
  Drive refreshes through the coordinator, not through private
  functions, so each scenario passes through every gate on the path.

## Incident replay scenarios

Each scenario is a test in `tests/integration/test_slot_gate_incidents.py`,
named `test_incident_<number>_<short>`. The PR that fixes the layout
adds the test (FR-081). Every scenario asserts all of these:

- the expected outcome within one refresh of a readable lock (SC-001);
- no code withheld from another slot or entry (SC-004);
- no current stay losing its working code (SC-009);
- no refusal kind outside the catalog in logs or diagnostics (FR-051).

<!-- markdownlint-disable MD013 -->

| # | Incident | Synthetic layout | Expected outcome | PR |
|---|----------|------------------|------------------|----|
| 1 | #1034 | Guest A's code was adopted in slot 11, which has no fence. The plan moves Guest A to slot 12. | Slot 12 gets the code, and slot 11 is cleared as a handoff copy once slot 12 confirms | 4e |
| 2 | #1036 | Guest B is planned for empty slot 12. Stale bookkeeping lingers from an earlier cycle: a fence, a seen flag and a claim by an ended record. | Slot 12 gets Guest B's code in the same refresh, and the bookkeeping is corrected | 4a |
| 3 | #1038 | Slot 13 has a pending allocation fence with no operation behind it | The fence is resolved from the read within the refresh. Guest C gets a code. | 5a |
| 4 | #1039 | An operator code sits in Guest A's old slot 11. The plan moves Guest A to slot 12. | Slot 12 is written. Slot 11 is stale, so it is cleared (P1). | 4e |
| 5 | #1042 | Slot 14 is stale under a persisted identity that belongs to an unrelated booking | Slot 14 is cleared on the first refresh | 1b |
| 6 | #1044 | Guest D has two same-name bookings, and slot 10 holds Booking 1's code | Slot 10 is matched to Booking 1. Booking 2 gets another slot, and no code is in two slots. | 4d |
| 7 | #1046 | A ledger record binds Guest E to slot 15, but slot 15 reads empty | Guest E's code is written to its planned slot, and the record follows | 4e |
| 8 | #1049 | Slot 11 holds a stale duplicate of Guest A's PIN, and slot 12 confirms Guest A | Slot 11 is cleared, and Guest A's code is not rotated | 1b |
| 9 | #1054 | After upgrade, a dead record sits on a cleared slot. The snapshot transition fails every refresh. | Only that record is held. Every other guest gets a code, and other entries are unaffected. | 5b, 5c |
| 10 | #1056 | A forced re-issue for Guest B, where one released owner fails the transition check | The re-issue applies on the next refresh, or is reported with a catalog kind. It is never dropped. | 5e |
| 11 | #1059 | An expired managed slot plus a protected adoption whose lock is unproven | The expired slot clears, the adoption follows the read, and reconciliation proceeds | 1b, 4g |
| 12 | #1066 | A stale managed slot whose clear the lock never confirms, and an unreadable slot on the same lock | The clear retries and escalates every refresh. Issuance continues for the other slots. The unreadable slot reserves only its own code. | 1a, 3a |

<!-- markdownlint-enable MD013 -->

### Follow-up checks from #1067 and earlier PRs

13. **Unreadable pending clear (#1067 item 1, FR-013)**: A slot pending
    clear becomes unreadable. The clear is retried every refresh, and
    its last code stays reserved. If the plan then selects the stay the
    slot shows, the clear is cancelled (PR 1a).
14. **Restart during a pending clear (#1067 item 2, SC-008)**: Reload
    the entry, then restart Home Assistant, while a clear is pending.
    The pending clear and the reserved code survive both (PR 2).
15. **Reset read-back (#1067 item 3, FR-014)**: A reset reads back code
    `4321`. Code `4321` is not issued to any entry until a read shows it
    gone (PR 1c).
16. **Stale copy of a live code (#1067 item 4, FR-016)**: The stale slot
    clears, and the live guest's code and record are untouched (PR 1b).
17. **Text-only confirmation (#1067 item 5, FR-015)**: On a Keymaster
    version that does not report occupancy, a wrong empty echo is
    healed on the next read (PR 1b).
18. **No first-read wait (FR-031)**: Registry lost and lock never read.
    Codes are issued immediately. When the first read shows a collision,
    it is handled by each of the three R0 rules, one test per rule.
    A lockless entry is unaffected throughout (PR 3b, 3c).
19. **Storage failure (FR-032)**: The Store save raises. The write is
    still dispatched, and diagnostics show `storage_unavailable`
    (PR 2, 5d).
20. **Lock-link carry (#1075, FR-041)**: A switch to lockless and then a
    lock add keep the current stay's code. An out-of-range reservation
    is dropped (PR 2).
21. **Lockless entry (#1073, FR-033)**: With the registry unverified, a
    lockless entry still gets codes (PR 3c).
22. **Name-based cleanup (#1076 follow-up, FR-070 to FR-072)**: Rename
    the Keymaster lock. Listeners, startup readability and slot handlers
    still resolve through the linked lock, and no entity ID derived from
    the lock name is built (PR 7).
23. **Repair (FR-053)**: A due guest is refused `slot_unreadable` for
    two refreshes. One `door_code_missing` Repair is raised with reason
    `slot_unreadable` and its resolution. It names the entry and slot
    but no guest or code, and it is removed when the slot reads. A due
    guest whose write is dispatched but never confirmed (the lock is
    offline) still raises it. A stale slot whose clear stays
    `clear_unconfirmed` for two refreshes raises the
    `stale_slot_not_cleared` text (PR 6b).

## Manual smoke test

This test is optional and runs on a development instance.

1. Link an entry to a Keymaster test lock with a range of 4 slots.
2. Add a calendar event that ended yesterday. Put its code by hand in
   the first managed slot.
3. Refresh. The slot clears within one refresh.
4. Add a current event. It gets a code within one refresh.
5. Download the diagnostics. Each slot row shows `refusal_kind: null`.
