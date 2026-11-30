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
   Submit. The result is VERIFIED, the owners (including observed aliases and
   a forced-release hold) are kept with their lock key moved from
   `front_door` to Front Door's Keymaster entry ID, an owner left under an
   earlier lock's name is released, an audit attestation over the moved
   references is recorded and no code is cleared or reissued. An owner
   observed on the lock is re-fenced on the next cycle. Repeat via Options
   with an unrelated option changed. Before the Submit, the unlinked entry's
   codes stay reserved and are never issued to another entry (FR-008a).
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
11. **Dev-build self-heal (US4, SC-004, FR-015a)**: Fixtures for linked
    entries with a missing, blank, matching and mismatched copy, a linked
    entry whose owners, aliases and fences are keyed by lock name, an
    unlinked entry, a lockless entry with a leftover copy, and an existing
    `keymaster_selector_repair_*` issue. After one setup: the runtime names
    are derived with no commit, the name-keyed entry's lock-bound tracking is
    released by one heal commit with no notice and no service call, and the
    codes still on its lock are adopted again under the Keymaster entry ID.
    The selector issue is deleted and the other states are preserved. A
    linked Keymaster entry with a blank `lockname` makes no commit and keeps
    codes withheld. With the store not ready, the heal retries on refresh and
    codes stay withheld. A pending new entry saved through Options loses its
    pending key.
12. **Rename (US5.1, SC-007)**: Change Keymaster `lockname` on a linked entry
    with owners, an observed alias, a forced-release hold and a pending
    clear. Exactly one reload is scheduled and no registry commit happens:
    every owner, fence and reference is unchanged. Codes are withheld until
    the reload, then resume under the new entity names. The RC reload's own
    config-entry signal schedules no further reload.
13. **Duplicate titles and slugs (US5.2, edge case)**: Labels get a suffix. A
    lock-name service call refuses with `ambiguous_lock` when the name maps to
    two linked Keymaster entries.
14. **Removed target (US5.3, FR-006a, FR-016)**: Delete the linked Keymaster
    entry. A fixable Repair appears and Options shows "Front Door (removed)".
    Saving unchanged is accepted. A new Keymaster entry with the same name is
    not selected.
15. **Strings (SC-006)**: The translation test passes and no shipped string
    mentions attestation, the second selector or the selector Repair.
