"""
H-CACTUS 멀티 에이전트 QMIX 추론기 (1단계)

CACTUS의 단일 추론(qmix_agent.predict_single)을 N명 동시 추론으로 일반화한다.
핵심 차이:
  - predict_single은 타 에이전트 위치 마스크를 0으로 비워둔다(협력 불가).
  - 본 모듈은 GraphMAPFEnv를 rollout 환경으로 직접 사용하여, env가
    타 에이전트 위치 마스크(_get_obs)와 충돌 처리(vertex 양보 / edge swap 정지)를
    모두 담당한다. → 여기서 다중 에이전트 협력이 발현된다.

체크포인트: 기존 cactus_qmix.pt의 per-agent Q-net(qmix_agent.q_net)을 그대로 재사용
            (per-agent 네트워크라 N명이 동일 가중치를 공유 가능 — 재학습 불필요).

출력: dict[agent_id -> [(unit_id, timestep)]]  (CBS detect_conflicts / repair 호환 timed 포맷)
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

import networkx as nx

from engine.cactus.multi_agent_env import GraphMAPFEnv, MAX_NEIGHBORS

logger = logging.getLogger(__name__)


def multi_agent_qmix_rollout(
    graph: nx.DiGraph,
    agent_tasks: List[Tuple[str, str]],
    q_net,
    n_actions: int = MAX_NEIGHBORS,
    max_steps: Optional[int] = None,
) -> Tuple[Dict[str, List[Tuple[str, int]]], Dict[str, bool]]:
    """
    학습된 per-agent Q-net으로 다중 에이전트를 동시 rollout.

    Args:
        graph:        NetworkX DiGraph
        agent_tasks:  [(src_uuid, dst_uuid), ...] — 에이전트 i 는 "amr_{i}" 로 매핑됨
        q_net:        AgentQNet (qmix_agent.q_net). None이면 호출자가 폴백 처리.
        n_actions:    행동 차원 (이웃 인덱스 수)
        max_steps:    최대 스텝 (기본 3 * 노드 수)

    Returns:
        (paths, reached)
        - paths:   amr_id -> [(unit_id, timestep)]  (시작~종료, 완료 후엔 목적지 점유 유지)
        - reached: amr_id -> 목적지 도달 여부
    """
    import torch

    if not agent_tasks:
        return {}, {}

    n_nodes = len(graph.nodes())
    if max_steps is None:
        max_steps = 3 * n_nodes

    env = GraphMAPFEnv(graph, agent_tasks, max_steps=max_steps)
    obs, _ = env.reset()
    all_agents = list(env.possible_agents)

    # 시작 위치를 t=0으로 기록
    paths: Dict[str, List[Tuple[str, int]]] = {
        a: [(env._positions[a], 0)] for a in all_agents
    }
    reached: Dict[str, bool] = {a: False for a in all_agents}

    t = 0
    while env.agents and t < max_steps:
        t += 1
        actions: Dict[str, int] = {}
        for a in list(env.agents):
            cur = env._positions[a]
            neighbors = list(graph.successors(cur))
            if not neighbors:
                actions[a] = 0  # 막다른 노드 → 제자리(무효 액션 처리됨)
                continue
            o = torch.tensor(obs[a], dtype=torch.float32).unsqueeze(0)
            with torch.no_grad():
                q = q_net(o).squeeze(0)
            n_valid = min(len(neighbors), n_actions)
            actions[a] = int(q[:n_valid].argmax().item())

        obs, _rewards, _terms, _truncs, _infos = env.step(actions)

        # 모든 에이전트 위치 기록 (완료된 에이전트는 목적지에서 정지 상태로 점유 유지)
        for a in all_agents:
            pos = env._positions[a]
            paths[a].append((pos, t))
            if pos == env._goals[a]:
                reached[a] = True

    # 미도달 에이전트 로깅 (폴백 진단 — 난관 #5)
    n_reached = sum(reached.values())
    if n_reached < len(all_agents):
        logger.info(
            f"[H-CACTUS rollout] 도달 {n_reached}/{len(all_agents)} "
            f"(미도달 {len(all_agents) - n_reached}명 — 호출자가 A* 폴백 처리)"
        )

    return paths, reached


def trim_timed_path(path: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """
    완료 후 목적지에서 정지하며 생긴 꼬리 중복을 제거.
    (마지막으로 위치가 바뀐 시점 이후의 동일 위치 반복을 1개만 남김)
    detect_conflicts는 목적지 점유 충돌을 보려면 꼬리가 필요할 수 있으나,
    SOC 비용/경로 길이 계산용으로는 trim된 버전을 쓴다.
    """
    if len(path) <= 1:
        return path
    # 뒤에서부터 동일 unit_id 연속 구간 축약
    trimmed = [path[0]]
    for uid, t in path[1:]:
        if uid != trimmed[-1][0]:
            trimmed.append((uid, t))
    return trimmed
