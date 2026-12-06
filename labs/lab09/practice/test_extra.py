"""My own tests for Practice 9 (the public contract is in test_student.py).

    .venv/bin/python labs/lab09/practice/test_extra.py
"""

import random
import unittest

import numpy as np

from student import ShardedVectorStore, TransactionAborted, Unavailable

NODES = ["n1", "n2", "n3", "n4", "n5"]
DIM = 8


def vec(seed):
    return np.random.default_rng(seed).normal(size=DIM)


def placement_invariant_holds(store, live_only=True):
    """Each node holds exactly the written documents whose placement includes it.

    With live_only the rule is stated for what the live nodes can see: for every document
    with at least one live copy, the live nodes holding it are exactly its live placement
    nodes. Two exceptions are allowed by design: a document with no live copy (nobody can
    copy it yet), and a document whose placement nodes are all down (the live node keeping
    the only reachable copy must not drop it).
    """
    if not live_only:
        return all(docs == sorted(d for d in store._written if node in store.placement(d))
                   for node, docs in store.copies().items())
    live = set(store.live_nodes())
    for d in store._written:
        holders = {n for n, (_, _, up) in store.versions(d).items() if up}
        targets = {n for n in store.placement(d) if n in live}
        if holders and targets and holders != targets:
            return False
    return True


class TwoFailuresInARow(unittest.TestCase):
    def test_two_failures_then_two_recoveries_converge_on_the_newest_version(self):
        store = ShardedVectorStore(NODES, DIM, write_quorum=1)
        a, b, c = store.placement("doc")
        store.upsert("doc", vec(1), "v1")
        store.fail(a)
        store.upsert("doc", vec(2), "v2")        # b, c
        store.fail(b)
        written = store.upsert("doc", vec(3), "v3")  # only c is left
        self.assertEqual(written, [c])
        self.assertEqual(store.get("doc"), "v3")
        # a holds v1 and b holds v2: two different stale versions
        self.assertEqual(store.versions("doc")[a][1], "v1")
        self.assertEqual(store.versions("doc")[b][1], "v2")
        self.assertEqual(store.recover(a), 1)    # a: v1 -> v3
        self.assertEqual(store.recover(b), 1)    # b: v2 -> v3
        self.assertEqual({t for _, t, _ in store.versions("doc").values()}, {"v3"})
        # any single replica now answers with v3
        for keep in (a, b, c):
            for other in (a, b, c):
                (store.recover if other == keep else store.fail)(other)
            self.assertEqual(store.get("doc"), "v3")

    def test_second_failure_drops_below_quorum(self):
        store = ShardedVectorStore(NODES, DIM)  # N=3, W=2
        a, b, _ = store.placement("doc")
        store.fail(a)
        store.upsert("doc", vec(1), "ok with 2 of 3")
        store.fail(b)
        with self.assertRaises(Unavailable):
            store.upsert("doc", vec(2), "only 1 of 3")
        self.assertEqual(store.get("doc"), "ok with 2 of 3")


class EdgeCases(unittest.TestCase):
    def test_empty_store_and_k_larger_than_the_collection(self):
        store = ShardedVectorStore(NODES, DIM)
        empty = store.search(vec(0), 3)
        self.assertEqual(empty["results"], [])
        self.assertTrue(empty["complete"])       # nothing was written, nothing is missing
        self.assertEqual(empty["distances"], 0)
        for i in range(4):
            store.upsert(f"d{i}", vec(i))
        self.assertEqual(len(store.search(vec(0), 100)["results"]), 4)

    def test_replacing_a_document_on_a_full_node_is_allowed(self):
        store = ShardedVectorStore(["a", "b", "c"], DIM, replication=3, write_quorum=3, capacity=1)
        store.upsert("x", vec(1), "first")
        store.upsert("x", vec(2), "second")       # a replacement does not add a document
        self.assertEqual(store.get("x"), "second")
        with self.assertRaises(TransactionAborted):
            store.upsert("y", vec(3))             # a new id does
        self.assertEqual(store.last_transaction["votes"], {"a": False, "b": False, "c": False})

    def test_aborted_batch_keeps_the_previous_versions(self):
        store = ShardedVectorStore(NODES, DIM, replication=2, write_quorum=1, capacity=2)
        store.upsert("keep", vec(1), "old")
        batch = [("keep", vec(2), "new")] + [(f"f{i}", vec(10 + i), "") for i in range(10)]
        with self.assertRaises(TransactionAborted):
            store.upsert_many(batch)
        self.assertEqual(store.get("keep"), "old")
        self.assertEqual(sum(len(d) for d in store.copies().values()), 2)
        self.assertTrue(all(not n.pending for n in store._nodes.values()))  # nothing staged

    def test_bad_arguments(self):
        store = ShardedVectorStore(NODES, DIM)
        for call in (store.recover, store.remove_node):
            with self.assertRaises(KeyError):
                call("ghost")
        for bad in ("", "n1"):
            with self.assertRaises(ValueError):
                store.add_node(bad)
        for item in ([("a",)], [("a", vec(1), "t", "extra")], [("a", vec(1), 42)]):
            with self.assertRaises(ValueError):
                store.upsert_many(item)
        with self.assertRaises(ValueError):
            store.upsert("a", [1, 2, float("inf"), 4, 5, 6, 7, 8])
        with self.assertRaises(ValueError):
            store.search(vec(1).tolist() + [1.0], 2)
        with self.assertRaises(ValueError):
            ShardedVectorStore(["a", ""], DIM, replication=1, write_quorum=1)
        self.assertIsNone(store.get("never"))

    def test_vectors_are_stored_normalized(self):
        store = ShardedVectorStore(NODES, DIM)
        store.upsert("big", 1000 * vec(5))
        top = store.search(vec(5), 1)["results"][0]
        self.assertEqual(top[0], "big")
        self.assertAlmostEqual(top[1], 1.0, places=9)


class MembershipWithFailures(unittest.TestCase):
    def setUp(self):
        self.store = ShardedVectorStore(NODES, DIM, vnodes=32)
        for i in range(120):
            self.store.upsert(f"doc{i}", vec(i), f"t{i}")

    def test_add_node_while_one_node_is_down_then_recover(self):
        self.store.fail("n2")
        self.store.add_node("n6")
        self.assertTrue(placement_invariant_holds(self.store))          # live nodes are right
        self.assertFalse(placement_invariant_holds(self.store, False))  # n2 still has extras
        self.store.recover("n2")
        self.assertTrue(placement_invariant_holds(self.store, False))   # recover cleaned it
        self.assertTrue(self.store.search(vec(0), 5)["complete"])

    def test_removing_a_dead_node_rereplicates_from_survivors(self):
        self.store.fail("n3")
        self.store.remove_node("n3")
        self.assertNotIn("n3", self.store.copies())
        self.assertTrue(placement_invariant_holds(self.store, False))
        for i in range(120):
            self.assertEqual(len(self.store.versions(f"doc{i}")), 3)
            self.assertEqual(self.store.get(f"doc{i}"), f"t{i}")


    def test_removing_a_live_node_never_loses_the_only_reachable_copy(self):
        store = ShardedVectorStore(NODES, DIM, write_quorum=1, vnodes=32)
        a, b, c = store.placement("doc")
        store.fail(b)
        store.fail(c)
        store.upsert("doc", vec(1), "only on a")
        for other in NODES:  # take down every node except a
            if other != a:
                store.fail(other)
        before = store.copies()
        with self.assertRaises(Unavailable):
            store.remove_node(a)
        self.assertEqual(store.copies(), before)           # nothing changed
        self.assertEqual(store.placement("doc"), [a, b, c])  # ring restored
        self.assertEqual(store.get("doc"), "only on a")


class StaleReadWithSmallQuorum(unittest.TestCase):
    def test_complete_search_can_return_an_old_version_when_R_plus_W_le_N(self):
        store = ShardedVectorStore(NODES, DIM, write_quorum=1)
        a, b, c = store.placement("doc")
        old, new = vec(1), -vec(1)
        store.upsert("doc", old, "old")
        store.fail(a)
        store.fail(b)
        store.upsert("doc", new, "new")       # W = 1: only c
        store.fail(c)
        store.recover(a)
        store.recover(b)                      # nothing newer is reachable
        answer = store.search(old, 1)
        self.assertTrue(answer["complete"])
        self.assertEqual(answer["results"][0][0], "doc")
        self.assertAlmostEqual(answer["results"][0][1], 1.0)  # matched the OLD vector


class RandomizedInvariants(unittest.TestCase):
    def test_random_operations_keep_the_store_consistent(self):
        """After every operation: live copies of a doc agree on one version, live nodes obey the
        placement, and when everything is up `search` equals a brute-force search."""
        rng = random.Random(302)
        store = ShardedVectorStore(NODES, DIM, write_quorum=1, vnodes=16)
        truth = {}  # doc -> newest vector we managed to write
        extra = 6
        for step in range(400):
            op = rng.random()
            live = store.live_nodes()
            if op < 0.55:
                d = f"d{rng.randrange(40)}"
                v = vec(step)
                try:
                    store.upsert(d, v, str(step))
                    truth[d] = v
                except Unavailable:
                    pass
            elif op < 0.75 and len(live) > 1:
                store.fail(rng.choice(live))
            elif op < 0.92:
                down = [n for n in store.copies() if n not in live]
                if down:
                    store.recover(rng.choice(down))
            elif op < 0.96:
                store.add_node(f"n{extra}")
                extra += 1
            elif len(store.copies()) > 3 and live:
                try:  # decommission a live node (dead-node removal is tested separately)
                    store.remove_node(rng.choice(live))
                except Unavailable:
                    pass  # refused: its only copies had no live new owner
            # live copies agree on one version per document
            for d in truth:
                live_versions = {ver for ver, _, up in store.versions(d).values() if up}
                self.assertLessEqual(len(live_versions), 1, (step, d))
            self.assertTrue(placement_invariant_holds(store), step)

        for n in store.copies():
            store.recover(n)
        self.assertTrue(placement_invariant_holds(store, False))
        q = vec(9999)
        got = store.search(q, 10)
        self.assertTrue(got["complete"])  # every node is up and nothing was lost
        qn = q / np.linalg.norm(q)
        expect = sorted(truth, key=lambda d: (-(truth[d] / np.linalg.norm(truth[d])) @ qn, d))
        self.assertEqual([d for d, _ in got["results"]], expect[:10])
        for d, v in truth.items():  # and every document is back at its newest version
            self.assertEqual({t for _, t, _ in store.versions(d).values()},
                             {store.get(d)})


if __name__ == "__main__":
    unittest.main(verbosity=2)
