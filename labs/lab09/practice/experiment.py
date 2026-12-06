"""Practice 9 experiment: rebalancing cost, balance, and per-node HNSW in scatter-gather.

    .venv/bin/python labs/lab09/practice/experiment.py > labs/lab09/practice/experiment_output.txt

Part A: 2,000 documents, dim 32, 5 nodes, N=3. For vnodes = 1, 16, 128 measure the fraction
        of copies written by add_node('n6') against the ideal, and the per-node counts.
        Ring positions depend on node names, so every setting is repeated on 5 clusters
        with different names; trial 0 is shown in detail.
Part B: one store (vnodes=64), 100 queries. Each live node answers with an HNSWIndex built
        over its own documents; recall@10 is measured against the store's exact search.
        Two values of ef (10, 40), two graph degrees (M=12, M=4), and, for comparison,
        indexes that hold only each node's primary documents (one copy per document).
"""

import os
import statistics
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # labs/lab09, for vector_search.py

from student import ShardedVectorStore  # noqa: E402
from vector_search import HNSWIndex, make_dataset  # noqa: E402

N_DOCS, DIM, REPLICATION, K = 2000, 32, 3, 10
VNODES = (1, 16, 128)
TRIALS = 5
SEED = 302


def build(names, vnodes, data):
    store = ShardedVectorStore(names, DIM, replication=REPLICATION, write_quorum=2, vnodes=vnodes)
    store.upsert_many([(f"doc{i}", v, f"text {i}") for i, v in enumerate(data)])
    return store


def counts(store):
    return {n: len(d) for n, d in store.copies().items()}


def imbalance(c):
    values = list(c.values())
    return max(values) / statistics.mean(values)


# ------------------------------------------------------------------------- part A
def part_a(data):
    total = N_DOCS * REPLICATION
    ideal = REPLICATION / 6 * N_DOCS  # the new node should own R/(n+1) of the documents
    print(f"PART A  {N_DOCS} docs, dim {DIM}, N={REPLICATION}, 5 nodes + add n6; "
          f"{total} copies in total")
    print(f"ideal copies written by add_node = N_docs * R / 6 = {ideal:.0f} "
          f"(fraction {ideal / total:.3f})\n")

    print("A1. Copies moved by add_node (trial 0 and mean over 5 clusters)")
    print(f"{'vnodes':>6} {'moved t0':>9} {'frac t0':>8} {'mean frac':>10} {'min..max frac':>14} "
          f"{'/ideal':>7} {'docs changed t0':>16}")
    detail = {}
    for v in VNODES:
        fracs = []
        for t in range(TRIALS):
            names = [f"c{t}-n{i}" for i in range(1, 6)]
            store = build(names, v, data)
            before_counts = counts(store)
            before = {f"doc{i}": store.placement(f"doc{i}") for i in range(N_DOCS)}
            moved = store.add_node(f"c{t}-n6")
            fracs.append(moved / total)
            if t == 0:
                changed = sum(store.placement(d) != p for d, p in before.items())
                detail[v] = (before_counts, counts(store), moved, changed)
        m0, ch0 = detail[v][2], detail[v][3]
        print(f"{v:>6} {m0:>9} {m0 / total:>8.3f} {statistics.mean(fracs):>10.3f} "
              f"{min(fracs):>6.3f}..{max(fracs):<6.3f} {statistics.mean(fracs) * total / ideal:>7.2f} "
              f"{ch0:>16}")

    print("\nA2. Per-node copy counts, trial 0 (ideal 1200 before, 1000 after)")
    for v in VNODES:
        before_c, after_c, _, _ = detail[v]
        b = " ".join(f"{c:>5}" for c in before_c.values())
        a = " ".join(f"{c:>5}" for c in after_c.values())
        print(f"  vnodes={v:<4} before [{b}]  max/mean {imbalance(before_c):.2f}")
        print(f"  {'':<11} after  [{a}]  max/mean {imbalance(after_c):.2f}")

    print("\nA3. Balance over 5 clusters (5 nodes, before add): mean and worst max/mean, "
          "mean stdev of counts")
    print(f"{'vnodes':>6} {'mean max/mean':>14} {'worst max/mean':>15} {'mean stdev':>11}")
    for v in VNODES:
        ratios, stdevs = [], []
        for t in range(TRIALS):
            c = counts(build([f"c{t}-n{i}" for i in range(1, 6)], v, data))
            ratios.append(imbalance(c))
            stdevs.append(statistics.pstdev(c.values()))
        print(f"{v:>6} {statistics.mean(ratios):>14.2f} {max(ratios):>15.2f} "
              f"{statistics.mean(stdevs):>11.1f}")


# ------------------------------------------------------------------------- part B
def scatter_gather_hnsw(store, indexes, query, ef):
    """Ask every live node's HNSW for its local top-K, merge by score. Returns (ids, distances)."""
    q = query / np.linalg.norm(query)
    best, distances = {}, 0
    for name in store.live_nodes():
        ids, mat, index = indexes[name]
        before = index.distance_count
        local = index.search(q, K, ef=ef)
        distances += index.distance_count - before
        for i in local:  # the node returns its scores with the ids
            best[ids[i]] = float(mat[i] @ q)
    merged = sorted(best.items(), key=lambda p: (-p[1], p[0]))[:K]
    return [d for d, _ in merged], distances


def node_indexes(store, M, primaries_only=False):
    """One HNSWIndex per live node, over all its copies (or only the docs it is primary for)."""
    indexes = {}
    for name in store.live_nodes():
        ids, mat = store.node_vectors(name)
        if primaries_only:
            keep = [i for i, d in enumerate(ids) if store.placement(d)[0] == name]
            ids, mat = [ids[i] for i in keep], mat[keep]
        indexes[name] = (ids, mat, HNSWIndex(DIM, M=M, ef_construction=80, seed=0).build(mat))
    return indexes


def evaluate(store, indexes, queries, truth, ef):
    recalls, dists = [], []
    for q, t in zip(queries, truth):
        found, d = scatter_gather_hnsw(store, indexes, q, ef)
        recalls.append(len(set(found) & set(t)) / K)
        dists.append(d)
    return statistics.mean(recalls), statistics.mean(dists)


def part_b(data):
    queries = make_dataset(100, DIM, seed=2)  # the same kind of query set as ann_benchmark.py
    store = build(["n1", "n2", "n3", "n4", "n5"], 64, data)
    print(f"\nPART B  per-node HNSW (ef_construction=80) in scatter-gather, vnodes=64, "
          f"{len(queries)} queries, recall@{K} vs the store's exact search")
    truth = [[d for d, _ in store.search(q, K)["results"]] for q in queries]
    exact_dist = store.search(queries[0], K)["distances"]

    print(f"\n{'node search':<34} {'recall@10':>9} {'distances/query':>16} {'vs exact':>9}")
    print(f"{'exact (store.search)':<34} {1.0:>9.3f} {exact_dist:>16.0f} {1.0:>9.2f}")
    built = {}
    for M in (12, 4):
        for primaries_only in (False, True):
            t0 = time.perf_counter()
            built[M, primaries_only] = node_indexes(store, M, primaries_only)
            secs = time.perf_counter() - t0
            label = "primary copy only" if primaries_only else "all 3 copies"
            for ef in (10, 40):
                r, d = evaluate(store, built[M, primaries_only], queries, truth, ef)
                print(f"{f'HNSW M={M} ef={ef}, {label}':<34} {r:>9.3f} {d:>16.0f} "
                      f"{d / exact_dist:>9.2f}")
            print(f"{'':<34} (built in {secs:.1f}s)")

    # The same indexes with one node down: replicas still cover every document.
    store.fail("n3")
    truth_down = [[d for d, _ in store.search(q, K)["results"]] for q in queries]
    print(f"\nwith n3 down (search complete={store.search(queries[0], K)['complete']}, "
          f"exact distances={store.search(queries[0], K)['distances']}):")
    for M in (12, 4):
        for ef in (10, 40):
            r, d = evaluate(store, built[M, False], queries, truth_down, ef)
            print(f"{f'HNSW M={M} ef={ef}, all 3 copies':<34} {r:>9.3f} {d:>16.0f}")


if __name__ == "__main__":
    dataset = make_dataset(N_DOCS, DIM, clusters=50, seed=SEED).astype(np.float64)
    part_a(dataset)
    part_b(dataset)
