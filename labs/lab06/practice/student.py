"""Practice 6: selectivity-aware access-path advisor.

Extends the lab's equality-only model with histogram range estimates and
multi-predicate combination. Only the data classes are imported from the
reference optimizer; all estimation and costing is implemented here.

Cost formulas (educational units, not milliseconds):

    SeqScan      = pages * seq_page_cost
                 + rows * cpu_tuple_cost * number_of_predicates

    IndexScan(c) = index_depth * index_page_cost
                 + estimated_rows * index_tuple_cost
                 + min(pages, estimated_rows) * random_page_cost
                 + estimated_rows * cpu_tuple_cost * number_of_predicates
"""

from dataclasses import replace
from math import floor, fsum, isfinite
from numbers import Real
from pathlib import Path
import sys

# Make the sibling teaching module importable when this starter is run directly
# from the repository-root command shown in the practice README.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from optimizer import ColumnStats, CostParameters, Plan, Predicate, TableStats


RANGE_OPS = {"<", "<=", ">", ">="}
SUPPORTED_OPS = RANGE_OPS | {"="}


# ---------------------------------------------------------------- helpers

def _number(value: object, label: str) -> float:
    """Return value as a finite float, rejecting bools, strings, inf and NaN."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    number = float(value)
    if not isfinite(number):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    return number


def _clamp(x: float) -> float:
    if not isfinite(x):
        raise ValueError("selectivity is not finite")
    return min(1.0, max(0.0, x))


def _residual_mass(stats: ColumnStats) -> float:
    return max(0.0, 1.0 - stats.null_frac - fsum(stats.most_common.values()))


def _equality_selectivity(stats: ColumnStats | None, value: object) -> float:
    """Exact MCV frequency, else residual_mass / residual_distinct (0 if none left)."""
    if value is None:  # SQL `col = NULL` is UNKNOWN: no rows qualify.
        return 0.0
    if stats is None:
        raise ValueError("cannot estimate equality: statistics were not collected")
    try:
        if value in stats.most_common:
            return _clamp(float(stats.most_common[value]))
    except TypeError as exc:
        raise ValueError(f"predicate value must be hashable, got {value!r}") from exc
    remaining = stats.n_distinct - len(stats.most_common)
    if remaining <= 0:
        return 0.0
    return _clamp(_residual_mass(stats) / remaining)


def _residual_cdf(bounds: tuple[float, ...], x: float) -> float:
    """F(x) for an equal-population histogram with uniform values inside each bin."""
    if x <= bounds[0]:
        return 0.0
    if x >= bounds[-1]:
        return 1.0
    bins = len(bounds) - 1
    for j in range(bins):
        low, high = bounds[j], bounds[j + 1]
        if low <= x < high:
            return (j + (x - low) / (high - low)) / bins
    return 1.0  # unreachable: x < last bound is always inside some bin


def _compare(left: float, op: str, right: float) -> bool:
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    return left >= right


# ---------------------------------------------------------------- public API

def estimate_range_selectivity(column_stats: ColumnStats | None,
                               operator: str,
                               value: object) -> float:
    """Estimate a numeric range predicate under the assignment histogram contract.

    selectivity = sum(MCV freqs satisfying op) + residual_mass * residual_fraction
    where residual_fraction is F(x) for < / <= and 1 - F(x) for > / >=.
    """
    if operator not in RANGE_OPS:
        raise ValueError(f"unsupported range operator {operator!r}; use <, <=, > or >=")
    if column_stats is None:
        raise ValueError("cannot estimate a range: statistics were not collected")
    if not isinstance(column_stats, ColumnStats):
        raise ValueError("column_stats must be ColumnStats or None")
    x = _number(value, "range boundary")

    bounds = tuple(_number(b, "histogram bound") for b in column_stats.histogram_bounds)
    if len(bounds) < 2:
        raise ValueError("range estimate needs a histogram with at least two bounds")
    if any(a >= b for a, b in zip(bounds, bounds[1:])):
        raise ValueError("histogram bounds must be strictly increasing")

    mcv_part = 0.0
    for mcv, freq in column_stats.most_common.items():
        if _compare(_number(mcv, "MCV value in a range column"), operator, x):
            mcv_part += float(freq)

    cdf = _residual_cdf(bounds, x)
    fraction = cdf if operator in {"<", "<="} else 1.0 - cdf
    return _clamp(mcv_part + _residual_mass(column_stats) * fraction)


def _validate_predicates(table_stats: TableStats, predicates: list[Predicate]) -> None:
    if not isinstance(table_stats, TableStats):
        raise ValueError("table_stats must be TableStats")
    for p in predicates:
        if not isinstance(p, Predicate):
            raise ValueError("every predicate must be a Predicate")
        if p.op not in SUPPORTED_OPS:
            raise ValueError(f"unsupported operator {p.op!r}")
        if p.column not in table_stats.columns:
            raise ValueError(f"unknown column: {p.column!r}")


def _column_group_selectivity(stats: ColumnStats | None, preds: list[Predicate]) -> float:
    """Selectivity of all predicates on one column, without assuming independence."""
    equalities = [p.value for p in preds if p.op == "="]
    ranges = [p for p in preds if p.op in RANGE_OPS]

    # Equality group: = NULL kills the group; differing values contradict.
    if equalities:
        if any(v is None for v in equalities):
            return 0.0
        first = equalities[0]
        try:
            if any(v != first for v in equalities[1:]):
                return 0.0
        except TypeError as exc:
            raise ValueError("incomparable equality values on one column") from exc
        if ranges:
            x = _number(first, "equality value combined with a range")
            for r in ranges:
                if not _compare(x, r.op, _number(r.value, "range boundary")):
                    return 0.0
        return _equality_selectivity(stats, first)

    # Ranges only: keep the strongest lower and upper bound.
    lower = upper = None  # (value, strict)
    for r in ranges:
        v = _number(r.value, "range boundary")
        strict = r.op in {"<", ">"}
        if r.op in {">", ">="}:
            if lower is None or v > lower[0] or (v == lower[0] and strict):
                lower = (v, strict)
        else:
            if upper is None or v < upper[0] or (v == upper[0] and strict):
                upper = (v, strict)

    if lower is None:
        return estimate_range_selectivity(stats, "<" if upper[1] else "<=", upper[0])
    if upper is None:
        return estimate_range_selectivity(stats, ">" if lower[1] else ">=", lower[0])

    lo, lo_strict = lower
    hi, hi_strict = upper
    if lo > hi:
        return 0.0
    if lo == hi:
        if lo_strict or hi_strict:
            return 0.0
        return _equality_selectivity(stats, lo)

    upper_mass = estimate_range_selectivity(stats, "<" if hi_strict else "<=", hi)
    lower_mass = estimate_range_selectivity(stats, "<=" if lo_strict else "<", lo)
    return max(0.0, upper_mass - lower_mass)


def combine_predicate_selectivities(table_stats: TableStats,
                                    predicates: list[Predicate]) -> float:
    """Combine same-column constraints, then apply independence across columns."""
    predicates = list(predicates)
    _validate_predicates(table_stats, predicates)

    groups: dict[str, list[Predicate]] = {}
    for p in predicates:
        groups.setdefault(p.column, []).append(p)

    selectivity = 1.0
    for column in sorted(groups):
        selectivity *= _column_group_selectivity(table_stats.columns[column], groups[column])
    return _clamp(selectivity)


def _estimated_rows(table_stats: TableStats, selectivity: float) -> int:
    if table_stats.rows == 0:
        return 0
    rows = floor(table_stats.rows * selectivity + 0.5)
    return min(table_stats.rows, max(0, rows))


def _check_cost(label: str, value: float) -> float:
    if not isfinite(value) or value < 0:
        raise ValueError(f"{label} is not a finite non-negative cost")
    return value


def estimate_candidate_costs(table_stats: TableStats,
                             predicates: list[Predicate],
                             cost_params: CostParameters) -> list[Plan]:
    """Build a sequential-scan fallback and only legal predicate-index paths."""
    predicates = list(predicates)
    if not isinstance(cost_params, CostParameters):
        raise ValueError("cost_params must be CostParameters")
    selectivity = combine_predicate_selectivities(table_stats, predicates)
    rows = _estimated_rows(table_stats, selectivity)
    n_preds = len(predicates)
    p = cost_params

    seq_pages = _check_cost("seq page cost", table_stats.pages * p.seq_page_cost)
    seq_cpu = _check_cost("seq CPU cost", table_stats.rows * p.cpu_tuple_cost * n_preds)
    seq_total = _check_cost("seq total", fsum([seq_pages, seq_cpu]))
    summary = f"selectivity={selectivity:.4f}, estimated_rows={rows}"
    plans = [Plan(
        "SeqScan", rows, seq_total,
        breakdown={"page_cost": seq_pages, "cpu_cost": seq_cpu, "total_cost": seq_total},
        rationale=f"{summary}; full scan of {table_stats.pages} pages is always legal.",
    )]

    index_columns = sorted({pr.column for pr in predicates} & table_stats.indexed_columns)
    for column in index_columns:
        heap_pages = min(table_stats.pages, rows)
        traversal = _check_cost("index traversal", p.index_depth * p.index_page_cost)
        leaf = _check_cost("index leaf work", rows * p.index_tuple_cost)
        heap = _check_cost("heap I/O", heap_pages * p.random_page_cost)
        cpu = _check_cost("index CPU", rows * p.cpu_tuple_cost * n_preds)
        total = _check_cost("index total", fsum([traversal, leaf, heap, cpu]))
        plans.append(Plan(
            "IndexScan", rows, total, index_column=column,
            breakdown={"index_traversal_cost": traversal, "index_leaf_work": leaf,
                       "heap_io_cost": heap, "cpu_cost": cpu, "total_cost": total},
            rationale=f"{summary}; uses existing index on {column} "
                      f"(~{heap_pages} heap pages).",
        ))
    return plans


def recommend_plan(table_stats: TableStats,
                   predicates: list[Predicate],
                   cost_params: CostParameters) -> Plan:
    """Return the cheapest candidate using the documented deterministic tie-break."""
    candidates = estimate_candidate_costs(table_stats, predicates, cost_params)
    best = min(candidates, key=lambda plan: (plan.estimated_cost,
                                             0 if plan.kind == "SeqScan" else 1,
                                             plan.index_column or ""))
    legal = ", ".join(
        f"{c.kind}{'(' + c.index_column + ')' if c.index_column else ''}={c.estimated_cost:g}"
        for c in candidates
    )
    return replace(best, rationale=f"{best.rationale} Candidates: {legal}. "
                                   f"Chose the lowest cost (ties: SeqScan, then index name).")
