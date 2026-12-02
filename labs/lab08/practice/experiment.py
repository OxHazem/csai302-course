"""Checkpoint-policy experiment for Practice 8.

One seeded workload (128 transactions plus one long-running batch transaction)
runs once per checkpoint policy. After the workload: truncate_log(), crash(),
recover(). Each run is checked against an independent "oracle" dict that applies
only the committed work.

    python labs/lab08/practice/experiment.py            # prints a Markdown table
    python labs/lab08/practice/experiment.py --seed 7 --transactions 300
"""

from __future__ import annotations

import argparse
import random

from student import RecoverableStore

PAGES = {f"P{p}": {f"k{p * 4 + i}": 0 for i in range(4)} for p in range(5)}
PAGES["P0"]["batch_total"] = 0  # only the long-running batch transaction writes this key
KEYS = sorted(k for page in PAGES.values() for k in page if k != "batch_total")
POLICIES = [  # (name, checkpoint every N transactions, run the long batch transaction?)
    ("none", None, True), ("every 50", 50, True), ("every 20", 20, True), ("every 5", 5, True),
    ("every 5, no long tx", 5, False),
]


def run(policy_every: int | None, *, transactions: int = 128, seed: int = 302,
        flush_every: int = 3, with_batch: bool = True) -> dict:
    """Run the workload under one checkpoint policy, then truncate, crash, and recover."""
    rng = random.Random(seed)  # same seed -> the same workload for every policy
    store = RecoverableStore(PAGES)
    oracle = store.snapshot()  # independent record of committed work
    checkpoints = 0
    batch = None

    for number in range(1, transactions + 1):
        if number == 10 and with_batch:
            batch = store.begin("batch-job")  # starts early and never commits: a loser
        if batch is not None and number % 15 == 0:
            store.write(batch, "batch_total", number)

        last = number == transactions  # the final transaction is still running at the crash
        tx = store.begin(f"user{number % 7}")
        pending: list[tuple[str, int]] = []  # this transaction's writes still in effect
        point, point_len = None, 0
        for step in range(rng.randint(1, 4)):
            if step == 1 and rng.random() < 0.15:
                point, point_len = store.savepoint(tx), len(pending)
            key, value = rng.choice(KEYS), rng.randint(1, 1000)
            store.write(tx, key, value)
            pending.append((key, value))
        if point is not None and rng.random() < 0.7:
            store.rollback_to(tx, point)
            del pending[point_len:]

        if last:
            pass  # leave it running
        elif rng.random() < 0.1:
            store.abort(tx)
        else:
            store.commit(tx)
            for key, value in pending:
                oracle[key] = value

        if flush_every and number % flush_every == 0:
            store.flush_page(rng.choice(sorted(PAGES)))  # one random page write (steal)
        if policy_every and number % policy_every == 0:
            store.checkpoint()
            checkpoints += 1

    written = store.records_written
    present = len(store.log_records())
    first_kept = store.truncate_log()
    kept = len(store.log_records())
    store.crash()
    report = store.recover()
    return {
        "checkpoints": checkpoints,
        "written": written,
        "present": present,
        "first_kept": first_kept,
        "kept": kept,
        "analysis_start": report["analysis_start"],
        "scanned": report["analysis_scanned"],
        "redo_start": report["redo_start"],
        "redo_examined": report["redo_examined"],
        "redone": len(report["redo_applied"]),
        "clrs": len(report["clrs_written"]),
        "losers": report["losers"],
        "match": store.snapshot() == oracle,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--transactions", type=int, default=128)
    parser.add_argument("--seed", type=int, default=302)
    parser.add_argument("--flush-every", type=int, default=3)
    args = parser.parse_args()

    print(f"Workload: {args.transactions} transactions + 1 long-running batch job, "
          f"seed {args.seed}, one page write every {args.flush_every} transactions\n")
    print("| Policy | Checkpoints | Log records written | Present before truncate "
          "| First LSN kept | Kept after truncate | Analysis start | Analysis scanned "
          "| Redo start | Redo examined | Redone | CLRs | Losers | State matches oracle |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
    for name, every, with_batch in POLICIES:
        r = run(every, transactions=args.transactions, seed=args.seed,
                flush_every=args.flush_every, with_batch=with_batch)
        print(f"| {name} | {r['checkpoints']} | {r['written']} | {r['present']} "
              f"| {r['first_kept']} | {r['kept']} | {r['analysis_start']} | {r['scanned']} "
              f"| {r['redo_start']} | {r['redo_examined']} | {r['redone']} | {r['clrs']} "
              f"| {r['losers']} | {'yes' if r['match'] else 'NO'} |")


if __name__ == "__main__":
    main()
