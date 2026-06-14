"""
@className   : bottleneck_classifier
@description : agent_id별 plan_rows → normalized_bottleneck_type 분류 모듈입니다.
               analyzer.py(수정 금지)가 반환한 plan_rows를 재분류해
               BOTTLENECK_TUNING_MAP 키와 1:1 대응되는 정규화 값을 생성합니다.

@modification : 2026.06.01(Kyungeun Shin) 최초생성

@author Kyungeun Shin
@Date 2026.06.01
@version 1.0

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.06.01      Kyungeun Shin        최초 생성 (Oracle agent_id=1 전용 패턴 포함)

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

from typing import Any

# (operation 포함 패턴, normalized_bottleneck_type) 순서 중요: 더 구체적인 패턴이 앞에 위치합니다.
_ORACLE_OPERATION_PATTERNS: list[tuple[str, str]] = [
    # 파티션 스캔 — TABLE ACCESS FULL보다 먼저 체크합니다.
    ("PARTITION RANGE ALL", "PARTITION_FULL_SCAN"),
    ("PARTITION RANGE FULL", "PARTITION_FULL_SCAN"),
    ("PARTITION HASH ALL", "PARTITION_FULL_SCAN"),
    ("PARTITION HASH FULL", "PARTITION_FULL_SCAN"),
    # 풀 테이블 스캔
    ("TABLE ACCESS FULL", "FULL_TABLE_SCAN"),
    # 인덱스 비효율
    ("INDEX FULL SCAN", "INDEX_INEFFICIENCY"),
    ("INDEX SKIP SCAN", "INDEX_INEFFICIENCY"),
    # 조인 순서·전략 문제 — CARTESIAN이 더 구체적이므로 앞에 위치합니다.
    ("MERGE JOIN CARTESIAN", "BAD_JOIN_ORDER"),
    ("HASH JOIN", "BAD_JOIN_ORDER"),
    ("NESTED LOOPS", "BAD_JOIN_ORDER"),
    ("MERGE JOIN", "BAD_JOIN_ORDER"),
    # 정렬 비용
    ("SORT", "SORT_OPERATION"),
    # 서브쿼리·뷰 비효율
    ("FILTER", "EXPENSIVE_SUBQUERY"),
    ("VIEW", "EXPENSIVE_SUBQUERY"),
]

# agent_id → 패턴 목록 레지스트리입니다. 신규 DBMS 지원 시 여기에만 추가합니다.
_PATTERN_REGISTRY: dict[int, list[tuple[str, str]]] = {
    1: _ORACLE_OPERATION_PATTERNS,  # Oracle
}


def classify_bottleneck_from_plan_rows(
    plan_rows: list[dict[str, Any]],
    agent_id: int,
) -> str:
    """plan_rows에서 최고 cost 노드를 찾아 agent_id별 패턴으로 분류합니다.

    반환값은 BOTTLENECK_TUNING_MAP의 키와 1:1 대응됩니다.
    등록되지 않은 agent_id이거나 매칭 패턴이 없으면 "UNKNOWN_BOTTLENECK"을 반환합니다.
    """
    patterns = _PATTERN_REGISTRY.get(agent_id)
    if not patterns or not plan_rows:
        return "UNKNOWN_BOTTLENECK"

    bottleneck_row = _find_highest_cost_row(plan_rows, patterns)
    operation = (bottleneck_row.get("operation") or "").upper()
    return _match_pattern(operation, patterns)


def _find_highest_cost_row(
    plan_rows: list[dict[str, Any]],
    patterns: list[tuple[str, str]],
) -> dict[str, Any]:
    """최고 cost row 중 패턴 매칭 가능한 operation을 우선 반환합니다.

    UNION-ALL 루트 노드처럼 최고 cost이지만 패턴이 없는 경우,
    전체 plan_rows를 cost 내림차순으로 재탐색해 첫 번째 매칭 row를 반환합니다.
    """
    max_cost = max((row.get("cost") or 0) for row in plan_rows)
    max_cost_rows = [r for r in plan_rows if (r.get("cost") or 0) == max_cost]

    for row in max_cost_rows:
        operation = (row.get("operation") or "").upper()
        if _match_pattern(operation, patterns) != "UNKNOWN_BOTTLENECK":
            return row

    # 최고 cost 노드 중 패턴 매칭 없음 (UNION-ALL 등) → 전체 재탐색
    for row in sorted(plan_rows, key=lambda r: r.get("cost") or 0, reverse=True):
        operation = (row.get("operation") or "").upper()
        if _match_pattern(operation, patterns) != "UNKNOWN_BOTTLENECK":
            return row

    return max_cost_rows[0]


def _match_pattern(operation: str, patterns: list[tuple[str, str]]) -> str:
    """패턴 목록을 순서대로 순회해 첫 번째 매칭 normalized_bottleneck_type을 반환합니다."""
    for pattern, bottleneck_type in patterns:
        if pattern in operation:
            return bottleneck_type
    return "UNKNOWN_BOTTLENECK"
