"""
CAIE 실험 Ⅲ — 디스패칭 정책별 운영 KPI 비교
=============================================
정책 5종(random/fifo/nearest/greedy_load/llm_rule) × 3밀도 × 30시드.
LLM 생성 룰(llm_rule = 가용 필터 + 부하 정렬)이 baseline 대비 KPI를 정량 개선함을 실증.

KPI: throughput·avg_wait_time·avg_transfer_time·load_balance_cv·tardiness_rate·equipment_utilization
통계: Kruskal-Wallis(정책 간) + Wilcoxon signed-rank(llm_rule vs 각 baseline, Holm-Bonferroni 보정).

실행: cd apps/ai-engine && .venv/bin/python scripts/dispatch_kpi_experiment.py
"""
from __future__ import annotations
import csv
import statistics
from pathlib import Path

from scipy import stats

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.dispatch_sim import DispatchSim, POLICIES, load_graph  # noqa: E402

FIXTURE = str(Path(__file__).parent / "fixtures" / "fab_layout_real.json")
SCENARIOS = [
    ("S1_Low",    100,  8, 300.0),
    ("S2_Medium", 200, 16, 300.0),
    ("S3_High",   350, 32, 600.0),
]
SEEDS = list(range(1, 31))
POLICY_ORDER = ["random", "fifo", "nearest", "greedy_load", "llm_rule"]
KPIS = ["throughput", "avg_wait_time", "avg_transfer_time",
        "load_balance_cv", "tardiness_rate", "equipment_utilization"]
LOWER_BETTER = {"avg_wait_time", "avg_transfer_time", "load_balance_cv", "tardiness_rate"}
OUT = Path(__file__).parent / "dispatch_kpi_results.csv"


def holm(pvals):
    """Holm-Bonferroni 보정. [(label,p)] → {label: p_adj}"""
    order = sorted(pvals, key=lambda x: x[1])
    m = len(order)
    adj, prev = {}, 0.0
    for i, (lab, p) in enumerate(order):
        a = min(1.0, (m - i) * p)
        a = max(a, prev)
        adj[lab] = a
        prev = a
    return adj


def main():
    g = load_graph(FIXTURE)
    # results[scenario][policy][kpi] = [seed별 값]
    rows_csv = []
    data = {sc[0]: {p: {k: [] for k in KPIS} for p in POLICY_ORDER} for sc in SCENARIOS}

    for scn, n_lots, agv, dur in SCENARIOS:
        for pol in POLICY_ORDER:
            for seed in SEEDS:
                r = DispatchSim(g, n_lots=n_lots, carrier_count=agv,
                                duration=dur, seed=seed, policy=POLICIES[pol]()).run()
                for k in KPIS:
                    data[scn][pol][k].append(r[k])
                rows_csv.append({"scenario": scn, "policy": pol, "seed": seed,
                                 **{k: r[k] for k in KPIS}})
        print(f"  [{scn}] 완료")

    # CSV 저장
    with open(OUT, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["scenario", "policy", "seed"] + KPIS)
        w.writeheader()
        w.writerows(rows_csv)

    # 요약 + 통계
    print("\n" + "=" * 78)
    for scn, *_ in SCENARIOS:
        print(f"\n[{scn}]  (평균, 30 seed)")
        hdr = f"{'policy':12}" + "".join(f"{k[:10]:>13}" for k in KPIS)
        print(hdr)
        for pol in POLICY_ORDER:
            line = f"{pol:12}"
            for k in KPIS:
                line += f"{statistics.mean(data[scn][pol][k]):>13.3f}"
            print(line)
        # Kruskal-Wallis (정책 간 throughput 차이)
        groups = [data[scn][p]["throughput"] for p in POLICY_ORDER]
        H, pkw = stats.kruskal(*groups)
        print(f"  Kruskal-Wallis(throughput): H={H:.2f}, p={pkw:.2e}")
        # llm_rule vs 각 baseline (Wilcoxon, throughput) + Holm
        pvals = []
        for base in ["random", "fifo", "nearest", "greedy_load"]:
            try:
                _, p = stats.wilcoxon(data[scn]["llm_rule"]["throughput"],
                                      data[scn][base]["throughput"])
            except ValueError:
                p = 1.0
            pvals.append((base, p))
        adj = holm(pvals)
        print("  llm_rule vs baseline (throughput, Wilcoxon, Holm-adj):")
        for base, p in pvals:
            llm_m = statistics.mean(data[scn]["llm_rule"]["throughput"])
            base_m = statistics.mean(data[scn][base]["throughput"])
            imp = (llm_m / base_m - 1) * 100 if base_m else 0
            sig = "***" if adj[base] < 0.001 else "**" if adj[base] < 0.01 else "*" if adj[base] < 0.05 else "ns"
            print(f"    vs {base:12}: +{imp:5.1f}% throughput  p_adj={adj[base]:.2e} {sig}")

    print(f"\n💾 {OUT}")


if __name__ == "__main__":
    main()
