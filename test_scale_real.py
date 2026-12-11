import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import networkx as nx

from checkpoints.scale_real import load_component, summarize


class RealScaleTest(unittest.TestCase):
    def test_loader_preserves_road_adjacency_and_solver_capacity_schema(self):
        graph = nx.DiGraph()
        graph.add_edge("a", "b", road_class="primary", lat=12.345678)
        graph.add_edge("b", "c", road_class="primary")
        graph.add_edge("c", "a", road_class="primary")
        graph.add_edge("c", "d", road_class="secondary")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roads_test.graphml"
            nx.write_graphml(graph, path)
            path.with_suffix(".json").write_text(json.dumps(dict(
                graphml=path.name, graphml_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                nodes=4, directed_edges=4)))
            loaded, counts = load_component(folder, {"primary": 1800})
        self.assertEqual((len(loaded), loaded.number_of_edges()), (3, 3))
        self.assertEqual(counts["class_filtered_edges"], 3)
        self.assertTrue(all(set(attrs) == {"capacity"} and attrs["capacity"] == 1800
                            for *_, attrs in loaded.edges(data=True)))

    def test_aggregate_time_verdict_requires_10k_edges_and_a_limit(self):
        row = dict(milp_seconds=4.0, greedy_seconds=1.0, gap=0.0, status="optimal",
                   error=0.0, nominal=2.0, shifted=1.0)
        run = dict(detailed_edges=10000, reduced_edges=100, candidates=12, budgets={2: row})
        self.assertEqual(summarize([run], 10000, 2, None)["time_requirement_verdict"], "Unmeasured")
        self.assertEqual(summarize([run], 10000, 2, 5)["time_requirement_verdict"], "Pass")
        self.assertEqual(summarize([run], 10000, 2, 3)["time_requirement_verdict"], "Fail")
        run["detailed_edges"] = 9999
        self.assertEqual(summarize([run], 10000, 2, 5)["time_requirement_verdict"], "Fail")


if __name__ == "__main__":
    unittest.main()
