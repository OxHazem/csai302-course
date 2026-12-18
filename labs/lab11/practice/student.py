"""Starter API for Practice 11. Complete the classes without changing their signatures."""

import bisect
import heapq
import itertools
import math
import threading
import time
from collections import OrderedDict

MISSING = object()          # "no entry" marker returned by SharedStore.get


# ===================================================== Part A: the two-tier cache
class SharedStore:
    """The L2 tier (like Redis), shared by every TieredCache. Must be thread-safe.

    Representation:
      _data : OrderedDict key -> (value, expires_at, seq). Order = recency (last item = most
              recently used), so the LRU victim is always the first item. expires_at is None
              for keys without a TTL.
      _expiry_heap : min-heap of (expires_at, seq, key) for keys that have a TTL. It lets us
              drop every expired key in O(log n) each, instead of scanning the whole dict,
              before we evict a live key. Heap items can be outdated (the key was set again or
              deleted); `seq` tells us whether an item still matches the current entry.
    """

    def __init__(self, clock=time.monotonic, max_keys=None):
        self.clock = clock
        self.max_keys = max_keys
        self._data = OrderedDict()
        self._expiry_heap = []
        self._seq = itertools.count()
        self._subscribers = []
        self._lock = threading.RLock()

    # ---- helpers (call with the lock held)
    def _is_expired(self, entry, now):
        expires_at = entry[1]
        return expires_at is not None and now >= expires_at

    def _purge_expired(self, now):
        heap = self._expiry_heap
        while heap and heap[0][0] <= now:
            _, seq, key = heapq.heappop(heap)
            entry = self._data.get(key)
            if entry is not None and entry[2] == seq:      # still the same version of the key
                del self._data[key]

    # ---- API
    def get(self, key):
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return MISSING
            if self._is_expired(entry, self.clock()):
                del self._data[key]
                return MISSING
            self._data.move_to_end(key)                     # a read is a "use" for LRU
            return entry[0]

    def set(self, key, value, ttl=None) -> None:
        with self._lock:
            now = self.clock()
            if key not in self._data and self.max_keys is not None and len(self._data) >= self.max_keys:
                self._purge_expired(now)                    # expired keys never count
                while len(self._data) >= self.max_keys:
                    self._data.popitem(last=False)          # evict the least recently used
            seq = next(self._seq)
            expires_at = None if ttl is None else now + ttl
            self._data[key] = (value, expires_at, seq)
            self._data.move_to_end(key)                     # a write is a "use" too
            if expires_at is not None:
                heapq.heappush(self._expiry_heap, (expires_at, seq, key))

    def delete(self, key) -> bool:
        with self._lock:
            entry = self._data.pop(key, None)
            return entry is not None and not self._is_expired(entry, self.clock())

    def subscribe(self, callback) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def publish(self, message) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        # Call the callbacks *outside* the lock: a callback takes its own cache's lock, and we
        # must never hold two locks in an order another thread could reverse (deadlock).
        for callback in subscribers:
            callback(message)


class _Flight:
    """One in-progress load of a key. Waiting threads block on `done`."""

    def __init__(self):
        self.done = threading.Event()
        self.value = None
        self.error = None
        self.stale = False          # set when the key is invalidated while this load runs


class TieredCache:
    """One application server's cache: L1 (in process) -> L2 (SharedStore) -> loader.

    Negative caching: the loader returns None for a product that does not exist, so we cache
    None itself (with negative_ttl). SharedStore keeps None as a real value, which is exactly
    what makes this work; any None we find in a tier is a cached "does not exist".

    Concurrency: one lock (self._lock) protects L1, the in-flight table and the stats. The
    loader is always called *without* the lock, so different keys load in parallel.
    """

    def __init__(self, loader, store, clock=time.monotonic, l1_size=128, l1_ttl=5.0, l2_ttl=60.0,
                 negative_ttl=10.0):
        self.stats = {"l1_hits": 0, "l2_hits": 0, "loads": 0, "negative_hits": 0}
        self.last_tier = None
        self.loader = loader
        self.store = store
        self.clock = clock
        self.l1_size = l1_size
        self.l1_ttl = l1_ttl
        self.l2_ttl = l2_ttl
        self.negative_ttl = negative_ttl
        self._l1 = OrderedDict()            # key -> (value, expires_at); LRU order
        self._flights = {}                  # key -> _Flight currently loading it
        self._lock = threading.RLock()
        self._id = object()                 # identifies messages this instance published
        store.subscribe(self._on_message)

    # ---- L1 helpers (call with the lock held)
    def _l1_get(self, key, now):
        entry = self._l1.get(key)
        if entry is None:
            return MISSING
        if now >= entry[1]:
            del self._l1[key]
            return MISSING
        self._l1.move_to_end(key)
        return entry[0]

    def _l1_put(self, key, value, now):
        ttl = self.negative_ttl if value is None else self.l1_ttl
        self._l1[key] = (value, now + ttl)
        self._l1.move_to_end(key)
        while len(self._l1) > self.l1_size:
            self._l1.popitem(last=False)

    def _forget_locally(self, key):
        """Drop the key from L1 and make any load in progress for it unable to fill the cache."""
        self._l1.pop(key, None)
        flight = self._flights.pop(key, None)
        if flight is not None:
            flight.stale = True             # rule 5: its result must not be installed
            # It is also removed from _flights, so a get() after this starts a fresh load
            # instead of joining the old one and receiving the old value.

    def _on_message(self, message):
        sender, key = message
        if sender is self._id:              # we already handled our own invalidation
            return
        with self._lock:
            self._forget_locally(key)

    # ---- API
    def get(self, key):
        with self._lock:
            now = self.clock()
            value = self._l1_get(key, now)
            if value is not MISSING:
                self.stats["l1_hits"] += 1
                if value is None:
                    self.stats["negative_hits"] += 1
                self.last_tier = "L1"
                return value

            # L2 is read while holding our lock, so an invalidation of this key (which needs
            # our lock in _on_message) cannot slip in between reading L2 and filling L1.
            value = self.store.get(key)
            if value is not MISSING:
                self.stats["l2_hits"] += 1
                if value is None:
                    self.stats["negative_hits"] += 1
                self._l1_put(key, value, now)
                self.last_tier = "L2"
                return value

            # Miss in both tiers: join the load in progress, or become the one who loads.
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = _Flight()
                self._flights[key] = flight
                self.stats["loads"] += 1

        if not leader:
            flight.done.wait()
            with self._lock:
                self.last_tier = "loader"
            if flight.error is not None:
                raise flight.error
            return flight.value

        try:
            flight.value = self.loader(key)                 # slow: no lock held here
        except BaseException as exc:                        # shared with every waiter, not cached
            flight.error = exc

        with self._lock:
            if self._flights.get(key) is flight:
                del self._flights[key]
            # Install only a successful load that was not invalidated while it ran. The check
            # and both writes happen under our lock, and an invalidation needs that lock to
            # mark the flight stale, so the two can never interleave.
            if flight.error is None and not flight.stale:
                ttl = self.negative_ttl if flight.value is None else self.l2_ttl
                self.store.set(key, flight.value, ttl)
                self._l1_put(key, flight.value, self.clock())
            self.last_tier = "loader"
        flight.done.set()                                   # wake the waiters

        if flight.error is not None:
            raise flight.error
        return flight.value

    def invalidate(self, key) -> None:
        # Never publish while holding our lock: other instances' callbacks take their own lock
        # and could be waiting on ours -> deadlock.
        with self._lock:
            self._forget_locally(key)
        self.store.delete(key)
        self.store.publish((self._id, key))   # every other instance drops L1 and marks loads stale
        # Delete again: a load on another server may have passed its "not stale" check and
        # written L2 between our first delete and the moment our message reached it.
        self.store.delete(key)

    def put(self, key, value) -> None:
        # Same order as invalidate (it counts as one for rule 5), but end by writing the new value.
        with self._lock:
            self._forget_locally(key)
        self.store.delete(key)
        self.store.publish((self._id, key))
        with self._lock:
            ttl = self.negative_ttl if value is None else self.l2_ttl
            self.store.set(key, value, ttl)
            self._l1_put(key, value, self.clock())


# ========================================== Part B: an error-bounded learned index
class LearnedIndex:
    """An error-bounded piecewise linear index (the PGM idea) with an insert buffer.

    Representation:
      _keys      : the trained keys, sorted. A key's "position" is its index in this list.
      segments   : list of (first_key, first_pos, slope). A segment covers the keys from its
                   first_key up to the next segment's first_key, and predicts
                   first_pos + slope * (key - first_key).
      _seg_keys  : the first_key of every segment, so the right segment is found by bisect.
      _buffer    : newly inserted keys, sorted, not yet part of the model.
    """

    def __init__(self, keys, eps=32, buffer_limit=256):
        self.segments = []
        self.last_probes = 0
        self.retrains = 0
        self.eps = eps
        self.buffer_limit = buffer_limit
        self._keys = sorted(set(keys))      # keys may come in any order
        self._buffer = []
        self._build()

    def _build(self):
        """Greedy shrinking cone: one pass over the sorted keys.

        A segment starts at (k0, p0). For every later key k at position p, the prediction
        p0 + s * (k - k0) must stay within eps of p, which limits the slope s to
            [(p - eps - p0) / dx, (p + eps - p0) / dx]   with dx = k - k0.
        We keep the intersection of these intervals (the "cone"). When the next key's interval
        does not overlap the cone, no single line can serve it too, so a new segment starts
        at that key. Each segment uses the middle of its final cone as its slope.
        """
        keys, eps = self._keys, self.eps
        segments = []
        i, n = 0, len(keys)
        while i < n:
            k0, p0 = keys[i], i
            lo, hi = -float("inf"), float("inf")
            j = i + 1
            while j < n:
                dx = keys[j] - k0
                new_lo = max(lo, (j - eps - p0) / dx)
                new_hi = min(hi, (j + eps - p0) / dx)
                if new_lo > new_hi:         # the cone is empty: key j starts the next segment
                    break
                lo, hi = new_lo, new_hi
                j += 1
            if j == i + 1:                  # a segment with a single key
                slope = 0.0
            else:
                slope = (lo + hi) / 2
            segments.append((k0, p0, slope))
            i = j
        self.segments = segments
        self._seg_keys = [s[0] for s in segments]

    def predict(self, key) -> int:
        if not self.segments:
            return 0
        s = bisect.bisect_right(self._seg_keys, key) - 1   # last segment starting <= key
        if s < 0:
            s = 0                                          # key below every trained key
        first_key, first_pos, slope = self.segments[s]
        pos = round(first_pos + slope * (key - first_key))
        # A float within eps of an integer position rounds to an integer still within eps.
        return min(max(pos, 0), len(self._keys) - 1)

    def lookup(self, key):
        """Position of key among the trained keys, or None. Searches only [pred-eps, pred+eps]."""
        self.last_probes = 0
        if not self._keys:
            return None
        pred = self.predict(key)
        lo = max(0, pred - self.eps)
        hi = min(len(self._keys) - 1, pred + self.eps)
        keys = self._keys
        while lo <= hi:                     # binary search; at most floor(log2(2*eps+1)) + 1 probes
            mid = (lo + hi) // 2
            self.last_probes += 1
            k = keys[mid]
            if k == key:
                return mid
            if k < key:
                lo = mid + 1
            else:
                hi = mid - 1
        return None

    @staticmethod
    def _in_sorted(lst, key):
        i = bisect.bisect_left(lst, key)
        return i < len(lst) and lst[i] == key

    def contains(self, key) -> bool:
        return self._in_sorted(self._keys, key) or self._in_sorted(self._buffer, key)

    def insert(self, key) -> None:
        if self.contains(key):              # duplicates are ignored
            return
        bisect.insort(self._buffer, key)
        if len(self._buffer) >= self.buffer_limit:
            # Merge two sorted lists in O(n), then retrain the model on all keys.
            self._keys = list(heapq.merge(self._keys, self._buffer))
            self._buffer = []
            self._build()
            self.retrains += 1

    def range(self, lo, hi) -> list:
        """All stored keys k with lo <= k < hi, ascending, from the trained keys and the buffer."""
        def part(lst):
            return lst[bisect.bisect_left(lst, lo):bisect.bisect_left(lst, hi)]
        return list(heapq.merge(part(self._keys), part(self._buffer)))

    def __len__(self) -> int:
        return len(self._keys) + len(self._buffer)


# ======================================================== Part C: a simple recommender
def _buyers_by_item(interactions):
    """item -> set of users who bought it. Sets make a repeated purchase count once."""
    buyers = {}
    for user, item in interactions:
        buyers.setdefault(item, set()).add(user)
    return buyers


def _cosine(buyers_a, buyers_b):
    """|A & B| / sqrt(|A| * |B|): 1.0 when the same users bought both, 0.0 when none overlap."""
    if not buyers_a or not buyers_b:
        return 0.0
    return len(buyers_a & buyers_b) / math.sqrt(len(buyers_a) * len(buyers_b))


def item_similarity(interactions, a, b) -> float:
    """Cosine similarity of the sets of users who bought a and b."""
    buyers = _buyers_by_item(interactions)
    return _cosine(buyers.get(a, set()), buyers.get(b, set()))


def recommend(interactions, user, n=5) -> list:
    """Items the user has not bought, by summed similarity, then filled with popular items."""
    buyers = _buyers_by_item(interactions)       # built once, reused for every pair
    bought = {item for item, users in buyers.items() if user in users}

    # Step 1: score every item the user has not bought by its total similarity to what they bought.
    scores = {}
    for candidate, candidate_buyers in buyers.items():
        if candidate in bought:
            continue
        score = sum(_cosine(buyers[i], candidate_buyers) for i in bought)
        if score > 0:
            scores[candidate] = score
    result = sorted(scores, key=lambda item: (-scores[item], item))[:n]

    # Step 2: not enough? Fill with the most popular items (most buyers first, ties by name).
    if len(result) < n:
        chosen = set(result)
        popular = sorted(buyers, key=lambda item: (-len(buyers[item]), item))
        for item in popular:
            if len(result) == n:
                break
            if item not in bought and item not in chosen:
                result.append(item)
    return result
