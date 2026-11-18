"""My additional edge-case tests for Practice 6 (public tests are unchanged)."""

import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_student import PARAMS, planning_fixture
from optimizer import Predicate
from student import combine_predicate_selectivities, recommend_plan


class MyEdgeCaseTests(unittest.TestCase):
    def test_equal_inclusive_bounds_become_equality(self):
        # 10 <= price <= 10 collapses to price = 10, which is an MCV (0.10).
        table = planning_fixture()
        both_inclusive = [Predicate("price", ">=", 10.0), Predicate("price", "<=", 10.0)]
        self.assertAlmostEqual(combine_predicate_selectivities(table, both_inclusive), 0.10)
        # If either side is strict, the interval is empty.
        one_strict = [Predicate("price", ">", 10.0), Predicate("price", "<=", 10.0)]
        self.assertEqual(combine_predicate_selectivities(table, one_strict), 0.0)

    def test_closed_open_interval_and_equality_inside_range(self):
        table = planning_fixture()
        # sel(<60) - sel(<20) = (0.10 + 0.85*0.6) - (0.10 + 0.85*0.2) = 0.34
        interval = [Predicate("price", ">=", 20.0), Predicate("price", "<", 60.0)]
        self.assertAlmostEqual(combine_predicate_selectivities(table, interval), 0.34)
        # Equality that satisfies the range is counted once, not multiplied.
        eq_in_range = [Predicate("price", "=", 10.0), Predicate("price", "<", 50.0)]
        self.assertAlmostEqual(combine_predicate_selectivities(table, eq_in_range), 0.10)

    def test_mixed_types_on_range_column_raise_and_rare_value_picks_index(self):
        table = planning_fixture()
        with self.assertRaises(ValueError):
            combine_predicate_selectivities(
                table, [Predicate("price", "=", "cheap"), Predicate("price", "<", 50.0)])
        # A rare status should make the index path win over the full scan.
        plan = recommend_plan(table, [Predicate("status", "=", "cancelled")], PARAMS)
        self.assertEqual((plan.kind, plan.index_column), ("IndexScan", "status"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
