# Practice 8 — Results

Files: `student.py` (the store), `test_extra.py` (my tests), `scenarios.py` +
`scenarios_output.txt` (the required cases), `experiment.py` +
`experiment_output.txt` (checkpoint experiment), `dr_plan.md` (CampusPay plan).
Every function is explained in `CODE_EXPLAINED.md`.

## 1. Representation choices

| Thing | Choice | Why |
|---|---|---|
| Log | A Python list of dicts, contiguous LSNs, plus `_flushed_lsn`. Record with LSN *n* is at index `n - first_lsn`. | Truncation removes from the front without renumbering; lookup is still O(1). |
| Durable vs volatile log | Everything with `lsn <= _flushed_lsn` is durable; `crash()` drops the rest and sets the next LSN to `flushed + 1`. | Matches "LSNs of the lost tail may be reused". |
| Disk page | `DiskPage(values: dict, page_lsn)` | A page holds several keys, but there is one page LSN for the whole page. |
| Buffer frame | `Frame(values, page_lsn, dirty, rec_lsn)` | `rec_lsn` is set only on the first change after the page was clean. |
| Catalog | `_key_page: {key: page}`, built once in `__init__` | Keys never move (no inserts or deletes), so it is static metadata, like a schema. |
| Transaction IDs | A durable counter `_next_tx_id` that `crash()` does not reset | An ID whose `BEGIN` was lost in the volatile tail must still never be reused. Deriving IDs from the log cannot see lost or truncated records. It works like PostgreSQL's next-XID in the control file. |
| Savepoint token | A store-wide counter → the transaction's `lastLSN` at that moment | Tokens are unique, so a token from another transaction is always rejected. Release = drop tokens greater than the target. |
| CLR | `after` = restored value, `before` = the value being undone, `undo_next` = undone update's `prev` | `undo_next` lets every later undo jump over work that is already compensated. |
| Checkpoint | `CKPT_END` carries `att` (a list of `{tx, user, status, last_lsn, first_lsn}`) and `dpt` (`{page: recLSN}`) | `user` lets recovery audit a loser whose `BEGIN` is older than the checkpoint. `first_lsn` records where the transaction pins the log. |
| Audit | A list of dicts, chained by `prev_hash`; `UPDATE` entries also carry `page` and `lsn` | Extra fields are covered by the hash, so they are tamper-evident too. |
| Recovery report | Has the five required keys plus `analysis_start`, `analysis_scanned`, `redo_start`, `redo_examined`, `redo_skipped`, `audit_repaired` | The experiment and the scenarios need these counters. |

## 2. Required scenarios (from `scenarios.py`, see `scenarios_output.txt`)

| # | Scenario | Observed outcome | LSN / CLR evidence |
|---|---|---|---|
| 1 | Committed change only in the buffer pool at the crash | `alice` = 90 after recovery; disk had 100 before | Winner T1. DPT `{P1: 2}`, redo applied `[2]` because disk pageLSN 0 < 2. No CLRs. Commit forced the log to LSN 3, so no page write was needed (no-force). |
| 2 | Uncommitted change stolen to disk by `flush_page` | `bob` back to 50; disk had 0 | `flush_page` forced the log through LSN 2 first (WAL). Redo skipped LSN 2 with `pageLSN >= LSN`. Undo: `3 ABORT`, `4 CLR P1.bob ->50 undoNext=1`, `5 END`. |
| 3 | Winner T1 and loser T2 on the same page P1, page flushed between them | `alice` = 111 is kept, `bob` back to 50 | Disk P1 held both 111 and 222 (pageLSN 6). Redo skipped 3 and 6 (`pageLSN >= LSN`). Undo touched only T2: `8 CLR P1.bob ->50 undoNext=2`. The page is shared, but undo is per *record*, so alice's key is never touched. |
| 4a | Savepoint rollback, then commit | `{alice: 90, bob: 50, carol: 70, dave: 40}`; audit `UPDATE alice, UPDATE dave, COMMIT` | Chain: `2 U alice`, `3 U bob`, `4 U carol`, `5 CLR carol undoNext=3`, `6 CLR bob undoNext=2`, `7 U dave (prev=6)`, `8 COMMIT`. The audit walked 7 → 6 → jump to 2, so bob and carol are not audited. Redo repeated history, including the CLRs (applied 2–7). |
| 4b | Savepoint rollback, then crash before commit | All values restored; recovery wrote exactly 1 CLR | Before the crash: `2 U alice`, `3 U bob`, `4 CLR bob undoNext=2`. Recovery added `5 ABORT`, then undo went 5 → 4 (CLR: jump to 2) → `6 CLR alice undoNext=1`, `7 END`. bob was **not** undone twice. |
| 5 | Crash during recovery (`undo_limit=1`), then a second recovery | First run `complete=False`, second `complete=True`, all values original | Run 1 wrote `5 ABORT` and `6 CLR carol undoNext=3`. Run 2 redid CLR 6 (`redo_applied [6]`), started undo at 6 → jump to 3, and wrote `7 CLR bob`, `8 CLR alice`, `9 END`. 3 CLRs in total for 3 updates. |
| 6 | Truncation with a long-running transaction | `truncate_log()` returned **1** while the batch ran; **27** after it committed | The batch's `BEGIN` is LSN 1. Pages were clean and the checkpoint was at 15, but a running transaction pins the log from its BEGIN, because undo may need to walk back that far. After the batch committed, everything before the new checkpoint (27) was removed. |
| 7 | Crash between the commit log force and the audit write | Exactly one `COMMIT` entry for T1 (`ivan`), chain verifies | `SimulatedCrash` left the audit empty. Recovery 1: T1 is a winner (COMMIT without END), `audit_repaired [1]`, END written. Recovery 2 sees END, so no repair: audit `[(1, UPDATE), (2, COMMIT)]`, `verify_audit() = None`. |

## 3. Checkpoint experiment

`python experiment.py` (seed 302, 128 transactions with 1–4 writes each, ~10%
aborts, ~15% savepoints, one page write every 3 transactions; a batch
transaction starts at transaction 10, writes `batch_total` every 15 transactions,
and never commits):

| Policy | Checkpoints | Log records written | Present before truncate | First LSN kept | Kept after truncate | Analysis start | Analysis scanned | Redo start | Redo examined | Redone | CLRs | Losers | State matches oracle |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| none | 0 | 780 | 780 | 1 | 780 | 1 | 777 | 2 | 396 | 57 | 8 | [10] | yes |
| every 50 | 2 | 784 | 784 | 56 | 729 | 622 | 160 | 473 | 153 | 57 | 8 | [10] | yes |
| every 20 | 6 | 792 | 792 | 56 | 737 | 749 | 41 | 534 | 125 | 57 | 8 | [10] | yes |
| every 5 | 25 | 830 | 830 | 58 | 773 | 815 | 13 | 558 | 125 | 57 | 8 | [10] | yes |
| every 5, no long tx | 25 | 821 | 821 | 552 | 270 | 806 | 13 | 552 | 122 | 56 | 0 | [] | yes |

(The last row runs the same workload without the batch transaction, to show what
was pinning the log.)

**Interpretation.**

- **Checkpoints cut analysis work.** With no checkpoint, analysis reads the whole
  log (777 records). Every 5 transactions, it reads only 13. Each checkpoint costs
  two records and one log force: 25 checkpoints added 50 records (780 → 830).
- **They do not change the real repair work.** "Redone" (57) and "CLRs" (8) are
  the same under every policy. What has to be repaired depends on which changes
  reached disk and which transactions lost, not on checkpoints. Checkpoints only
  shorten the *search* for that work.
- **Redo start depends on page flushing, not on checkpoint frequency.** Without a
  checkpoint, analysis must assume each page has been dirty since its first update
  in the log, so redo starts at LSN 2 and examines 396 records (most are then
  skipped by the pageLSN test). With checkpoints, the DPT in `CKPT_END` gives real
  recLSNs, so redo starts around 470–560. Going from every 20 to every 5 did not
  move redo much (534 → 558) because the oldest dirty page sets the start, and
  only page writes clean pages. That is why the reference
  `checkpoint(flush_dirty=True)` exists.
- **A long-running transaction defeats truncation.** With the batch job running,
  truncation keeps the log from LSN ~56 (its BEGIN) whatever the policy: 729–773
  of ~800 records survive. Without it, the same policy keeps only 270 records
  (from LSN 552, the oldest recLSN). Frequent checkpoints make the log *longer*
  in that case, because they add records but cannot release any.
- **Losers.** Only the batch job (T10) is a loser. The last transaction was still
  running, but none of its records were durable at the crash, so it disappeared
  with the tail and had nothing to undo.

**Trade-off in my words:** checkpointing often is cheap insurance for restart
*time* (less to scan), but it costs log space and forces during normal work. It
also cannot shorten redo unless pages are written, and cannot shorten the log
while an old transaction is still open. A moderate checkpoint interval, a
background page writer, and a limit on transaction duration together give a
short restart.

## 4. Key invariants

1. **WAL:** a page is written to disk only after the log is durable through its
   pageLSN (`flush_page` calls `_force(frame.page_lsn)` first).
2. **Force at commit:** `commit()` makes the log durable through `COMMIT` before
   anything else. It writes no data pages.
3. **pageLSN is monotone** and equals the LSN of the newest change the page
   contains; redo applies a record only if `pageLSN < LSN`.
4. **recLSN** is the LSN of the first change since the page was last clean, so
   nothing older than `min(recLSN)` can be missing from disk.
5. **Never undo twice:** a CLR's `undo_next` points past the update it
   compensated. `abort`, `rollback_to`, recovery undo, and the audit all follow it.
6. **Exactly one COMMIT audit entry per committed transaction:**
   `_audit_commit` checks for an existing entry, and recovery calls it only for
   winners (COMMIT without END).
7. **Truncation safety:** the first LSN kept is `min(master, flushedLSN+1,
   min recLSN, every active BEGIN)`, so analysis, redo, and undo all still find
   what they need.
8. **Restart idempotence:** after a completed recovery, the next recovery finds
   no losers and writes no CLRs (test `test_recovering_a_recovered_system_does_no_work`).

## 5. Known simplifications

- One process, no lock manager: callers follow strict 2PL. No threads.
- A page write is atomic (no torn pages) and there is no media recovery.
- The master record, the durable tx counter, and the audit trail are updated
  "instantly durably", without their own WAL.
- `recover()` always rebuilds from disk + log (it clears the buffer and the ATT
  first), even after an incomplete pass. That is simpler than reusing the
  half-finished state, and correct because everything is in the log.
- Truncation uses the *current* DPT and ATT. Records older than the checkpoint's
  stale recLSN may be removed if the page was flushed since. Redo then starts at
  the first present LSN, which is safe because those changes are on disk.
- `verify_audit` detects edited, inserted, or removed entries in the middle, but
  cannot detect that the *last* entries were cut off. A real system would anchor
  the latest hash externally.
- `abort()` does not force the log. If a crash loses its CLRs, recovery simply
  undoes the transaction again (visible in the experiment).

## 6. Test evidence

```text
$ python test_student.py      -> Ran 20 tests ... OK
$ python test_extra.py        -> Ran 11 tests ... OK
$ python test_worksheet.py    -> Ran 13 tests ... OK
```

My 11 tests in `test_extra.py` include two crashes in a row (two incomplete
recoveries in a row, then a full one), a commit crash point followed by two
restarts, savepoint release semantics, flush edge cases, truncation with no
checkpoint, truncation that must keep a dirty page's recLSN, audit copy and
deletion detection, LSN reuse after a lost tail together with tx-ID non-reuse,
and the methods that are rejected while recovery is incomplete.
