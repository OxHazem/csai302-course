# Practice 9 — Results

Files: `student.py` (the store), `test_extra.py` (my tests), `scenarios.py` +
`scenarios_output.txt` (the six required cases), `experiment.py` +
`experiment_output.txt` (rebalancing, balance, per-node HNSW).

Run everything from the repository root:

```bash
.venv/bin/python labs/lab09/practice/test_student.py
.venv/bin/python labs/lab09/practice/test_extra.py
.venv/bin/python labs/lab09/practice/scenarios.py   > labs/lab09/practice/scenarios_output.txt
.venv/bin/python labs/lab09/practice/experiment.py  > labs/lab09/practice/experiment_output.txt
```

## 1. Representation choices

| Thing | Choice | Why |
|---|---|---|
| Ring | A sorted list of `(position, node)`, with `vnodes` points per node at `blake2b("name#i")` (64-bit). A parallel list of positions is used with `bisect`. | Stable across runs, unlike `hash()`. `bisect_right` finds the first point clockwise from a document's hash. |
| Placement | Walk clockwise from `blake2b(doc_id)` and collect new node names until there are `replication` of them. Cached per id, and the cache is cleared whenever the ring changes. | Depends only on the ring, never on who is up, so a failure never moves data. |
| Node | `Node(name, up, docs: {id: Copy}, pending: {tx: share})` | A down node keeps `docs` (crash, not disk loss). `pending` is the 2PC staging area. |
| Version | `Copy(version, unit_vector, text)`, frozen. Versions come from one counter in the coordinator, which is a logical clock. | The store runs in one process, so a global counter totally orders writes. "Newest" is the largest version. Frozen copies can be shared between nodes safely. |
| Written set | `_written`: every id that was ever committed | Tells "never written" (`get` gives `None`) apart from "written but unreachable" (`Unavailable`). Defines `complete`. |
| 2PC | `Node.prepare(tx, share, capacity)` gives a vote and stages the share. The coordinator then calls `commit` or `abort` on every participant. `last_transaction` records votes, shares and the decision. | Keeps the protocol explicit. The scenarios print the votes. |
| Capacity vote | `len(docs) + (ids in the share that are new to this node) > capacity` means NO | Replacing a document already on the node does not add one (`test_replacing_a_document_on_a_full_node_is_allowed`). |
| Repair and rebalance | One routine, `_reconcile(doc)`. It copies the newest **live** version to every live placement node that is missing it or holds an older one. Then it drops copies on live nodes outside the placement, but only if a live placement node now has the document. | `recover`, `add_node` and `remove_node` all reuse it. The return values count copies **written**. Drops are not counted. |
| Search scores | Each node keeps a cached `(sorted ids, matrix)` and computes `matrix @ q`. A stable sort on `-score` breaks ties by `doc_id`. | Vectors are unit length, so a dot product equals cosine similarity. `distances` adds up the rows compared. |
| Extras (not in the API) | `versions(doc_id)` and `node_vectors(name)` are read-only. | The scenarios use the first and the experiment uses the second. |

## 2. The six required cases (`scenarios.py`, see `scenarios_output.txt`)

| # | Case | Observed outcome |
|---|---|---|
| 1 | Placement of five documents (N=3), then `add_node("n6")` | `doc1 [n2,n3,n5]`, `doc2 [n5,n1,n2]`, `doc3 [n4,n2,n5]`, `doc4 [n1,n5,n4]`, `doc5 [n1,n4,n5]`. After adding n6: `doc3 → [n6,n4,n2]` and `doc5 → [n1,n6,n4]` (n6 replaces n5 in both); the other three do not change. `add_node` returned **2**: both copies went to n6, and n5 only dropped copies. Consistent hashing moves data only onto the new node. |
| 2 | Search with one node down, then with all replicas of a document down | All up: 5 nodes asked, 90 distances (30 docs × 3). n3 down: `complete=True`, 4 nodes asked, 78 distances, and **the same results**, because every document still has a live replica. With doc0's replicas `[n1,n5,n4]` down: `complete=False`, doc0 is missing from the results, and `get("doc0")` raises `Unavailable`. |
| 3 | Write while one replica is down, then `recover` | Placement `[n1,n4,n5]`, n1 down. `upsert v2` wrote `[n4,n5]`, so n1 still has v1. **Before recover:** `get` = `v2` (served by n4/n5). If n1 were the only live node it would answer `v1`. **After `recover(n1)`** (returned 1): all three hold v2, and with only n1 up `get` = `v2`. |
| 4 | A write that fails with `Unavailable` | N=3, W=2, n1 and n4 down: `'doc': 1 live replicas < write quorum 2`. n5 has nothing and `get` gives `None`: the quorum check runs **before** any write. The quorum exists so that an acknowledged write survives a failure. With W=2 at least 2 replicas have it, so one crash cannot lose it. Two write quorums always overlap (2W > N), so two conflicting writes always share a replica. |
| 5 | A batch that aborts because one node is full | capacity=3, N=2. Votes: n2 has 1 + 4 = **NO**, n3 has 2 + 3 = **NO**, n4 has 1 + 2 = YES, n5 has 0 + 3 = YES. Decision ABORT. `copies()` is identical to before, and no node has a staged share left. n4 and n5 voted YES and staged their share, but phase 2 told them to abort, so they kept none of it. |
| 6 | Complete search that returns an old version | N=3, **W=1**: write `old` to all three, fail n1 and n4, write `new` (only n5 gets it), fail n5, recover n1 and n4. `search(old vector)` returns `complete=True` with `('doc', 1.0)`, which is the **old** vector. `get` gives `'old'`, so the acknowledged write is invisible. See §4. |

## 3. Experiment (`experiment.py`, see `experiment_output.txt`)

Setup: 2,000 clustered documents (`make_dataset`, dim 32), 5 nodes, N=3, so 6,000 copies.
Ring positions depend on node names, so Part A repeats each setting on 5 clusters with
different names.

### A1. Copies moved by `add_node` (ideal: n6 should own R/6 of the documents, so 1,000 copies = 0.167)

| vnodes | moved (trial 0) | fraction (trial 0) | mean fraction (5 clusters) | range | mean / ideal |
|---:|---:|---:|---:|---:|---:|
| 1 | 1538 | 0.256 | 0.129 | 0.065 – 0.256 | 0.77 |
| 16 | 1146 | 0.191 | 0.174 | 0.132 – 0.205 | 1.04 |
| 128 | 936 | 0.156 | 0.167 | 0.156 – 0.180 | 1.00 |

In every run, "documents whose placement changed" equals "copies moved". Each changed
document gains n6 and loses exactly one old replica, so no copy moves between old nodes.

### A2/A3. Balance (copies per node; ideal 1,200 with 5 nodes, 1,000 with 6)

| vnodes | trial 0, before add | trial 0, after add | mean max/mean (5 clusters) | worst max/mean | mean stdev |
|---:|---|---|---:|---:|---:|
| 1 | 485 1550 1753 1561 651 | 485 439 1515 1561 462 1538 | 1.37 | 1.46 | 334 |
| 16 | 844 1416 1273 1282 1185 | 654 1046 1102 1062 990 1146 | 1.16 | 1.20 | 157 |
| 128 | 1148 1308 1194 1139 1211 | 985 1104 1006 993 976 936 | 1.09 | 1.15 | 77 |

**Interpretation.**
- **Consistent hashing moves only what it must.** Even the worst run moved 26% of the copies,
  never the ~80% that `hash mod n` would move when going from 5 to 6 nodes. With 128 vnodes the cost is right at the ideal
  (mean 1.00×, range 0.156–0.180).
- **With one point per node, the result is luck.** A single node owns one arc, so the new node
  takes whatever arc it lands in: between 6.5% and 25.6% of the copies across five clusters.
  Balance is just as random. One node held 485 copies and another 1,753 (3.6×).
- **More vnodes, smoother everything.** Each node becomes the sum of many small arcs, so the
  spread shrinks roughly like 1/√vnodes: stdev 334 → 157 → 77, and max/mean
  1.37 → 1.16 → 1.09. The cost is a bigger ring (5 × 128 = 640 points) and a slightly longer
  walk per placement.

### B. Per-node HNSW in scatter-gather (vnodes=64, 100 queries, recall@10 vs exact `search`)

| node search | recall@10 | distances / query | vs exact |
|---|---:|---:|---:|
| exact (`store.search`) | 1.000 | 6000 | 1.00 |
| HNSW M=12 **ef=10**, all 3 copies | 0.961 | 723 | 0.12 |
| HNSW M=12 **ef=40**, all 3 copies | 0.999 | 1491 | 0.25 |
| HNSW M=12 ef=10, primary copy only | 0.947 | 664 | 0.11 |
| HNSW M=12 ef=40, primary copy only | 1.000 | 1348 | 0.22 |
| HNSW M=4 ef=10, all 3 copies | 0.892 | 396 | 0.07 |
| HNSW M=4 ef=40, all 3 copies | 0.983 | 805 | 0.13 |
| HNSW M=4 ef=10, primary copy only | 0.736 | 363 | 0.06 |
| HNSW M=4 ef=40, primary copy only | 0.980 | 774 | 0.13 |
| *n3 down:* M=12 ef=10 / ef=40, all copies | 0.930 / 0.999 | 579 / 1194 | (exact: 4819) |
| *n3 down:* M=4 ef=10 / ef=40, all copies | 0.814 / 0.963 | 317 / 647 | |

The queries are `make_dataset(100, 32, seed=2)`, the same kind of query set that
`ann_benchmark.py` uses. Each node returns its local top-10 together with the scores it
computed, and the coordinator merges them.

**Interpretation.**
- **`ef` is the recall/cost dial.** Raising `ef` from 10 to 40 roughly doubles the distances
  (723 → 1,491) and lifts recall from 0.961 to 0.999. Both are still 4–8× cheaper than exact
  scatter-gather, which compares all 6,000 copies.
- **Replication makes exact scatter-gather 3× more expensive.** Every document is compared on
  all three of its replicas. HNSW cost grows roughly with log(n), so indexing all copies
  instead of one costs only ~10% more distances (723 vs 664).
- **Replicas raise HNSW recall.** Each document sits in three different graphs, and a miss in
  one is often found in another. With a sparse graph (M=4, ef=10), recall is 0.892 with all
  copies against 0.736 with one copy, for almost the same number of distances. The price is
  3× the memory and 3–4× the build time (5.6 s vs 1.5 s).
- **A failure lowers recall but keeps the result complete.** With n3 down, every document
  still has a live replica (`complete=True`). The documents that were on n3 now sit in two
  graphs instead of three, so recall at ef=10 drops from 0.961 to 0.930. A "primary copy only"
  design would lose n3's documents completely until the queries fall back to replicas.

## 4. CAP analysis

During a partition (here, nodes that are down or unreachable), the store chooses:

- **Writes: consistency over availability (CP), set by `write_quorum`.** A write needs W live
  placement replicas or it raises `Unavailable` and writes nothing (case 4). A batch is also
  all-or-nothing through 2PC (case 5). Raising W makes writes more durable and less available.
  W=1 accepts writes almost always, but one crash can hide an acknowledged write. W=N refuses
  writes as soon as any replica is down.
- **Reads: availability over consistency (AP).** `get` and `search` answer from any live
  copy (effectively R=1) and never refuse while one copy is reachable. `complete` only means
  "every document has at least one live copy". It does **not** mean "every document is at its
  newest version".

**The stale-but-complete sequence** (case 6, N=3, W=1): write `old` to `[n1,n4,n5]`; fail n1
and n4; write `new`, which only n5 receives (W=1 is satisfied); fail n5; recover n1 and n4.
Anti-entropy runs, but the newest *live* version is `old`. `search` reports `complete=True`
and scores the **old** vector (`('doc', 1.0)` for the old query), and `get` returns `'old'`.

Why: the write reached W=1 replica and the read reached R=2 different ones. R + W = 3 is not
greater than N = 3, so the read set and the write set do not have to overlap. Here they do
not overlap at all. **R + W > N** prevents this: any read quorum then shares at least one
replica with the last write quorum, and choosing the largest version returns the newest
value. With W=1 that rule needs R=3, so every replica must answer and the read refuses while
one is down. Raising W helps writes only if reads use a matching quorum. `scenarios.py`
shows that with W=2 the first sequence's write is refused. A second sequence with W=2 (fail
n1, write `new` to n4 and n5, fail both, recover n1) still returns `old` with `complete=True`,
because the store reads with R=1 (1 + 2 = 3, not > 3). A read rule of R = N − W + 1 = 2 live
replicas per document would raise `Unavailable` there instead of answering stale data. That
moves reads from AP to CP.

## 5. Key invariants

1. **Placement is a pure function of the ring.** Same names give the same placement in every
   run, `replication` distinct nodes, unaffected by `fail` or `recover`.
2. **All or nothing.** A failed `upsert` or `upsert_many` (`ValueError`, `Unavailable`,
   `TransactionAborted`) changes no copy, adds nothing to `_written`, and leaves no staged
   share.
3. **One version per document among live nodes.** After every public operation, all live
   copies of a document carry the same version. Writes go to every live replica. `recover`
   and rebalancing copy the newest live version to every live replica. An older leftover copy
   is dropped. This is why merging each node's local top-k is exact: no live node can rank a
   stale copy above the current one.
4. **Live nodes hold their placement.** For every document with a live copy, the live nodes
   holding it are exactly its live placement nodes. The one exception: if all its placement
   nodes are down, the live node with the newest leftover copy keeps it. A down node is
   brought in line when it recovers.
5. **A reachable copy is never deleted.** Rebalancing drops a leftover copy only after a live
   owner has the document. `remove_node` on a live node raises `Unavailable` (and restores the
   ring) when its copy is the only reachable one and every new owner is down.
6. **`complete=True` ⇒ results equal an exact search over the newest live versions.**

Invariants 3 and 4, and exact search at the end, are checked after every step of 400 random
operations (`test_random_operations_keep_the_store_consistent`). During development I also
ran that test with 300 different seeds, and all passed.

## 6. Known simplifications

- One process and a global version counter. A real system needs vector clocks or hybrid
  logical clocks, plus conflict resolution for concurrent writers. Here "newest" is always
  well defined.
- A failure is a clean crash seen by everyone at once. There is no network partition in
  which two halves both stay up, no timeouts, no gossip, no hinted handoff, no deletes, no
  persistence.
- The 2PC coordinator never fails. There is no prepare log, so the blocking case (coordinator
  dies after PREPARE) cannot happen. Participants that are down are simply not involved,
  because the write goes only to live replicas.
- Repair and rebalancing ignore `capacity`. Only client writes are subject to the vote.
- `recover` repairs the documents placed on the node, as required, and also fixes leftover
  copies the node held from before a membership change made while it was down. Without
  membership changes those two sets are identical, so the counts match the specification.
- Removing a **dead** node loses whatever only it held. Those ids stay in `_written`, so
  `search` honestly reports `complete=False` and `get` raises `Unavailable`.
- Anti-entropy compares versions document by document. Real systems compare Merkle trees so
  they do not scan everything.
- Search asks every live node and compares every copy, so replication makes exact search 3×
  more expensive (§3B).

## 7. Test evidence

```
$ .venv/bin/python labs/lab09/practice/test_student.py
Ran 17 tests in 0.074s
OK

$ .venv/bin/python labs/lab09/practice/test_extra.py
test_aborted_batch_keeps_the_previous_versions (EdgeCases) ... ok
test_bad_arguments (EdgeCases) ... ok
test_empty_store_and_k_larger_than_the_collection (EdgeCases) ... ok
test_replacing_a_document_on_a_full_node_is_allowed (EdgeCases) ... ok
test_vectors_are_stored_normalized (EdgeCases) ... ok
test_add_node_while_one_node_is_down_then_recover (MembershipWithFailures) ... ok
test_removing_a_dead_node_rereplicates_from_survivors (MembershipWithFailures) ... ok
test_removing_a_live_node_never_loses_the_only_reachable_copy (MembershipWithFailures) ... ok
test_random_operations_keep_the_store_consistent (RandomizedInvariants) ... ok
test_complete_search_can_return_an_old_version_when_R_plus_W_le_N (StaleReadWithSmallQuorum) ... ok
test_second_failure_drops_below_quorum (TwoFailuresInARow) ... ok
test_two_failures_then_two_recoveries_converge_on_the_newest_version (TwoFailuresInARow) ... ok
Ran 12 tests in 0.148s
OK
```

Required test types: **two failures in a row** (`TwoFailuresInARow`: n1 fails, a write lands
on n4 and n5, then n4 fails, a write lands on n5 only; the two stale replicas hold different
old versions and both are repaired to v3). **Edge cases the public tests do not cover**: an
empty store and k larger than the collection, replacing a document on a full node,
dead-node removal, a refused live-node removal, and adding a node while another is down.

What the extra tests caught during development: the random test found that two leftover
copies on live nodes could hold different versions when every owner was down, so
`_reconcile` now drops the older leftover. It also found that removing a live node could
delete the only reachable copy, so `remove_node` now refuses in that case.
