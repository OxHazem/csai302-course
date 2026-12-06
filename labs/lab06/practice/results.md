# Practice 6 — Results

Fixture: `planning_fixture()` from the public tests (orders table, 1000 rows, 50 pages,
indexes on `price` and `status`), default `CostParameters`.

## Test output

```text
$ python labs/lab06/practice/test_student.py
Ran 14 tests ... OK

$ python labs/lab06/practice/test_my_student.py
Ran 3 tests ... OK
```

## Scenarios

| # | Predicates | Observed plan | Est. rows | Cost | Why |
|---|---|---|---:|---:|---|
| 1 | `status = 'paid'` | SeqScan | 800 | 60.0 | `paid` is an MCV with 0.80 frequency. The index path would touch all 50 pages randomly (75.0) plus traversal/CPU, giving 87.6, so the full scan is cheaper. |
| 2 | `status = 'cancelled'` | IndexScan(status) | 10 | 18.12 | Rare MCV (0.01) → 10 rows. Index cost = 3 + 0.02 + 10×1.5 + 0.1, which is much cheaper than reading the whole table (60). |
| 3 | `price < 50 AND status = 'paid'` | SeqScan | 420 | 70.0 | Different columns, so they are multiplied: 0.525 × 0.80 = 0.42. 420 rows still hit every page, so the index loses. The seq CPU term doubles because there are 2 predicates. |
| 4 | `price > 80 AND price < 20` | IndexScan(price) | 0 | 3.0 | Same column: lower bound 80 > upper bound 20 is a contradiction, so selectivity is 0. A zero-row index scan pays only the traversal cost (3.0). |
| 5 | no predicates | SeqScan | 1000 | 50.0 | Selectivity 1. Only SeqScan is a candidate, and the CPU term is 0 because the predicate count is 0. |
| 6 | `10 <= price <= 10` (my test) | — | sel = 0.10 | — | Equal inclusive bounds are treated as `price = 10`, which is an MCV, so the frequency is exact. Making either side strict gives 0. |

## Stale statistics example

Suppose `ANALYZE` ran when only 1% of orders were `cancelled`, but after a bad
promotion 40% of orders get cancelled. The advisor still estimates 10 rows and picks
the `status` index (scenario 2), but the real query returns ~400 rows scattered across
all pages, so the random heap reads cost more than a sequential scan would.

**How to diagnose it:** run `EXPLAIN (ANALYZE, BUFFERS)` on the query. The index
scan node will show `rows=10` estimated against roughly `rows=400` actual, plus a high
buffer read count. Re-running `ANALYZE orders` refreshes the MCV list and fixes the
plan choice.
