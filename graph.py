"""
@className   : graph
@description : tuning_performance 서브에이전트의 LangGraph 3노드 서브그래프를 정의합니다.
               Supervisor 그래프의 leaf 노드에서 compiled graph 로 호출됩니다.

@modification : 2026.05.25(Kyungeun Shin) 최초생성

@author Kyungeun Shin
@Date 2026.05.25
@version 1.1
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.05.25      Kyungeun Shin        최초 생성
2026.06.07      최지호              Supervisor leaf 용 planner-runner-evaluator 그래프 정리
2026.06.08      최지호              evaluator → planner retry 루프 복구 (max_try 반영)

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agents.state import TuningState
from agents.tuning_performance.evaluator import EvaluatorAgent
from agents.tuning_performance.planner import PlannerAgent
from agents.tuning_performance.runner import run_node


# [최지호] 2026-06-12 D1: init_node 제거 — max_try 는 BE /tuning/start 가 항상 전송(TuningServiceImplement.java:275)하므로
# 기본값 채움 분기는 프로덕션에서 죽은 코드. START → planner 직접 배선.
# [최지호] 2026-06-14 머지: origin/main(#50)이 _MAX_TRY_BY_ROLE/_resolve_max_try/init_node 를 재도입했으나
# 그래프 미배선(add_edge(START,"planner")) + 호출처 0건이라 여전히 死코드 → D1 삭제 유지.
async def planner_node(state: TuningState) -> dict[str, Any]:
    """성능 튜닝 후보 SQL을 생성합니다."""
    return await PlannerAgent().plan(state)


async def runner_node(state: TuningState) -> dict[str, Any]:
    """Planner 후보 SQL을 실행하고 측정 결과를 생성합니다."""
    return await run_node(state)


async def evaluator_node(state: TuningState) -> dict[str, Any]:
    """측정 결과를 평가해 최종 후보 또는 재시도 피드백을 생성합니다."""
    return await EvaluatorAgent().evaluate(state)


def route_after_evaluator(state: TuningState) -> Literal["planner", "end"]:
    """evaluator 산출물로 planner 재시도 또는 종료를 결정합니다.

    - retry_count >= max_try → end (라운드 소진).
    - eval_feedback 있음 → planner (목표 미달 또는 SQL 실행 에러 후 재시도).
    - error_log 있고 eval_feedback 없음 → end (retry 불가 상태의 실측 실패).
    - 그 외 → end (목표 달성).
    """
    retry_count = state.get("retry_count", 0)
    max_try = state.get("max_try")
    if max_try is not None and retry_count >= max_try:
        return "end"
    if state.get("eval_feedback"):
        return "planner"
    if state.get("error_log"):
        return "end"
    return "end"


def build_tuning_performance_graph() -> CompiledStateGraph:
    """tuning_performance 3노드 subgraph 를 빌드해 compiled 객체를 반환합니다."""
    graph = StateGraph(TuningState)
    graph.add_node("planner", planner_node)
    graph.add_node("runner", runner_node)
    graph.add_node("evaluator", evaluator_node)

    graph.add_edge(START, "planner")
    graph.add_edge("planner", "runner")
    graph.add_edge("runner", "evaluator")
    graph.add_conditional_edges(
        "evaluator",
        route_after_evaluator,
        {"planner": "planner", "end": END},
    )

    return graph.compile()


tuning_performance_graph = build_tuning_performance_graph()

# 기존 테스트/문서의 import 경로를 깨지 않기 위한 호환 alias 입니다.
tuning_graph = tuning_performance_graph
