# FIX-12 Session Control Plane

Authority: `docs/session-control-plane-spec.md`; the task's seven-state vocabulary
maps CREATING to ALLOCATING, READY/RUNNING/IDLE_REUSABLE to ACTIVE, and confirmed
terminal states to RELEASED. UNKNOWN and QUARANTINED never release a task slot.

## Phase 0

- Dispatch, retry and recovery use `SessionAllocator.ensure_session()`; there is
  no `reuse_failed -> create` or plain-session worktree fallback.
- All HTTP session creation is allocator-owned, reason-coded and audited before
  the side effect. The generation key is `task_id:generation`, not attempt_id.
- A lost response becomes UNKNOWN and retains its binding. Subsequent calls only
  reconcile; they never launch another creation for the same generation.
- A negative probe requests termination. Only bridge-confirmed worker termination
  permits RELEASED and a later, separately allocated generation.
- Actual adapter/host/store/workspace identity is persisted; route aliases are not
  compared to the session backend. Existing bindings keep their actual route.
- G0/G1/G2 verdict, SHA, paths and aggregation rules are unchanged. Only G2's
  session acquisition moves to the allocator; its private, unscheduled owner keeps
  the judge conversation separate from the producer's task session slot.

## Validation

`python3 -m unittest discover -s ledger/tests -p 'test_session*.py' -v`

The suite uses local SQLite and fake bridges, with no network or external CLI.
Temporary databases stay within `ledger/tests/` and are cleaned up by the suite.

## Phase 1

- `uq_task_active_session` protects all six occupied states, including UNKNOWN,
  QUARANTINED and TERMINATING. `uq_external_session_owner` protects the actual
  backend/host/external ID; released tombstones prevent resurrection and rebinding.
- `uq_task_active_attempt` maps the existing attempt vocabulary conservatively:
  created/launching/running/suspected/lost/cancel_requested and recovery-required
  cancellation hold the slot. Reviewing/awaiting_merge also reject new attempts.
- Bindings use state-and-version CAS. Events and mutations share BEGIN IMMEDIATE,
  including create decisions, attempt association, termination and tombstones.
- Opening Ledger installs the migration idempotently. Conflicting historical rows
  abort migration, retaining all records and events instead of guessing worker death.
- Inventory: `python3 -m ledger.migrate_session_bindings --db PATH` is read-only.
  An operator can supply `--confirmed-stopped evidence.json` to retire duplicate
  attempts after bridge confirmation. Evidence must bind attempt/task/external ID,
  confirm process identity and name the confirmer. No original events are rewritten.
- Legacy sessions are imported as UNKNOWN or QUARANTINED. Actual backend is derived
  from bridge evidence, never from the contract alias. Ambiguous ownership pauses.

Database tests: `python3 -m unittest ledger.tests.test_session_repository -v`

SQLite CLI smoke test:

```sh
sqlite3 :memory: <<'SQL'
.bail on
.read ledger/schema.sql
.read ledger/session_schema.sql
.read ledger/session_indexes.sql
.read ledger/session_operations.sql
.read ledger/session_schema.sql
.read ledger/session_indexes.sql
.read ledger/session_operations.sql
PRAGMA integrity_check;
SQL
```

## Phase 2: Ledger portion

- Persist the original creation request, task:generation key, hash, creation owner,
  fencing epoch and 60-second creation lease before HTTP. An unstarted intent may
  be claimed once; an expired in-flight intent becomes UNKNOWN, never a relaunch.
- A persistent scheduler lease fences old identities/epochs. Dispatcher shares one
  allocator with monitor/retry/G2. An unchanged owner can renew an expired lease;
  a superseded owner cannot reclaim leadership or submit creation/turn side effects.
- `session_turns` independently deduplicates binding:attempt:turn_sequence. REQUESTED,
  SUBMITTED and UNKNOWN retain the execution slot. A lost prompt response is UNKNOWN;
  identical requests replay, changed content conflicts, and a new turn is blocked.
- The two existing empty-delivery continuation nudges use sequences 2/3 on the same
  binding; durable nudge events prevent restarts or repeated ticks resetting the cap.
- Create/turn keys and fencing tokens travel in HTTP requests; the existing bridge
  is not assumed to enforce them. Network calls never hold a SQLite write transaction.
- A workspace query failure retains UNKNOWN rather than dispatching into the main
  clone. The actual worktree ID/path becomes part of compatibility identity.

## Deterministic acceptance coverage

The twelve specification scenarios are covered at the Ledger/adapter boundary:

| Scenario | Regression |
| --- | --- |
| Repeated tick x10 | `test_repeated_tick_ten_has_one_binding`, `test_ten_concurrent_ticks_across_connections_have_one_creation` |
| Two schedulers | `test_two_scheduler_processes_one_binding_one_creation` |
| Bridge crash after creation | `test_bridge_crash_replays_original_binding_and_key_without_recreate` |
| CLI create response lost | `test_lost_create_response_unknown_blocks_new_creation` |
| Three rework attempts | `test_three_rework_attempts_share_one_session` |
| Zombie without rollout | `test_zombie_no_rollout_termination_precedes_generation` |
| Soft-delete/tombstone | `test_soft_deleted_session_tombstone_never_rebinds` |
| Actual fallback backend | `test_fallback_matches_actual_target_not_contract_alias` |
| Bridge unavailable | `test_bridge_unavailable_defers_without_second_session` |
| Worktree replacement | `test_worktree_replacement_requires_termination_before_rotation` |
| Duplicate attempt turn | `test_same_attempt_turn_key_submits_only_once_after_restart` |
| Old scheduler restored | `test_stale_scheduler_epoch_blocks_creation_after_new_leader` |

This is deterministic fake-bridge coverage, not end-to-end CLI chaos acceptance.
Database tests also inject event failures and SIGKILL inside state/event transactions.
The regression suite currently contains 50 tests. G0 compilation and repeated
SQLite `:memory:` migrations are also checked. Existing monitor (5), FIX-9 (4),
gate decision rules (4), DAG (16), and plan layer/compiler/gates (23) regressions pass.

## Existing test fixtures

Old fixtures that implement only `create_plain_session`/`create_worktree_session`,
or create multiple nonterminal attempts for a task, predate the new contract and
must be migrated; weakening the allocator/index to accommodate them is forbidden.
The new G2 integration regression preserves verdict parsing and producer ownership.

## Deployment boundary

No bridge runtime files change. Existing bridges without persistent-state probe
or termination evidence fail closed. Metadata existence or a dead PID alone does
not prove resumability. End-to-end bridge deduplication and bridge-side fencing
remain a later bridge rollout; ledger-side intent does not claim CLI exactly-once.
Full Phase 2 still requires bridge request storage, crash reconciliation, tombstones
and bridge-side fencing. Backend-specific Claude/Codex/Kimi file probes and the
scheduled Zombie Reconciler (Phase 3), plus Phase 4 metrics/limits, are not delivered.

## Phase 3: Zombie Reconciler (FIX-17)

- `ledger/session_reconciler.py` runs `reconcile_stale()` once per scheduler tick
  (wired in `Dispatcher.tick`). It scans bindings in UNKNOWN/SUSPECT/QUARANTINED,
  plus ACTIVE bindings without progress for 5 minutes (`stale_minutes`).
- Spec decision tree per binding: probe RESUMABLE → back to ACTIVE with evidence
  (scenario A); stuck (UNKNOWN/IN_PROGRESS/BRIDGE_UNAVAILABLE) → keep state,
  exponential re-probe backoff 1m/5m/15m/1h, notify once per (binding, state)
  until the state flips (scenario B); confirmed invalid (NO_ROLLOUT/CORRUPT/
  NOT_FOUND/TARGET_MISMATCH/WORKSPACE_MISMATCH) → allocator `_terminate` +
  `release` with the probe as worker-confirmed evidence (scenario C).
- `backend='unresolved'` legacy bindings resolve their actual backend via
  `bridge.session_info` and `resolve_legacy_target`, then re-enter the tree.
- Idempotent via CAS+version and event idempotency keys; a binding with an
  active attempt is never auto-released. Zero-action ticks stay silent; the
  per-tick summary only reports action counts.
- Tests: `python3 -m unittest ledger.tests.test_session_reconciler -v`
  (scenarios A/B/C, legacy backend resolution, backoff without repeat
  notification, same-tick idempotency, active-attempt red line).
