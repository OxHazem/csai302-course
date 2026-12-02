"""Lab 8 Worksheet, Part D: three short recovery functions.

Each one is small. Read the docstring, then write the body in place of the TODO.
Records are the `LogRecord` objects of `labs/lab08/aries.py` (for example `db.log.records`).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # labs/lab08, for aries.py
from aries import ABORT, BEGIN, CLR, COMMIT, END, UPDATE  # noqa: E402,F401  (use these names)


def redo_decision(record, dpt, disk_page_lsn):
    """Decide what ARIES redo does with one UPDATE or CLR.

    dpt is the dirty page table built by analysis ({page_id: rec_lsn}); disk_page_lsn is the
    pageLSN of record.page_id on disk. Test in this order and return the first that holds:
        "not in DPT"      the page is not in dpt
        "LSN < recLSN"    record.lsn < dpt[page]
        "pageLSN >= LSN"  disk_page_lsn >= record.lsn
        "apply"           otherwise
    Any record that is not an UPDATE or a CLR raises ValueError.
    """
    if record.kind not in (UPDATE, CLR):
        raise ValueError(f"redo only looks at UPDATE and CLR records, not {record.kind}")
    page = record.page_id
    if page not in dpt:
        return "not in DPT"          # the page was clean at the crash: change is on disk
    if record.lsn < dpt[page]:
        return "LSN < recLSN"        # the page was flushed after this change
    if disk_page_lsn >= record.lsn:
        return "pageLSN >= LSN"      # the disk page already contains this change
    return "apply"


def undo_chain(records, tx_id):
    """Return the LSNs of tx_id's UPDATE records that undo still has to compensate, newest first.

    Start at the transaction's last record in `records` and walk backwards:
        UPDATE -> it needs undoing; continue at its prev_lsn
        CLR    -> its update is already undone; continue at its undo_next_lsn
        ABORT or END -> continue at its prev_lsn
        BEGIN  -> stop
    A transaction with no records, or with a COMMIT record, raises ValueError
    (committed work is never undone). `records` may be any slice of the log, so look
    records up by their .lsn, not by their position in the list.
    """
    by_lsn = {r.lsn: r for r in records}
    mine = [r for r in records if r.tx_id == tx_id]
    if not mine:
        raise ValueError(f"no log records for transaction {tx_id}")
    if any(r.kind == COMMIT for r in mine):
        raise ValueError(f"transaction {tx_id} committed; committed work is never undone")
    chain = []
    lsn = max(r.lsn for r in mine)           # the transaction's last record
    while lsn is not None and lsn in by_lsn:
        record = by_lsn[lsn]
        if record.kind == UPDATE:
            chain.append(lsn)                # still in effect: undo must compensate it
            lsn = record.prev_lsn
        elif record.kind == CLR:
            lsn = record.undo_next_lsn       # jump over everything this CLR already undid
        elif record.kind == BEGIN:
            lsn = None
        else:                                # ABORT or END
            lsn = record.prev_lsn
    return chain


def failover_loss(commits, standby_lsn):
    """What a standby promotion loses.

    commits: [(tx_id, commit_lsn, commit_time_seconds), ...] on the old primary, in commit order.
    standby_lsn: the last LSN the standby has flushed. A commit survives if commit_lsn <= standby_lsn.

    Return (lost, window):
        lost   = tx ids of the commits that do not survive, in commit order
        window = 0.0 if nothing is lost; otherwise the time of the last lost commit minus the time of
                 the last surviving commit (or minus the first lost commit, if none survives)
    Raise ValueError if standby_lsn is negative or the commit LSNs do not strictly increase.
    """
    if standby_lsn < 0:
        raise ValueError("standby_lsn cannot be negative")
    lsns = [lsn for _, lsn, _ in commits]
    if any(a >= b for a, b in zip(lsns, lsns[1:])):
        raise ValueError("commit LSNs must strictly increase")
    survived = [c for c in commits if c[1] <= standby_lsn]
    lost = [c for c in commits if c[1] > standby_lsn]
    if not lost:
        return [], 0.0
    start = survived[-1][2] if survived else lost[0][2]
    return [tx for tx, _, _ in lost], float(lost[-1][2] - start)
