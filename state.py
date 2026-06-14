"""
@className   : state
@description : Tuning Agent LangGraph에서 공유하는 State 타입 정의 모듈입니다.

@modification : 2026.05.25(Kyungeun Shin) 최초생성

@author Kyungeun Shin
@Date 2026.05.25
@version 1.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.05.25      Kyungeun Shin        TuningState 및 SchemaMeta 타입 정의

2026.06.08      최지호              tuning_points 키 통일 + auto-tune 폐기 (D3 갱신)

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

from typing import Any, Literal, Optional, TypedDict

# [최지호] 2026-06-12 TuningRole/role 삭제 — D1으로 role 기반 max_try 분기 제거 후 미사용. 역할 분기는 user_role(DBA/DEV)이 담당(tuning_ddl).

TuningPoint = Literal[
    "SQL 재작성 (기존 인덱스 활용)",
    "힌트 삽입",
    "서브쿼리 재작성",
    "파티션 프루닝",
]


class SchemaMeta(TypedDict, total=False):
    """Analyzer가 수집한 DB schema_meta 구조입니다."""

    schema_name: str  # 접속한 DB 스키마명입니다.
    # [2026.06.09 multi-schema 정식 지원] per-table owner 매핑.
    # cross-schema 인덱스 DDL 의 owner prefix 를 테이블별로 정확히 박기 위해
    # oracle_adapter 가 채워 tuning_ddl 이 읽습니다.
    table_owners: dict[str, str]
    tables: list[dict[str, Any]]  # 스키마 내 테이블 메타데이터 목록입니다.
    columns: list[dict[str, Any]]  # 테이블별 컬럼 메타데이터 목록입니다.
    indexes: list[dict[str, Any]]  # 테이블별 인덱스 메타데이터 목록입니다.
    partitions: list[dict[str, Any]]  # 파티션 테이블의 파티션 메타데이터 목록입니다.
    constraints: list[dict[str, Any]]  # DB 제약조건 메타데이터 목록입니다.
    primary_keys: list[dict[str, Any]]  # 기본키 제약조건 목록입니다.
    foreign_keys: list[dict[str, Any]]  # 외래키 제약조건 목록입니다.
    unique_constraints: list[dict[str, Any]]  # 유니크 제약조건 목록입니다.
    bind_variables: list[dict[str, Any]]  # SQL 실행 시 사용된 바인드 변수 정보입니다.
    optimizer_env: dict[str, Any]  # Oracle Optimizer 환경 설정 정보입니다.


class TuningState(TypedDict, total=False):
    """Agent 워크플로우에서 공유되는 상태입니다."""

    # 1. 외부 입력값
    session_id: str  # 하나의 튜닝 요청을 식별하는 세션 ID입니다.
    agent_id: int  # 대상 DBMS를 식별하는 Agent ID입니다. 현재 Oracle은 1로 사용합니다.
    sql_query: str  # 사용자가 입력한 원본 SQL입니다.
    oracle: dict[str, Any]  # Oracle 접속 정보입니다.
    tuning_points: list[
        TuningPoint
    ]  # 허용된 튜닝 포인트 목록입니다. user_role 이 "DBA"일 때만 전달됩니다. "DEV"는 미전달되며 전체 튜닝포인트가 기본값으로 사용됩니다.
    tuning_objective: list[
        dict[str, Any]
    ]  # 튜닝 목표 지표 목록입니다. 각 항목: {"metric": str, "priority": int, "max_value": int|float|None, "unit": str}. max_value는 허용 최대 절댓값이며 None이면 절댓값 임계값 검사를 스킵합니다.

    # 1-1. 재시도 제어 (max_try 는 BE /tuning/start 외부 입력 — init_node 자동설정 제거됨)
    max_try: int  # Planner-Evaluator 피드백 재시도 최대 횟수입니다. 초기 1회 실행 후 evaluator 가 피드백을 발사하면 retry_count 가 +1 되고, retry_count >= max_try 시 라운드 종료(graph.py route_after_evaluator). 즉 총 planner 호출 = max_try + 1. [최지호 2026-06-12] BE /tuning/start 가 항상 전송(init_node 제거됨).

    # 2. 외부 입력값 - Analyzer Agent 결과 (Analyzer Agent → Tuning Agent 공유)
    schema_meta: SchemaMeta  # Analyzer가 수집한 전체 DB 메타데이터입니다.
    baseline_result: dict[
        str, Any
    ]  # 원본 SQL 실행계획, trace, 성능 지표 등 기준 성능 분석 결과입니다.
    bottleneck_type: (
        str  # Analyzer가 판단한 원본 병목 유형입니다. (예: "Full Table Scan")
    )
    normalized_bottleneck_type: str  # BOTTLENECK_TUNING_MAP 키로 정규화된 병목 유형입니다. (예: "FULL_TABLE_SCAN")

    # 3. Planner 결과 (Planner → Runner 공유, Validator 통과된 SQL만 담깁니다)
    candidate_sqls: list[
        dict[str, Any]
    ]  # Planner가 생성·검증한 튜닝 SQL 후보 목록입니다.

    # 4. Runner 결과 (Runner → Evaluator 공유)
    runner_results: list[
        dict[str, Any]
    ]  # Runner가 실행한 후보 SQL별 성능 측정 결과입니다.

    # 5. Evaluator → Planner 재시도 제어
    eval_feedback: Optional[
        str
    ]  # Evaluator가 Planner에 전달하는 개선 피드백입니다. None이면 루프 종료입니다.
    retry_count: int  # Planner-Evaluator 재시도 횟수입니다.

    # 6. Supervisor에게 전달하는 출력값
    planner_warnings: list[
        str
    ]  # 튜닝 한계 등 Planner 과정 중 발생한 참고 경고 메시지입니다.
    final_candidates: list[
        dict[str, Any]
    ]  # 최종적으로 사용자에게 전달할 튜닝 후보 목록입니다.
    error_log: Optional[str]  # 전체 워크플로우에서 발생한 에러 메시지입니다.
