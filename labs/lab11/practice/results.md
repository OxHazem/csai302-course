# Practice 11 — Results

All numbers below were measured on my machine with the final `student.py`. Counts are
deterministic; wall times depend on the machine.

## 1. Summary

| Check | Result |
|---|---|
| Public tests (`test_student.py`) | 19 / 19 pass |
| My tests (`test_extra.py`) | 12 / 12 pass, 10 repeated runs all OK |
| Benchmark stale reads (40,000 requests, 1% writes) | 0 in all three L1 settings |
| Single flight (32 threads, 0.2 s loader) | 1 loader call |
| Learned index on 200,000 sequential ids | 1 segment |

## 2. Design and representation choices

### Part A — `SharedStore`
- `_data` is an `OrderedDict` of `key -> (value, expires_at, seq)`. The order is recency: `get`
  and `set` move a key to the end, so the least recently used key is always first and is
  evicted with `popitem(last=False)`.
- `_expiry_heap` is a min-heap of `(expires_at, seq, key)`. Before evicting a live key, the
  store pops every expired key from the heap, so expired keys never count against `max_keys`
  and this costs O(log n) per expired key instead of a scan of the whole store. A heap item
  whose `seq` no longer matches the entry (the key was set again or deleted) is ignored.
- One `RLock` protects everything. `publish` copies the subscriber list under the lock and calls
  the callbacks **after** releasing it, because each callback takes its cache's own lock; holding
  two locks in an order that another thread could reverse would deadlock.

### Part A — `TieredCache`
- L1 is an `OrderedDict` of `key -> (value, expires_at)` with LRU eviction at `l1_size`.
- **Negative caching** stores `None` itself (with `negative_ttl`) in both tiers. Since the
  loader returns `None` only for a missing product, a cached `None` always means "does not
  exist". This is why `SharedStore` must return a stored `None` as a real value.
- **Single flight**: `_flights` maps a key to a `_Flight` object (an `Event`, the value or
  exception, and a `stale` flag). The first thread to miss both tiers becomes the leader and
  calls the loader **without** holding the lock (so different keys load in parallel); the others
  wait on the event and receive the same value or the same exception. An exception is never
  cached.
- **Invalidation** removes the key from this L1 and from L2 and publishes `(sender_id, key)`.
  Every other instance drops the key from its L1. An instance ignores its own messages, which
  lets `put` keep the new value in its own L1.
- **No stale fills**: invalidation (local or received) marks the in-progress flight for the key
  as `stale` and removes it from `_flights`. When the load finishes, it installs its value only
  if `stale` is false, and the check plus both writes happen under the instance lock, which an
  invalidation also needs, so they cannot interleave. Removing the flight means a `get` after the
  invalidation starts a fresh load instead of joining the old one.
- **Delete, publish, delete**: `invalidate` deletes L2 before and after publishing. The second
  delete removes a value that another server's load may have written between the first delete
  and the moment the message reached it (its stale check passed just before the message).
- Copying an L2 hit into L1 is done while holding the instance lock, so an invalidation cannot
  land between reading L2 and filling L1.
- `put` follows the same steps as `invalidate` (so it also counts for rule 5) and then writes
  the new value to L2 and to its own L1.
- Threads that waited on another thread's load report `last_tier = "loader"`.

### Part B — `LearnedIndex`
- `_keys` is the sorted list of trained keys; a key's position is its index there.
- `segments` is a list of `(first_key, first_pos, slope)`, and `_seg_keys` holds the first key
  of each segment for a `bisect`. A segment predicts `first_pos + slope * (key - first_key)`,
  rounded and clamped to `[0, n-1]`.
- Segments are built with the **greedy shrinking cone**: for a segment starting at `(k0, p0)`,
  each key `(k, p)` limits the slope to `[(p - eps - p0)/dx, (p + eps - p0)/dx]`. The intersection
  of these intervals shrinks as keys are added; when the next key's interval does not overlap it,
  a new segment starts. The slope is the middle of the final interval. Since every position is
  an integer, rounding a prediction that is within `eps` keeps it within `eps`.
- `lookup` binary-searches only `[pred - eps, pred + eps]`, counting each compared key in
  `last_probes` (at most `floor(log2(2*eps + 1)) + 1`, inside the required bound).
- `_buffer` is a sorted list of inserted keys. When it reaches `buffer_limit`, it is merged with
  `_keys` in one linear pass (`heapq.merge`), the segments are rebuilt and `retrains` grows by 1.
  `contains`, `range` and `len` look at both lists; `lookup` only at the trained keys.

### Part C — recommender
- `_buyers_by_item` builds `item -> set(users)` once; sets make a repeated purchase count once.
- `_cosine(A, B) = |A ∩ B| / sqrt(|A| * |B|)` (0 if either set is empty).
- `recommend` builds the buyer sets once and reuses them for every pair, instead of calling
  `item_similarity` (which rescans all interactions) for every pair. I added these two small
  private helpers so both public functions share one formula; no classes are used.

## 3. The five required cases

### Case 1 — cold read, then a second server

| Step | Tier that answered | Loader calls so far |
|---|---|---|
| Server A `get("p1")` | `loader` (miss in L1 and L2) | 1 |
| Server B `get("p1")` | `L2` | 1 |
| Server B `get("p1")` again | `L1` | 1 |

A's load wrote the value to L2 (shared) and to A's L1. B's L1 is empty, but L2 already has the
value, so B never calls the loader; it copies the value into its own L1, which answers next time.

### Case 2 — 32 threads, same missing key, 0.2 s loader

| Loader | With single flight | Without single flight (plain cache-aside) |
|---|---|---|
| returns a value | **1** call, 32 threads get `"v"`, 211 ms | 32 calls, 207 ms |
| raises `TimeoutError` | **1** call, all 32 threads get the error, 208 ms | 32 calls, 32 errors, 212 ms |

Wall time is about the same because the threads wait in parallel; what single flight saves is
database load (32 → 1 queries for one hot key, the "thundering herd"). With the raising loader,
nothing was cached (L2 stayed `MISSING`), and the next `get` called the loader again (2 calls in
total).

### Case 3 — the stale-fill race

Order of events:
1. Server A: `get("p7")` misses both tiers and starts a load; the loader reads price **17**.
2. The database is changed to price **777**.
3. Server B: `invalidate("p7")` → deletes L2, publishes; A's callback drops its L1 and marks its
   running load `stale`.
4. A's load finishes.

| | A's caller receives | L2 afterwards | next `A.get` | next `B.get` |
|---|---|---|---|---|
| With rule 5 | 17 | `MISSING` | **777** from `loader` | **777** from `L2` |
| Without rule 5 (stale check disabled) | 17 | **17** | 17 from `L1` | 17 from `L2` |

Without rule 5 the old price sits in L2 for the full `l2_ttl` (60 s) and every server serves it,
even though the invalidation happened. With rule 5 the caller still gets what its load read (it
started before the change), but the value is not installed anywhere.

### Case 4 — a missing product looked up 1,000 times

| Setting | Loader calls | `negative_hits` |
|---|---|---|
| `negative_ttl = 10` | **1** | 999 |
| `negative_ttl = 0` (no negative caching) | 1,000 | 0 |

If the product is created at t = 3 s while the negative entry is cached, `get` still returns
`None` (from L1) until the entry expires at t = 10 s; the first `get` after that loads the new
product. If the code that creates the product also calls `invalidate(key)`, the very next `get`
loads it. So negative caching trades up to `negative_ttl` of "not found yet" for protection
against repeated lookups of ids that do not exist (or of a flood of made-up ids).

### Case 5 — learned index (200,000 keys; probes averaged over every 50th key)

| Keys | eps | Segments | Avg probes | Max probes | Max error | log2(n) |
|---|---|---|---|---|---|---|
| sequential | 8 | 1 | 1.00 | 3 | 0 | 17.6 |
| sequential | 64 | 1 | 1.00 | 7 | 0 | 17.6 |
| uniform | 8 | 1,035 | 3.34 | 5 | 8 | 17.6 |
| uniform | 64 | 17 | 6.08 | 8 | 64 | 17.6 |
| lognormal | 8 | 1,037 | 3.31 | 5 | 8 | 17.6 |
| lognormal | 64 | 60 | 6.08 | 8 | 64 | 17.6 |

- Sequential ids are a perfect line, so one segment predicts every position exactly. Max probes
  above 1 come from the first and last keys, where the search window is clipped at the array
  ends and the middle of the window is no longer the predicted position.
- A larger `eps` gives far fewer segments (1,035 → 17) but a wider window (about 3.3 → 6.1
  probes). Probes grow with log2(eps), not with n, which is why both stay far below the 17.6 of a
  binary search over the whole array.
- The max error equals `eps` exactly for the random data, which shows the bound is respected and
  also used fully by the cone.
- Lognormal keys need more segments than uniform at `eps = 64` (60 vs 17) because their density
  changes a lot along the key range, so one line fits fewer keys.

## 4. Benchmark output

```
== Cache, 40,000 requests on 4 servers
  L1 | L1 hits | L2 hits | loader calls | negative hits | stale reads
  off | 0.0% | 71.7% | 11,218 | 74 | 0
  50 entries | 27.5% | 44.2% | 11,217 | 74 | 0
  500 entries | 30.9% | 40.8% | 11,214 | 74 | 0

== Single flight
  case | loader calls | wall time
  32 threads, one cold key, 0.2 s loader | 1 | 214 ms

== Learned index
  keys | eps | segments | B+tree leaves | avg probes | log2(n) | build
  sequential | 8 | 1 | 3,125 | 1.0 | 17.6 | 0.33 s
  sequential | 64 | 1 | 3,125 | 1.0 | 17.6 | 0.31 s
  uniform | 8 | 1,035 | 3,125 | 3.3 | 17.6 | 0.54 s
  uniform | 64 | 17 | 3,125 | 6.1 | 17.6 | 0.56 s
  lognormal | 8 | 1,037 | 3,125 | 3.3 | 17.6 | 0.52 s
  lognormal | 64 | 60 | 3,125 | 6.1 | 17.6 | 0.55 s
  uniform + 5,000 inserts | 32 | 20 |  |  |  | 5 retrains
```

**Cache table.** About 72% of reads are served from a cache in every setting. The loader count
(about 11,200, roughly 28% of reads) barely changes with L1 because it is limited by L2: L2 holds
at most 2,000 of the 10,000 products, so the long tail of the Zipf distribution keeps missing,
and an L1 (at most 500 entries per server) is smaller than L2 and cannot hold anything L2 cannot.
What L1 changes is **where** a hit is served: with 500 entries, 31% of reads never leave the app
server, which saves a network round trip to the shared cache on every one of them. Stale reads
are 0 although 1% of requests change a product, which shows invalidation reaches every server's
L1 and L2. The negative hits (74) are low because the 2% of missing ids are spread over 500
different ids for 400 seconds, so most of them are not asked again within `negative_ttl = 30` s.

**Single flight table.** 32 threads asking for the same cold key at once cause one database
call, and the total time (214 ms) is about one loader call (200 ms), so the waiting threads add
almost no extra time.

**Loader calls chart (L1 = 50).** The run starts cold at 52 loader calls per 100 reads, falls to
about 25–30 within the first minute as L2 fills, and then stays flat. The small rise around
t = 120–140 s is the `l2_ttl = 120` expiry of the entries loaded at the start, which are then
loaded again.

**Learned index table.** See Case 5 above: segments drop sharply as `eps` grows while the
average probes only go from 3.3 to 6.1, all far below log2(n) = 17.6. The B+tree column (3,125
leaves of 64 keys) shows that even the worst case here (1,037 segments) is a third of the B+tree's
leaf count, and at `eps = 64` it is 50 to 180 times smaller on the random data (and a single
segment for sequential ids). The last row is 100,000 keys plus
5,000 inserts with `buffer_limit = 1,000`: exactly 5 retrains, and the rebuilt model still needs
only 20 segments.

The dashboard is in `out/practice_dashboard.html` (submitted as `practice_dashboard.html`).

## 5. Invariants of the cache

- **Never stale after an invalidation:** once `invalidate(k)` or `put(k, v)` returns, no server's
  L1 and not L2 hold the value that was there before, and no load that started before it can
  install its result. Every later `get` returns the value loaded after the invalidation (or the
  `put` value). This assumes the database is updated **before** `invalidate` is called.
- **Errors are never cached:** a failed load leaves both tiers unchanged, so the next `get`
  retries.
- **One load per key per server:** while a key is loading on a server, no second loader call is
  made for it on that server.
- **When nobody calls `invalidate`** (the database is changed directly), a value can be stale for
  at most `l2_ttl + l1_ttl` (65 s with the defaults): L2 keeps it for `l2_ttl`, and an L1 copy
  made just before L2 expires lives `l1_ttl` longer. For a cached "does not exist", the bound is
  `2 × negative_ttl` (20 s), because L1 negative entries also use `negative_ttl`.

## 6. Comparison with the lab's B+tree

Measured with the lab's `BPlusTree` (fanout 64) on the same 200,000 keys, every 50th key:

| | B+tree (fanout 64) | Learned index, eps = 64 |
|---|---|---|
| Comparisons per lookup | 18.8 (inner nodes + leaf) | 6.1 in the final window, plus log2(segments) ≈ 0–6 to find the segment |
| Index size beyond the keys | 3,174 separators × 16 B ≈ 50 KB | 1 / 17 / 60 segments × 24 B ≈ 24 B / 0.4 KB / 1.4 KB |
| Depends on the data | no | yes: 1 segment for sequential, 60 for lognormal |
| Inserts | in place, page splits | buffered, then a full O(n) rebuild |
| Worst case | guaranteed log(n) | still bounded by `eps`, but segments can approach n on adversarial data |

Note that `last_probes` does not count the bisect over the segments (the spec says it should
not), while the B+tree count includes its inner levels. Even with the segment search added, the
learned index uses fewer comparisons, and its model is 35–2,000 times smaller. The B+tree wins on
updates and on predictable performance for any data.

## 7. Known simplifications

- Single flight is per server. If two servers miss the same key at the same moment, each calls
  the loader once (a real system would use a lock or lease key in Redis).
- Pub/sub is synchronous and in-process, so every message arrives before `invalidate` returns.
  Real Redis pub/sub is asynchronous and can drop messages, so the TTLs would be the safety net.
- The delete–publish–delete order narrows the race between an invalidation and another server's
  load to a tiny window but does not make it impossible across machines; real systems use
  versions or leases.
- An L1 copy of an L2 entry can outlive the L2 entry by up to `l1_ttl`, because the store API does
  not return the remaining TTL.
- The same exception object is raised in every waiting thread, so their tracebacks are shared.
- `put` only updates the caches; the caller writes the database.
- The expiry heap keeps outdated items until their time passes (bounded by the number of `set`s
  within one TTL).
- The learned index rebuilds every segment on each retrain (O(n)); a real PGM index merges into
  levels like an LSM tree. Inserting into the sorted buffer costs O(buffer_limit).
- The recommender recomputes the buyer sets from all interactions on every call.

## 8. Part C questions

**1. `item_similarity` for laptop and mouse by hand.**
From `SALES` in `test_student.py`: buyers(laptop) = {u1, u2, u3} and buyers(mouse) = {u1, u2, u6}
(u2 bought the mouse twice, which counts once because these are sets). The intersection is
{u1, u2}, so the similarity is 2 / sqrt(3 × 3) = 2/3 ≈ 0.6667. My code returns
`0.6666666666666666`, the same value.

**2. A shop where "never recommend what the user bought" is wrong.**
A supermarket or pharmacy, or any shop selling consumables (coffee, printer ink, pet food), where
customers buy the same products again and again. I would stop skipping bought items for
products marked as repeatable (for example, pass a set of consumable items and only apply the
`if candidate in bought` filter to the others), and with purchase dates, recommend a repeatable
item again once its usual reorder interval has passed.

**3. A brand-new user and a brand-new item.**
A new user has no purchases, so every similarity score is 0 and the list is filled entirely from
the most popular items (for `SALES`: laptop, mouse, case). A brand-new item can never be
recommended: it has no buyers, so its similarity to every item is 0 and it gets no score, and
since items only come from `interactions`, it is not even in the popularity list. This is the
cold-start problem; it needs another source of information such as item features (category,
brand) or a "new arrivals" slot.

**4. Caching recommendations with the Part A cache.**
I would create a `TieredCache` whose loader is `lambda key: recommend(interactions, user, n)`,
with a key like `rec:<user>:<n>`. The list then comes from L1 on most page views, and the
expensive computation runs once per user per TTL across all servers. The cached list must be
invalidated when **that user buys something** (their bought set changes, so the list may now
contain the item they just bought). Other users' purchases also change the similarities slightly;
for those, the `l2_ttl` (for example, a few hours) or invalidating everything after a nightly
recomputation is enough.

**5. Showing everyone the same popular products.**
This is **popularity bias** (also called the rich-get-richer or Matthew effect): popular items
are shown more, so they are bought more and become even more popular, while the long tail is
never seen. One way to reduce it is to mix exploration into the list, for example reserving one
or two slots for random long-tail or new items, or dividing each score by a power of the item's
popularity so that less popular but relevant items move up.

## 9. Evidence from test runs

```
$ .venv/bin/python labs/lab11/practice/test_student.py
...
Ran 19 tests in 1.431s

OK

$ .venv/bin/python labs/lab11/practice/test_extra.py
...
Ran 12 tests in 0.011s

OK
```

`test_extra.py` covers what STUDENT_TASK.md asks for:

| Required test | Test name |
|---|---|
| LRU eviction order in `SharedStore` | `test_lru_eviction_order` |
| Loader that fails, then succeeds | `test_loader_fails_then_succeeds` |
| Stale fill started on a different instance from the one that invalidates | `test_stale_fill_invalidated_by_third_server` |
| Learned-index edge case | `test_eps_zero_and_misses_outside_the_key_range` |
| `put` on one server read from another | `test_put_on_one_server_is_read_from_another` |

It also has 7 more tests: a TTL replaced by an overwrite, `put` during a running load, a product
created while negatively cached, `buffer_limit = 1`, `range` across the buffer, similarity
symmetry and bounds, and `recommend` with `n = 0` and `n = 1`.

To check the tests are meaningful, I ran them against 6 deliberately broken copies of
`student.py` (a read not counted for LRU, no stale-fill check, `put` not notifying other servers,
errors cached, a too-wide learned-index window, recommending bought items). Each broken copy
failed at least one test.
