<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Validating the Single Keymaster Lock Selector

## Commands

Run from the repository root:

```bash
uv run pytest tests/ -x -q
uv run ruff check custom_components/ tests/
uv run --extra test mypy --show-error-codes custom_components/ scripts/ tests/
uv run reno lint
uv run pre-commit run --all-files
```

Targeted runs while working on a phase:

```bash
uv run pytest tests/unit/test_lock_link.py tests/unit/test_registry_lock_link_rules.py -q
uv run pytest tests/integration/test_lock_choice.py tests/integration/test_lock_link_transition.py -q
uv run pytest tests/unit/test_config_flow.py tests/unit/test_config_flow_schemas.py -q
```

## Scenarios (each maps to an automated test)

1. **New entry with a lock (US1, SC-003)**: Two Keymaster entries exist.
   Create an entry selecting "Front Door". After setup, the tuple is
   VERIFIED(front), no Repair exists, the pending key is gone and a
   reservation gets a code. Restart and the result is the same.
2. **New calendar-only entry (US1.3, US1.4)**: Select "No lock / calendar
   only", with and without Keymaster installed. No tuple or pending key is
   stored, the entry is calendar-only and there are no Repairs.
3. **Upgrade one-click (US2, SC-002)**: A v4.0.3 config with
   `keymaster_entry_id: front_door` and ledger owners, some unfenced. A
   fixable Repair appears. Open Fix: one field with Front Door pre-selected.
   Submit. The result is VERIFIED, the owners are kept, an audit attestation
   is recorded and no code is cleared or reissued. Repeat via Options with an
   unrelated option changed.
4. **Upgrade ambiguous or no match (US2.5)**: The default is `decide_later`.
   Saving unrelated Options keeps the entry unlinked and the Repair open.
5. **Upgrade choosing another lock (US2.7)**: Choose Back Door. This is
   handled as a switch: the legacy owners are released, the notice is shown
   and Front Door is never contacted.
6. **Switch with active codes, lock A offline or removed (US3, SC-005)**:
   Linked to A with fenced owners, a pending clear, a slot exclusion and a
   forced-release hold. Select B. One commit happens, with no service calls
   to A. E has no lock-bound owners or fences left. Tombstones are
   `association_released`. Another entry on A is untouched. Exactly one
   notice is shown and B receives codes. With a dispatch to A stalled, the
   switch still commits at once. When that dispatch later completes, it is
   rejected as `operation_invalidated_after_dispatch` and records nothing.
7. **Remove the lock (US3.4)**: Linked to A, select lockless. Same release
   and notice. No notice is shown when nothing was tracked.
8. **Unchanged save (US3.5)**: No transaction and no notice.
9. **Registry not ready or entry unloaded**: A lock change is rejected with
   `association_unavailable` while the store is not ready. An unrelated save
   with the lock unchanged succeeds. With the store ready but the RC entry
   unloaded, a lock change commits and applies on the next load.
10. **Interrupted switch (FR-013)**: The store commit succeeds and
    `async_update_entry` is not run, and another RC entry named in the chain
    has been deleted. On the next setup the reconcile projects the tuple and
    drops E's `CONF_EXCLUDED_SLOTS`, because the replayed change is a switch.
    Nothing is double-attributed and no tracking for A remains. Codes stay
    withheld until then.
11. **Dev-build self-heal (US4, SC-004)**: Fixtures for linked entries with a
    missing, blank, matching and mismatched copy, an unlinked entry, a
    lockless entry, and an existing `keymaster_selector_repair_*` issue. After
    one setup: the copies are derived, owners and fences on mismatched copies
    are re-keyed, the selector issue is deleted and the other states are
    preserved. A linked Keymaster entry with a blank `lockname` makes no
    commit and keeps codes withheld. A pending new entry saved through
    Options loses its pending key.
12. **Rename (US5.1)**: Change Keymaster `lockname` on a linked entry with
    owners and a pending clear. Exactly one reload is scheduled and the re-key
    commits. If the re-key fails, no reload loop occurs and the next refresh
    retries.
    An attested, unfenced v4.0.3 owner confirmed before the rename has an
    allocation fence afterwards and can still be released. Forced-release
    holds carry the new name and still match their slot on the renamed
    lock. Two owners sharing one code and slot are
    re-keyed without rejection. A switch or re-key
    whose observed alias shares code and slot with another entry's owner on a
    different lock is accepted.
    Owners, aliases and fences carry the new name. The pending clear survives
    and codes resume.
13. **Duplicate titles and slugs (US5.2, edge case)**: Labels get a suffix. A
    lock-name service call refuses with `ambiguous_lock` when the name maps to
    two linked Keymaster entries.
14. **Removed target (US5.3, FR-006a, FR-016)**: Delete the linked Keymaster
    entry. A fixable Repair appears and Options shows "Front Door (removed)".
    Saving unchanged is accepted. A new Keymaster entry with the same name is
    not selected.
15. **Strings (SC-006)**: The translation test passes and no shipped string
    mentions attestation, the second selector or the selector Repair.
