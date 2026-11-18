# Lab 6 — Code Trace Answer Key (for self-checking)

Reference values below were verified by running `optimizer.py` on each fixture.

**Fixture:** `TableStats(rows=10000, pages=200, indexed_columns={'status'})`,
`ColumnStats(null_frac=0.05, n_distinct=12, most_common={'hot': 0.60, 'warm': 0.20})`,
`CostParameters(seq_page_cost=1.0, random_page_cost=1.5, cpu_tuple_cost=0.01, index_page_cost=1.0, index_tuple_cost=0.002, index_depth=3.0)`

---

## Task 1 — Function map

| Function | Responsibility / I/O | Caller or next step |
|---|---|---|
| `estimate_equality_selectivity(stats, value)` | Returns the matching fraction: NULL value → 0, missing stats → 0.10, MCV value → its frequency, otherwise residual mass / remaining distinct values | Called by `estimate_rows()` |
| `estimate_rows(table, pred)` | Validates the predicate, gets selectivity, returns `min(rows, round_half_up(rows × sel))` | Result feeds `_index_scan_breakdown()` and `choose_plan()` |
| `_seq_scan_breakdown()` / `_index_scan_breakdown()` | Return dicts of cost components plus `total_cost`; the index version raises `ValueError` if the column has no index | Called by `choose_plan()` (and the `estimate_*_cost` wrappers) |
| `choose_plan()` | Builds legal candidates (SeqScan always, IndexScan only if indexed) and returns the cheapest `Plan` | Final output: a `Plan` record |

## Task 2a — `status = 'hot'`

| Step | Values |
|---|---|
| Input | `Predicate('status', '=', 'hot')` |
| `estimate_equality_selectivity()` | MCV branch taken → selectivity **0.60** (residual mass and non-MCV distinct count are not used) |
| `estimate_rows()` | 10000 × 0.60 = **6000** |
| `_seq_scan_breakdown()` | 200 × 1.0 + 10000 × 0.01 = 200 + 100 = **300** |
| `_index_scan_breakdown()` | traversal 3 × 1.0 = 3; leaf 6000 × 0.002 = 12; heap min(200, 6000) = 200 pages × 1.5 = 300; CPU 6000 × 0.01 = 60 → **375** |
| `choose_plan()` | min(300, 375) → **SeqScan** |

**Tie-break:** key is `(cost, 0 if SeqScan else 1, index_column or "")`, so on equal cost SeqScan wins.

## Task 2b — `status = 'rare'`

| Step | Values |
|---|---|
| Input | `Predicate('status', '=', 'rare')` — not in the MCV list |
| `estimate_equality_selectivity()` | residual = 1 − 0.05 − 0.80 = **0.15**; remaining distinct = 12 − 2 = **10**; selectivity = 0.15 / 10 = **0.015** |
| `estimate_rows()` | 10000 × 0.015 = **150** |
| `_seq_scan_breakdown()` | **300** (same as before) |
| `_index_scan_breakdown()` | 3 + 150 × 0.002 = 0.3 + min(200, 150) = 150 pages × 1.5 = 225 + 150 × 0.01 = 1.5 → **229.8** |
| `choose_plan()` | min(300, 229.8) → **IndexScan** |

## Task 3 — Code fragments

| Fragment | Code | Why it matters |
|---|---|---|
| Subtracting null + MCV mass | `residual = max(0.0, 1.0 - null_frac - sum(most_common.values()))` in `estimate_equality_selectivity` | A non-MCV value can't take rows already accounted for by NULLs or MCVs; `max` keeps it from going negative |
| No non-MCV distinct values left | `return min(1.0, residual / remaining) if remaining > 0 else 0.0` | Avoids division by zero; means no other value exists, so 0 rows are estimated |
| Seq vs index cost parts | Seq: `pages × seq_page_cost + rows × cpu_tuple_cost`. Index: `index_depth × index_page_cost + rows × index_tuple_cost + min(pages, rows) × random_page_cost + rows × cpu_tuple_cost` | Seq scans pay for the whole table; index scans pay per matching row plus random heap I/O, so they win only at low selectivity |
| Rejecting non-indexed path / ties | `if predicate.column not in table_stats.indexed_columns: raise ValueError` in `_index_scan_breakdown`, plus the same check guarding the candidate in `choose_plan`; tie key `(cost, 0 if SeqScan else 1, index_column)` | Stops the planner from costing an index that doesn't exist; makes ties deterministic in favour of SeqScan |

## Task 4 — Edge cases

| Case | Behavior | Reason / function |
|---|---|---|
| Empty table (rows=0, pages=0), 'hot' | Returns a plan: **SeqScan, 0 rows, cost 0.0** (IndexScan would cost 3.0) | `_round_rows` gives 0; the seq scan costs 0, while the index scan still pays the traversal cost of 3 |
| No index, 'rare' | Returns a plan: **SeqScan, 150 rows, cost 300.0** | `choose_plan` skips IndexScan because `status` isn't in `indexed_columns` |
| No remaining distinct values (500 rows, 10 pages, 'other') | Returns a plan: **IndexScan, 0 rows, cost 3.0** (SeqScan = 15.0) | `remaining = 2 − 2 = 0` → selectivity 0 → the index scan only pays the traversal cost |
| Invalid stats `ColumnStats(0.20, 1, {'a': 0.90})` | **Raises `ValueError`**: "MCV frequencies exceed the non-null row fraction" | `_validate_column_stats` in `__post_init__`: 0.90 > 1 − 0.20 = 0.80 |

## Task 5 — Controlled change (`hot` predicate)

| Input | SeqScan | IndexScan | Plan |
|---|---|---|---|
| `random_page_cost = 1.5` | 300 | 3 + 12 + 200 × 1.5 + 60 = **375** | SeqScan |
| `random_page_cost = 0.5` | 300 | 3 + 12 + 200 × 0.5 + 60 = **175** | IndexScan |

**Why the result rows don't change:** cost parameters only change which access path is chosen. The executor still applies `status = 'hot'`, so both plans return the same qualifying rows.

## Task 6 — Main points to cover

- **Failure case:** stale statistics (e.g. `'hot'` is now ~2% of rows but stats still say 60%, so the planner wrongly picks SeqScan), skew, or column correlation. The heap-page guess `min(pages, rows)` also ignores clustering: well-clustered rows touch far fewer pages.
- **Signal:** `EXPLAIN (ANALYZE, BUFFERS)` showing estimated rows far from actual rows, or unexpectedly high shared read/hit buffer counts.
- **Fix:** run `ANALYZE`, raise the column's statistics target (`ALTER TABLE ... SET STATISTICS`), or create extended statistics (`CREATE STATISTICS`) for correlated columns.
