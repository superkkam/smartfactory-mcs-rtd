"""
MCS-RTD 통신 아키텍처 지연 벤치마크 (RQ1 정량 답변용)
=====================================================
목적: "이벤트 기반 직결(event-driven push)"이 "주기적 폴링(periodic polling)" 대비
      디스패칭 결정 지연(dispatching-decision latency)을 얼마나 줄이는지 정량 비교한다.

배경: 본 플랫폼 구현은 100% 이벤트 기반(REST push)이며 폴링 baseline은 코드에 존재하지
      않는다. 따라서 폴링 baseline을 이산 사건(discrete-event) 단일 서버 대기열 모델로
      분석적으로 모델링하여 동일 부하 조건에서 두 아키텍처를 비교한다.

모델 (가정 명시):
  - 디스패칭 이벤트(반송 요청/완료에 따른 배차 결정 요청)는 포아송 도착으로 근사한다.
  - 도착률 λ = N_AGV / T_avg  (N_AGV대의 AMR이 각자 평균 반송시간 T_avg마다 1건의
    배차 결정을 요청 → 밀도(AGV 수)에 비례). T_avg는 실측 평균 반송시간(≈26.5 s)을 사용.
    총 이벤트 수는 시나리오의 반송 요청 수(transferRequestCount)와 동일.
  - RTD 디스패칭 처리(룰 시퀀스 SQL 평가)는 단일 서버 FIFO, 서비스시간 s = SERVICE_MS(상수).
  - 네트워크 전달 지연 T_net = T_NET_MS(상수, 로컬 REST push RTT 가정) — 양 모드 공통 가산.
  - event-driven: 이벤트 도착 즉시 서버 진입. 지연 = 큐 대기 + s + T_net.
  - polling(주기 P): 이벤트는 다음 폴 경계(⌈t/P⌉·P)까지 대기 후 배치 방출 → 서버 진입.
    지연 = (폴 경계 대기) + 큐 대기 + s + T_net. 복수 이벤트가 한 주기에 누적되면 대기열
    backlog가 추가 지연을 유발(M/D/1 누적)한다.
  - 시드 30개로 도착열을 무작위 생성하여 평균±표준편차 보고(기존 경로 실험과 동일 30 seed).

산출: scripts/latency_results.csv  (scenario, mode, poll_period_ms, mean/p95/max latency)

주의: 본 벤치마크는 통신 아키텍처 지연을 모델링한 것으로, 경로 최적화 알고리즘 성능
      (Table 5/6/7)과는 독립적인 별도 실험이다. T_net·s·λ 가정값은 위에 명시했으며,
      절대값보다 두 아키텍처의 상대 비교가 결론의 핵심이다.
"""
from __future__ import annotations
import argparse
import csv
import math
import random
import statistics
from pathlib import Path

# --- 시나리오: (name, label, N_AGV, n_events, duration_s) ---
SCENARIOS = [
    ("S1_Low",    "Low (8 AGV / 100 tasks)",    8,  100, 300.0),
    ("S2_Medium", "Medium (16 AGV / 200 tasks)", 16, 200, 300.0),
    ("S3_High",   "High (32 AGV / 350 tasks)",   32, 350, 600.0),
]

POLL_PERIODS_MS = [100.0, 500.0, 1000.0]  # 폴링 주기 (수백 ms ~ 수 초)
T_AVG_S    = 26.5   # 실측 평균 반송시간(초) — 도착률 산정용 (Table 5 A* 평균 ≈ 26.5 s)
SERVICE_MS = 20.0   # RTD 디스패칭 룰 실행 서비스시간 가정(ms)
T_NET_MS   = 5.0    # 네트워크 전달 지연 가정(ms, 로컬 REST push RTT)
N_SEEDS    = 30


def gen_arrivals_ms(n_events: int, lam_per_s: float, rng: random.Random) -> list[float]:
    """포아송 도착(지수 inter-arrival) 도착 시각열(ms) 생성."""
    t = 0.0
    out = []
    for _ in range(n_events):
        t += rng.expovariate(lam_per_s)      # 초 단위 inter-arrival
        out.append(t * 1000.0)               # ms로 변환
    return out


def simulate_latencies(arrivals_ms: list[float], poll_period_ms: float | None) -> list[float]:
    """단일 서버 FIFO 대기열. poll_period_ms=None이면 event-driven, 값이면 polling.
    각 이벤트의 end-to-end 지연(ms) 리스트 반환."""
    server_free_at = 0.0
    latencies = []
    for a in arrivals_ms:
        if poll_period_ms is None:
            release = a                                   # 즉시
        else:
            release = math.ceil(a / poll_period_ms) * poll_period_ms  # 다음 폴 경계
        start  = max(release, server_free_at)             # FIFO 큐 대기
        finish = start + SERVICE_MS
        server_free_at = finish
        latencies.append((finish - a) + T_NET_MS)         # 도착~서비스완료 + 네트워크
    return latencies


def p95(xs: list[float]) -> float:
    s = sorted(xs)
    k = max(0, math.ceil(0.95 * len(s)) - 1)
    return s[k]


def run() -> list[dict]:
    rows = []
    modes = [("event", None)] + [("polling", p) for p in POLL_PERIODS_MS]
    for name, label, n_agv, n_events, _dur in SCENARIOS:
        lam = n_agv / T_AVG_S  # 밀도 비례 도착률 (events/s)
        for mode, period in modes:
            means, p95s, maxs = [], [], []
            for seed in range(1, N_SEEDS + 1):
                rng = random.Random(seed)
                arr = gen_arrivals_ms(n_events, lam, rng)
                lat = simulate_latencies(arr, period)
                means.append(statistics.mean(lat))
                p95s.append(p95(lat))
                maxs.append(max(lat))
            rows.append({
                "scenario":       name,
                "label":          label,
                "lambda_per_s":   round(lam, 3),
                "mode":           mode,
                "poll_period_ms": "" if period is None else int(period),
                "mean_latency_ms": round(statistics.mean(means), 2),
                "mean_latency_sd": round(statistics.pstdev(means), 2),
                "p95_latency_ms":  round(statistics.mean(p95s), 2),
                "max_latency_ms":  round(statistics.mean(maxs), 2),
            })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).parent / "latency_results.csv"))
    args = ap.parse_args()

    rows = run()
    fields = ["scenario", "label", "lambda_per_s", "mode", "poll_period_ms",
              "mean_latency_ms", "mean_latency_sd", "p95_latency_ms", "max_latency_ms"]
    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    # 콘솔 요약
    print(f"가정: T_avg={T_AVG_S}s, service={SERVICE_MS}ms, T_net={T_NET_MS}ms, seeds={N_SEEDS}")
    print(f"{'scenario':10} {'mode':8} {'P(ms)':6} {'mean':>9} {'p95':>9} {'max':>9}")
    for r in rows:
        print(f"{r['scenario']:10} {r['mode']:8} {str(r['poll_period_ms']):6} "
              f"{r['mean_latency_ms']:>7}ms {r['p95_latency_ms']:>7}ms {r['max_latency_ms']:>7}ms")
    # 이벤트 대비 폴링 지연 감소율(평균) 출력
    print("\n[이벤트기반 대비 폴링 평균지연]")
    for name, *_ in [(s[0],) for s in SCENARIOS]:
        ev = next(r for r in rows if r["scenario"] == name and r["mode"] == "event")
        for r in rows:
            if r["scenario"] == name and r["mode"] == "polling":
                red = (1 - ev["mean_latency_ms"] / r["mean_latency_ms"]) * 100
                print(f"  {name} P={r['poll_period_ms']}ms: 폴링 {r['mean_latency_ms']}ms "
                      f"vs 이벤트 {ev['mean_latency_ms']}ms → {red:.1f}% 감소")
    print(f"\n저장: {args.out}")


if __name__ == "__main__":
    main()
