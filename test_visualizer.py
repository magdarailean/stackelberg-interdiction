import unittest
from unittest.mock import patch
import networkx as nx

from visualizer import benchmark_summary, run_corridor


class BenchmarkSummaryTest(unittest.TestCase):
    def test_exposes_only_aggregate_results(self):
        report = {
            "component": {"edges": 20000, "coordinates": [1, 2]},
            "time_requirement_basis": "Self-imposed benchmark",
            "data_status": {"capacities": "synthetic", "flows": "simulated"},
            "runs": [{"budget_hours": 2, "seeds": 3, "detailed_edges_mean": 12000,
                      "milp_seconds_mean": 0.2, "max_absolute_gap": 0,
                      "nominal": {"gain_ci95": [0, 0, 0]},
                      "time_requirement_seconds": 5, "time_requirement_verdict": "Pass",
                      "statuses": {"optimal": 3}, "site_list": ["private"]}],
            "observed_border_stats": {
                "vehicle_crossings_all_moldova_borders": 10, "source_url": "https://example.org/a",
                "moldova_customs_four_crossing_traffic": {
                    "annual_totals": {"2022": {"cars": 3, "trucks": 2, "buses": 1}},
                    "source_url": "https://example.org/b"},
                "moldova_customs_weekly_traffic": {
                    "all_moldova_customs_posts": 4, "source_url": "https://example.org/c"},
                "moldova_romania_border_truck_throughput_2026": {
                    "processed_trucks": 2, "source_url": "https://example.org/d"}},
            "caveats": ["Scaling test only."],
        }
        result = benchmark_summary(report)
        self.assertEqual(result["runs"][0]["optimal_solves"], 3)
        self.assertEqual(result["observations"][1]["value"], 6)
        self.assertNotIn("site_list", str(result))
        self.assertNotIn("coordinates", str(result))

    def test_live_corridor_run_uses_road_graph_and_returns_aggregates_only(self):
        graph = nx.DiGraph()
        graph.add_edge(1, 2)
        row = {"status": "optimal", "milp_seconds": 0.5, "gap": 0.0,
               "nominal": 1.2, "shifted": -0.1, "error": 0.0}
        sampled = {"detailed_edges": 10001, "reduced_edges": 123,
                   "candidates": 12, "budgets": {2: row}}
        with patch("visualizer.corridor_component", return_value=graph), \
             patch("checkpoints.scale_real.one_seed", return_value=sampled) as solve:
            result = run_corridor({"edges": 10000, "budget": 2, "seed": 7, "time_limit": 5})
        self.assertIs(solve.call_args.args[0], graph)
        self.assertEqual(result["nominal_gain_over_greedy"], 1.2)
        self.assertNotIn("site_ids", str(result))
        self.assertNotIn("coordinates", str(result))
        with self.assertRaises(ValueError):
            run_corridor({"edges": 999999, "budget": 2})


if __name__ == "__main__":
    unittest.main()
