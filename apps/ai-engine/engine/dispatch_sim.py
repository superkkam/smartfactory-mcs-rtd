"""
디스패칭 정책 비교 SimPy 시뮬레이터 (CAIE 실험 Ⅲ)
====================================================
목적: "어떤 설비로 Lot을 보낼지" 결정하는 디스패칭 정책이 운영 KPI
      (throughput·대기시간·부하균형)에 미치는 영향을 정량 측정한다.

기존 경로 실험(simulation.py, 경로 알고리즘 비교)과 독립된 별도 모듈.
여기서는 경로 알고리즘을 A* 고정으로 두고 **디스패칭 정책**을 독립변수로 한다.

모델:
  - 설비(station) = 레이아웃의 Port 노드(처리 station). 각 station은 단일 서버
    처리 큐(simpy.Resource capacity=1) + 처리시간 service_time.
  - Lot = 포아송 도착. 각 Lot은 출발 Port(src)에서 발생하며, 납기(due_time)·
    우선순위를 가진다.
  - AGV 풀(simpy.Resource capacity=carrier_count): 이동 시 점유.
  - 디스패칭 정책: 각 Lot을 처리할 설비(dst station)를 후보 중 선택 + 처리 순서.
  - Lot 흐름: 도착 → 정책이 dst 설비 선택 → AGV 확보 → src→dst 이동(경로거리/속도)
    → 설비 큐 대기 → 처리(service_time) → 완료.

KPI: throughput(완료/초), avg_wait_time(설비 큐 대기), avg_transfer_time(이동+대기+처리),
     makespan, load_balance_cv(설비별 처리수 변동계수), tardiness_rate(납기 위반율),
     equipment_utilization(설비 평균 가동률).

정책 5종: random / fifo(round-robin) / greedy_load(부하 최소) / edd(납기 우선) / llm_rule.
"""
from __future__ import annotations
import json
import math
import random
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import networkx as nx
import simpy

CARRIER_SPEED = 1.0      # 엣지 weight / speed = 이동 시간
SERVICE_MEAN  = 28.0     # 설비 처리시간 평균(초), 지수분포 — 고부하(ρ≈0.8@S3)
DUE_SLACK     = 30.0     # 납기 여유 평균(초) — 빡빡한 납기로 EDD 효과 발현


# ── 디스패칭 정책 ─────────────────────────────────────────────────
class DispatchPolicy:
    """후보 설비 중 dst를 선택. state: 각 station의 (큐길이, 처리완료수, 가용)."""
    name = "base"
    def select(self, lot: "Lot", sim: "DispatchSim") -> str:
        raise NotImplementedError
    def order_priority(self, lot: "Lot") -> float:
        """투입 대기열 정렬 키(작을수록 먼저). 기본=도착순."""
        return lot.arrival
    def queue_priority(self, lot: "Lot") -> float:
        """설비 큐 처리 우선순위(작을수록 먼저). 기본=도착순(FIFO)."""
        return lot.arrival


class RandomPolicy(DispatchPolicy):
    """무작위 설비 배정 (부하·거리 무시 baseline)."""
    name = "random"
    def select(self, lot, sim):
        return sim.rng.choice(sim.candidates(lot))


class FifoPolicy(DispatchPolicy):
    """라운드로빈 — 설비를 순환 할당(정적 균등, 동적 부하·거리 무시)."""
    name = "fifo"
    def select(self, lot, sim):
        cands = sim.candidates(lot)
        s = cands[sim._rr_idx % len(cands)]
        sim._rr_idx += 1
        return s


class NearestPolicy(DispatchPolicy):
    """출발지에서 이동거리 최소 설비 선택 (이동시간↓, 인기 설비 부하 몰림)."""
    name = "nearest"
    def select(self, lot, sim):
        return min(sim.candidates(lot), key=lambda s: sim._dist(lot.src, s))


class GreedyLoadPolicy(DispatchPolicy):
    """현재 예상 부하(예약+큐+처리중) 최소 설비 선택 = 동적 부하 균형."""
    name = "greedy_load"
    def select(self, lot, sim):
        return min(sim.candidates(lot), key=lambda s: sim.queue_len(s))


class RuleBasedPolicy(DispatchPolicy):
    """실제 LLM이 생성한 룰 시퀀스(ruleId 배열)를 디스패칭 정책으로 해석.
    - SORT-EQUIP-LOAD / SORT-EQUIP-CAPACITY → 부하 최소 설비 선택(부하균형)
    - 설비 SORT 없음 → 필터 후 무작위 설비(설비 정렬 의도 없는 룰)
    - FILTER-EQUIP-AVAIL/STATE/LOAD → 가용(부하<임계) 후보 제약, 없으면 Fallback 완화
    - SORT-CARRIER-DUEDATE → 설비 큐 처리를 납기 우선(EDD)
    LLM 출력에서 직접 파생되므로 '생성 룰 → 운영 효과'가 1:1로 연결된다."""
    AVAIL_THRESHOLD = 2
    def __init__(self, rule_ids):
        self.ids = set(rule_ids)
        self.use_load = bool({"SORT-EQUIP-LOAD", "SORT-EQUIP-CAPACITY"} & self.ids)
        self.avail = bool({"FILTER-EQUIP-AVAIL", "FILTER-EQUIP-STATE",
                           "FILTER-EQUIP-LOAD", "FILTER-EQUIP-HEARTBEAT"} & self.ids)
        self.duedate = "SORT-CARRIER-DUEDATE" in self.ids
        self.name = "llm_rule"
    def select(self, lot, sim):
        cands = sim.candidates(lot)
        if self.avail:
            f = [s for s in cands if sim.queue_len(s) < self.AVAIL_THRESHOLD]
            cands = f if f else cands                     # jumpNextSequence Fallback
        if self.use_load:
            return min(cands, key=lambda s: sim.queue_len(s))
        return sim.rng.choice(cands)                      # 설비 정렬 의도 없음 → 무작위
    def order_priority(self, lot):
        return lot.due_time if self.duedate else lot.arrival
    def queue_priority(self, lot):
        return lot.due_time if self.duedate else lot.arrival


POLICIES: Dict[str, Callable[[], DispatchPolicy]] = {
    "random":      RandomPolicy,
    "fifo":        FifoPolicy,
    "nearest":     NearestPolicy,
    "greedy_load": GreedyLoadPolicy,
}


# ── Lot ───────────────────────────────────────────────────────────
@dataclass
class Lot:
    lid: int
    src: str
    arrival: float
    due_time: float
    priority: int
    # 기록
    dispatch_time: float = 0.0
    service_start: float = 0.0
    done_time: float = 0.0
    dst: str = ""
    travel: float = 0.0
    wait: float = 0.0


# ── 시뮬레이터 ────────────────────────────────────────────────────
class DispatchSim:
    def __init__(self, graph: nx.DiGraph, n_lots: int, carrier_count: int,
                 duration: float, seed: int, policy: DispatchPolicy):
        self.graph = graph
        self.n_lots = n_lots
        self.carrier_count = carrier_count
        self.duration = duration
        self.seed = seed
        self.policy = policy
        self.rng = random.Random(seed)
        self._rr_idx = 0

        self.stations = [n for n in graph.nodes()
                         if graph.nodes[n].get("unit_type") == "Port"]
        if len(self.stations) < 2:
            raise ValueError("Port(설비) 노드가 2개 미만입니다.")

        self._dist_cache: Dict[Tuple[str, str], float] = {}
        self._cand_cache: Dict[str, List[str]] = {}
        self.env = simpy.Environment()
        self.agv = simpy.Resource(self.env, capacity=max(1, carrier_count))
        self.station_res = {s: simpy.PriorityResource(self.env, capacity=1) for s in self.stations}
        self.station_done = {s: 0 for s in self.stations}        # 부하균형용 처리수
        self.reserved = {s: 0 for s in self.stations}            # 배차됐으나 미완료(예약)
        self.lots: List[Lot] = []
        self.completed: List[Lot] = []

    # 설비 예상 부하(예약 + 큐 대기 + 처리중) — 이동 지연을 반영해 herding 방지
    def queue_len(self, s: str) -> int:
        r = self.station_res[s]
        return self.reserved[s] + len(r.queue) + r.count

    # 배차 후보 설비(출발지 제외)
    def candidates(self, lot: "Lot") -> List[str]:
        return self._cand_cache.setdefault(
            lot.src, [s for s in self.stations if s != lot.src])

    def _dist(self, a: str, b: str) -> float:
        key = (a, b)
        if key not in self._dist_cache:
            try:
                d = nx.shortest_path_length(self.graph, a, b, weight="weight")
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                d = 50.0
            self._dist_cache[key] = d
        return self._dist_cache[key]

    def _gen_lots(self):
        lam = self.n_lots / max(self.duration, 1.0)   # 포아송 도착률
        t = 0.0
        for i in range(self.n_lots):
            t += self.rng.expovariate(lam)
            src = self.rng.choice(self.stations)
            due = t + self.rng.expovariate(1.0 / DUE_SLACK)
            self.lots.append(Lot(lid=i, src=src, arrival=t, due_time=due,
                                 priority=self.rng.randint(1, 3)))
        # 투입 순서: 정책의 order_priority (EDD는 납기 우선)
        self.lots.sort(key=lambda l: (l.arrival, self.policy.order_priority(l)))

    def _lot_process(self, lot: Lot):
        # 도착까지 대기
        yield self.env.timeout(max(0.0, lot.arrival - self.env.now))
        # 디스패칭 결정: dst 설비 선택 + 예약(미래 부하 반영)
        dst = self.policy.select(lot, self)
        lot.dst = dst
        lot.dispatch_time = self.env.now
        self.reserved[dst] += 1
        # AGV 확보 + 이동
        travel = self._dist(lot.src, dst) / max(CARRIER_SPEED, 0.001)
        with self.agv.request() as req:
            yield req
            yield self.env.timeout(travel)
        lot.travel = travel
        # 설비 큐 대기 + 처리
        q_enter = self.env.now
        with self.station_res[dst].request(priority=self.policy.queue_priority(lot)) as sreq:
            yield sreq
            lot.wait = self.env.now - q_enter
            lot.service_start = self.env.now
            service = self.rng.expovariate(1.0 / SERVICE_MEAN)
            yield self.env.timeout(service)
        lot.done_time = self.env.now
        self.reserved[dst] -= 1
        self.station_done[dst] += 1
        self.completed.append(lot)

    def run(self) -> dict:
        self._gen_lots()
        for lot in self.lots:
            self.env.process(self._lot_process(lot))
        self.env.run()
        return self._summary()

    def _summary(self) -> dict:
        if not self.completed:
            return {k: 0.0 for k in ("throughput", "avg_wait_time", "avg_transfer_time",
                                     "makespan", "load_balance_cv", "tardiness_rate",
                                     "equipment_utilization")}
        waits = [l.wait for l in self.completed]
        transfers = [l.done_time - l.dispatch_time for l in self.completed]  # 이동+큐+처리
        t0 = min(l.arrival for l in self.completed)
        makespan = max(l.done_time for l in self.completed) - t0
        throughput = len(self.completed) / max(makespan, 1.0)
        tardy = sum(1 for l in self.completed if l.done_time > l.due_time)
        # 부하 균형: 설비별 처리수 변동계수(CV) — 낮을수록 균형
        loads = list(self.station_done.values())
        m = statistics.mean(loads) if loads else 0.0
        cv = (statistics.pstdev(loads) / m) if m > 0 else 0.0
        # 설비 가동률: Σ처리시간 / (설비수 × makespan)
        busy = sum(l.done_time - l.service_start for l in self.completed)
        util = min(busy / (len(self.stations) * max(makespan, 1.0)) * 100.0, 100.0)
        return {
            "throughput":            round(throughput, 4),
            "avg_wait_time":         round(statistics.mean(waits), 3),
            "avg_transfer_time":     round(statistics.mean(transfers), 3),
            "makespan":              round(makespan, 3),
            "load_balance_cv":       round(cv, 4),
            "tardiness_rate":        round(tardy / len(self.completed) * 100.0, 2),
            "equipment_utilization": round(util, 2),
            "completed":             len(self.completed),
        }


def load_graph(fixture_path: str) -> nx.DiGraph:
    d = json.loads(Path(fixture_path).read_text())
    g = nx.DiGraph()
    for n in d["nodes"]:
        g.add_node(n["id"], unit_type=n.get("unit_type"), label=n.get("label"))
    for e in d["edges"]:
        g.add_edge(e["source"], e["target"], weight=e.get("weight", 1.0))
    return g
