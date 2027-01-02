<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Simplify Slot Gates

All findings were checked against `main` at `efe6da6`, the merge of the
spec (#1077). Its code matches `d6a5aa4`, the merge of #1076, and
includes #1073, #1074, #1075 and #1076. Paths are relative to
`custom_components/rental_control/`. Symbols are cited by module and
function, with line numbers from that commit. Line numbers go stale as
PRs land, but symbol names do not.

## R0: Maintainer decisions (binding)

These decisions are confirmed. Research below builds on them and does
not reopen them.

- **FR-031, no first-read wait**: issuance never waits for a lock that
  has not been read since registry loss, a link change, or a sibling's
  failed setup. Codes are issued immediately. Each code read later is
  compared with issued codes, and each collision is resolved by the
  spec's three rules:
  - If a code is not yet any current guest's working code, regenerate
    it.
  - If an old slot holds a current guest's code, clear the old slot and
    report it.
  - If both codes belong to current guests, change neither and report
    it.
- **FR-011, full capacity**: the latest-starting upcoming stay
  overflows.
- **FR-032, storage**: a storage failure never blocks a write. It is
  reported in diagnostics.
- **FR-040, reservations**: a reservation for a slot outside every
  managed range on that lock is dropped.
- **Policy P1 to P7** from the spec binds every decision.

## R1: Method and counting rules

The inventory in [R2](#r2-rule-inventory) lists every rule on `main`
that can refuse, delay or withhold any of these:

- a write, clear, relocation or adoption;
- a whole cycle, or issuance for a whole entry.

It starts from the spec's Appendix A seed and adds rules found by
reading these areas:

- the write path: `shell_apply`, `keymaster_operations`,
  `keymaster_operation_validation` and `keymaster_operation_fences`;
- relocation and fallback: `keymaster_owner_relocation*` and
  `keymaster_owner_fallback*`;
- the clear path: `shell_apply_clear`, `keymaster_stale_clear` and
  `keymaster_services`;
- the planner: `reconciliation/desired*`;
- the coordinator helpers: `code_allocation`, `adoption_gate`,
  `unreadable_slots`, `withheld_cycles`, `rotation_guard` and
  `door_code_alerts`;
- the allocator.

Decisions mean:

- **Keep**: the rule stays as it is. It rests on a permitted ground
  (FR-003), or it is not a refusal at all (a reservation or report).
- **Simplify**: the rule stays, reduced to a permitted ground or turned
  into a reservation or report. Its refusal kind is merged into a catalog
  kind or dropped.
- **Remove**: the rule and its refusal kinds are deleted (FR-061).
- **Kept removed**: #1067 or #1073 already removed the rule. A
  regression test pins it.

"Seen" means either the guarded situation happens in practice, or
"lock reset" (it arises only after a lock reset or manual repair).
"Incidents" lists the production incidents that the rule blocked.

The **PR** column names the implementation PR from
[plan.md](plan.md#implementation-prs) that changes the rule. The
**Status** column is the FR-062 tracker. Each implementation PR updates
it from `planned` to `done (#PR)`.

## R2: Rule inventory

### R2.1 Write and relocation refusals

<!-- markdownlint-disable MD013 -->

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| W01 | `target_unmanaged` | `keymaster_owner_relocation_evidence._observe` (209); `keymaster_stale_clear.in_managed_range` (82) | Acting outside the range or on an excluded slot | Yes | None (correct) | Keep | 1 / FR-001 | 6a | planned |
| W02 | `target_not_free` | `event_overrides_helpers/shell_apply._apply_set_locked` (156, `_slot_confirmed_empty` at 167); `_observe` | Overwriting slot content | Yes | None (correct) | Simplify: refuse only if the slot holds a current stay's code or an operator override. Other content is stale, so it is cleared (FR-010) or updated in place (FR-011). | 2 / FR-002 | 4f | planned |
| W03 | `capability_unavailable` | `keymaster_owner_relocation.async_relocate_owner_for_set` (94); `shell_apply_clear._apply_expired_clear` (109) | Keymaster cannot take the operation | Yes | None (correct) | Simplify: merge into `lock_unavailable` | 3 | 6a | planned |
| W04 | `entry_not_verified` | `evaluate_relocation` (58); `keymaster_slot_read_truth.evaluate_slot_reads` (97) | Lock link not verified | Yes | None (correct) | Simplify: merge into `lock_unavailable` | 3 | 6a | planned |
| W05 | `observation_not_current` | `_observe`; `evaluate_slot_reads` | Keymaster entities stale or unloaded | Yes | None (correct) | Simplify: merge into `lock_unavailable` | 3 | 6a | planned |
| W06 | `intent_unavailable` | `keymaster_operations.async_prepare_verified_operation_intent` (142–218); `keymaster_operation_validation._authorization_inputs` (34–96); `keymaster_owner_relocation` (46) | Writing without a verified lock lifecycle | Yes | #1046 | Simplify: keep the lifecycle, association and entity checks (ground 3). Drop the need for ledger references, for `owner_slot == slot`, and for a ready protected snapshot or token. Merge into `lock_unavailable`. | 3 / FR-021, FR-032 | 4f | planned |
| W07 | `registry_unavailable` | `keymaster_owner_relocation_evidence._owner_refusal` (111); `keymaster_owner_fallback_evidence._allocator_refusal` (115) | Registry lost or not ready | Storage problems | None reported | Remove as a write refusal. Report in diagnostics only. | FR-032, FR-033 | 4e | planned |
| W08 | `adoption_pending` (write path) | `_owner_refusal` (uses `_pending_adoption`, `_readoption_barriers` and `recovery.adoption_blocks`) | Writing before a lock's first read | Registry loss, link change | #1038, #1054, #1066 | Remove | FR-031 | 4e | planned |
| W09 | `owner_shared` | `_owner_refusal` | Moving a record shared by bookings | Same-guest bookings | #1044 | Simplify: the planner's code-owned match decides (FR-023). Kind dropped. | FR-023 | 4e | planned |
| W10 | `owner_invalid` | `_owner_refusal`; `_safety_refusal` (266) | Record malformed | Stale records | #1044 | Remove. The record follows the plan. | FR-021 | 4e | planned |
| W11 | `owner_other_lock` | `_owner_refusal` | Record bound to another lock | Link change | None reported | Simplify: #1075 carry and the FR-040 release rules keep the record. Kind dropped. | FR-040, FR-041 | 4e | planned |
| W12 | `owner_observed` | `_owner_refusal` (`lock_observed`) | Moving a record marked seen | Stale flags | #1036 | Remove | FR-021 | 4e | planned |
| W13 | `owner_unfenced` | `_safety_refusal`; `keymaster_owner_fallback_evidence._stale_fences` (204, 208) | Moving a record RC never wrote | Adopted records | #1034, #1036 | Remove | FR-022 | 4e | planned |
| W14 | `owner_missing`, `owner_unbound`, `owner_other_slot` | `event_overrides_helpers/set_refusals.ledger_refusal_reason` (105); `evaluate_relocation` | Record in the wrong place | Stale records | #1044 | Remove. The write binds the record to the planned slot. | FR-021 | 4e | planned |
| W15 | `owner_held` | `keymaster_owner_relocation_evidence._claim_refusal` (166); `_stale_sightings` (303) | Writing while a re-issue hold stands | After re-issue | None reported | Simplify: the hold keeps the replaced code reserved only | FR-026 | 5e | planned |
| W16 | `target_claimed` | `_claim_refusal`; `_stale_sightings` (314) | Writing a slot another record claims | Stale records | #1036, #1038, #1046 | Remove | FR-021 | 4e | planned |
| W17 | `source_held` | `_claim_refusal` (`reserves_source_code` at 146); `_stale_sightings` (307) | Moving a record whose old slot holds its code | Stale records | #1039 | Remove. The old slot is a handoff copy (FR-023). | FR-022 | 4e | planned |
| W18 | `code_observed` | `keymaster_owner_relocation_evidence._slot_refusal` (239) | Writing a code already on the lock | Yes | None reported | Simplify: match the guest to that slot (FR-023), or resolve as a collision (FR-031). Never refuse. | FR-023, FR-031 | 4d | planned |
| W19 | `source_unreadable` | `_slot_refusal`; `_stale_fences` (210) | Moving a record whose old slot is unreadable | Rare | None reported | Remove | FR-022 | 4e | planned |
| W20 | `slots_unreadable` | `_slot_refusal` | A code hidden in an unreadable slot | Rare | None reported | Simplify: reserve that slot's last-read code (FR-014, FR-030) | FR-030 | 4e | planned |
| W21 | `safety_history_invalid` | `_safety_refusal`; `evaluate_slot_reads` | Registry history inconsistent | Storage problems | None reported | Simplify: hold back only that record (FR-032). Never a write refusal. | FR-032 | 5c | planned |
| W22 | `rebind_hold` | `_safety_refusal` (association rebind hold) | Losing work across a lock rebind | Link change | None reported | Remove. No live case: the rebind history stays in the registry, and the slot write does not need it. | FR-021 | 4e | planned |
| W23 | `target_fenced` | `_safety_refusal`; `_stale_fences` (180–188) | Writing over an operation in flight | Only leftover markers | #1036, #1038 | Simplify: refuse only while an in-flight operation backs the fence | 4 / FR-024 | 5a | planned |
| W24 | `source_pending_clear` | `_safety_refusal`; `_stale_fences` (202) | Moving a record while its old slot clears | Yes, harmless | #1046 | Remove | FR-022 | 4e | planned |
| W25 | `relocation_evidence_failed` | `keymaster_owner_relocation` (54, 85) | Evidence build error | Yes | #1036 | Remove with the relocation gates | FR-021 | 4e | planned |
| W26 | `relocation_commit_refused` | `keymaster_owner_relocation._async_commit_relocation` (104, 115); `evaluate_slot_reads` | Relocation snapshot commit refused | Yes | #1036 | Remove. A commit failure holds back the record only (FR-032). | FR-032 | 4e | planned |
| W27 | `owner_changed` | `keymaster_operation_fences.append_operation_fence` (131); `keymaster_owner_fallback` (143); `keymaster_owner_relocation` (135, 150, 167) | Plan changed during dispatch | Concurrency | None reported | Keep. Catalog kind for ground 4 "plan changed". | 4 | 6a | planned |
| W28 | Owner fallback path: `FALLBACK_REASONS` and `evaluate_stale_bookkeeping` | `keymaster_owner_fallback_evidence` (41, 64); `keymaster_owner_fallback.async_bind_owner_for_planned_set` (40) and `_async_reconcile_stale_bookkeeping` (72) | Stale bookkeeping blocking relocation | Yes | #1036, #1046 | Remove. Fold into the single fresh-read correction in `keymaster_slot_read_truth`. | FR-021 | 4a, 4b, 4c | planned |
| W29 | Allocation refused while the slot has a pending-clear fence | `async_prepare_verified_operation_intent` (pending-clear check) | Writing over a clear in flight | Yes | #1046 | Simplify: ground 4 only while the clear is in flight. A retained clear never blocks the write that supersedes it. | 4 / FR-024 | 5a | planned |
| W30 | `fence_already_present`, `pending_clear`, `ambiguous_pending_clear` | `append_operation_fence` (41–93) | Two fences on one slot | Leftover markers | #1038 | Simplify: refuse only while an in-flight operation backs the fence. Report as `target_fenced`. | 4 / FR-024 | 5a | planned |
| W31 | `intent_not_current`, `pending_fence_changed` | `shell_apply._set_invalidation_reason` (253) | Plan or fence changed before dispatch | Concurrency | None reported | Keep. Report as `owner_changed`. | 4 | 6a | planned |
| W32 | Slot ownership by name | `event_overrides_helpers/shell_compat.verify_slot_ownership` (458), called by `keymaster_services.async_fire_set_code` (77), `_clear_targets_verified` (203) and `keymaster_date_services` (47); log in `keymaster_ownership_reports` | Writing a slot whose cached name differs | Yes | None reported (silent skip) | Remove. The planner and the fresh read decide (FR-021), and W02 guards ground 2. | FR-021 | 4f (set, times), 1b (clear) | planned |
| W33 | Overwrite clears before it writes | `shell_apply._apply_overwrite_manual_change_locked` (360) via `shell_apply_clear._authorize_clear` (204) | Correcting an operator change | Yes | None reported | Simplify: update in place and never clear first (FR-011 definition). The clear authorization no longer blocks the write. | FR-002, FR-011 | 4f | planned |
| W34 | Rotation withheld unless the registry owns the slot's code | `coordinator_helpers/rotation_guard.require_owned_code_for_rotation` (34) | Issuing a replaced code elsewhere before the new write confirms | Date changes | None reported | Simplify: the FR-014 reservation of the read code replaces the registry-owner check. A current stay's code is never rotated (FR-042). | FR-014, FR-042 | 4f | planned |

### R2.2 Adoption refusals

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| A01 | `association_alias_changed` | `allocator/adoption.adopt_associated_alias_unlocked` (102) | Lock association changed mid-migration | Concurrency | None reported | Keep. Report as `owner_changed`. | 4 | 6a | planned |
| A02 | `reissue_pending` | `adoption.adopt_unlocked` (130) | Adopting the old code during a forced re-issue | After re-issue | None reported | Simplify: reservation only, never blocks the replacement write | FR-026 | 5e | planned |
| A03 | `identity_code_mismatch` | `adoption.adopt_unlocked` (140) | A different code observed for a known identity | Operator override | None reported | Keep. It is a report, not a refusal: the code is adopted (FR-002). | FR-002 | 6a | planned |
| A04 | Deferred adoption move (`unverifiable_original_keymaster`) | `adoption.defer_adoption_move` (191) | Moving an unobserved owner without lock proof | Link change | #1059 | Remove. The fresh read decides (FR-021) and the destination code stays reserved (FR-014). | FR-021 | 4g | planned |
| A05 | `adoption_conflict` | `allocator/release_guard.release_guard_reason` (58) | Two owners recording one code | Manual copying | None reported | Simplify: reserve the code for both holders and block nothing else | FR-014, FR-031 | 4g | planned |
| A06 | `adoption_barrier` | `allocator/adoption_barriers` (`hold_for_adoption` 73, `restore_adoption_barriers` 82); `allocator/barrier_repairs` (229) | Issuing before a re-linked lock is read | Link change | None reported | Remove. The loader ignores the stored section, and the next save drops it. | FR-031 | 3e | planned |

### R2.3 Clear refusals

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| C01 | Expired-clear grounds (`target_unmanaged`, `capability_unavailable`) | `shell_apply_clear._apply_expired_clear` (109), `_in_range_only` (159); `keymaster_stale_clear.expired_slot_reset` (267) | Clearing outside the range or without Keymaster | Yes | None (correct) | Keep (as `target_unmanaged` and `lock_unavailable`) | 1, 3 / FR-010 | 6a | planned |
| C02 | Owner-intent clear authorization (`owner_missing`, intent refusals) | `shell_apply_clear.clear_owner_arguments` (28), `_apply_clear_locked` (72), `_authorize_clear` (204) | Clearing under the wrong owner | Stale records | #1042 | Simplify: every stale-slot clear uses the expired path, limited to grounds 1, 3 and 4 | FR-010 | 1b | planned |
| C03 | `protected_active_pending_clear` | `reconciliation/desired._classify_slot` (271) | Clearing a current stay's slot | Yes | None reported | Simplify: judge by the fresh read (FR-011). If the slot shows an eligible stay's code, the plan selects it, so nothing is refused. | FR-011 | 1a | planned |
| C04 | Unreadable pending clear becomes BLOCKED and is not retried | `coordinator_helpers/coordinator_reservation_shell._observe_managed_slots` (247–291); `desired._classify_slot` (UNKNOWN branch) | Clearing a slot RC cannot see | Yes | #1067 item 1 | Remove. Keep the clear pending and retry it every refresh. | FR-013 | 1a | planned |
| C05 | `code_owner_current` | (removed) | Clearing a slot a current stay owns | Stale fingerprints | #1046, #1049 | Kept removed | FR-010 | 1b (test) | planned |
| C06 | Persisted-identity clear owner | `clear_owner_arguments` (fixed in #1043) | Clearing under an unrelated identity | Stale identity | #1042 | Kept removed. Pinned by FR-010 tests. | FR-010 | 1b (test) | planned |
| C07 | Clear escalation: reset, then clear name and PIN | `keymaster_services._async_fire_clear_code_locked` (130–185), from #1067 | n/a (a missing step) | Yes | #1066 | Keep. Keep the slot's identity and last-read content across retries. | FR-012 | 1b | planned |
| C08 | Text read-back confirmation | `event_overrides_helpers/shell_compat` (74–91); `shell_apply_clear._still_reset` (352), `_apply_clear_result` (284) | Confirming a clear that did not happen | Yes | #1066 | Keep. Require read-back that is independent of RC's own write (FR-012). A wrong confirmation heals on the next read (FR-015). | FR-012, FR-015 | 1b | planned |
| C09 | Optional clear fence carrier | `keymaster_stale_clear.expired_clear_carrier` (99) | Bookkeeping for the clear | Yes | None | Keep. Bookkeeping only, never blocks. | FR-010 | — | n/a |
| C10 | Clear-retry escalation notification | `shell_compat.record_retry_failure` (474), `DEFAULT_MAX_RETRY_CYCLES`; `keymaster_service_helpers` (230) | Silent repeated clear failure | Yes | None | Simplify: replace with the FR-053 stale-slot Repair, driven by the `clear_unconfirmed` report | FR-053 | 6b | planned |

### R2.4 Planner outcomes

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| P01 | `desired_slot_not_matched` | `desired._classify_slot` (286) | Writing into an occupied slot that was not paired | Rare | None reported | Remove. Content that is neither the guest's code (FR-023 match) nor protected is stale, so it is cleared and written. | FR-010, FR-023 | 4d | planned |
| P02 | UNKNOWN slot BLOCKED as "unreadable" | `desired._classify_slot` (UNKNOWN branch) | Writing a slot RC cannot read | Yes | #1067 item 1 | Simplify: `slot_unreadable` for writes only. A clear is still retried (C04). | 3 / FR-013, FR-030 | 1a | planned |
| P03 | `code_unavailable` | `desired.assign_unmatched_reservations` (210, 282); `reconciliation/actions` (41) | Guest without a code | Yes | #1042, #1054, #1059 | Simplify: only when no code can be generated (the code space is exhausted). Report it; it is not a refusal kind. | P2 | 3c | planned |
| P04 | `code_in_other_slot` overflow | `desired.assign_unmatched_reservations` (218) | Writing a code into a second slot | Yes | #1044 | Remove as an overflow reason. FR-023 matches the guest to the slot holding its code, or treats that slot as a handoff copy. | FR-023 | 4d | planned |
| P05 | `no_empty_slot` overflow | `desired.assign_unmatched_reservations` (228); `reconciliation/desired_capacity.record_capacity_overflow` (41) | Over capacity | Yes | None (correct) | Keep. At full capacity the latest-starting upcoming stay overflows (R0). | FR-011 | 1a | planned |
| P06 | Codeless occupied holds | `desired_capacity.retain_codeless_occupied_holds` (19) | Evicting a slot during a codeless gap | Yes | None | Keep. This is a capacity selection rule, not a refusal. | FR-011 | — | n/a |

### R2.5 Cycle and issuance withholding

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| I01 | Adoption gate on an unreadable slot | `coordinator_helpers/code_allocation._gated_cycle_request` (159–204); `coordinator_helpers/adoption_gate.evaluate` (51); `allocator/issuance_observation.blocking_slots` (151) | A code hidden in an unreadable slot | Yes | #1066 | Simplify: only that slot's last-read code stays reserved. Allocations always proceed. | FR-030 | 3a | planned |
| I02 | Adoption gate on an unmatched code | (removed in #1067) | Issuing over an unknown code | Yes | #1066 | Kept removed | FR-030 | 3a (test) | planned |
| I03 | `adoption_pending` from the pending-adoption gate | `allocator/recovery.adoption_blocks` (305), `issuance_block` (372–405); `allocator/reissue_preview.preview_reissue` | Issuing before a lock's first read | Registry loss, link change | #1038, #1054, #1066 | Remove (R0). The FR-031 comparison replaces it. | FR-031 | 3c | planned |
| I04 | Lock hold for an unread sibling | `allocator/lock_holds.unobserved_lock_siblings` (117), `report_lock_holds` (181) | A sibling that never read its lock | Setup failures | None reported | Remove | FR-031 | 3d | planned |
| I05 | `unaccounted_slots` (`issuance_allowed`) | `recovery.issuance_block` (392); `issuance_observation.unaccounted_slots` (189); `allocator/issuance` (275) | Unreadable slots no record claims | Yes | #1066 | Remove. The unreadable slot reserves its own code (FR-030). | FR-030 | 3a | planned |
| I06 | `published_code_unknown` | `recovery.issuance_block` (383) | Issuing a code other than the one published | Lock reset (registry loss) | None reported | Simplify: never withhold. Always issue a code (P2). When the published code is unknown because its slot is unreadable, that slot's last read code stays reserved (FR-014), so the new code cannot collide. | P2, FR-030 | 3c | planned |
| I07 | `recovery_fail_closed` | `recovery.issuance_block` (396), `lockless_recovery_allowed` (269); `issuance.allocate_request` (110, 123); `reissue_preview` | Re-issuing after registry loss without proof | Registry loss | #1005 (lockless) | Simplify: lockless is never gated (P6, #1073). Continuity conflicts become FR-031 collisions. | P6, FR-031 | 3c | planned |
| I08 | `exhausted` | `issuance.allocate_request` (126); `code_allocation._notify_exhausted` (235) | No free code | Rare | None | Keep. This is the only source of P03. | P2 | — | n/a |
| I09 | `protective_unknown` whole cycle | `allocator/issuance.resolve_cycle` (160–190), `_resolve_protected_cycle`; `allocator/protection_gate.protective_unknown_cycle_result` (145) | Committing unprovable registry changes | Yes | #1038, #1054, #1056 | Simplify: hold back only the failing record (FR-032). Writes proceed under an in-flight reservation. | FR-032 | 5c | planned |
| I10 | `protective_unknown` on allocate, adopt and rekey | `allocator/allocator.async_allocate` (250–292), `async_adopt` (188–196); `protection_gate.async_rekey` (110) | The same, per call | Yes | #1054 | Simplify as I09 | FR-032 | 5c | planned |
| I11 | Detail codes `protection_not_ready`, `snapshot_not_ready`, `request_not_current`, `observation_preflight_failed` | `issuance.resolve_cycle`, `_resolve_protected_cycle` | Storage or snapshot not ready; stale request | Storage problems | #1054 | Simplify: storage is never a ground, so report in diagnostics. `request_not_current` retries next refresh (ground 4). | FR-032, 4 | 5c | planned |
| I12 | `snapshot_transition_invalid` | `allocator/registry_commit._commit_transaction_locked` (243–280); `allocator/registry_transition_reports` (66) | An invalid snapshot transition | Yes | #1056, #1059 | Simplify: validate per record and hold back only failing records and their dependants | FR-032 | 5b | planned |
| I13 | Owner-transition refusals (`record_missing` and release-guard reasons) | `allocator/owner_transitions.owner_transition_refusals` (34), `owner_transition_authorizer` (106) | Removing owners without proof | Yes | #1056, #1059 | Simplify: per record (FR-032), with the reasons reduced per I14 to I16 | FR-032 | 5b | planned |
| I14 | Release guard `unverifiable_original_keymaster`, `unverifiable_lock` | `release_guard._owners_reason` (202, 214) | Releasing a record without proof of its lock | Yes | #1042, #1059 | Simplify: the fresh read decides (FR-021) | FR-021 | 4g | planned |
| I15 | Release guard `code_still_programmed` | `release_guard._owners_reason` (218), `owner_still_programmed` (238) | Releasing a code still on the lock | Yes | None (correct) | Keep, as a reservation and not a refusal | FR-014 | — | n/a |
| I16 | Release proofs, sibling fences, unfenced relocation | `allocator/registry_owner_release_proofs` (all); `allocator/sibling_fences` (all); `allocator/unfenced_relocation` (all); the proof branch of `allocator/registry_safety_transitions._validate_ledger_transition` (253–356) | Proving a record may leave its slot | Yes | #1034 | Remove. An owner may leave or move when the fresh read or plan says so. | FR-021, FR-022 | 4g, 4h, 4i | planned |
| I17 | Structural transition checks (`structure`, `new_fences`, `association`, `fence`) | `registry_safety_transitions.failed_transition_check` (52) | A corrupt snapshot | Storage problems | #1056 | Simplify: keep them as integrity checks, scoped per record (FR-032) | FR-032 | 5b | planned |
| I18 | Owner-transition slot locks and `invalid safety history` errors | `allocator/registry_snapshot_owner_transitions.owner_transition_slots` (33), `resolve_released_owner_fences` (134) | Releasing an owner whose fence state is invalid | Yes | #1056 | Simplify: per record (FR-032) | FR-032 | 5b | planned |
| I19 | Withheld-cycle Repair `adoption_withheld` | `coordinator_helpers/withheld_cycles.report` (44) | A silent entry-wide withhold | Yes | #1054 | Remove. No entry-wide withhold remains, and the FR-053 per-slot Repair replaces it. | FR-053 | 6b | planned |
| I20 | Unreadable and unaccounted slot notifications | `coordinator_helpers/unreadable_slots.report_unreadable_slots` (65), `report_unaccounted_slots` (40) | A silent unreadable slot | Yes | None | Simplify: show `slot_unreadable` in diagnostics, with an FR-053 Repair when the slot blocks a due guest | FR-052, FR-053 | 6b | planned |
| I21 | Adoption gate log | `adoption_gate.report` (61) | A silent gate | Yes | None | Remove with I01 | FR-030 | 3a | planned |
| I22 | Missing allocator withholds the entry | `code_allocation._withhold_without_allocator` (130) | Running without the shared allocator (setup defect) | No (defect only) | None | Keep. The component is absent, so no code can be generated (ground 3 for the entry). It is logged as an error. | 3 | — | n/a |
| I23 | Door-code alert suppressed while gated | `coordinator_helpers/door_code_alerts._adoption_gated` (136) | Repair noise during the gate | Yes | None | Remove with I03 to I05 | FR-053 | 3c | planned |
| I24 | Lockless gating | (removed in #1073); `allocator/unverified_lockless` | Issuing without a ready registry | Yes | #1005 | Kept removed (P6) | FR-033 | 3c (test) | planned |

### R2.6 Reissue refusals

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| R01 | `slot_unreadable`, `lock_unavailable` | `allocator/reissue_service._physical_refusal` (263) | Re-issuing into a slot RC cannot read | Yes | None reported | Keep. The request is retained and reported, never dropped. | 3 / FR-025 | 5e | planned |
| R02 | Preview and real refusals `adoption_pending`, `unaccounted_slots`, `recovery_fail_closed`, `protective_unknown` | `reissue_service._PREVIEW_REFUSALS`, `_REAL_REFUSALS` (36–43); `reissue_preview` (27–31, 107–110) | Inherited from the issuance gates | Yes | #1056 | Remove, following I03, I05, I07 and I09 | FR-025 | 5e | planned |
| R03 | `no_existing_allocation` | `reissue_service._PREVIEW_REFUSALS` | Re-issuing a booking that has no code | Yes | None | Keep. This is service input validation, raised to the caller and not a slot refusal. | — | — | n/a |
| R04 | Forced re-issue dropped on `protective_unknown` | `coordinator_helpers/reissue` (280) | Committing an unprovable re-issue | Yes | #1056 | Remove. Retain the request until it applies or is reported. | FR-025 | 5e | planned |
| R05 | Forced hold retention | `allocator/reissue_holds.forced_hold_retention_reason` (117) | Releasing a replaced code too early | Yes | None | Simplify: reserve the replaced code until a read shows it gone. Never block the replacement (FR-026). | FR-026 | 5e | planned |

### R2.7 Fresh-read correction and fences

| ID | Rule / kind | Anchor | Guards against | Seen | Incidents | Decision | Ground / FR | PR | Status |
|----|-------------|--------|----------------|------|-----------|----------|-------------|----|--------|
| F01 | Fresh-read correction refusals | `keymaster_slot_read_truth.async_reconcile_slot_reads` (51), `evaluate_slot_reads` (97) | Correcting bookkeeping without a verified read | Yes | #1046 | Simplify: this becomes the single authoritative correction. Only ground 3 stops it. Registry failures hold back one record (FR-032). | 3 / FR-021 | 4a | planned |
| F02 | Skip slots with operations in flight | `keymaster_slot_read_truth._slots_in_flight` (161) | Racing an in-flight operation | Yes | None | Keep | 4 | — | n/a |
| F03 | Unbacked pending markers | `event_overrides._pending_fences` (227–228); `keymaster_slot_read_truth._stale_fences` (202) | A marker outliving its operation | Yes | #1038 | Simplify: resolve from the fresh read within the refresh that finds it (FR-024) | FR-024 | 5a | planned |

<!-- markdownlint-enable MD013 -->

### R2.8 Name-based addressing (FR-070, FR-071)

These are not refusals, so they are not counted in
[R3](#r3-counts-and-target-catalog).

| ID | Rule | Anchor | Decision | PR | Status |
|----|------|--------|----------|----|--------|
| N01 | Lock-name listener entity IDs | `keymaster_feedback_listener._legacy_listener_entities` (185–204) | Remove | 7 | planned |
| N02 | Startup readability fallback | `startup_readability._managed_slot_readability_entity_ids` (80–91) | Remove | 7 | planned |
| N03 | Slot state handler fallback | `state_handlers._resolve_context` (142–150), `_read_slot_state_snapshot` (279–281), `_read_enabled_slot_states` (312–345) | Remove. Resolve through the linked lock. | 7 | planned |
| N04 | No-op override setup step | `coordinator_helpers/coordinator_setup_shell._async_setup_keymaster_overrides_impl` (94–129); `coordinator.async_setup_keymaster_overrides` (328); callers `__init__` (167) and `coordinator_config_shell` (176) | Remove, or merge into the linked-lock setup | 7 | planned |

`listeners._normalized_event_lockname` (180–187) only normalizes names
for events. It addresses no entities, so it stays.

## R3: Counts and target catalog

### Decision counts

There are 88 refusal rules (R2.1 to R2.7). R2.8 is excluded.

| Decision | Count | IDs |
|----------|-------|-----|
| Keep | 17 | W01, W27, W31, A01, A03, C01, C07, C08, C09, P05, P06, I08, I15, I22, R01, R03, F02 |
| Simplify | 38 | W02–W06, W09, W11, W15, W18, W20, W21, W23, W29, W30, W33, W34, A02, A05, C02, C03, C10, P02, P03, I01, I06, I07, I09–I14, I17, I18, I20, R05, F01, F03 |
| Remove | 29 | W07, W08, W10, W12–W14, W16, W17, W19, W22, W24–W26, W28, W32, A04, A06, C04, P01, P04, I03–I05, I16, I19, I21, I23, R02, R04 |
| Kept removed | 4 | C05, C06, I02, I24 |

### Refusal kinds: 29 → 6

The 29 catalog kinds in `event_overrides_helpers/set_refusals._REASONS`
and the whole-cycle withholding causes collapse into the 6 kinds in
[contracts/refusal-catalog.md](contracts/refusal-catalog.md):

| Target kind | Ground | Absorbs |
|-------------|--------|---------|
| `target_unmanaged` | 1 | `target_unmanaged` |
| `target_not_free` | 2 | `target_not_free` (narrowed) |
| `lock_unavailable` | 3 | `capability_unavailable`, `entry_not_verified`, `observation_not_current`, `intent_unavailable`, reissue `lock_unavailable` |
| `slot_unreadable` | 3 | `slot_unreadable` (write, relocation, adoption and reissue targets), planner "unreadable" |
| `target_fenced` | 4 | `target_fenced` (backed fences only), `fence_already_present`, `pending_clear`, `ambiguous_pending_clear` |
| `owner_changed` | 4 | `owner_changed`, `intent_not_current`, `pending_fence_changed`, `association_alias_changed` |

**Target: 6 kinds (at most 10, per SC-006).** All six are existing
names, so no refusal kind is added (FR-004). A dispatched clear the lock
has not yet confirmed is not a refusal. It is the `clear_unconfirmed`
report below, which counts toward the FR-053 Repair.

Reports that are not refusals stay outside the count: the `code_reuse`
collision (FR-031), `registry_change_held` (FR-032),
`storage_unavailable` (FR-032), `clear_unconfirmed` (FR-053), the
`no_empty_slot` overflow,
`code_unavailable` (exhausted), and `identity_code_mismatch`.

### SC-007 size baseline

The baseline is 6,216 lines on `main`. It counts the Appendix A anchor
modules plus `allocator/owner_transitions.py` and `allocator/recovery.py`.

| Module | Lines | Module | Lines |
|--------|-------|--------|-------|
| `keymaster_operation_fences` | 294 | `allocator/lock_holds` | 245 |
| `keymaster_owner_fallback` | 212 | `allocator/reissue_holds` | 164 |
| `keymaster_owner_fallback_evidence` | 332 | `allocator/sibling_fences` | 236 |
| `keymaster_owner_relocation` | 232 | `allocator/protection_gate` | 197 |
| `keymaster_owner_relocation_evidence` | 317 | `allocator/release_guard` | 420 |
| `keymaster_stale_clear` | 301 | `allocator/registry_owner_release_proofs` | 215 |
| `keymaster_ownership_reports` | 68 | `allocator/registry_snapshot_owner_transitions` | 219 |
| `keymaster_slot_read_truth` | 279 | `allocator/unfenced_relocation` | 164 |
| `keymaster_operation_validation` | 430 | `allocator/registry_safety_transitions` | 356 |
| `allocator/adoption` | 344 | `coordinator_helpers/adoption_gate` | 127 |
| `allocator/adoption_barriers` | 111 | `coordinator_helpers/unreadable_slots` | 114 |
| `coordinator_helpers/withheld_cycles` | 114 | `event_overrides_helpers/set_refusals` | 132 |
| `allocator/owner_transitions` | 158 | `allocator/recovery` | 435 |

The target is at most **4,351** lines, a cut of at least 1,865 lines
(30%). Nine baseline modules are deleted outright, for 1,697 lines:

- `keymaster_owner_fallback` (212) and
  `keymaster_owner_fallback_evidence` (332);
- `keymaster_ownership_reports` (68);
- `registry_owner_release_proofs` (215);
- `sibling_fences` (236);
- `unfenced_relocation` (164);
- `lock_holds` (245);
- `adoption_barriers` (111);
- `withheld_cycles` (114).

About 120 of those lines move into `keymaster_slot_read_truth` (PR 4a),
so the deletions net about 1,580. Cutting about 290 more lines reaches
the target. They come from the relocation evidence refusals (PR 4e),
the release guard (PR 4g), the `recovery` gates (PR 3c) and the
`adoption_gate` gate (PR 3a). PR 6a measures the result.

## R4: Phase 1, clears always land

**Decision**: make three changes.

- **Unreadable pending clears keep retrying.** In
  `coordinator_reservation_shell._observe_managed_slots`, a slot with a
  pending clear stays `PENDING_CLEAR` even when its status is
  `UNKNOWN`. `desired._classify_slot` then emits `RETRY_CLEAR` for it,
  not BLOCKED.
- **Pending clears are judged by the read.** `_classify_slot` judges a
  `PENDING_CLEAR` slot by its last-read content, not by
  `persisted_identity_key`. If the read shows an eligible stay's code
  and no other selected slot confirms that code, the slot is matched to
  the stay. That cancels the clear and updates the slot in place. This
  reuses the existing code-owned match (`match_code_owned_slots`, #1045)
  and removes `protected_active_pending_clear`.
- **Every stale clear takes one path.** Every clear with no planned
  owner in that slot goes through `_apply_expired_clear`.
  `clear_owner_arguments` stops selecting the owner-intent path for
  stale and mis-assigned clears. The name check in
  `_clear_targets_verified` is dropped.

In `track_read_lock`, the code read back after a reset is carried as
read evidence. This gives the FR-014 reservation, and
`recovery.unrecorded_lock_codes` already honours it.

**Rationale**: C04 is the #1067 item 1 bug, where an unreadable pending
clear is never retried. C02 and C03 are the clear-side record checks
behind #1042, #1049 and #1059. The retry and escalation already exist
(C07), so only their inputs change.

**Alternatives rejected**: keeping an identity-based pending-clear block
for current stays. It violates FR-011, and the read-based match
protects the same working code.

## R5: Phase 2, persist read evidence

**Decision**: persist the read evidence in one new shared Store,
`rental_control.read_evidence`, owned by the allocator and independent of
every entry's slot-mappings Store and lifecycle. It holds:

- a section per entry with the allocator's `_read_locks` data for that
  entry (lock, managed range, codes per slot, unreadable slots) and the
  entry's pending clears, with last-read identity and content;
- codes retained for slots no entry's current link and range cover;
- the in-flight write reservations of every entry (PR 5d);
- the open FR-031 collision reports (PR 3b).

Codes use `code_codec` encoding with one salt stored in the same Store,
so they decode without the protected registry. The Store is loaded once
per process in `allocator/singleton.async_get_or_create_allocator`,
after `allocator.async_load()` returns whatever its activation outcome,
and before the allocator is published, so before any entry's first
cycle. That restores `_retained_reads`, `_in_flight` and the collision
reports, and reserves every entry section's codes at once as retained
codes, so a late, failed or disabled entry's codes stay reserved. Each
entry's section is applied when the entry sets up: into
`_read_locks` and `event_overrides._pending_clear_slots` when its lock
key is the entry's current lock, or into `_retained_reads` when the link
changed. Retained codes end on any entry's read of the same lock, not
only the retiring entry's. Details are in [data-model.md](data-model.md).

**What survives what**:

- *Lock-link switch while loaded*: `lock_link.async_rebind_slot_cache`
  still removes the slot-mappings Store. The evidence is not in it. On
  the reload, the entry's section no longer matches its lock and its
  codes move to `_retained_reads`. A same-lock confirm re-keys the
  section with the cache.
- *Link change committed while unloaded, or a discarded slot cache*:
  `coordinator_store_shell._async_load_slot_store_impl` still empties the
  slot cache on `cache_lock_changed`, `cache_corrupt` and
  `cache_load_failed`. The evidence is applied by lock key, independently
  of that outcome.
- *Reload or in-place config change*: main drops the entry's
  `_read_locks` item in `allocator.async_register_entry` (every setup or
  reload, and an in-place change when `recovery.needs_readoption` is
  true) and in `lock_link_transition._Transition.publish_state`. Each
  drop, like those on removal below and the lockless branch of
  `track_read_lock`, moves the codes to `_retained_reads` instead, so no
  window between the drop and the section's apply leaves them
  unreserved. An in-place range change runs no setup, so the entry's
  evidence and pending clears are re-applied against the new range
  after `_sync_lock_config` rebuilds `EventOverrides`. Details are in
  data-model.md, Dropping `_read_locks`.
- *Unload or removal*: the Store belongs to no entry. Removal moves the
  entry's codes to `retained` on every removal path, including
  `allocator_lifecycle._forget_removed_entry_gate` when the snapshot is
  not ready or the commit fails, and rule 2 drops any code no remaining
  entry covers. In-flight reservations stay until a readable read, or until
  rule 2 finds their slot outside every managed range (R0).
- *Evidence Store load failure or corruption*: logged and reported as
  `storage_unavailable`, and the Store starts empty. The startup read
  reserves codes again (FR-014), and the FR-031 comparison handles codes
  no read has seen. Nothing waits on storage (R0).

**Rationale**:

- The slot-mappings Store is per entry, and main deletes or empties it on
  a link switch, a link change found at load, an unreadable or corrupt
  cache, and entry removal. Evidence kept there would be lost in exactly
  the cases FR-040 and SC-008 cover.
- The new Store sits outside the protected registry snapshot. Its save
  can never fail the registry's consistency check, and a failed save or
  load is only reported (R0). It adds no gate.
- The slot-mappings payload is unchanged, so no `STORE_SCHEMA_VERSION`
  bump is needed and a downgrade loads it as before. An older release
  never reads the new Store. After a later upgrade, every restored item
  is ended or re-judged by the next read.
- One writer, the allocator, matches the in-memory maps, which are
  already global rather than per entry.

**Alternatives rejected**:

- *An optional `read_evidence` key in each entry's slot-mappings Store.*
  The rebind removal and the load discards above would drop it, and it
  would go with a removed entry's Store. Salvaging it on each of those
  paths adds more code than a separate Store.
- *The protected registry snapshot.* Its transitions are what FR-032
  isolates, and storing evidence there couples reads to the consistency
  checks.

## R6: Phase 3, isolate uncertainty

**Decision**: make three changes.

- **Unreadable slots affect only themselves.**
  `code_allocation._gated_cycle_request` always builds the allocation
  requests. An unreadable slot's last-read code stays reserved through
  `_read_locks`, as `issuance_observation.known_slots` already does for
  slots pending clear. The following are deleted:
  - `adoption_gate.evaluate` and `report` as a gate;
  - `blocking_slots`, `unaccounted_slots` and `issuance_allowed`.
- **The FR-031 collision comparison is added before the wait is
  removed.** After each read, `allocator/issuance` compares the codes
  read on a lock with the codes issued on the registry, ignoring owners
  and aliases. It resolves each collision by the R0 rules before any
  write of that code is dispatched. If the code is not yet a current
  guest's working code, it is regenerated, and `select_code` excludes
  the read code. The other two rules emit the `code_reuse` report.
- **The first-read wait is removed.** This deletes:
  - `recovery.adoption_blocks` and the gate parts of `issuance_block`
    (`adoption_pending`, `unaccounted_slots`);
  - `lock_holds` and `adoption_barriers`;
  - `door_code_alerts._adoption_gated`.

  It also simplifies `published_code_unknown` and
  `recovery_fail_closed` (I06, I07).

**Rationale**: R0 (no first-read wait) and P4. The comparison ships
before the wait is removed, so every release stays safe on its own
(FR-081).

**Alternatives rejected**: a per-lock first-read wait. R0 rejects it.

## R7: Phase 4, fresh read decides writes

**Decision**:

- `keymaster_slot_read_truth` becomes the single correction of
  bookkeeping against the read (FR-021). It absorbs what
  `keymaster_owner_fallback_evidence._stale_sightings` and
  `_stale_claim` correct today. It also takes over the three helpers it
  imports from the fallback modules. Then the fallback path (W28) is
  deleted in two PRs, so each stays under 400 lines.
- `evaluate_relocation` reduces to three steps:
  - the ground 3 lock checks;
  - the target observation (`target_unmanaged`, `target_not_free` and
    `slot_unreadable`);
  - the commit of the record move.

  Every owner, claim, source and safety refusal is removed (W07 to W26),
  and so is `ledger_refusal_reason`.
- In the planner, P01 and P04 are removed and W18 is folded into the
  code-owned match.
- `async_prepare_verified_operation_intent` stops requiring ledger
  references, `owner_slot == slot` and a ready protected snapshot
  (W06). `verify_slot_ownership` and the clear-first overwrite are
  removed (W32, W33), and the rotation guard is simplified (W34).
- In the allocator, release guard reasons I14, A04 and A05 are removed
  or simplified. The release proofs, sibling fences and unfenced
  relocation are deleted (I16). The ledger transition then accepts any
  owner release or move that the cycle's fresh read or plan produced.

**Rationale**: these rules refuse because bookkeeping disagrees with a
read. FR-003 forbids that. The fallback path exists only because the
primary path refused, so removing the refusals makes it dead code.

**Alternatives rejected**: keeping the fallback as a safety net. It
would keep the refusal kinds alive (FR-061).

## R8: Phase 5, markers and registry scope

**Decision**:

- **Backed fences only.** An operation fence is valid only while an
  in-flight operation backs it, meaning `async_slot_operation` holds the
  slot. `keymaster_slot_read_truth._stale_fences` resolves every other
  fence from the read in the same refresh (FR-024). `append_operation_fence`
  refuses only when a backed fence exists (W29, W30).
- **Per-record commits.** `registry_commit` validates each record's
  transition separately (`failed_transition_check` per record). It
  commits the passing records, and holds back each failing record
  together with the group it depends on (for example, both records of a
  forced re-issue). `protective_unknown` stops withholding whole cycles
  (I09 to I13, I17, I18).
- **Shared in-flight reservations.** Before a write is dispatched, its
  code is added to a shared in-flight reservation on the allocator,
  which every allocation honours (`select_code` exclusion). It is also
  persisted with the read evidence (R5). The first readable read of its
  lock and slot (one that records the code or shows it absent) taken
  after the write settles (acknowledged, failed or raised) ends the
  reservation; a read that leaves the slot unreadable does not. Rule 2
  also ends it once it is settled: no
  managed range on its lock covers its slot (R0). Unloading or removing
  the entry that wrote it does not.
- **Re-issue requests are never dropped.** They are retained across
  refreshes until they apply, and are reported with a catalog kind when
  refused. Holds reserve codes and never block (R01 to R05).

**Rationale**: #1038, #1054, #1056 and #1059. One bad record must not
freeze every entry (P4, P5).

**Alternatives rejected**: retrying the whole transaction. Today's
behaviour already does that, and it repeats forever (P5).

## R9: Phase 6, catalog, diagnostics and Repairs

**Decision**:

- `set_refusals._REASONS` is replaced by the six-kind catalog in
  [contracts/refusal-catalog.md](contracts/refusal-catalog.md).
  `report_set_refusal` maps every internal reason to a catalog kind,
  keeps a per-slot consecutive-refresh count, and logs once per slot,
  operation and kind change.
- `slot_write_diagnostics.annotate` adds three fields per slot:
  `refusal_kind`, `refusal_resolution` and `refusal_refreshes`.
- `door_code_alerts` keeps its per-slot `door_code_missing` Repair and
  its two-refresh streak, so a due guest whose write is dispatched but
  unconfirmed still raises it. Its `reason` placeholder becomes the
  catalog kind, and a `resolution` placeholder is added. The same
  issue also covers a stale slot whose clear is refused or stays
  unconfirmed, under a second translation key, `stale_slot_not_cleared`.
  That key replaces the clear-retry notification (C10). The Repair
  names the entry, the slot and the resolution, and never a guest or a
  code.
- The `withheld_cycles` Repair and the unreadable-slot notifications are
  removed.
- The README gains a "Why a slot was not written" section listing the
  catalog.

**Rationale**: FR-050 to FR-054. This lands after the removals, so the
catalog documents the final set.

## R10: Phase 7, name-based cleanup

**Decision**: delete N01 to N03, so that entity resolution goes only
through the linked lock's entity registry, as the primary paths already
do. Delete N04 and its two callers. The linked-lock setup in
`coordinator_setup_shell` already does the work.

**Rationale**: FR-070 to FR-072. This is independent of the other
phases.

## R11: Incident replay

Each incident gets a synthetic scenario in a new integration module,
`tests/integration/test_slot_gate_incidents.py`. Scenarios use
fabricated lock names, guest names, slot numbers and 4-digit codes. No
production data or logs are copied. See
[quickstart.md](quickstart.md#incident-replay-scenarios).

## R12: Agent context

`.specify/scripts/bash/update-agent-context.sh copilot` was run. The
plan adds no technology: it uses the same Python, Home Assistant and
Store stack. The script therefore added nothing for 027. Its only
change was to drop an unrelated older "Recent Changes" line. That churn
was reverted, so `.github/agents/copilot-instructions.md` is unchanged.
