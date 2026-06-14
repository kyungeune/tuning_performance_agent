"""
@className   : runner
@description : 후보 SQL을 실행하고 candidate_results(raw after 지표)를
               반환하는 Run Agent입니다. 책임 분리: before/improvement_rate
               계산은 Evaluator가 담당합니다.

@modification : 2026.04.30(최지호) 최초생성

@author 최지호
@Date 2026.04.30
@version 2.1
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.04.30      최지호              최초 생성 (RunnerAgent 클래스)
2026.05.05      최지호              함수형 run_node로 재작성. QueryRunner 폐기.
                                    AdapterFactory + OracleAdapter 직접 사용.
2026.05.05      최지호              MVP1: DDL/DML 차단 정책 적용.
                                    DDL/DML 격리 로직은 _measure_with_ddl_dml_isolation
                                    으로 함수만 보존하고 MVP1에서는 호출하지 않습니다.
2026.05.25      신경은              DML (INSERT/UPDATE/DELETE/MERGE)은
                                    SAVEPOINT + ROLLBACK으로 허용

2026.06.08      최지호              tuning_points 키 통일 + auto-tune 폐기 (D3 갱신)

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import text

from config.llm import PERFORMANCE_RUNNER_HELPER
from db.adapter_factory import AdapterFactory
from db.base_adapter import DBAdapter
from db.oracle.connection import create_db_engine
from db.oracle.connection import get_session
from observability import get_logger
from .runner_prompt import TEARDOWN_PROMPT_TEMPLATE
from .state import TuningState

_log = get_logger("tuning_performance.runner")

# Oracle DDL 키워드 목록입니다.
# DDL은 Oracle 암묵적 COMMIT으로 SAVEPOINT 보호 불가 → 실행을 차단합니다.
_DDL_KEYWORDS: tuple[str, ...] = (
    "CREATE",
    "ALTER",
    "DROP",
    "TRUNCATE",
    "RENAME",
    "COMMENT",
)

# DML 키워드 목록입니다.
# DML은 SAVEPOINT + ROLLBACK으로 실행·측정 후 원복합니다.
_DML_KEYWORDS: tuple[str, ...] = ("INSERT", "UPDATE", "DELETE", "MERGE")

# DML 격리 측정 시 사용할 SAVEPOINT 이름입니다.
_DML_SAVEPOINT_NAME = "sp_runner"


"""Planner가 생성한 후보 SQL들을 실제 DB에서 실행하고, Evaluator 입력용 결과를 생성합니다."""


async def run_node(state: TuningState) -> dict[str, Any]:
    """후보 SQL 목록을 실행하고 candidate_results state slice를 반환합니다.

    실행 정책:
      - DDL(CREATE/ALTER/DROP/TRUNCATE/RENAME/COMMENT): Oracle DDL은 암묵적
        COMMIT을 유발해 SAVEPOINT로 보호할 수 없으므로 skip하고 error_log에 기록합니다.
      - DML(INSERT/UPDATE/DELETE/MERGE): SAVEPOINT 설정 후 실행·측정하고
        항상 ROLLBACK합니다. candidate_results에 포함됩니다.
      - SELECT/WITH 등 read-only 쿼리: 직접 실행합니다.

    반환 slice:
      - candidate_results: 측정 성공 후보의 after 지표 목록
        (state.py 의 TuningState TypedDict 채널과 일치 — 키 명을 candidate_results
        로 두지 않으면 LangGraph state 채널 정의 누락으로 evaluator 가 빈 list 를
        받는다.)
        (Evaluator가 before/improvement_rate를 채우는 책임 분리 패턴).
      - error_log: 차단/측정 실패 메시지 누적(있는 경우만).

    State 키는 mutate하지 않고 새 slice dict를 반환합니다.
    """
    session_id = state.get("session_id")
    incoming_candidates = state.get("candidate_sqls") or []
    _log.info(
        "trace.runner.enter",
        session_id=session_id,
        candidate_sqls_in=len(incoming_candidates),
        retry_count=state.get("retry_count"),
        max_try=state.get("max_try"),
    )

    adapter = AdapterFactory.create(state["agent_id"])
    engine = create_db_engine(state["agent_id"], state["oracle"])

    runner_results: list[dict[str, Any]] = []
    new_errors: list[str] = []

    with get_session(engine) as session:
        for candidate in incoming_candidates:
            plan_id = candidate.get("plan_id", "unknown")
            tuned_sql = candidate.get("tuned_sql", "")

            # DDL 포함 후보는 SAVEPOINT 보호가 불가능하므로 실행을 차단합니다.
            if _detect_ddl(tuned_sql):
                new_errors.append(
                    f"candidate {plan_id}: DDL detected and skipped because Oracle DDL cannot be protected by SAVEPOINT rollback. "
                    f"SQL prefix: {tuned_sql[:80]}"
                )
                continue

            try:
                # DML이면 SAVEPOINT 격리 측정, 그 외(SELECT/WITH)는 직접 실행합니다.
                if _detect_dml(tuned_sql):
                    metrics = _execute_dml_with_savepoint_metrics(
                        session, adapter, tuned_sql
                    )
                    explain_plan = {}
                else:
                    metrics = adapter.execute_with_metrics(session, tuned_sql)
                    # 실행계획 수집: baseline explain_plan과 비교해 실제 플랜 변경 여부를 판단합니다.
                    explain_plan = adapter.explain(session, tuned_sql)

                runner_results.append(
                    {
                        "plan_id": plan_id,
                        "strategy": candidate.get("strategy", ""),
                        "reason": candidate.get("reason", ""),
                        "tuning_points": candidate.get("tuning_points", ""),
                        "risk_level": candidate.get("risk_level", ""),
                        "tuned_sql": tuned_sql,
                        "timed_out": False,
                        # after + unit만 채우고 before/improvement_rate는 Evaluator 담당
                        "metrics": _format_metrics_after_only(metrics),
                        # baseline explain_plan과 비교용 — Evaluator가 실행계획 변경 여부 판단
                        "explain_plan": explain_plan,
                    }
                )
            except Exception as error:
                # 실행 중 예외는 error_log에 누적하고 다음 후보로 진행합니다.
                new_errors.append(
                    f"run_node candidate {plan_id}: {type(error).__name__}: {error}"
                )
                continue

    result_slice: dict[str, Any] = {"candidate_results": runner_results}
    if new_errors:
        existing = state.get("error_log") or ""
        added = "\n".join(new_errors)
        result_slice["error_log"] = (
            f"{existing}\n{added}".strip() if existing else added
        )
    _log.info(
        "trace.runner.exit",
        session_id=session_id,
        runner_results_out=len(runner_results),
        new_errors_count=len(new_errors),
        first_error_preview=(new_errors[0][:200] if new_errors else None),
    )
    return result_slice


def _execute_dml_with_savepoint_metrics(
    session: Any,
    adapter: DBAdapter,
    sql: str,
) -> dict[str, Any]:
    """DML을 SAVEPOINT 안에서 실행·측정하고 항상 ROLLBACK합니다.

    흐름:
      1) 고유 marker 주석을 SQL에 삽입합니다 (v$sql 조회용 식별자).
      2) SAVEPOINT를 설정합니다.
      3) STATISTICS_LEVEL=ALL 활성화 후 SQL 실행.
      4) marker로 sql_id를 조회하고 성능 지표를 수집합니다.
      5) finally에서 SAVEPOINT까지 ROLLBACK합니다 (성공/실패 무관).
    """
    marker = uuid4().hex[:16]
    hinted_sql = f"/* AI_DBA_MARKER={marker} */ {sql.lstrip()}"

    # OracleAdapter의 내부 헬퍼 메서드가 있어야 DML 격리 측정이 가능합니다.
    if not hasattr(adapter, "_lookup_sql_id_by_marker") or not hasattr(
        adapter, "_fetch_sql_metrics"
    ):
        raise RuntimeError(
            "DML SAVEPOINT measurement requires OracleAdapter metric helpers."
        )

    # 변경사항을 이 SAVEPOINT까지 되돌릴 수 있도록 설정합니다.
    session.execute(text(f"SAVEPOINT {_DML_SAVEPOINT_NAME}"))
    try:
        session.execute(text("ALTER SESSION SET STATISTICS_LEVEL = ALL"))
        session.execute(text(hinted_sql))

        sql_id = adapter._lookup_sql_id_by_marker(session, marker)  # noqa: SLF001
        sql_metrics = adapter._fetch_sql_metrics(session, sql_id)  # noqa: SLF001

        return {
            "elapsed_time": sql_metrics.get("elapsed_time"),
            "cpu_time": sql_metrics.get("cpu_time"),
            "logical_reads": sql_metrics.get("logical_reads"),
            "physical_reads": sql_metrics.get("physical_reads"),
            "sql_id": sql_id,
        }
    finally:
        # 성공/실패 무관하게 DML 변경사항을 항상 되돌립니다.
        session.execute(text(f"ROLLBACK TO SAVEPOINT {_DML_SAVEPOINT_NAME}"))


# -----------------------------------------------------------------------------
# [후속 PR에서 활성화 예정] DDL/DML 격리 측정 로직
# -----------------------------------------------------------------------------
# 본 섹션의 함수/상수는 MVP1에서 run_node가 호출하지 않습니다.
# DDL/DML 차단 해제 시점에 _measure_with_ddl_dml_isolation을 run_node 본체에서
# 호출하도록 복원합니다.
#
# 차단 해제 전 선행 작업:
#   1) oracle_adapter.execute_with_metrics에 returns_rows 가드 추가
#      (DML은 row를 반환하지 않으므로 fetchall() 호출이 깨집니다).
#   2) LLM teardown 환각 방지 fallback 추가 (예: 화이트리스트 정규식 기반
#      자동 원복 — CREATE INDEX → DROP INDEX 등).
#   3) run_node의 차단 분기(_detect_ddl/_detect_dml)를 이 함수 호출로 교체.
# -----------------------------------------------------------------------------


def _detect_ddl(sql: str) -> bool:
    """SQL 토큰 첫 단어가 DDL 키워드인지 감지합니다.

    세미콜론으로 statement를 분리한 뒤 각 토큰의 첫 단어를 검사합니다.
    예: "CREATE INDEX IX1 ON T(C); SELECT 1" → True (CREATE 매칭).
    문자열 리터럴 내부 키워드(예: SELECT 'CREATE TABLE')는 MVP 범위 외이며
    오탐 가능성이 있습니다.
    """
    return _has_keyword_in_statements(sql, _DDL_KEYWORDS)


def _detect_dml(sql: str) -> bool:
    """SQL 토큰 첫 단어가 DML 키워드인지 감지합니다."""
    return _has_keyword_in_statements(sql, _DML_KEYWORDS)


def _has_keyword_in_statements(sql: str, keywords: tuple[str, ...]) -> bool:
    """세미콜론 분리 후 각 statement 첫 단어가 keyword에 포함되는지 검사합니다."""
    for statement in (sql or "").split(";"):
        stripped = statement.strip()
        if not stripped:
            continue
        first_word = stripped.split(None, 1)[0].upper()
        if first_word in keywords:
            return True
    return False


def _split_ddl(sql: str) -> tuple[str, str]:
    """[후속 PR 활성화 예정] 첫 세미콜론으로 setup_query와 measure_query를 분리합니다.

    DDL 포함 candidate는 `<DDL>; <측정 대상 SQL>` 형태를 가정합니다.
    setup_query는 측정 전에 실행할 사전 작업(CREATE INDEX 등)이고,
    measure_query는 그 위에서 성능을 측정할 SELECT입니다.
    """
    head, separator, tail = sql.partition(";")
    setup_query = head.strip()
    measure_query = tail.strip().rstrip(";").strip() if separator else ""
    return setup_query, measure_query


async def _generate_teardown_query(setup_query: str) -> str:
    """[후속 PR 활성화 예정] LLM(gpt-4o-mini)으로 setup_query의 원복 SQL을 생성합니다.

    측정이 끝난 뒤 setup_query를 되돌리기 위한 SQL을 LLM이 생성합니다.
    예: setup="CREATE INDEX IX1 ON T(C)" → teardown="DROP INDEX IX1".

    검증 가드:
      - 응답이 빈 문자열이면 RuntimeError.
      - 응답 첫 단어가 DDL 키워드가 아니면 RuntimeError(환각 방지).
    """
    llm = PERFORMANCE_RUNNER_HELPER.create()
    prompt = TEARDOWN_PROMPT_TEMPLATE.format(setup_query=setup_query)
    response = await llm.ainvoke(prompt)
    raw_content = getattr(response, "content", "") or ""
    teardown_query = raw_content.strip().strip("`").strip()
    if not teardown_query:
        raise RuntimeError(
            f"teardown_query 생성 결과가 비어있습니다. setup={setup_query!r}"
        )
    # 첫 단어가 DDL 키워드가 아니면 환각으로 간주해 거부합니다.
    first_word = teardown_query.split(None, 1)[0].upper()
    if first_word not in _DDL_KEYWORDS:
        raise RuntimeError(
            f"teardown_query 첫 단어가 DDL이 아닙니다: {teardown_query!r}"
        )
    return teardown_query


async def _measure_with_ddl_dml_isolation(
    session: Any,
    adapter: DBAdapter,
    tuned_sql: str,
    plan_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """[후속 PR 활성화 예정 — MVP1에서는 호출되지 않습니다.]

    DDL/DML 격리 측정 로직을 보존하는 함수입니다. 재활성화 시 run_node 본체의
    차단 분기를 이 함수 호출로 교체합니다.

    측정 절차:
      1) DDL이 있으면 split → setup 실행 + teardown SQL을 LLM으로 미리 생성.
      2) DML이 있으면 SAVEPOINT 설정 (측정 변경분을 ROLLBACK 가능하게).
      3) measure_query에 대해 execute → explain → fetch_trace 순차 측정.
      4) finally에서 DML이면 SAVEPOINT까지 ROLLBACK, DDL이면 teardown 실행.
    """
    has_ddl = _detect_ddl(tuned_sql)
    has_dml = _detect_dml(tuned_sql)
    new_errors: list[str] = []

    if has_ddl:
        # DDL은 SAVEPOINT로 보호 불가 → 차단
        raise RuntimeError(
            f"candidate {plan_id}: DDL cannot be protected by SAVEPOINT rollback."
        )
    else:
        teardown_query = None
        measure_query = tuned_sql

    # DML이면 SAVEPOINT를 설정해 측정 후 원복할 준비를 합니다.
    if has_dml:
        session.execute(text(f"SAVEPOINT {_DML_SAVEPOINT_NAME}"))

    try:
        metrics = adapter.execute_with_metrics(session, measure_query)
        explain_plan = adapter.explain(session, measure_query)
        trace = adapter.fetch_trace(session, metrics["sql_id"])
    finally:
        if has_dml:
            try:
                session.execute(text(f"ROLLBACK TO SAVEPOINT {_DML_SAVEPOINT_NAME}"))
            except Exception as rollback_error:
                new_errors.append(
                    f"run_node candidate {plan_id} ROLLBACK CRITICAL: "
                    f"{type(rollback_error).__name__}: {rollback_error}"
                )
        if has_ddl and teardown_query:
            try:
                session.execute(text(teardown_query))
            except Exception as teardown_error:
                new_errors.append(
                    f"run_node candidate {plan_id} teardown CRITICAL: "
                    f"{type(teardown_error).__name__}: {teardown_error}"
                )

    return metrics, explain_plan, trace, new_errors


# -----------------------------------------------------------------------------
# 측정 결과 가공 / 진단 공용 헬퍼
# -----------------------------------------------------------------------------


def _format_metrics_after_only(metrics: dict[str, Any]) -> dict[str, Any]:
    """Run Agent 측정 결과를 candidate_results.metrics 스키마로 변환합니다.

    책임 분리: after + unit만 채우고 before/improvement_rate는 Evaluator가
    채웁니다. Run Agent는 raw 측정값만 노출하고, baseline 비교/개선율 계산은
    Evaluator가 baseline_result와 함께 수행합니다.

    Oracle Adapter가 elapsed_time·cpu_time을 ms 단위로 반환하므로 변환 없이 pass-through.
    """
    return {
        "elapsed_time": {
            "before": None,
            "after": metrics.get("elapsed_time"),
            "improvement_rate": None,
            "unit": "ms",
        },
        "cpu_time": {
            "before": None,
            "after": metrics.get("cpu_time"),
            "improvement_rate": None,
            "unit": "ms",
        },
        "logical_reads": {
            "before": None,
            "after": metrics.get("logical_reads"),
            "improvement_rate": None,
            "unit": "blocks",
        },
        "physical_reads": {
            "before": None,
            "after": metrics.get("physical_reads"),
            "improvement_rate": None,
            "unit": "blocks",
        },
    }
