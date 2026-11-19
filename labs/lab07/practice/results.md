# Practice 7 — Results

## Design summary

- **History:** `_versions` maps each key to a list of immutable `StoredVersion(value, commit_seq, writer_tx)`, appended in commit order. Initial values are at sequence 0.
- **Deletes:** a delete is stored as a version whose value is the `TOMBSTONE` marker. A read that lands on a tombstone returns `None`. Older snapshots still see the version before it.
- **Transactions:** `TxState` keeps the role, `snapshot_seq` (the commit sequence at `begin()`), the state (`active` / `committed` / `aborted`), and `pending` (key → int or `TOMBSTONE`).
- **Conflicts (first-committer-wins):** before publishing anything, `commit()` checks every touched key. If the key's newest version has `commit_seq > snapshot_seq`, the transaction is aborted, its pending changes are cleared and `WriteConflict` is raised. Otherwise all changes are appended at one new sequence.
- **Roles:** `reader` = begin/read/commit/rollback, `writer` = + write, `admin` = + delete. A forbidden call raises `PermissionError` before touching any state, and the transaction stays active.

**Representation changes:** I used my own `StoredVersion` / `TxState` instead of the reference `Version` / `Transaction`, because I needed a value that can be a tombstone and a `role` field. The public API is unchanged.

## Scenarios

All runs start from `{"A": 100, "B": 50}` unless stated otherwise.

| # | Scenario | Steps | Observed outcome |
|---|---|---|---|
| 1 | Snapshot / no dirty read | T1 writes A=80; T2 (began earlier) reads A; T1 commits; T2 reads again; new T3 reads A | T2 reads 100 both times (repeatable read, no dirty read); T3 reads 80 |
| 2 | Rollback + read-only commit | T1 writes A=75, rolls back; reader T2 reads A and commits | A is still 100; T2's commit returns 0 (sequence unchanged) |
| 3 | Stale writer on an existing key | T1 and T2 begin at 0; both write A; T1 commits (seq 1); T2 commits | T2 raises `WriteConflict`, is aborted, and later calls raise `RuntimeError`; A = T1's value |
| 4 | Two creations of a missing key | T1 and T2 both write new key C; T1 commits | T2 raises `WriteConflict`; C = T1's value |
| 5 | Write vs delete race | Writer writes A=90, admin deletes A; admin commits first | Writer raises `WriteConflict`; A is deleted |
| 6 | Two keys, one conflicts | T1 writes A and B; T2 writes A and commits; T1 commits | T1 raises `WriteConflict`; A = T2's value, B still 50 (no partial commit) |
| 7 | Delete of a missing key vs creation (extra) | Admin deletes missing C; writer creates C and commits first | Admin raises `WriteConflict`; C = 5 |
| 8 | Write skew | Start `{on_call_A: 1, on_call_B: 1}`; T1 and T2 both read both keys; T1 sets A=0, T2 sets B=0; both commit | Both commits succeed; final state (0, 0) |

## Key invariants

1. Committed versions are never edited or removed. Commits only append.
2. A transaction only sees its own pending changes plus versions with `commit_seq <= snapshot_seq`.
3. A commit is all-or-nothing: either every touched key gets a version at the same new sequence, or none does.
4. `commit_seq` only increases, and only when a commit with changes succeeds. Read-only and failed commits don't move it.
5. Transaction IDs strictly increase. A finished (committed or aborted) transaction can't be used again.
6. A rejected call (bad input, forbidden role) changes neither pending nor committed state.

## Write skew explanation

The rule is "at least one doctor must be on call" (`on_call_A + on_call_B >= 1`). T1 and T2 both start from the same snapshot, both see (1, 1), and each decides it is safe to leave. T1 writes only `on_call_A` and T2 writes only `on_call_B`. First-committer-wins only checks the keys a transaction **wrote**, so there is no overlap and no conflict, and both commit. The final state (0, 0) breaks the rule.

No serial order gives that result: if T1 ran fully before T2, T2 would see A = 0 and keep B = 1, and the reverse order behaves the same way. So snapshot isolation with first-committer-wins is **not serializable**. Preventing this would need read-set tracking (as in PostgreSQL SERIALIZABLE / SSI), locking the rows that were read (`SELECT ... FOR UPDATE`), or putting the rule into a single key or constraint.

## Known simplifications

- In-memory and single process only: no thread safety, persistence, WAL, or vacuum (old versions are kept forever).
- Conflicts are detected only at commit time, not at write time.
- Roles are trusted strings from the application, not real authentication or database roles.
- Write skew is not prevented (by design).
- Reading a version is a linear scan of the key's history, which is fine for a teaching model.

## Test evidence

```
$ python labs/lab07/practice/test_student.py
...
Ran 12 tests in 0.002s
OK

$ python labs/lab07/practice/test_extra.py
test_conflict_discards_changes_and_does_not_advance_sequence ... ok
test_default_initial_data ... ok
test_deleting_missing_key_is_allowed_and_conflicts_with_creation ... ok
test_forbidden_operation_keeps_pending_changes_and_tx_active ... ok
test_negative_values_allowed_and_invalid_inputs_rejected ... ok
test_rollback_publishes_nothing_and_closes_tx ... ok
test_write_after_own_delete_and_recreate_after_delete ... ok
Ran 7 tests in 0.002s
OK
```

Edge cases not covered by the public tests: deleting a key that never existed (it still conflicts with a concurrent creation), a failed commit not using up a sequence number, and a forbidden delete leaving the writer's earlier pending write intact.
