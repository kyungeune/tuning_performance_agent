"""
@className   : performance_runner_node
@description : LangGraph Runner 노드의 진입점 래퍼입니다.
               agents/runner.py의 run_node를 호출하고 예외를 error_log로 변환합니다.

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

from .runner import run_node
from .state import TuningState


async def runner_node(state: TuningState) -> dict[str, Any]:
    """LangGraph Runner 노드 진입점입니다.

    run_node를 호출하고 예외를 catch해 error_log로 기록합니다.
    예외 발생 시 runner_results를 빈 리스트로 반환해 Evaluator가
    빈 결과 경로(retry 또는 FAIL)를 처리할 수 있게 합니다.
    """
    try:
        return await run_node(state)
    except Exception as exc:
        existing = state.get("error_log") or ""
        new_error = f"run_node failed: {type(exc).__name__}: {exc}"
        return {
            "candidate_results": [],
            "error_log": f"{existing}\n{new_error}".strip() if existing else new_error,
        }
