# Lab 8 Practice — Code Explained, Function by Function

This file explains what every class and function in the Lab 8 practice code
does, step by step, like long comments placed beside the code. Line numbers
point into the files in this folder.

| File | What it is |
|---|---|
| [`student.py`](student.py) | The main work: `RecoverableStore`, a page store with WAL, savepoints, ARIES recovery, log truncation, and an audit trail |
| [`worksheet.py`](worksheet.py) | Worksheet Part D: three small recovery helpers that work on the reference `aries.py` log |
| [`test_extra.py`](test_extra.py) | My own 11 tests on top of the public `test_student.py` |
| [`scenarios.py`](scenarios.py) | Runs the 7 required cases and prints the log/CLR evidence (`scenarios_output.txt`) |
| [`experiment.py`](experiment.py) | The checkpoint-policy experiment (`experiment_output.txt`) |
| [`results.md`](results.md), [`dr_plan.md`](dr_plan.md) | The report and the CampusPay disaster-recovery plan |

How to run (from this folder):

```bash
python test_student.py     # 20 public tests
python test_extra.py       # 11 extra tests
python test_worksheet.py   # 13 worksheet tests
python scenarios.py        # required cases with evidence
python experiment.py       # checkpoint table
```

---

## 0. The big picture (read this first)

### Vocabulary

| Term | Meaning in this code |
|---|---|
| **LSN** | Log Sequence Number. Each log record gets the next integer: 1, 2, 3, … |
| **WAL** | Write-Ahead Logging: write the log record *before* changing the page, and make the log durable *before* the page goes to disk |
| **pageLSN** | Stored inside each page: the LSN of the newest change the page contains |
| **recLSN** | For a dirty page in memory: the LSN of the *first* change since it was last clean |
| **ATT** | Active Transaction Table: `{tx_id: TxEntry}` — who is running, their last LSN |
| **DPT** | Dirty Page Table: `{page_id: recLSN}` for every dirty page in the buffer pool |
| **CLR** | Compensation Log Record: written when an UPDATE is undone. Says "restore this value", and `undo_next` says where to continue undoing |
| **Steal** | A dirty page of an *uncommitted* transaction may be written to disk (so recovery may need **undo**) |
| **No-force** | Commit does *not* write pages to disk (so recovery may need **redo**) |
| **Winner / loser** | After a crash: a winner committed, a loser did not and must be rolled back |

### What survives a crash, and what does not

```
              DURABLE (survives crash())                VOLATILE (lost in crash())
  +-------------------------------------------+   +--------------------------------+
  | _disk        {page: DiskPage(values,lsn)} |   | log tail (lsn > _flushed_lsn)  |
  | _log[ lsn <= _flushed_lsn ]               |   | _buffer  {page: Frame}         |
  | _master_lsn  (last checkpoint)            |   | _txns    {tx: TxEntry}  (ATT)  |
  | _audit       (hash chain)                 |   | crash_points                   |
  | _next_tx_id  (tx-ID counter)              |   |                                |
  | _key_page    (catalog: key -> page)       |   |                                |
  +-------------------------------------------+   +--------------------------------+
```

### Life of a change

```
write(tx, "bob", 60)
   1. append UPDATE {before: 50, after: 60}   -> log tail (volatile)       [WAL: log first]
   2. change bob in the buffered page P1, P1.pageLSN = that LSN, P1 dirty
commit(tx)
   3. append COMMIT, force the log through it  -> now durable               [force at commit]
   4. audit entries, END                        (P1 is still only in memory: no-force)
flush_page("P1")   (any time later, even before commit = steal)
   5. force the log through P1.pageLSN, then copy P1 to disk                [WAL rule]
crash() + recover()
   6. analysis -> redo (repeat history) -> undo losers with CLRs
```

### A log record (a plain `dict`)

| Field | Meaning |
|---|---|
| `lsn` | its LSN |
| `kind` | `BEGIN`, `UPDATE`, `COMMIT`, `ABORT`, `CLR`, `END`, `CKPT_BEGIN`, `CKPT_END` |
| `tx` | transaction ID (`None` for checkpoint records) |
| `prev` | the same transaction's previous record (the backward chain) |
| `page`, `key` | what was changed (UPDATE / CLR) |
| `before`, `after` | UPDATE: old and new value. CLR: `after` is the value restored |
| `undo_next` | CLR only: the next LSN of this transaction that still needs undo |
| `user` | BEGIN only: the user given to `begin()` |
| `att`, `dpt` | CKPT_END only: copies of the ATT and DPT |

---

## 1. `student.py`

### 1.1 Module constants (lines 1–39)

- `BEGIN`, `UPDATE`, … `CKPT_END` — the record kinds as string constants, so a
  typo becomes a `NameError` instead of a silent bug.
- `REDOABLE = (UPDATE, CLR)` — the only kinds that change a page, so the only
  kinds redo looks at and the only kinds that add pages to the DPT.
- `GENESIS_HASH = "0" * 64` — the `prev_hash` of the first audit entry.
- `DEFAULT_PAGES` — used when `RecoverableStore(None)` is called.

### 1.2 `class SimulatedCrash(Exception)` (line 42)

An exception raised at an *injected* crash point. The only one used is
`"commit:after-log-flush"`. The test catches it, then calls `crash()` and
`recover()`, as if the machine died at that exact line.

### 1.3 Small data classes (lines 47–75)

| Class | Fields | Role |
|---|---|---|
| `DiskPage` (48) | `values: dict`, `page_lsn` | A page as stored on disk. A page holds **several keys** but has **one** pageLSN. |
| `Frame` (56) | `values`, `page_lsn`, `dirty`, `rec_lsn` | A page in the buffer pool. `rec_lsn` is set on the first change after it was clean, and cleared on flush. |
| `TxEntry` (66) | `tx_id`, `user`, `status`, `last_lsn`, `first_lsn`, `savepoints` | One ATT row. `status` ∈ `running` / `committed` / `aborting`. `last_lsn` is the head of the transaction's backward chain. `first_lsn` = its BEGIN (pins truncation). `savepoints` maps token → lastLSN at the time of the savepoint. |

### 1.4 `RecoverableStore.__init__(pages=None)` (line 81)

Builds a fresh store.

1. Sets `crash_points` to an empty set (required public attribute).
2. Uses `DEFAULT_PAGES` if `pages` is `None`. Raises `ValueError` if it is not a dict.
3. For every page: checks the page ID (non-empty string) and that its value is a
   dict. For every key, checks the key name and the value (int, not bool), and
   that the key is not already on another page. Records `key -> page` in
   `_key_page`. Copies the values into a `DiskPage` with `page_lsn = 0`.
4. Durable state: empty `_log`, `_next_lsn = 1`, `_flushed_lsn = 0`,
   `_master_lsn = 0` (no checkpoint), empty `_audit`, `_next_tx_id = 1`.
5. Volatile state: empty `_buffer` and `_txns`, `_crashed = False`, savepoint
   counter at 1.
6. `records_written = 0` — a statistic for the experiment (total records ever appended).

The input dict is copied, so changing it later does not change the store.

### 1.5 Validation helpers (lines 120–157)

| Function | What it does | Raises |
|---|---|---|
| `_check_name(name, what)` (121) | Page IDs, keys, and users must be non-empty `str` | `ValueError` |
| `_check_value(value)` (127) | Must be an `int`. `bool` is rejected explicitly because `True` is an `int` in Python | `ValueError` |
| `_require_up()` (132) | Blocks every normal method between `crash()` and a *completed* `recover()` | `RuntimeError` |
| `_active(tx_id)` (137) | Calls `_require_up()`, then returns the transaction's `TxEntry` only if it exists **and** is `running`. Unknown, committed, or finished transactions are rejected | `RuntimeError` |
| `_page_of(key)` (145) | Validates the key name, then looks up its page in the catalog | `ValueError` (bad name), `KeyError` (unknown key) |
| `_crash_point(name)` (152) | If `name` is armed in `crash_points`, removes it (so it fires once) and raises `SimulatedCrash` | `SimulatedCrash` |

### 1.6 Log helpers (lines 158–190)

| Function | What it does |
|---|---|
| `_append(kind, **fields)` (159) | Creates a record dict with **all** standard fields (`None` where unused), fills in `fields`, gives it LSN `_next_lsn`, appends it to `_log`, increments `_next_lsn` and `records_written`, and returns it. The record is in the **volatile tail** until a force. |
| `_first_lsn()` (171) | LSN of the oldest record still present. After truncation this is > 1. If the log is empty, it returns the next LSN. |
| `_get(lsn)` (175) | Finds a record by LSN. LSNs are contiguous, so the index is `lsn - first_lsn` (O(1)). Raises `KeyError` if the record was truncated or never existed. |
| `_scan(start)` (182) | Generator: yields the present records with `lsn >= start`, oldest first. Analysis and redo use it. |
| `_force(up_to)` (187) | Makes the log durable through `up_to` by moving `_flushed_lsn` forward (never backward, never past the last record). This is the "fsync" of the simulator. |

### 1.7 Buffer-pool helpers (lines 192–213)

| Function | What it does |
|---|---|
| `_fetch(page_id)` (193) | Returns the page's `Frame`. On a miss, copies the disk page (values + pageLSN) into a new clean frame. |
| `_apply(page_id, key, value, lsn)` (202) | Changes one key in the buffered page and sets `page_lsn = lsn`. If the frame was clean, marks it dirty and sets `rec_lsn = lsn`. If it was already dirty, `rec_lsn` is **not** changed, because recLSN must stay the *oldest* change not yet on disk. |
| `_dirty_page_table()` (211) | Builds the DPT `{page: rec_lsn}` from the dirty frames. Used by `checkpoint()` and `truncate_log()`. |

### 1.8 Normal operation

#### `begin(user) -> int` (line 216)
1. Rejects the call if the system is crashed, and checks the user name.
2. Takes `tx_id = _next_tx_id` and increments the counter. The counter is durable,
   so an ID is never reused, even if its BEGIN was lost in a crash.
3. Appends `BEGIN {tx, user}` and adds `TxEntry(status="running", last_lsn=first_lsn=BEGIN's LSN)` to the ATT.
4. Returns the ID.

#### `read(tx_id, key) -> int` (line 226)
Checks that the transaction is running and the key is valid, then returns the
value from the buffered page (`_fetch`). It writes no log record.

#### `write(tx_id, key, value) -> int` (line 232)
1. Checks the transaction, then the key (`KeyError` if unknown), then the value
   (`ValueError` for bool and non-int), in that order.
2. Reads the current value from the buffered page: this is the **before image**.
3. **Logs first:** appends `UPDATE {tx, prev=last_lsn, page, key, before, after}`.
4. **Then changes the page:** `_apply(...)` sets the value and the pageLSN.
5. Moves the transaction's `last_lsn` to the new record (extends its chain).
6. Returns the UPDATE's LSN.

#### `savepoint(tx_id) -> int` (line 246)
Creates a unique token from a store-wide counter and stores `token -> current last_lsn`
in the transaction's `savepoints`. Undoing "back to the savepoint" then means
"undo everything in the chain with LSN greater than that stored LSN".

#### `rollback_to(tx_id, savepoint) -> int` (line 254)
1. Checks the transaction is running and the token belongs to it and is not
   released (`ValueError` otherwise; `bool` tokens are rejected too).
2. Calls `_rollback(entry, stop_after=mark)`: undoes newest first, writing one
   CLR per update still in effect.
3. **Releases** later savepoints: keeps only tokens `<=` the target, so the
   target stays usable and the newer ones are gone.
4. Returns the number of CLRs. The transaction is still `running`.

#### `commit(tx_id) -> int` (line 265)
1. Appends `COMMIT`.
2. **Forces the log through COMMIT.** From this instant the transaction is
   durable, even though no data page was written (no-force).
3. Status becomes `committed`, `last_lsn = COMMIT`.
4. `_crash_point("commit:after-log-flush")`: if armed, raises here, leaving a
   durable COMMIT with **no audit entries and no END**. Recovery repairs that.
5. Writes the audit entries (`_audit_commit`), appends `END`, and removes the
   transaction from the ATT.
6. Returns the COMMIT LSN.

#### `abort(tx_id) -> None` (line 278)
1. Appends `ABORT`, status `aborting`.
2. `_rollback(entry, stop_after=0)` undoes *everything* still in effect,
   skipping work already compensated by a savepoint rollback.
3. `_finish_rollback(entry, "ABORT")`: END + audit `ABORT` + remove from the ATT.

`abort()` does not force the log. If a crash loses its CLRs, recovery treats the
transaction as a loser and undoes it again. That is correct, only repeated.

### 1.9 Undo helpers (lines 287–343) — the "never undo twice" machinery

#### `_undo_record(record, entry) -> (next_lsn, clr_or_None)` (line 288)
Undoes **one** record of a transaction's chain. One function is shared by
`abort`, `rollback_to`, and recovery's undo pass:

| Record kind | Action | Next LSN to visit |
|---|---|---|
| `UPDATE` | Appends a CLR (`after = record.before`, `before = record.after`, `undo_next = record.prev`), applies the restored value to the page, and moves `entry.last_lsn` to the CLR | `record.prev` |
| `CLR` | Nothing — this work is already undone | `record.undo_next` (**jumps over** the compensated update) |
| `BEGIN` | Nothing — reached the start | `None` (stop) |
| `ABORT` (others) | Nothing | `record.prev` |

#### `_rollback(entry, stop_after) -> int` (line 312)
Starts at `entry.last_lsn` and keeps calling `_undo_record` while the LSN is
`> stop_after`. Returns the number of CLRs written. `stop_after=0` means "the
whole transaction" (abort). `stop_after=savepoint_lsn` means a partial rollback.

#### `_finish_rollback(entry, event)` (line 321)
Appends `END`, writes one audit entry (`ABORT` for an application abort,
`RECOVERY_ROLLBACK` when recovery finished a loser), and removes the
transaction from the ATT.

#### `_effective_updates(last_lsn) -> list` (line 327)
Walks a chain the same way undo does (UPDATE → prev, CLR → undo_next, BEGIN →
stop) and collects the UPDATEs that are **still in effect**, returned oldest
first. `_audit_commit` uses it, so an update undone by `rollback_to` never
appears in the audit trail.

### 1.10 Storage

#### `flush_log()` (line 345)
Forces every record. It is allowed even while crashed. The tests use it to make
the CLRs of an incomplete recovery durable before the next crash.

#### `flush_page(page_id) -> bool` (line 349)
1. Rejects the call if crashed. Bad page ID → `ValueError`, unknown page → `KeyError`.
2. Not buffered, or clean → returns `False` (nothing to write).
3. **WAL rule:** `_force(frame.page_lsn)` — the log that describes this page's
   contents must be durable *before* the page is. Otherwise a stolen
   uncommitted value could reach disk with no log record to undo it.
4. Copies the whole frame (all keys + pageLSN) into a new `DiskPage`.
5. Marks the frame clean (`dirty=False`, `rec_lsn=None`) and returns `True`.

#### `checkpoint() -> int` (line 364)
A **fuzzy** checkpoint: it writes no data pages and does not stop transactions.
1. Appends `CKPT_BEGIN`.
2. Appends `CKPT_END` carrying a copy of the ATT (`tx, user, status, last_lsn,
   first_lsn`) and the DPT.
3. Forces the log through `CKPT_END`.
4. Only then sets `_master_lsn = CKPT_BEGIN's LSN`. The master record therefore
   never points to an incomplete checkpoint.
5. Returns that LSN.

#### `truncate_log() -> int` (line 378)
Removes old records that no restart could ever need, and returns the first LSN kept.
- No checkpoint yet → removes nothing (analysis would start at the oldest record).
- Otherwise the cut point is the **minimum** of:
  - `_master_lsn` — analysis starts at the checkpoint;
  - `_flushed_lsn + 1` — a non-durable record is never removed;
  - every recLSN in the current DPT — redo may have to start there;
  - every active transaction's `first_lsn` (BEGIN) — undo may walk back that far.
- Records below that point are deleted from the front of `_log`. LSNs are
  **not** renumbered.

#### `crash()` (line 394)
Simulates power loss.
- Keeps only the durable log records (`lsn <= _flushed_lsn`) and sets
  `_next_lsn = _flushed_lsn + 1`, so the lost LSNs may be reused.
- Clears the buffer pool, the ATT, and `crash_points`.
- Sets `_crashed = True`, so normal methods now raise `RuntimeError`.
- Disk, the durable log, the master record, the audit trail, and the tx counter survive.

### 1.11 Recovery

#### `recover(undo_limit=None) -> dict` (line 404)
1. `RuntimeError` unless crashed. `ValueError` if `undo_limit` is not a
   non-negative int (or `None`).
2. Clears the buffer and the ATT, so recovery always rebuilds from disk + log,
   also after an earlier *incomplete* recovery.
3. Creates the report dict (required keys `winners`, `losers`, `redo_applied`,
   `clrs_written`, `complete`, plus counters for the experiment).
4. Runs `_analysis` → `_redo` → `_undo`.
5. If undo finished: forces the log and sets `_crashed = False`. If `undo_limit`
   stopped it: `complete=False` and the system **stays crashed**; the caller
   must `crash()` + `recover()` again.

Returned keys:

| Key | Meaning |
|---|---|
| `winners` | committed transactions that analysis found without END |
| `losers` | transactions this recovery rolls back |
| `redo_applied` | LSNs actually re-applied by redo |
| `clrs_written` | LSNs of the CLRs written by undo |
| `complete` | `True` when undo finished |
| `analysis_start`, `analysis_scanned` | where analysis started and how many records it read |
| `redo_start`, `redo_examined`, `redo_skipped` | where redo started, how many UPDATE/CLRs it looked at, and `(lsn, reason)` for each skip |
| `audit_repaired` | winners whose missing audit entries were written by recovery |

#### `_analysis(report) -> dpt` (line 429) — phase 1
**Goal:** rebuild the ATT and DPT as they were at the crash.
1. Starts at the master checkpoint, or at the oldest present record if there is none.
2. For every record (counted in `analysis_scanned`):
   - `CKPT_END`: loads its ATT rows and DPT entries (`setdefault`, so
     information already seen is not overwritten).
   - `CKPT_BEGIN`: ignored.
   - a transaction record: creates the ATT entry if new (status `running`) and
     sets `last_lsn`. `BEGIN` stores the user and `first_lsn`, `COMMIT` →
     `committed`, `ABORT` → `aborting`, `END` → removes the entry.
   - `UPDATE`/`CLR`: if the page is not in the DPT yet, adds it with this LSN as
     recLSN (the first change seen is the oldest possibly missing from disk).
3. Then it handles each transaction left in the ATT:
   - **Winner** (`committed` but no END): if the audit has no COMMIT entry for it
     (crash between log force and audit write), writes the audit entries now
     (`audit_repaired`). Then appends END and removes it from the ATT.
   - **Loser** (`running` or `aborting`): a `running` one gets an `ABORT` record
     first. It stays in the ATT for undo and is listed in `losers`.
4. Returns the DPT for redo.

#### `_redo(report, dpt)` (line 480) — phase 2, "repeat history"
**Goal:** bring every page back to its exact state at the crash, *including*
losers' changes and CLRs. Undo removes the losers' changes afterwards.
1. If the DPT is empty, nothing can be missing from disk: it returns.
2. Starts at `min(recLSN)`, but not before the first present record. A record
   older than that was truncated, which is only allowed once its effect is on disk.
3. For each `UPDATE`/`CLR`, it applies the **three ARIES skip tests** in order:
   1. page **not in the DPT** → the page was clean at the crash, so the change is on disk;
   2. **LSN < recLSN** → the page was flushed after this change;
   3. fetches the page: **pageLSN ≥ LSN** → the disk page already contains it.
   Tests 1 and 2 need only the DPT. Test 3 needs a page read, so it comes last.
4. Otherwise it sets the key to `after`, sets `page_lsn = LSN`, marks the page
   dirty (recLSN from the DPT), and records the LSN in `redo_applied`.

#### `_undo(report, undo_limit)` (line 510) — phase 3
**Goal:** roll back all losers in **one backward pass**.
1. Puts every loser's `last_lsn` into a max-heap (stored as negative numbers in `heapq`).
2. Repeatedly pops the **largest** LSN, so the log is read backwards only once,
   even with many losers.
   - If `undo_limit` CLRs have already been written, it stops (simulated second
     crash; `complete` stays `False`).
   - `_undo_record` undoes it: UPDATE → CLR, CLR → jump to `undo_next`.
   - If the next LSN is `None` (reached BEGIN), `_finish_rollback(...,
     "RECOVERY_ROLLBACK")` writes END and the audit entry. Otherwise it pushes the next LSN.
3. When the heap is empty: `complete = True`.

**Why a crash during undo is safe:** every CLR records `undo_next`. The next
recovery redoes the CLRs that were made durable (repeating history), then
starts undo at the newest CLR and jumps straight past everything already undone.

### 1.12 Audit trail

| Function | What it does |
|---|---|
| `_digest(body)` (530) | SHA-256 hex of `json.dumps(body, sort_keys=True)`. `sort_keys` makes the hash independent of dict order. |
| `_audit_append(event, tx, user, **detail)` (534) | Builds `{seq, event, tx, user, ...detail, prev_hash}` with `seq = len + 1` and `prev_hash` = the previous entry's hash (or 64 zeros), adds `hash = _digest(body)`, and appends it. Changing any old entry breaks its hash and every later `prev_hash`. |
| `_audit_has(event, tx)` (545) | True if such an entry exists. It makes the commit audit idempotent. |
| `_audit_commit(tx, user, commit_lsn)` (548) | If a COMMIT entry for `tx` already exists, does nothing, so it is safe after any number of crashes. Otherwise writes one `UPDATE` entry (`key, page, before, after, lsn`) for each **effective** update, oldest first, then one `COMMIT`. Called by `commit()` and by analysis for winners. |
| `_user_of(entry)` (560) | The user who called `begin()`. Taken from the ATT, which analysis fills from BEGIN or from the checkpoint's ATT copy. Falls back to searching the log for BEGIN, then `"unknown"`. |
| `audit_entries()` (569) | Returns a **deep copy**, so callers cannot tamper with the store's trail. |
| `verify_audit(entries=None)` (573) | Walks the list (default: the store's own) with `previous = "0"*64`. For each entry it recomputes the hash of everything except `hash` and compares `prev_hash` with `previous`. Returns the `seq` of the first bad entry, or `None` if all are fine. If entry 2 of 5 is deleted, entry 3's `prev_hash` no longer matches entry 1's hash, so it reports **3**. Malformed entries (not a dict, unhashable values) also count as bad. |

### 1.13 Inspection

| Function | What it returns |
|---|---|
| `snapshot()` (592) | `{key: value}` for all keys. A buffered page overrides the disk page: what a reader would see now. |
| `disk_snapshot()` (600) | `{key: value}` as stored on disk only. |
| `log_records()` (607) | A deep copy of every present record (durable and volatile tail), oldest first. |
| `flushed_lsn`, `master_lsn` (613, 617) | Read-only properties used by the tests, `scenarios.py`, and `experiment.py`. |

---

## 2. `worksheet.py` (Worksheet Part D)

These functions work on the reference `aries.py` objects (`LogRecord` with
`.lsn`, `.kind`, `.tx_id`, `.prev_lsn`, `.page_id`, `.undo_next_lsn`).

#### `redo_decision(record, dpt, disk_page_lsn) -> str` (line 13)
The three ARIES redo tests for **one** record:
1. not `UPDATE`/`CLR` → `ValueError`;
2. page not in `dpt` → `"not in DPT"`;
3. `record.lsn < dpt[page]` → `"LSN < recLSN"`;
4. `disk_page_lsn >= record.lsn` → `"pageLSN >= LSN"`;
5. otherwise → `"apply"`.

The order matters. With `dpt={"C": 9}` and `disk_page_lsn=99`, the answer is
`"LSN < recLSN"` because test 2 is checked first (and it needs no disk read).

#### `undo_chain(records, tx_id) -> list[int]` (line 36)
The UPDATE LSNs that undo still has to compensate, newest first.
1. Indexes records by LSN (`records` may be any slice of the log, in any order).
2. No records for `tx_id` → `ValueError`. Has a `COMMIT` → `ValueError`
   (committed work is never undone).
3. Starts at the transaction's largest LSN and walks: UPDATE → collect it, go to
   `prev_lsn`; CLR → go to `undo_next_lsn` (skip what was already undone);
   ABORT/END → `prev_lsn`; BEGIN → stop. It also stops if the next record is not
   in the slice.

#### `failover_loss(commits, standby_lsn) -> (lost, window)` (line 70)
What promoting a standby that has flushed up to `standby_lsn` loses.
1. `ValueError` if `standby_lsn < 0` or the commit LSNs do not strictly increase.
2. A commit survives if `commit_lsn <= standby_lsn`. `lost` = the others, in order.
3. Nothing lost → `([], 0.0)`. Otherwise `window = time of last lost commit −
   time of last surviving commit`, or `− time of first lost commit` if none survived.

Example: commits at LSN 10/25/40/52 and times 0/4/9.5/12 with a standby at 30
gives `([3, 4], 12 − 4 = 8.0)`.

---

## 3. `experiment.py` — checkpoint policies

| Name | What it does |
|---|---|
| `PAGES` | 5 pages × 4 keys (`k0…k19`) plus `batch_total` on P0, written only by the batch transaction (strict 2PL: no one else touches its key). |
| `POLICIES` | `(name, checkpoint every N transactions, with batch?)`: none, 50, 20, 5, and "every 5 without the long transaction". |
| `run(policy_every, transactions=128, seed=302, flush_every=3, with_batch=True)` | Builds a store and an **oracle** dict (the independent record of committed work). With a fixed `random.Random(seed)` so every policy sees the same workload, it runs the transactions: at #10 the batch transaction begins and writes every 15 transactions, never committing; each normal transaction does 1–4 random writes, sometimes takes a savepoint and rolls back to it, and aborts ~10% of the time; the last one is left running. Only committed writes still in effect are copied into the oracle. Every `flush_every` transactions it flushes one random page (steal), and every `policy_every` transactions it checkpoints. At the end it records log size, calls `truncate_log()`, `crash()`, `recover()`, and returns all counters plus `match = (snapshot == oracle)`. |
| `main()` | Parses `--transactions`, `--seed`, and `--flush-every`, runs every policy, and prints a Markdown table (saved as `experiment_output.txt`, copied into `results.md`). |

## 4. `scenarios.py` — the 7 required cases

| Name | What it does |
|---|---|
| `show_log(store)` | Prints every present log record on one line. `*` marks records still in the volatile tail. |
| `show_report(report)` | Prints the interesting keys of a `recover()` result. |
| `case(title)` | Prints a header and returns a fresh store with the standard pages. |
| `main()` | Runs the cases one after another: 1 redo of a buffered commit · 2 undo of a stolen page · 3 winner and loser on one page · 4a/4b savepoint rollback then commit / then crash · 5 `undo_limit=1` then a second recovery · 6 truncation pinned by a long transaction · 7 crash between commit force and audit. Output is in `scenarios_output.txt`. |

## 5. `test_extra.py` — my tests

| Test | What it proves |
|---|---|
| `test_two_crashes_in_a_row_with_winner_and_loser` | Two **incomplete** recoveries in a row (the first CLR is lost the first time), then a full one: exactly 2 CLRs for 2 updates, one END, one `RECOVERY_ROLLBACK`; the winner survives. |
| `test_commit_crash_point_then_two_restarts_keeps_one_commit_entry` | A crash after the commit force, then two restarts (the first with `undo_limit=0`): the audit has exactly `UPDATE bob, UPDATE dave, COMMIT`, and the chain verifies. |
| `test_rollback_releases_later_savepoints_but_keeps_target` | Rolling back to savepoint 1 releases savepoint 2 (`ValueError`), savepoint 1 stays reusable, a repeated rollback writes 0 CLRs, and abort adds no extra CLR. |
| `test_abort_after_partial_rollback_never_undoes_twice` | The exact CLR sequence `(bob→2), (bob→50), (alice→100)`: abort skips the updates already compensated. |
| `test_flush_page_edge_cases` | Unknown page → `KeyError`, empty name → `ValueError`, unbuffered or clean page → `False`, and after a flush `flushed_lsn >= pageLSN` (WAL). |
| `test_constructor_validation` | A duplicate key across pages, a bool value, or an empty page ID → `ValueError`. The default pages are used for `None`. |
| `test_truncation_without_checkpoint_removes_nothing` | Without a checkpoint, `truncate_log()` returns 1 and keeps everything. |
| `test_truncation_never_drops_undurable_records_or_recLSN` | A dirty page's recLSN pins truncation, and recovery after truncation is correct. |
| `test_audit_entries_are_copies_and_deletion_is_detected` | Clearing the returned list does not affect the store. Deleting entry 2 is reported as seq 3. |
| `test_lsns_of_lost_tail_are_reused_and_tx_ids_are_not` | A lost END's LSN is reused by recovery, but a lost transaction's ID is never handed out again. |
| `test_methods_rejected_during_incomplete_recovery` | After `undo_limit` stops recovery, `begin`, `checkpoint`, `flush_page`, and `truncate_log` raise `RuntimeError`, while `flush_log` and `verify_audit` still work. |

`kinds(store, tx)` lists the record kinds, optionally for one transaction.
`restart(store, **kw)` is `crash()` followed by `recover(**kw)`.
