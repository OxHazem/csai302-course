"""Run the seven required cases of STUDENT_TASK.md and print the LSN / CLR evidence.

    python labs/lab08/practice/scenarios.py
"""

from student import RecoverableStore, SimulatedCrash

PAGES = {"P1": {"alice": 100, "bob": 50}, "P2": {"carol": 70, "dave": 30}}


def show_log(store, title="log"):
    """Print the log still present, one record per line; '*' marks the volatile tail."""
    print(f"  {title} (durable through LSN {store.flushed_lsn}):")
    for r in store.log_records():
        mark = " " if r["lsn"] <= store.flushed_lsn else "*"
        text = f"   {mark}{r['lsn']:>3} {r['kind']:<10} T{r['tx']} prev={r['prev']}"
        if r["kind"] == "UPDATE":
            text += f" {r['page']}.{r['key']} {r['before']}->{r['after']}"
        elif r["kind"] == "CLR":
            text += f" {r['page']}.{r['key']} ->{r['after']} undoNext={r['undo_next']}"
        elif r["kind"] == "CKPT_END":
            text = f"   {mark}{r['lsn']:>3} CKPT_END   ATT={[(a['tx'], a['status']) for a in r['att']]} DPT={r['dpt']}"
        elif r["kind"] == "CKPT_BEGIN":
            text = f"   {mark}{r['lsn']:>3} CKPT_BEGIN"
        print(text)


def show_report(report):
    keys = ("analysis_start", "analysis_scanned", "winners", "losers", "redo_start",
            "redo_applied", "redo_skipped", "clrs_written", "audit_repaired", "complete")
    print("  recover():", {k: report[k] for k in keys})


def case(title):
    print("\n" + "=" * 78 + f"\n{title}\n" + "=" * 78)
    return RecoverableStore(PAGES)


def main():
    s = case("1. Committed change only in the buffer pool at the crash (redo)")
    t = s.begin("alice"); s.write(t, "alice", 90); s.commit(t)
    print("  disk before crash:", s.disk_snapshot())
    s.crash(); r = s.recover(); show_report(r); print("  after:", s.snapshot())

    s = case("2. Uncommitted change stolen to disk by flush_page (undo)")
    t = s.begin("mallory"); s.write(t, "bob", 0); s.flush_page("P1")
    print("  disk before crash:", s.disk_snapshot())
    s.crash(); r = s.recover(); show_report(r); show_log(s); print("  after:", s.snapshot())

    s = case("3. Winner and loser on the same page, page flushed between them")
    w = s.begin("alice"); l = s.begin("bob")
    s.write(w, "alice", 111); s.commit(w); s.flush_page("P1")
    s.write(l, "bob", 222); s.flush_page("P1")
    print("  disk before crash:", s.disk_snapshot())
    s.crash(); r = s.recover(); show_report(r); show_log(s); print("  after:", s.snapshot())

    s = case("4a. Savepoint rollback, then commit")
    t = s.begin("alice"); s.write(t, "alice", 90); p = s.savepoint(t)
    s.write(t, "bob", 60); s.write(t, "carol", 80)
    print("  rollback_to wrote", s.rollback_to(t, p), "CLRs")
    s.write(t, "dave", 40); s.commit(t); show_log(s)
    print("  audit:", [(e["event"], e.get("key")) for e in s.audit_entries()])
    s.crash(); r = s.recover(); show_report(r); print("  after:", s.snapshot())

    s = case("4b. Savepoint rollback, then crash before commit")
    t = s.begin("alice"); s.write(t, "alice", 1); p = s.savepoint(t)
    s.write(t, "bob", 2); s.rollback_to(t, p); s.flush_log()
    s.crash(); r = s.recover(); show_report(r); show_log(s); print("  after:", s.snapshot())

    s = case("5. Crash during recovery (undo_limit=1), then a second recovery")
    t = s.begin("erin")
    for key, value in (("alice", 1), ("bob", 2), ("carol", 3)):
        s.write(t, key, value)
    s.flush_page("P1"); s.flush_page("P2")
    s.crash(); r = s.recover(undo_limit=1); show_report(r)
    s.flush_log(); s.crash(); r = s.recover(); show_report(r); show_log(s)
    print("  after:", s.snapshot())

    s = case("6. Truncation with a long-running transaction")
    old = s.begin("batch"); s.write(old, "dave", 1)
    for _ in range(3):
        t = s.begin("alice"); s.write(t, "alice", 7); s.commit(t)
    s.flush_page("P1"); s.flush_page("P2"); s.checkpoint()
    print("  first LSN kept:", s.truncate_log(), "(BEGIN of the batch transaction is LSN 1)")
    s.commit(old)
    for _ in range(2):
        t = s.begin("alice"); s.write(t, "alice", 8); s.commit(t)
    s.flush_page("P1"); s.checkpoint()
    print("  after the batch commits, first LSN kept:", s.truncate_log())
    show_log(s)

    s = case("7. Crash between the commit log force and the audit write")
    t = s.begin("ivan"); s.write(t, "carol", 1)
    s.crash_points.add("commit:after-log-flush")
    try:
        s.commit(t)
    except SimulatedCrash as exc:
        print("  SimulatedCrash:", exc, "| audit entries:", s.audit_entries())
    s.crash(); show_report(s.recover())
    s.crash(); show_report(s.recover())
    print("  audit:", [(e["seq"], e["event"], e["tx"], e["user"]) for e in s.audit_entries()],
          "| verify:", s.verify_audit())


if __name__ == "__main__":
    main()
