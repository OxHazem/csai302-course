"""Extra tests for Practice 7 that go beyond the public contract."""

import unittest

from student import SnapshotStore, WriteConflict


class ExtraSnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = SnapshotStore()  # default {"A": 100, "B": 50}

    def test_default_initial_data(self):
        tx = self.store.begin("reader")
        self.assertEqual((self.store.read(tx, "A"), self.store.read(tx, "B")), (100, 50))
        self.assertIsNone(self.store.read(tx, "missing"))

    def test_deleting_missing_key_is_allowed_and_conflicts_with_creation(self):
        # Edge case: a tombstone on a key that never existed still counts as touching it.
        deleter = self.store.begin("admin")
        creator = self.store.begin("writer")
        self.store.delete(deleter, "C")
        self.assertIsNone(self.store.read(deleter, "C"))
        self.store.write(creator, "C", 5)
        self.assertEqual(self.store.commit(creator), 1)
        with self.assertRaises(WriteConflict):
            self.store.commit(deleter)
        check = self.store.begin("reader")
        self.assertEqual(self.store.read(check, "C"), 5)

    def test_write_after_own_delete_and_recreate_after_delete(self):
        admin = self.store.begin("admin")
        self.store.delete(admin, "A")
        self.store.write(admin, "A", 7)  # last staged change wins
        self.assertEqual(self.store.read(admin, "A"), 7)
        self.store.commit(admin)

        deleter = self.store.begin("admin")
        self.store.delete(deleter, "B")
        self.store.commit(deleter)
        creator = self.store.begin("writer")
        self.assertIsNone(self.store.read(creator, "B"))
        self.store.write(creator, "B", 1)  # recreate a deleted key
        self.assertEqual(self.store.commit(creator), 3)
        check = self.store.begin("reader")
        self.assertEqual((self.store.read(check, "A"), self.store.read(check, "B")), (7, 1))

    def test_forbidden_operation_keeps_pending_changes_and_tx_active(self):
        writer = self.store.begin("writer")
        self.store.write(writer, "A", 60)
        with self.assertRaises(PermissionError):
            self.store.delete(writer, "B")
        self.assertEqual(self.store.read(writer, "A"), 60)
        self.assertEqual(self.store.read(writer, "B"), 50)
        self.assertEqual(self.store.commit(writer), 1)

    def test_conflict_discards_changes_and_does_not_advance_sequence(self):
        first = self.store.begin("writer")
        stale = self.store.begin("writer")
        self.store.write(first, "A", 1)
        self.store.write(stale, "A", 2)
        self.store.write(stale, "B", 3)
        self.assertEqual(self.store.commit(first), 1)
        with self.assertRaises(WriteConflict):
            self.store.commit(stale)
        with self.assertRaises(RuntimeError):
            self.store.commit(stale)
        # Next successful commit is 2, so the failed one used no sequence number.
        tx = self.store.begin("writer")
        self.store.write(tx, "B", 4)
        self.assertEqual(self.store.commit(tx), 2)

    def test_negative_values_allowed_and_invalid_inputs_rejected(self):
        tx = self.store.begin("admin")
        self.store.write(tx, "A", -5)
        self.assertEqual(self.store.read(tx, "A"), -5)
        with self.assertRaises(ValueError):
            self.store.write(tx, "A", 1.5)
        with self.assertRaises(ValueError):
            self.store.delete(tx, "")
        with self.assertRaises(ValueError):
            self.store.read(tx, 3)
        with self.assertRaises(ValueError):
            SnapshotStore({"A": "1"})

    def test_rollback_publishes_nothing_and_closes_tx(self):
        tx = self.store.begin("admin")
        self.store.delete(tx, "A")
        self.store.rollback(tx)
        with self.assertRaises(RuntimeError):
            self.store.write(tx, "A", 1)
        check = self.store.begin("reader")
        self.assertEqual(self.store.read(check, "A"), 100)
        self.assertEqual(self.store.commit(check), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
