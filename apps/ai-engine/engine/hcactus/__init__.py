"""
H-CACTUS: 하이브리드 다중 에이전트 경로 계획 (학회 트랙)

온라인 패러다임 한계 극복을 위한 3계층 결합 알고리즘:
  Stage 1 (상위) — CBS-TS의 MILP 작업배분: AMR별 작업/시작시간 최적화
  Stage 2 (중위) — CACTUS QMIX 분산정책: 협력 경로 생성 (멀티 rollout)
  Stage 3 (하위) — CBS Conflict Repair: 잔존 충돌을 MLA*로 회피 재계획

CBS-TS의 solve_multi_agent()와 동일한 반환 시그니처를 유지하여
시뮬레이션/평가 파이프라인이 그대로 사용할 수 있게 한다.
"""
from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Tuple

import networkx as nx

from engine.cbs_ts.milp_task_order import Task, TaskAssignment, solve_task_assignment
from engine.cbs_ts.mla_star import mla_star_with_time
from engine.cbs_ts.cbs_high_level import (
    Constraint,
    detect_conflicts,
    _build_mla_constraints,
)
from engine.cbs_ts.search_forest import SearchForest
from engine.hcactus.qmix_multi_infer import multi_agent_qmix_rollout

logger = logging.getLogger(__name__)

__all__ = ["solve_hcactus"]

# Stage 3 repair 안전 상한
MAX_REPAIR_ITERS = 100


def solve_hcactus(
    graph: nx.DiGraph,
    tasks: List[Task],
    available_amrs: Dict[str, str],                       # amr_id → amr_type
    travel_time_matrix: Optional[Dict[Tuple[str, str], float]] = None,
    compatibility_map: Optional[Dict[str, List[str]]] = None,
    cbs_time_limit: float = 30.0,
) -> Tuple[SearchForest, List[TaskAssignment]]:
    """
    H-CACTUS 다중 에이전트 경로 계획.

    Returns:
        (SearchForest, list[TaskAssignment])  — solve_multi_agent()와 동일 시그니처
        - SearchForest.merge_solutions() → {agent_key: path_unit_ids}
        - TaskAssignment 목록 (MILP 할당 결과)
    """
    travel_matrix = travel_time_matrix or {}

    # ── Stage 1: MILP 작업 배분 ─────────────────────────────────────
    assignments: List[TaskAssignment] = solve_task_assignment(
        tasks, available_amrs, travel_matrix
    )
    logger.info(f"[H-CACTUS] Stage1 MILP 할당: {len(assignments)}개 작업")

    task_map = {t.task_id: t for t in tasks}
    agent_keys: List[str] = []
    agent_tasks: List[Tuple[str, str]] = []
    amr_type_map: Dict[str, str] = {}
    for asgn in assignments:
        task = task_map.get(asgn.task_id)
        if task is None:
            continue
        key = f"{asgn.amr_id}_task{asgn.task_id}"
        agent_keys.append(key)
        agent_tasks.append((task.source_unit_id, task.dest_unit_id))
        amr_type_map[key] = available_amrs.get(asgn.amr_id, "TYPE_A")

    if not agent_keys:
        return SearchForest(), assignments

    task_by_key = {agent_keys[i]: agent_tasks[i] for i in range(len(agent_keys))}

    # ── Stage 2: CACTUS QMIX 멀티 rollout ───────────────────────────
    from engine.cactus.qmix_agent import qmix_agent

    raw_paths: Dict[str, List[Tuple[str, int]]] = {}
    reached: Dict[str, bool] = {}
    if qmix_agent.is_loaded and qmix_agent.q_net is not None:
        raw_paths, reached = multi_agent_qmix_rollout(
            graph, agent_tasks, qmix_agent.q_net
        )
    else:
        logger.warning("[H-CACTUS] QMIX 미로드 — 전 에이전트 MLA* 폴백")

    # amr_{i} → agent_key 매핑, timed 솔루션 구성 (미도달은 MLA* 폴백)
    solution_timed: Dict[str, List[Tuple[str, int]]] = {}
    n_fallback = 0
    for i, key in enumerate(agent_keys):
        amr_i = f"amr_{i}"
        src, dst = agent_tasks[i]
        if reached.get(amr_i) and amr_i in raw_paths:
            solution_timed[key] = raw_paths[amr_i]
        else:
            n_fallback += 1
            solution_timed[key] = _mla_fallback(
                graph, src, dst, amr_type_map[key], compatibility_map
            )
    logger.info(
        f"[H-CACTUS] Stage2 QMIX 경로: {len(agent_keys) - n_fallback}개 협력 / "
        f"{n_fallback}개 MLA* 폴백"
    )

    # ── Stage 3: CBS Conflict Repair ────────────────────────────────
    solution_timed, n_repaired = _cbs_repair(
        graph, solution_timed, task_by_key, amr_type_map,
        compatibility_map, cbs_time_limit,
    )
    logger.info(f"[H-CACTUS] Stage3 충돌 수리: {n_repaired}회 재계획")

    # ── SearchForest 병합 (timed → unit_id 리스트) ──────────────────
    forest = SearchForest()
    for key in agent_keys:
        forest.add_agent(key)
    cbs_solution = {
        key: [uid for uid, _ in path] for key, path in solution_timed.items()
    }
    forest.update_from_cbs_solution(cbs_solution)

    return forest, assignments


def _mla_fallback(
    graph: nx.DiGraph,
    src: str,
    dst: str,
    amr_type: str,
    compatibility_map: Optional[Dict[str, List[str]]],
) -> List[Tuple[str, int]]:
    """미도달 에이전트를 시간확장 MLA*로 보충. 경로 없으면 출발지 정지."""
    try:
        return mla_star_with_time(
            graph, src, dst,
            amr_type=amr_type,
            compatibility_map=compatibility_map,
            constraints=[],
        )
    except ValueError:
        logger.warning(f"[H-CACTUS] MLA* 폴백 경로 없음: {src} → {dst}")
        return [(src, 0)]


def _cbs_repair(
    graph: nx.DiGraph,
    solution: Dict[str, List[Tuple[str, int]]],
    task_by_key: Dict[str, Tuple[str, str]],
    amr_type_map: Dict[str, str],
    compatibility_map: Optional[Dict[str, List[str]]],
    time_limit: float,
) -> Tuple[Dict[str, List[Tuple[str, int]]], int]:
    """
    QMIX 경로의 잔존 충돌을 CBS 제약 + MLA* 재계획으로 해소.

    완전 CBS(양쪽 분기 탐색) 대신, 충돌의 첫 에이전트에 제약을 누적하고
    재계획하는 greedy repair (휴리스틱 — 속도 우선, 최적성 비보장).
    """
    constraints: List[Constraint] = []
    start = time.time()
    n_repaired = 0

    for _ in range(MAX_REPAIR_ITERS):
        if time.time() - start > time_limit:
            logger.warning("[H-CACTUS] repair 시간 초과 — 충돌 잔존 가능")
            break

        conflict = detect_conflicts(solution)
        if conflict is None:
            break  # 충돌 없음 → 완료

        a1, _a2, t, ctype, info = conflict
        agent = a1  # greedy: 첫 에이전트만 회피

        if ctype == "vertex":
            constraints.append(Constraint(agent_id=agent, node_id=info, time_step=t))
        else:  # edge
            parts = info.split("→")
            if len(parts) == 2:
                constraints.append(Constraint(
                    agent_id=agent, from_node=parts[0], to_node=parts[1],
                    time_step=t + 1,
                ))
            else:
                break  # 파싱 실패 → 중단

        src, dst = task_by_key[agent]
        mla_cons = _build_mla_constraints(constraints, agent)
        try:
            solution[agent] = mla_star_with_time(
                graph, src, dst,
                amr_type=amr_type_map.get(agent, "TYPE_A"),
                compatibility_map=compatibility_map,
                constraints=mla_cons,
            )
            n_repaired += 1
        except ValueError:
            logger.warning(f"[H-CACTUS] repair 회피 경로 없음: {agent} → 중단")
            break

    return solution, n_repaired
