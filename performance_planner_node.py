"""
@className   : performance_planner_node
@description : LangGraph Planner 노드의 진입점 래퍼입니다.
               PlannerAgent.plan()을 호출하고 결과를 그대로 반환합니다.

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

from .planner import PlannerAgent
from .state import TuningState


async def planner_node(state: TuningState) -> dict[str, Any]:
    """LangGraph Planner 노드 진입점입니다.

    PlannerAgent.plan()을 호출하고 결과를 그대로 반환합니다.
    성공 시 candidate_sqls(Validator 통과 SQL)와 planner_warnings를 반환하고,
    실패 시 candidate_sqls=[]와 error_log를 반환합니다.
    """
    try:
        planner = PlannerAgent()
        return await planner.plan(state)
    except Exception as exc:
        return {
            "candidate_sqls": [],
            "error_log": f"planner_node failed: {type(exc).__name__}: {exc}",
        }
