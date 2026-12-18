"""My own tests for Practice 11 (in addition to the public test_student.py).

Run from the repository root:
    .venv/bin/python labs/lab11/practice/test_extra.py
"""

import math
import threading
import unittest

from student import MISSING, LearnedIndex, SharedStore, TieredCache, item_similarity, recommend


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class GatedDB:
    """A loader that reads the value first and then waits on `gate`, so a test can change the
    database (and invalidate) while a load is in the middle of running."""

    def __init__(self, data):
        self.data = dict(data)
        self.calls = 0
        self.gate = None
        self.started = threading.Event()        # set as soon as a load has read its value
        self.lock = threading.Lock()

    def __call__(self, key):
        with self.lock:
            self.calls += 1
        value = self.data.get(key)
        self.started.set()
        if self.gate is not None:
            self.gate.wait(5)
        return value


# ===================================================================== Part A: SharedStore
class SharedStoreExtraTests(unittest.TestCase):
    def test_lru_eviction_order(self):
        """With 3 slots, each new key evicts the least recently used one, and both get and set
        count as a use."""
        s = SharedStore(max_keys=3)
        for k in ("a", "b", "c"):
            s.set(k, k.upper())
        s.get("a")                  # recency order is now: b, c, a
        s.set("b", "B2")            # overwriting is a use too:   c, a, b
        s.set("d", "D")             # full -> evicts c (LRU):      a, b, d
        self.assertIs(s.get("c"), MISSING)
        s.set("e", "E")             # evicts a:                    b, d, e
        self.assertIs(s.get("a"), MISSING)
        self.assertEqual([s.get(k) for k in ("b", "d", "e")], ["B2", "D", "E"])

    def test_overwrite_replaces_ttl_and_delete_of_expired_is_false(self):
        clock = FakeClock()
        s = SharedStore(clock)
        s.set("k", 1, ttl=5)
        s.set("k", 2)                           # new value and no TTL any more
        clock.now = 100
        self.assertEqual(s.get("k"), 2)
        s.set("t", 3, ttl=1)
        clock.now = 101
        self.assertFalse(s.delete("t"))         # expired: no live entry was removed


# ===================================================================== Part A: TieredCache
class TieredCacheExtraTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.db = GatedDB({f"p{i}": {"id": i, "price": 10 + i} for i in range(20)})
        self.store = SharedStore(self.clock)
        self.a, self.b, self.c = (TieredCache(self.db, self.store, self.clock, l1_size=8, l1_ttl=5,
                                              l2_ttl=60, negative_ttl=10) for _ in range(3))

    def test_loader_fails_then_succeeds(self):
        """A failure is raised to the caller, is not cached (not even as a negative entry), and
        the next get calls the loader again and caches the real value."""
        calls = [0]

        def flaky(key):
            calls[0] += 1
            if calls[0] == 1:
                raise ConnectionError("db down")
            return "value"

        cache = TieredCache(flaky, SharedStore(self.clock), self.clock)
        with self.assertRaises(ConnectionError):
            cache.get("k")
        self.assertIs(cache.store.get("k"), MISSING)
        self.assertEqual(cache.get("k"), "value")
        self.assertEqual(cache.last_tier, "loader")
        self.assertEqual(cache.get("k"), "value")
        self.assertEqual(cache.last_tier, "L1")
        self.assertEqual((calls[0], cache.stats["loads"]), (2, 2))

    def test_stale_fill_invalidated_by_third_server(self):
        """Server A starts a load, server C (not A, not B) changes the product and invalidates.
        A's old value must not reach L2 or A's L1, so B and A both read the new price."""
        self.db.gate = threading.Event()
        got = []
        reader = threading.Thread(target=lambda: got.append(self.a.get("p3")))
        reader.start()
        self.assertTrue(self.db.started.wait(5))     # A's load has read the old price
        self.db.data["p3"] = {"id": 3, "price": 333}
        self.c.invalidate("p3")
        self.db.gate.set()
        reader.join()
        self.db.gate = None
        self.assertEqual(got[0]["price"], 13)        # A's caller gets what its load read
        self.assertIs(self.store.get("p3"), MISSING)
        self.assertEqual(self.b.get("p3")["price"], 333)
        self.assertEqual(self.b.last_tier, "loader")
        self.assertEqual(self.a.get("p3")["price"], 333)
        self.assertEqual(self.a.last_tier, "L2")     # B's fresh load filled L2, A's L1 was empty

    def test_put_counts_as_invalidation_for_a_running_load(self):
        """A put on B while A is loading: A's old value must not overwrite B's new one."""
        self.db.gate = threading.Event()
        reader = threading.Thread(target=self.a.get, args=("p4",))
        reader.start()
        self.assertTrue(self.db.started.wait(5))
        self.b.put("p4", {"id": 4, "price": 1})
        self.db.gate.set()
        reader.join()
        self.assertEqual(self.store.get("p4"), {"id": 4, "price": 1})
        self.assertEqual(self.a.get("p4")["price"], 1)

    def test_put_on_one_server_is_read_from_another(self):
        """B has the old value in L1. A put on A must drop it, so B reads the new value from L2
        without calling the database."""
        self.assertEqual(self.b.get("p5")["price"], 15)
        self.assertEqual(self.b.get("p5")["price"], 15)
        self.assertEqual(self.b.last_tier, "L1")
        self.a.put("p5", {"id": 5, "price": 50})
        self.assertEqual(self.b.get("p5")["price"], 50)
        self.assertEqual(self.b.last_tier, "L2")
        self.assertEqual(self.c.get("p5")["price"], 50)
        self.assertEqual(self.c.last_tier, "L2")
        self.assertEqual(self.a.get("p5")["price"], 50)
        self.assertEqual(self.a.last_tier, "L1")
        self.assertEqual(self.db.calls, 1)           # only B's first read hit the database

    def test_created_product_is_seen_after_invalidate(self):
        """A negative entry hides a new product until negative_ttl, unless it is invalidated."""
        self.assertIsNone(self.a.get("new"))
        self.db.data["new"] = {"id": "new"}
        self.assertIsNone(self.b.get("new"))         # still the cached "does not exist"
        self.assertEqual(self.b.stats["negative_hits"], 1)
        self.a.invalidate("new")
        self.assertEqual(self.b.get("new"), {"id": "new"})
        self.assertEqual(self.db.calls, 2)


# ===================================================================== Part B
class LearnedIndexExtraTests(unittest.TestCase):
    def test_eps_zero_and_misses_outside_the_key_range(self):
        """eps=0 means every prediction is exact, so a lookup compares a single key. Keys below
        the smallest or above the largest key must miss, not crash."""
        keys = [k * k for k in range(1, 500)]           # a curve: needs many segments
        index = LearnedIndex(keys, eps=0)
        for i, k in enumerate(keys):
            self.assertEqual(index.predict(k), i)
            self.assertEqual(index.lookup(k), i)
            self.assertEqual(index.last_probes, 1)
        self.assertIsNone(index.lookup(-10))
        self.assertIsNone(index.lookup(10**9))
        self.assertIsNone(index.lookup(2))              # between 1 and 4

    def test_buffer_limit_one_retrains_on_every_insert(self):
        index = LearnedIndex([10, 20, 30], eps=1, buffer_limit=1)
        for k in (25, 5, 35, 20):                       # 20 is a duplicate: ignored
            index.insert(k)
        self.assertEqual(index.retrains, 3)
        self.assertEqual(index.range(0, 100), [5, 10, 20, 25, 30, 35])
        self.assertEqual(index.lookup(25), 3)
        self.assertEqual(len(index), 6)

    def test_range_merges_buffer_and_is_half_open(self):
        index = LearnedIndex(range(0, 100, 10), eps=2, buffer_limit=50)
        for k in (15, 55, 100):
            index.insert(k)
        self.assertEqual(index.range(10, 60), [10, 15, 20, 30, 40, 50, 55])
        self.assertEqual(index.range(100, 101), [100])
        self.assertEqual(index.range(50, 50), [])


# ===================================================================== Part C
class RecommenderExtraTests(unittest.TestCase):
    SALES = [("u1", "a"), ("u1", "b"), ("u2", "a"), ("u2", "b"), ("u3", "a"), ("u3", "c"),
             ("u4", "d")]

    def test_similarity_is_symmetric_and_bounded(self):
        items = "abcd"
        for x in items:
            for y in items:
                s = item_similarity(self.SALES, x, y)
                self.assertAlmostEqual(s, item_similarity(self.SALES, y, x))
                self.assertTrue(0.0 <= s <= 1.0)
        self.assertAlmostEqual(item_similarity(self.SALES, "a", "b"), 2 / math.sqrt(6))

    def test_never_recommends_bought_items_and_respects_n(self):
        rec = recommend(self.SALES, "u3", 10)
        self.assertNotIn("a", rec)
        self.assertNotIn("c", rec)
        self.assertEqual(rec, ["b", "d"])               # b is similar to a; d is the popular fill
        self.assertEqual(recommend(self.SALES, "u3", 1), ["b"])
        self.assertEqual(recommend(self.SALES, "u3", 0), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
