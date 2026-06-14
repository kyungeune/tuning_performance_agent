"""
@className   : performance_evaluator_node
@description : LangGraph Evaluator 노드의 진입점 래퍼입니다.
               EvaluatorAgent.evaluate()를 호출하고 결과를 그대로 반환합니다.

@modification : 2026.05.25(Kyungeun Shin) 최초생성

@author Kyungeun Shin
@Date 2026.05.25
@version 1.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.05.25      Kyungeun Shin        최초 생성

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

from typing import Any

from .evaluator import EvaluatorAgent
from .state import TuningState


async def evaluator_node(state: TuningState) -> dict[str, Any]:
    """LangGraph Evaluator 노드 진입점입니다.

    EvaluatorAgent.evaluate()를 호출하고 결과를 그대로 반환합니다.
    - eval_feedback 있음 → graph.py의 route_after_evaluator가 planner로 재라우팅
    - eval_feedback 없음 → final_candidates 확정 후 end로 종료
    """
    try:
        return await EvaluatorAgent().evaluate(state)
    except Exception as exc:
        return {
            "final_candidates": [],
            "eval_feedback": None,
            "error_log": f"EvaluatorAgent failed: {type(exc).__name__}: {exc}",
        }
