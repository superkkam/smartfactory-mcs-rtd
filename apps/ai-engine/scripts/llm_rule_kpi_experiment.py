"""
CAIE 실험 Ⅲ — 실제 LLM 생성 룰 50개의 디스패칭 KPI 분포
========================================================
gen-llm-rules.ts가 추출한 실제 LLM 생성 룰(llm-generated-rules.json)을 각각
디스패칭 정책으로 해석(RuleBasedPolicy)하여 운영 KPI를 측정한다.
"생성 룰 → 운영 효과"를 1:1로 연결하고, 룰별 KPI 분포로 LLM 귀속을 입증한다.

실행: cd apps/ai-engine && .venv/bin/python scripts/llm_rule_kpi_experiment.py
"""
from __future__ import annotations
import json
import statistics
import sys
from pathlib import Path

from scipy import stats

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.dispatch_sim import DispatchSim, POLICIES, RuleBasedPolicy, load_graph  # noqa: E402

FIXTURE = str(Path(__file__).parent / "fixtures" / "fab_layout_real.json")
RULES = json.loads((Path(__file__).resolve().parents[3] / "apps" / "rtd" / "scripts" /
                    "llm-generated-rules.json").read_text())
# S3 고밀도, 30 seed
N_LOTS, AGV, DUR = 350, 32, 600.0
SEEDS = list(range(1, 31))
OUT = Path(__file__).parent / "llm_rule_kpi_results.csv"


def eval_policy(g, policy_factory):
    rows = [DispatchSim(g, n_lots=N_LOTS, carrier_count=AGV, duration=DUR,
                        seed=s, policy=policy_factory()).run() for s in SEEDS]
    return {k: statistics.mean(r[k] for r in rows) for k in
            ("throughput", "avg_wait_time", "avg_transfer_time", "tardiness_rate")}, \
           [r["throughput"] for r in rows]


def main():
    g = load_graph(FIXTURE)
    # baseline
    base = {}
    base_thru = {}
    for name in ["random", "fifo", "greedy_load"]:
        m, thru = eval_policy(g, POLICIES[name])
        base[name] = m
        base_thru[name] = thru

    # 50개 LLM 룰 각각
    per_rule = []
    csv_rows = []
    for r in RULES:
        m, thru = eval_policy(g, lambda ids=r["ruleIds"]: RuleBasedPolicy(ids))
        # random 대비 유의 개선?
        try:
            _, p = stats.wilcoxon(thru, base_thru["random"])
        except ValueError:
            p = 1.0
        improved = m["throughput"] > statistics.mean(base_thru["random"]) and p < 0.05
        per_rule.append({**m, "id": r["id"], "category": r["category"],
                         "p_vs_random": p, "improved": improved})
        csv_rows.append({"id": r["id"], "category": r["category"],
                         **{k: round(m[k], 4) for k in m}, "improved": int(improved)})

    with open(OUT, "w") as f:
        import csv
        w = csv.DictWriter(f, fieldnames=list(csv_rows[0].keys()))
        w.writeheader(); w.writerows(csv_rows)

    # 분포 통계
    thrus = [r["throughput"] for r in per_rule]
    waits = [r["avg_wait_time"] for r in per_rule]
    n_improved = sum(1 for r in per_rule if r["improved"])
    rand_thru = statistics.mean(base_thru["random"])
    greedy_thru = base["greedy_load"]["throughput"]

    print("=" * 64)
    print("실제 LLM 생성 룰 50개 — 디스패칭 KPI 분포 (S3, 30 seed)")
    print("=" * 64)
    print(f"  baseline: random thru={rand_thru:.3f}, fifo={base['fifo']['throughput']:.3f}, "
          f"greedy={greedy_thru:.3f}")
    print(f"  LLM 룰 throughput: 평균={statistics.mean(thrus):.3f} "
          f"[min={min(thrus):.3f}, max={max(thrus):.3f}], 중앙={statistics.median(thrus):.3f}")
    print(f"  LLM 룰 대기시간:   평균={statistics.mean(waits):.1f}s "
          f"[min={min(waits):.1f}, max={max(waits):.1f}]")
    print(f"  Random 대비 통계 유의 개선: {n_improved}/50 ({n_improved/50*100:.0f}%)")
    # 카테고리별 (설비 부하 룰 vs 그 외)
    load_rules = [r for r in per_rule if r["throughput"] >= greedy_thru * 0.98]
    print(f"  greedy 수준(98%+) 달성 룰: {len(load_rules)}/50")
    # 평균 LLM 룰 vs baseline Wilcoxon (룰 평균 throughput 분포 vs random 분포)
    print(f"\n  LLM 룰 평균이 random 대비: +{(statistics.mean(thrus)/rand_thru-1)*100:.1f}% throughput")
    print(f"\n💾 {OUT}")


if __name__ == "__main__":
    main()
