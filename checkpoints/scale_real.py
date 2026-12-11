"""Topology-scaling benchmark on a real road snapshot. Aggregates only.

Purpose: measure whether series-chain reduction and the interception optimizer scale
to a real-sized road graph. Capacities and flows are synthetic; terminals and candidate
sites are derived from graph structure (hop distance, saturated-flow edges). Nodes
are relabeled to integers in memory; no node ids, coordinates, site lists, terminal
lists or maps are written anywhere. OSM geometry does not establish border access,
authority or operational suitability.
"""
import argparse
import hashlib
import json
from collections import deque
from random import Random
from statistics import mean
from time import perf_counter
from xml.etree.ElementTree import iterparse

import networkx as nx

from .defender import Rules
from .evaluate import Sample, interval
from .follower import Scenario
from .geo import DATA
from .interception import expected_interception, optimize_interception

ALLOWED_KEYS = {"snapshot", "component", "load_seconds", "peak_memory_mib", "runs", "time_requirement_basis", "data_status", "observed_border_stats", "public_source_catalog", "missing_real_inputs", "caveats"}


def peak_memory_mib() -> float | None:
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except ImportError:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("ws", ctypes.c_size_t),
                        ("a", ctypes.c_size_t), ("b", ctypes.c_size_t),
                        ("c", ctypes.c_size_t), ("d", ctypes.c_size_t),
                        ("e", ctypes.c_size_t), ("f", ctypes.c_size_t)]
        info = Counters()
        info.cb = ctypes.sizeof(info)
        ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(info), info.cb)
        return info.peak / 2**20
    except Exception:
        return None


def load_component(directory, capacity: dict) -> tuple[nx.DiGraph, dict]:
    """Stream the verified GraphML; keep listed road classes; return largest SCC (int ids)."""
    from pathlib import Path
    directory = Path(directory).resolve()
    manifests = sorted(directory.glob("roads_*.json"))
    if len(manifests) != 1:
        raise ValueError(f"Expected one roads_*.json manifest in {directory}")
    meta = json.loads(manifests[0].read_text(encoding="utf-8"))
    path = directory / meta["graphml"]
    if path.parent.resolve() != directory:
        raise ValueError("GraphML must be inside the snapshot directory")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 23), b""):
            digest.update(chunk)
    if digest.hexdigest() != meta.get("graphml_sha256"):
        raise ValueError("GraphML SHA-256 does not match the manifest")
    ids: dict[str, int] = {}
    graph = nx.DiGraph()
    road_key, seen, kept = None, 0, 0
    for _, element in iterparse(path, events=("end",)):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "key":
            if element.get("for") == "edge" and element.get("attr.name") == "road_class":
                road_key = element.get("id")
            element.clear()
        elif tag == "edge":
            seen += 1
            road = next((d.text for d in element if d.get("key") == road_key), None)
            u, v = element.get("source"), element.get("target")
            if road in capacity and u != v:
                a = ids.setdefault(u, len(ids))
                b = ids.setdefault(v, len(ids))
                if graph.has_edge(a, b):
                    graph[a][b]["capacity"] += capacity[road]
                else:
                    graph.add_edge(a, b, capacity=capacity[road])
                kept += 1
            element.clear()
        elif tag == "node":
            element.clear()
    if road_key is None:
        raise ValueError("GraphML has no road_class edge attribute")
    if not graph:
        raise ValueError("No edges match the configured road classes")
    biggest = max(nx.strongly_connected_components(graph), key=len)
    component = nx.DiGraph(graph.subgraph(biggest))
    return component, dict(snapshot_nodes=meta.get("nodes"), snapshot_edges=meta.get("directed_edges"),
                           edges_seen=seen, class_filtered_edges=kept, filtered_nodes=len(graph),
                           filtered_edges=graph.number_of_edges())


def neighbourhood(graph: nx.DiGraph, rng: Random, target: int, retries: int) -> nx.DiGraph:
    """Strongly connected BFS ball with at least `target` directed edges."""
    if target >= graph.number_of_edges():
        return graph
    nodes = list(graph)
    for _ in range(retries):
        start = rng.choice(nodes)
        seen, edges, queue = {start}, 0, deque([start])
        while queue and edges < target * 3:
            n = queue.popleft()
            edges += graph.out_degree(n) + graph.in_degree(n)
            for m in (*graph.successors(n), *graph.predecessors(n)):
                if m not in seen:
                    seen.add(m)
                    queue.append(m)
        sub = graph.subgraph(seen)
        biggest = max(nx.strongly_connected_components(sub), key=len)
        part = nx.DiGraph(sub.subgraph(biggest))
        if part.number_of_edges() >= target:
            return part
    raise ValueError("Could not sample a strongly connected neighborhood at the requested edge count")


def structural_terminals(graph: nx.DiGraph, rng: Random, k: int) -> tuple[list[int], list[int]]:
    """Sources near one random node, sinks far from it, by hop distance only."""
    start = rng.choice(list(graph))
    dist = {start: 0}
    queue = deque([start])
    while queue:
        n = queue.popleft()
        for m in (*graph.successors(n), *graph.predecessors(n)):
            if m not in dist:
                dist[m] = dist[n] + 1
                queue.append(m)
    far = max(dist.values())
    near = [n for n, d in dist.items() if d <= 0.15 * far]
    away = [n for n, d in dist.items() if d >= 0.85 * far]
    return rng.sample(near, min(k, len(near))), rng.sample(away, min(k, len(away)))


def contract(graph: nx.DiGraph, keep: set, candidates: set) -> nx.DiGraph:
    """Exact series contraction: one-way chains and two-way chains (min capacity, parallel add)."""
    g = graph.copy()
    stack = [n for n in g if n not in keep]
    while stack:
        n = stack.pop()
        if n not in g or n in keep:
            continue
        pred, succ = set(g.pred[n]), set(g.succ[n])
        if len(pred) == 1 and len(succ) == 1 and pred != {n}:
            (u,), (v,) = pred, succ
            links = [(u, v, min(g[u][n]["capacity"], g[n][v]["capacity"]))] if u != v else []
        elif len(pred) == 2 and pred == succ and n not in pred:
            a, b = pred
            links = [(a, b, min(g[a][n]["capacity"], g[n][b]["capacity"])),
                     (b, a, min(g[b][n]["capacity"], g[n][a]["capacity"]))]
        else:
            continue
        if any((u, v) in candidates for u, v, _ in links):
            continue
        touched = set(pred) | set(succ)
        g.remove_node(n)
        for u, v, cap in links:
            if g.has_edge(u, v):
                g[u][v]["capacity"] += cap
            else:
                g.add_edge(u, v, capacity=cap)
        stack.extend(touched)
    return g


def sample(graph, totals, sources, sinks) -> Sample:
    days = []
    for total in totals:
        g = graph.copy()
        for s in sources:
            g.add_edge("S", s, capacity=total / len(sources))
        for t in sinks:
            g.add_edge(t, "T", capacity=total / len(sinks))
        days.append((Scenario(g, "S", "T"),))
    return Sample(tuple(days))


def structural_candidates(graph, sources, sinks, count, rng) -> tuple:
    """Edges carrying saturated flow between the structural terminals (cut-like edges first)."""
    g = graph.copy()
    for s in sources:
        g.add_edge("S", s)
    for t in sinks:
        g.add_edge(t, "T")
    value, flow = nx.maximum_flow(g, "S", "T")
    tight = [(u, v) for u, v in graph.edges
             if flow.get(u, {}).get(v, 0) >= graph[u][v]["capacity"] - 1e-9 > 0]
    used = [(u, v) for u, v in graph.edges if flow.get(u, {}).get(v, 0) > 0 and (u, v) not in set(tight)]
    rng.shuffle(tight)
    rng.shuffle(used)
    return value, tuple((tight + used)[:count])


def one_seed(component, cfg, ledger, size, seed, budgets, seconds) -> dict:
    rng = Random(f"{seed}:{size}")
    detailed = neighbourhood(component, rng, size, cfg["max_edges_retries"]) if size else component
    sources, sinks = structural_terminals(detailed, rng, cfg["terminals"])
    base, sites = structural_candidates(detailed, sources, sinks, cfg["candidates"], rng)
    keep = {*sources, *sinks, *(n for edge in sites for n in edge)}
    reduced = contract(detailed, keep, set(sites))
    lo, hi = cfg["supply_range"]
    splits = {"nominal": 1.0, "shifted": cfg["shift_scale"]}
    totals = {name: [base * rng.uniform(lo, hi) * scale for _ in range(cfg["test_days"])]
              for name, scale in splits.items()}
    train_totals = [base * rng.uniform(lo, hi) for _ in range(cfg["train_days"])]
    small_train = sample(reduced, train_totals, sources, sinks)
    full = {k: sample(detailed, v, sources, sinks) for k, v in totals.items()}
    small = {k: sample(reduced, v, sources, sinks) for k, v in totals.items()}
    cfg_ledger = dict(ledger, processing_per_crew_hour=cfg["processing_fraction"] * base,
                      detection_probability=cfg["detection_probability"])
    out = dict(detailed_edges=detailed.number_of_edges(), reduced_edges=reduced.number_of_edges(),
               candidates=len(sites), budgets={})
    for budget in budgets:
        if len(sites) < budget:
            continue
        rules = Rules((sites,), budget=budget, crews=budget)
        started = perf_counter()
        greedy = frozenset()
        for _ in range(budget):
            greedy = max((greedy | {(0, s)} for s in sites if (0, s) not in greedy),
                         key=lambda p: expected_interception(small_train, p, cfg_ledger))
        greedy_seconds = perf_counter() - started
        fit = optimize_interception(small_train, rules, cfg_ledger, seconds, incumbent=greedy,
                                    target_hours=budget)
        row = dict(milp_seconds=fit.total_seconds, greedy_seconds=greedy_seconds,
                   gap=fit.absolute_gap, status=fit.status, error=0.0)
        for name in splits:
            g_full = expected_interception(full[name], greedy, cfg_ledger)
            f_full = expected_interception(full[name], fit.plan, cfg_ledger)
            row[name] = f_full - g_full
            for plan in (frozenset(), greedy, fit.plan):
                a, b = full[name].mean(plan), small[name].mean(plan)
                row["error"] = max(row["error"], abs(a - b) / max(1.0, abs(a)))
        out["budgets"][budget] = row
    return out


def summarize(per_seed: list[dict], size: int, budget: int, time_requirement: float | None) -> dict | None:
    rows = [(s, s["budgets"][budget]) for s in per_seed if budget in s["budgets"]]
    if not rows:
        return None
    result = dict(size_target=size or "full", budget_hours=budget, seeds=len(rows),
                  detailed_edges_mean=mean(s["detailed_edges"] for s, _ in rows),
                  reduced_edges_mean=mean(s["reduced_edges"] for s, _ in rows),
                  candidates=rows[0][0]["candidates"],
                  max_relative_reduction_error=max(r["error"] for _, r in rows),
                  milp_seconds_mean=mean(r["milp_seconds"] for _, r in rows),
                  greedy_seconds_mean=mean(r["greedy_seconds"] for _, r in rows),
                  max_absolute_gap=max(r["gap"] for _, r in rows),
                  statuses={st: sum(r["status"] == st for _, r in rows) for st in {r["status"] for _, r in rows}})
    result["time_requirement_seconds"] = time_requirement
    result["eligible_10k_edges"] = sum(s["detailed_edges"] >= 10000 for s, _ in rows)
    result["time_requirement_verdict"] = (
        "Unmeasured" if time_requirement is None else
        "Pass" if all(s["detailed_edges"] >= 10000 and
                      r["milp_seconds"] <= time_requirement for s, r in rows) else "Fail")
    for name in ("nominal", "shifted"):
        gains = [r[name] for _, r in rows]
        result[name] = dict(gain_ci95=interval(gains, 42), wins=sum(g > 1e-9 for g in gains),
                            ties=sum(abs(g) <= 1e-9 for g in gains), losses=sum(g < -1e-9 for g in gains))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corridor-dir", default="data/corridor")
    parser.add_argument("--edges", type=int, nargs="+", default=[10000, 50000],
                        help="target detailed edges per run; 0 = whole largest component")
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--time-requirement-seconds", type=float, default=5.0,
                        help="self-imposed maximum solve time for the benchmark (default: 5 seconds)")
    parser.add_argument("--out", default="real_scale_results.json")
    args = parser.parse_args()
    if args.seeds < 1 or args.seconds <= 0 or any(size < 0 for size in args.edges):
        parser.error("seeds and seconds must be positive; edges must be nonnegative")
    if args.time_requirement_seconds is not None and args.time_requirement_seconds <= 0:
        parser.error("time requirement must be positive")
    cfg = json.loads((DATA / "real_scale.json").read_text())
    observed = json.loads((DATA / "observed_border_stats.json").read_text())
    catalog = json.loads((DATA / "public_source_catalog.json").read_text())
    if (observed["used_as_solver_input"] is not False or
            any(source["used_as_solver_input"] is not False for source in
                (observed["romanian_road_traffic_census"],
                 observed["moldova_customs_processing_report"],
                 observed["moldova_customs_four_crossing_traffic"],
                 observed["moldova_customs_weekly_traffic"],
                 observed["moldova_customs_truck_throughput_example"],
                 observed["moldova_romania_border_truck_throughput_2026"], *catalog.values()))):
        raise ValueError("Public evidence must stay separate from solver inputs")
    if cfg["capacity_status"] != "synthetic" or cfg["flow_status"] != "simulated":
        raise ValueError("This harness requires synthetic capacities and simulated flows")
    ledger = json.loads((DATA / "research.json").read_text())
    started = perf_counter()
    component, counts = load_component(args.corridor_dir, cfg["capacity"])
    load_seconds = perf_counter() - started
    runs = []
    for size in args.edges:
        per_seed = [one_seed(component, cfg, ledger, size, seed, cfg["budgets"], args.seconds)
                    for seed in range(42, 42 + args.seeds)]
        runs.extend(r for b in cfg["budgets"]
                    if (r := summarize(per_seed, size, b, args.time_requirement_seconds)))
    report = dict(snapshot=counts, component=dict(nodes=len(component), edges=component.number_of_edges()),
                  load_seconds=load_seconds, peak_memory_mib=peak_memory_mib(), runs=runs,
                  time_requirement_basis="Self-imposed benchmark; not verified from the brief",
                  data_status=dict(topology="real OSM road graph", capacities=cfg["capacity_status"],
                                   flows=cfg["flow_status"], terminals="topology-derived",
                                   candidate_sites="topology-derived"),
                  observed_border_stats=observed,
                  public_source_catalog=catalog,
                  missing_real_inputs=["Road-edge capacity in the solver's flow units for all modeled countries",
                                       "Observed origin-destination flows for the modeled corridor and period",
                                       "Verified origin and destination terminals",
                                       "Operational eligibility of candidate checkpoint sites",
                                       "Checkpoint processing rate per crew-hour at topology-derived candidates",
                                       "Observed flow reduction when a checkpoint is active",
                                       "Detection probability for the modeled interception outcome",
                                       "Measured staffing, shift schedules and available checkpoint-hours",
                                       "A verified mapping from observations to eligible graph edges"],
                  caveats=["Real topology; synthetic capacities and simulated flows.",
                           "Official crossing counts cover selected sites or broader borders and are not solver inputs.",
                           "Topology-derived sites are not real checkpoints.",
                           "Scaling test only; not a placement plan."])
    assert set(report) == ALLOWED_KEYS
    text = json.dumps(report, indent=2)
    with open(args.out, "w", encoding="utf-8") as stream:
        stream.write(text)
    print(text)


if __name__ == "__main__":
    main()
