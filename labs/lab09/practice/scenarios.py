"""Run the six required cases of STUDENT_TASK.md and print the evidence.

    .venv/bin/python labs/lab09/practice/scenarios.py > labs/lab09/practice/scenarios_output.txt
"""

import numpy as np

from student import ShardedVectorStore, TransactionAborted, Unavailable

NODES = ["n1", "n2", "n3", "n4", "n5"]
DIM = 8


def vec(seed):
    return np.random.default_rng(seed).normal(size=DIM)


def header(title):
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def show_versions(store, doc):
    parts = [f"{n}:v{ver}={text!r}{'' if up else '(down)'}"
             for n, (ver, text, up) in store.versions(doc).items()]
    print(f"  copies of {doc}: {', '.join(parts) or 'none'}")


# ---------------------------------------------------------------------------- 1
def case1():
    header("1. Placement of five documents (N=3), then add_node('n6')")
    store = ShardedVectorStore(NODES, DIM, replication=3, write_quorum=2)
    docs = [f"doc{i}" for i in range(1, 6)]
    for i, d in enumerate(docs):
        store.upsert(d, vec(i), f"text of {d}")
    before = {d: store.placement(d) for d in docs}
    moved = store.add_node("n6")
    print(f"  {'doc':<6} {'before (primary first)':<24} {'after':<24} change")
    for d in docs:
        after = store.placement(d)
        change = "-" if after == before[d] else (
            f"+{','.join(sorted(set(after) - set(before[d])))} "
            f"-{','.join(sorted(set(before[d]) - set(after)))}")
        print(f"  {d:<6} {str(before[d]):<24} {str(after):<24} {change}")
    print(f"  add_node returned {moved} copies written (all to n6)")
    print(f"  copies(): {store.copies()}")


# ---------------------------------------------------------------------------- 2
def case2():
    header("2. Search with one node down, then with all replicas of doc0 down")
    store = ShardedVectorStore(NODES, DIM)
    data = {f"doc{i}": vec(100 + i) for i in range(30)}
    for d, v in data.items():
        store.upsert(d, v, d)
    q = data["doc0"]
    full = store.search(q, 3)
    print(f"  all up      : complete={full['complete']} asked={full['nodes_asked']} "
          f"distances={full['distances']} results={[(d, round(s, 3)) for d, s in full['results']]}")
    store.fail("n3")
    one = store.search(q, 3)
    print(f"  n3 down     : complete={one['complete']} asked={one['nodes_asked']} "
          f"distances={one['distances']} results={[(d, round(s, 3)) for d, s in one['results']]}")
    print(f"  same answer as all-up: {one['results'] == full['results']}")
    store.recover("n3")
    reps = store.placement("doc0")
    for n in reps:
        store.fail(n)
    gone = store.search(q, 3)
    print(f"  {reps} down: complete={gone['complete']} asked={gone['nodes_asked']} "
          f"results={[(d, round(s, 3)) for d, s in gone['results']]}")
    print(f"  doc0 in results: {'doc0' in [d for d, _ in gone['results']]}")
    try:
        store.get("doc0")
    except Unavailable as e:
        print(f"  get('doc0') -> Unavailable: {e}")


# ---------------------------------------------------------------------------- 3
def case3():
    header("3. Write while one replica is down, then recover")
    store = ShardedVectorStore(NODES, DIM)
    store.upsert("doc", vec(1), "v1")
    a, b, c = store.placement("doc")
    store.fail(a)
    print(f"  placement {[a, b, c]}; {a} fails")
    written = store.upsert("doc", vec(2), "v2")
    print(f"  upsert v2 wrote to {written}")
    show_versions(store, "doc")
    print(f"  get before recover -> {store.get('doc')!r} (served by {b}/{c})")
    store.fail(b)
    store.fail(c)
    store.recover(a)  # nothing newer reachable while b and c are down
    print(f"  if only {a} were up -> {store.get('doc')!r}  (stale copy, see case 6)")
    store.recover(b)
    store.recover(c)
    show_versions(store, "doc")
    print("  -> recovering b and c repaired a: anti-entropy copies the newest live version")

    store2 = ShardedVectorStore(NODES, DIM)
    store2.upsert("doc", vec(1), "v1")
    store2.fail(a)
    store2.upsert("doc", vec(2), "v2")
    repaired = store2.recover(a)
    print(f"  (clean run) recover({a}) returned {repaired}")
    show_versions(store2, "doc")
    store2.fail(b)
    store2.fail(c)
    print(f"  with only {a} up after repair -> {store2.get('doc')!r}")


# ---------------------------------------------------------------------------- 4
def case4():
    header("4. A write that fails with Unavailable (N=3, W=2)")
    store = ShardedVectorStore(NODES, DIM)
    a, b, c = store.placement("doc")
    store.fail(a)
    store.fail(b)
    print(f"  placement {[a, b, c]}; {a} and {b} are down, only {c} is live")
    try:
        store.upsert("doc", vec(1), "never")
    except Unavailable as e:
        print(f"  upsert -> Unavailable: {e}")
    print(f"  copies on {c}: {store.copies()[c]}; get -> {store.get('doc')}")


# ---------------------------------------------------------------------------- 5
def case5():
    header("5. A batch that aborts because one node is full (capacity=3, N=2, W=1)")
    store = ShardedVectorStore(NODES, DIM, replication=2, write_quorum=1, capacity=3)
    store.upsert_many([("old1", vec(1), "kept"), ("old2", vec(2), "kept")])
    before = store.copies()
    print(f"  before: {before}")
    batch = [(f"b{i}", vec(10 + i), "") for i in range(6)]
    try:
        store.upsert_many(batch)
    except TransactionAborted as e:
        print(f"  upsert_many(6 docs) -> TransactionAborted: {e}")
    tx = store.last_transaction
    for n in sorted(tx["votes"]):
        share = tx["shares"][n]
        print(f"    {n}: holds {len(before[n])}, share {share} -> "
              f"{len(before[n])}+{len(share)} {'YES' if tx['votes'][n] else 'NO'}")
    print(f"  decision {tx['decision']}; after: {store.copies()}")
    print(f"  unchanged: {store.copies() == before}; staged leftovers: "
          f"{sum(len(n.pending) for n in store._nodes.values())}")


# ---------------------------------------------------------------------------- 6
def live_replicas(store, doc):
    return [n for n in store.placement(doc) if n in store.live_nodes() and
            doc in store.copies()[n]]


def case6():
    header("6. CAP: a complete search that returns an old version (N=3, W=1)")
    store = ShardedVectorStore(NODES, DIM, write_quorum=1)
    old, new = vec(1), -vec(1)
    a, b, c = store.placement("doc")
    steps = [
        ("upsert old", lambda: store.upsert("doc", old, "old")),
        (f"fail {a}, {b}", lambda: (store.fail(a), store.fail(b))),
        ("upsert new", lambda: store.upsert("doc", new, "new")),
        (f"fail {c}", lambda: store.fail(c)),
        (f"recover {a}, {b}", lambda: (store.recover(a), store.recover(b))),
    ]
    for label, step in steps:
        result = step()
        extra = f" -> wrote {result}" if isinstance(result, list) else ""
        print(f"  {label}{extra}")
        show_versions(store, "doc")
    ans = store.search(old, 1)
    print(f"  search(old vector, 1): complete={ans['complete']} results={ans['results']}")
    print(f"  get('doc') -> {store.get('doc')!r}   <- the acknowledged write 'new' is invisible")
    print(f"  live replicas reached R={len(live_replicas(store, 'doc'))}, W=1, N=3: "
          f"R+W={len(live_replicas(store, 'doc')) + 1} <= N, so no overlap is guaranteed")

    print("\n  Same idea with W=2 (the store still reads from any single live copy, R=1):")
    s2 = ShardedVectorStore(NODES, DIM, write_quorum=2)
    s2.upsert("doc", old, "old")
    s2.fail(a)
    print(f"    fail {a}; upsert new -> wrote {s2.upsert('doc', new, 'new')}")
    s2.fail(b)
    s2.fail(c)
    s2.recover(a)
    print(f"    fail {b}, {c}; recover {a}")
    ans2 = s2.search(old, 1)
    print(f"    search: complete={ans2['complete']} get={s2.get('doc')!r} "
          f"(R=1: 1+2 = 3, not > 3)")
    r_needed = 3 - 2 + 1
    print(f"    a read quorum R = N-W+1 = {r_needed} would refuse here: only "
          f"{len(live_replicas(s2, 'doc'))} replica reachable -> Unavailable instead of stale")

    print("\n  With W=1 the first sequence's write is accepted; with W=2 it is refused:")
    s3 = ShardedVectorStore(NODES, DIM, write_quorum=2)
    s3.upsert("doc", old, "old")
    s3.fail(a)
    s3.fail(b)
    try:
        s3.upsert("doc", new, "new")
    except Unavailable as e:
        print(f"    W=2, {a},{b} down: upsert -> Unavailable ({e})")


if __name__ == "__main__":
    for case in (case1, case2, case3, case4, case5, case6):
        case()
