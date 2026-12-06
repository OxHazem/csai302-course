"""Original tests for Practice 8 (in addition to the public test_student.py)."""

import unittest

from student import RecoverableStore, SimulatedCrash

PAGES = {"P1": {"alice": 100, "bob": 50}, "P2": {"carol": 70, "dave": 30}}
START = {"alice": 100, "bob": 50, "carol": 70, "dave": 30}


def kinds(store, tx_id=None):
    return [r["kind"] for r in store.log_records() if tx_id is None or r["tx"] == tx_id]


def restart(store, **kwargs):
    store.crash()
    return store.recover(**kwargs)


class ExtraTests(unittest.TestCase):
    def setUp(self):
        self.store = RecoverableStore(PAGES)

    # --- two crashes in a row --------------------------------------------------
    def test_two_crashes_in_a_row_with_winner_and_loser(self):
        """Crash, crash again before any new work, then a third restart: no double undo."""
        winner = self.store.begin("alice")
        self.store.write(winner, "alice", 1)
        self.store.commit(winner)
        loser = self.store.begin("bob")
        self.store.write(loser, "carol", 2)
        self.store.write(loser, "dave", 3)
        self.store.flush_page("P2")  # steal: the loser's values reach disk
        first = restart(self.store, undo_limit=1)
        self.assertFalse(first["complete"])
        second = restart(self.store, undo_limit=1)  # the first CLR was never flushed
        self.assertFalse(second["complete"])
        self.store.flush_log()
        third = restart(self.store)
        self.assertTrue(third["complete"])
        self.assertEqual(self.store.snapshot(), {**START, "alice": 1})
        self.assertEqual(kinds(self.store, loser).count("CLR"), 2)
        self.assertEqual(kinds(self.store, loser).count("END"), 1)
        rollbacks = [e for e in self.store.audit_entries() if e["event"] == "RECOVERY_ROLLBACK"]
        self.assertEqual([e["tx"] for e in rollbacks], [loser])

    def test_commit_crash_point_then_two_restarts_keeps_one_commit_entry(self):
        tx = self.store.begin("ivan")
        self.store.write(tx, "bob", 9)
        self.store.write(tx, "dave", 8)
        self.store.crash_points.add("commit:after-log-flush")
        with self.assertRaises(SimulatedCrash):
            self.store.commit(tx)
        first = restart(self.store, undo_limit=0)  # winner handled in analysis, undo stops
        self.assertEqual(first["winners"], [tx])
        restart(self.store)
        events = [(e["event"], e.get("key")) for e in self.store.audit_entries()]
        self.assertEqual(events, [("UPDATE", "bob"), ("UPDATE", "dave"), ("COMMIT", None)])
        self.assertIsNone(self.store.verify_audit())

    # --- edge cases the public tests do not cover --------------------------------
    def test_rollback_releases_later_savepoints_but_keeps_target(self):
        tx = self.store.begin("alice")
        first = self.store.savepoint(tx)
        self.store.write(tx, "alice", 1)
        second = self.store.savepoint(tx)
        self.store.write(tx, "bob", 2)
        self.assertEqual(self.store.rollback_to(tx, first), 2)
        with self.assertRaises(ValueError):
            self.store.rollback_to(tx, second)  # released
        self.store.write(tx, "carol", 3)
        self.assertEqual(self.store.rollback_to(tx, first), 1)  # target still usable
        self.assertEqual(self.store.rollback_to(tx, first), 0)  # nothing left to undo
        self.store.abort(tx)
        self.assertEqual(self.store.snapshot(), START)
        self.assertEqual(kinds(self.store, tx).count("CLR"), 3)  # abort adds no CLR

    def test_abort_after_partial_rollback_never_undoes_twice(self):
        tx = self.store.begin("alice")
        self.store.write(tx, "alice", 1)
        point = self.store.savepoint(tx)
        self.store.write(tx, "bob", 2)
        self.store.write(tx, "bob", 3)
        self.store.rollback_to(tx, point)
        self.store.abort(tx)
        clrs = [r for r in self.store.log_records() if r["kind"] == "CLR"]
        self.assertEqual([(r["key"], r["after"]) for r in clrs],
                         [("bob", 2), ("bob", 50), ("alice", 100)])
        self.assertEqual(self.store.snapshot(), START)

    def test_flush_page_edge_cases(self):
        with self.assertRaises(KeyError):
            self.store.flush_page("P9")
        with self.assertRaises(ValueError):
            self.store.flush_page("")
        self.assertFalse(self.store.flush_page("P1"))  # not buffered
        tx = self.store.begin("alice")
        self.store.read(tx, "alice")
        self.assertFalse(self.store.flush_page("P1"))  # buffered but clean
        lsn = self.store.write(tx, "alice", 5)
        self.assertTrue(self.store.flush_page("P1"))
        self.assertGreaterEqual(self.store.flushed_lsn, lsn)  # WAL rule

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            RecoverableStore({"P1": {"a": 1}, "P2": {"a": 2}})  # key on two pages
        with self.assertRaises(ValueError):
            RecoverableStore({"P1": {"a": False}})
        with self.assertRaises(ValueError):
            RecoverableStore({"": {"a": 1}})
        self.assertEqual(RecoverableStore().snapshot(), START)

    def test_truncation_without_checkpoint_removes_nothing(self):
        for value in range(3):
            tx = self.store.begin("alice")
            self.store.write(tx, "alice", value)
            self.store.commit(tx)
        self.store.flush_page("P1")
        self.assertEqual(self.store.truncate_log(), 1)
        self.assertEqual(self.store.log_records()[0]["lsn"], 1)

    def test_truncation_never_drops_undurable_records_or_recLSN(self):
        tx = self.store.begin("alice")
        self.store.write(tx, "alice", 1)
        self.store.commit(tx)
        dirty = self.store.begin("bob")
        rec_lsn = self.store.write(dirty, "carol", 2)
        self.store.commit(dirty)  # P2 dirty with recLSN = rec_lsn
        self.store.flush_page("P1")
        self.store.checkpoint()
        self.assertLessEqual(self.store.truncate_log(), rec_lsn)
        restart(self.store)
        self.assertEqual(self.store.snapshot(), {**START, "alice": 1, "carol": 2})

    def test_audit_entries_are_copies_and_deletion_is_detected(self):
        for value in (1, 2, 3):
            tx = self.store.begin("alice")
            self.store.write(tx, "alice", value)
            self.store.commit(tx)
        entries = self.store.audit_entries()
        entries.clear()
        self.assertEqual(len(self.store.audit_entries()), 6)
        trail = self.store.audit_entries()
        del trail[1]  # remove seq 2: seq 3 now points at a hash that is not before it
        self.assertEqual(self.store.verify_audit(trail), 3)

    def test_lsns_of_lost_tail_are_reused_and_tx_ids_are_not(self):
        tx = self.store.begin("alice")
        self.store.commit(tx)  # BEGIN 1, COMMIT 2 (durable), END 3 (lost)
        lost_tx = self.store.begin("bob")  # BEGIN 4 (lost)
        restart(self.store)
        lsns = [r["lsn"] for r in self.store.log_records()]
        self.assertEqual(lsns, [1, 2, 3])  # recovery's END reused LSN 3
        self.assertGreater(self.store.begin("carol"), lost_tx)

    def test_methods_rejected_during_incomplete_recovery(self):
        tx = self.store.begin("erin")
        self.store.write(tx, "alice", 1)
        self.store.write(tx, "bob", 2)
        self.store.flush_log()
        restart(self.store, undo_limit=1)
        for call in (lambda: self.store.begin("x"), lambda: self.store.checkpoint(),
                     lambda: self.store.flush_page("P1"), lambda: self.store.truncate_log()):
            with self.assertRaises(RuntimeError):
                call()
        self.store.flush_log()  # allowed while crashed
        self.assertIsNone(self.store.verify_audit())  # inspection is allowed too


if __name__ == "__main__":
    unittest.main(verbosity=2)
