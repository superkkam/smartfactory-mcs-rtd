"""
H-CACTUS 1차 빠른 비교 (batch 모드)

A* vs CBS-TS vs H-CACTUS 를 동일 fixture·동일 시드로 batch 비교하여
H-CACTUS가 A* 이하의 avg_transfer_time을 내는지 1차 판정한다.
정식 30시드 통계는 유망할 때 caie_experiment.py로 진행.

사용법:
    python scripts/hcactus_quick_compare.py
    python scripts/hcactus_quick_compare.py --carriers 8 --tasks 50 --seeds 3
"""
from __future__ import annotations

import argparse
import logging
import statistics
import sys
import time
from pathlib import Path

logging.disable(logging.WARNING)  # 진행 로그 억제

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from export_layout import load_fixture          # noqa: E402
from engine.cactus.qmix_agent import qmix_agent  # noqa: E402
from engine.simulation import McsSimulation      # noqa: E402
from config import settings                      # noqa: E402

ALGOS = ["astar", "cbs_ts", "h_cactus"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", default="scripts/fixtures/fab_layout_real.json")
    ap.add_argument("--carriers", type=int, default=8)
    ap.add_argument("--tasks", type=int, default=50)
    ap.add_argument("--duration", type=float, default=300.0)
    ap.add_argument("--seeds", type=int, default=3)
    args = ap.parse_args()

    ok = qmix_agent.load(settings.cactus_model_path)
    print(f"QMIX 로드: {ok} ({settings.cactus_model_path})")

    graph, unit_labels = load_fixture(args.fixture)
    print(f"그래프: {graph.number_of_nodes()}노드 {graph.number_of_edges()}엣지 | fixture={args.fixture}")

    sc = {
        "carrierCount": args.carriers,
        "transferRequestCount": args.tasks,
        "simulationDuration": args.duration,
        "mode": "batch",
    }
    seeds = list(range(1, args.seeds + 1))
    print(f"시나리오(batch): {args.carriers} AGV / {args.tasks} tasks / {len(seeds)} seeds\n")

    results: dict[str, dict[str, float]] = {}
    for alg in ALGOS:
        att, mk, popt = [], [], []
        t0 = time.perf_counter()
        for s in seeds:
            sim = McsSimulation(
                graph=graph,
                unit_labels=unit_labels,
                scenario_params=sc,
                algorithms=[alg],
                seed=s,
            )
            r = sim.run().get(alg, {})
            att.append(float(r.get("avg_transfer_time", 0.0)))
            mk.append(float(r.get("makespan", 0.0)))
            popt.append(float(r.get("path_optimality", 0.0)))
        dt = time.perf_counter() - t0
        sd = statistics.stdev(att) if len(att) > 1 else 0.0
        results[alg] = {
            "avg_transfer_time": statistics.mean(att),
            "att_std": sd,
            "makespan": statistics.mean(mk),
            "path_optimality": statistics.mean(popt),
            "raw_att": att,
            "elapsed": dt,
        }
        print(
            f"{alg:10} | avg_transfer={results[alg]['avg_transfer_time']:7.3f}±{sd:5.3f} "
            f"| makespan={results[alg]['makespan']:7.1f} "
            f"| path_opt={results[alg]['path_optimality']:5.1f}% "
            f"| {dt:.1f}s"
        )

    # ── 통계 검정 (Wilcoxon signed-rank, 쌍체) ──────────────────────
    print("\n--- Wilcoxon signed-rank (avg_transfer_time, n={}) ---".format(len(seeds)))
    try:
        from scipy.stats import wilcoxon
        pairs = [("astar", "cbs_ts"), ("astar", "h_cactus"), ("cbs_ts", "h_cactus")]
        for a, b in pairs:
            xa, xb = results[a]["raw_att"], results[b]["raw_att"]
            try:
                stat, p = wilcoxon(xa, xb)
                sig = "***" if p < 0.001 else "**" if p < 0.01 else "*" if p < 0.05 else "ns"
                print(f"  {a:8} vs {b:8}: p={p:.4f} {sig}")
            except ValueError as e:
                print(f"  {a:8} vs {b:8}: 검정 불가 ({e})")
    except ImportError:
        print("  (scipy 없음 — Wilcoxon 생략)")

    # ── CSV 저장 (시드별 raw) ──────────────────────────────────────
    import csv
    out_csv = ROOT / "scripts" / "hcactus_compare_result.csv"
    with open(out_csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seed"] + ALGOS)
        for i, s in enumerate(seeds):
            w.writerow([s] + [f"{results[a]['raw_att'][i]:.4f}" for a in ALGOS])
        w.writerow([])
        w.writerow(["mean"] + [f"{results[a]['avg_transfer_time']:.4f}" for a in ALGOS])
        w.writerow(["std"] + [f"{results[a]['att_std']:.4f}" for a in ALGOS])
    print(f"\nCSV 저장: {out_csv}")

    # ── 1차 판정 ──────────────────────────────────────────────────
    astar_att = results["astar"]["avg_transfer_time"]
    h_att = results["h_cactus"]["avg_transfer_time"]
    cbs_att = results["cbs_ts"]["avg_transfer_time"]
    print("\n--- 종합 판정 ---")
    print(f"A* avg_transfer       : {astar_att:.3f}")
    print(f"CBS-TS avg_transfer   : {cbs_att:.3f} ({results['cbs_ts']['elapsed']:.0f}s)")
    print(f"H-CACTUS avg_transfer : {h_att:.3f} ({results['h_cactus']['elapsed']:.0f}s)")
    if h_att > 0 and astar_att > 0:
        diff = (h_att - astar_att) / astar_att * 100
        verdict = f"A* 대비 {-diff:.2f}% 우수" if h_att < astar_att else f"A* 대비 {diff:.2f}% 열세"
        print(f"H-CACTUS: {verdict}")
        if results["cbs_ts"]["elapsed"] > 0 and results["h_cactus"]["elapsed"] > 0:
            speedup = results["cbs_ts"]["elapsed"] / results["h_cactus"]["elapsed"]
            print(f"H-CACTUS 속도: CBS-TS 대비 {speedup:.1f}배 빠름")


if __name__ == "__main__":
    main()
