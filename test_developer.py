"""
tuning_performance 전체 플로우 통합 테스트입니다. (role=developer)
AnalyzerAgent → TuningGraph (Planner → Runner → Evaluator) 순으로 실행합니다.

Supervisor가 TuningGraph에 전달하는 필드를 그대로 재현합니다.
  - 섹션 1: 외부 입력값 (session_id, agent_id, sql_query, oracle,
              tuning_objective, role)
  - 섹션 2: Analyzer 결과 (schema_meta, baseline_result, bottleneck_type,
              normalized_bottleneck_type)

developer 모드: tuning_points 미전달, max_try=3 (명시 전달 — init_node 제거됨)

실행 방법 (프로젝트 루트에서):
    python -m agents.tuning_performance.test_developer
"""

import asyncio
import json
import os
from datetime import datetime

from agents._shared.analyzer.analyzer import AnalyzerAgent
from agents._shared.analyzer.state import AnalyzerState
from agents.tuning_performance.bottleneck_classifier import (
    classify_bottleneck_from_plan_rows,
)
from agents.tuning_performance.graph import tuning_graph
from agents.tuning_performance.state import TuningState

# ==============================
# 테스트 파라미터
# ==============================
SESSION_ID = "002"
AGENT_ID = 1
SQL_QUERY = """
SELECT
       LOG.SVC_NUM,
       LOG.OCCR_DTM,
       LOG.SER_NUM,
       LOG.OTHR_CO_SCRB_INFO_CD,
       LOG.SEND_RCV_CL_CD,
       LOG.RCV_CHK_RSLT_CD,
       LOG.CUST_NM,
       LOG.SCRB_DT,
       LOG.CHG_DT,
       LOG.OP_DTM,
       CASE
           WHEN LOG.SEND_RCV_CL_CD = 'SE'
               THEN 'SEND'
           ELSE 'UNKNOWN'
       END AS SEND_RCV_TYPE,
       CASE
           WHEN LOG.RCV_CHK_RSLT_CD = 'RC'
               THEN 'RECEIVED'
           WHEN LOG.RCV_CHK_RSLT_CD IS NULL
               THEN 'NOT_CHECKED'
           ELSE 'UNKNOWN'
       END AS RESULT_STATUS
FROM ZORD.ZORD_OCO_SCB_INF_SR_OFR_LOG LOG
WHERE SUBSTR(LOG.OCCR_DTM, 1, 6) = '202005'
  AND LOG.OTHR_CO_SCRB_INFO_CD = 'OT'
  AND LOG.SEND_RCV_CL_CD = 'SE'
  AND LOG.RCV_CHK_RSLT_CD = 'RC'
ORDER BY
       LOG.OCCR_DTM DESC,
       LOG.SVC_NUM ASC
FETCH FIRST 100 ROWS ONLY
""".strip()

# [최지호] 2026-06-13 E1: settings.oracle_default_* 삭제 — 테스트 단독 실행은 env 직접 읽기로 디커플.
#   미설정 시 KeyError 로 명시적 실패(no silent default) — .env 에 접속정보가 있어야 실행된다.
ORACLE_INFO = {
    "host": os.environ["AI_DBA_ORACLE_HOST"],
    "port": int(os.environ["AI_DBA_ORACLE_PORT"]),
    "service_name": os.environ["AI_DBA_ORACLE_SERVICE_NAME"],
    "user": os.environ["AI_DBA_ORACLE_USER"],
    "password": os.environ["AI_DBA_ORACLE_PASSWORD"],
}


def _print_section(title: str) -> None:
    print(f"\n{'=' * 60}")
    print(f"  {title}")
    print("=" * 60)


async def main() -> None:
    # ──────────────────────────────────────────────
    # Step 1. AnalyzerAgent 실행
    # ──────────────────────────────────────────────
    _print_section("Step 1. AnalyzerAgent 실행")
    print(f"  SQL: {SQL_QUERY}")

    analyzer_state: AnalyzerState = {
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "oracle": ORACLE_INFO,
        "sql_query": SQL_QUERY,
    }

    try:
        analyzer_result = await AnalyzerAgent().analyze(analyzer_state)
    except Exception as exc:
        print(f"  [ERROR] AnalyzerAgent 실패: {type(exc).__name__}: {exc}")
        return

    baseline_result: dict = analyzer_result.get("baseline_result") or {}
    plan_rows: list = baseline_result.get("explain_plan", {}).get("plan_rows") or []

    print(f"  bottleneck_type : {analyzer_result.get('bottleneck_type')}")
    print(f"  elapsed_time    : {baseline_result.get('elapsed_time')} ms")
    print(f"  logical_reads   : {baseline_result.get('logical_reads')}")
    print(
        f"  total_cost      : {baseline_result.get('explain_plan', {}).get('total_cost')}"
    )
    schema_tables = [
        t.get("table_name")
        for t in (analyzer_result.get("schema_meta") or {}).get("tables", [])
    ]
    print(f"  schema tables   : {schema_tables}")

    # ──────────────────────────────────────────────
    # Step 2. normalized_bottleneck_type 계산
    # ──────────────────────────────────────────────
    normalized_bottleneck_type = classify_bottleneck_from_plan_rows(plan_rows, AGENT_ID)
    print(f"\n  normalized_bottleneck_type: {normalized_bottleneck_type}")

    # ──────────────────────────────────────────────
    # Step 3. TuningState 구성
    # developer: tuning_points 미전달, max_try=3 명시 전달 (init_node 제거됨)
    # ──────────────────────────────────────────────
    _print_section("Step 3. TuningState 구성")

    # baseline 기준으로 max_value 계산 (각 지표의 90% = 10% 개선 목표)
    # Oracle Adapter가 elapsed_time·cpu_time을 ms로 반환하므로 그대로 사용
    elapsed_base_ms = baseline_result.get("elapsed_time") or 0
    logical_base = baseline_result.get("logical_reads") or 0
    cpu_base_ms = baseline_result.get("cpu_time") or 0

    tuning_state: TuningState = {
        # 섹션 1: 외부 입력값
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "sql_query": SQL_QUERY,
        "oracle": ORACLE_INFO,
        # [최지호] 2026-06-12 init_node 제거 — 기본값 자동설정 사라져 max_try 명시 전달 필요(BE 경로는 /tuning/start 가 항상 전송).
        "max_try": 3,
        "tuning_objective": [
            {
                "metric": "elapsed_time",
                "max_value": round(elapsed_base_ms * 0.9, 3)
                if elapsed_base_ms
                else None,
                "priority": 1,
                "unit": "ms",
            },
            {
                "metric": "logical_reads",
                "max_value": int(logical_base * 0.9) if logical_base else None,
                "priority": 2,
                "unit": "blocks",
            },
            {
                "metric": "cpu_time",
                "max_value": round(cpu_base_ms * 0.9, 3) if cpu_base_ms else None,
                "priority": 3,
                "unit": "ms",
            },
        ],
        # 섹션 2: Analyzer 결과 (Supervisor → TuningGraph 전달)
        "schema_meta": analyzer_result.get("schema_meta") or {},
        "baseline_result": baseline_result,
        "bottleneck_type": analyzer_result.get("bottleneck_type") or "",
        "normalized_bottleneck_type": normalized_bottleneck_type,
    }

    print("  TuningState 구성 완료")
    print(f"  bottleneck_type            : {tuning_state['bottleneck_type']}")
    print(
        f"  normalized_bottleneck_type : {tuning_state['normalized_bottleneck_type']}"
    )
    print(f"  tuning_objective           : {tuning_state['tuning_objective']}")
    print("  tuning_points     : (미전달 — 전체 튜닝포인트 기본값 사용)")

    # ──────────────────────────────────────────────
    # Step 4. TuningGraph 실행 (Planner → Runner → Evaluator)
    # max_try=3 명시 전달 (init_node 제거 — 기본값 자동설정 없음)
    # ──────────────────────────────────────────────
    _print_section("Step 4. TuningGraph 실행 (role=developer, max_try=3)")

    config = {"configurable": {"thread_id": SESSION_ID}}
    result = await tuning_graph.ainvoke(tuning_state, config=config)

    print(f"  max_try (명시 전달값)        : {result.get('max_try')}")
    print(f"  retry_count                 : {result.get('retry_count')}")

    # ──────────────────────────────────────────────
    # Step 5. 결과 출력
    # ──────────────────────────────────────────────
    _print_section("결과: Planner")
    candidate_sqls = result.get("candidate_sqls", [])
    print(f"  생성된 후보 SQL: {len(candidate_sqls)}개")
    for i, c in enumerate(candidate_sqls, 1):
        print(f"\n  [{i}] strategy   : {c.get('strategy')}")
        print(f"       tuning_points: {c.get('tuning_points')}")
        print(f"       risk_level  : {c.get('risk_level')}")
        print(f"       tuned_sql   :\n{c.get('tuned_sql', '')}")

    _print_section("결과: Runner")
    runner_results = result.get("runner_results", [])
    print(f"  실행된 후보 SQL: {len(runner_results)}개")
    for i, r in enumerate(runner_results, 1):
        print(f"\n  [{i}] candidate_id : {r.get('candidate_id')}")
        print(f"       elapsed_time : {r.get('elapsed_time')} ms")
        print(f"       logical_reads: {r.get('logical_reads')}")
        print(f"       timed_out    : {r.get('timed_out', False)}")

    _print_section("결과: Evaluator")
    final_candidates = result.get("final_candidates", [])
    print(f"  최종 후보: {len(final_candidates)}개")
    for i, c in enumerate(final_candidates, 1):
        print(f"\n  [{i}] strategy            : {c.get('strategy')}")
        print(f"       recommendation_point : {c.get('recommendation_point')}")
        print(f"       business_value       : {c.get('business_value')}")
        for metric_name, metric_val in c.get("metrics", {}).items():
            print(f"       {metric_name}: {metric_val}")

    if result.get("error_log"):
        _print_section("ERROR")
        print(f"  {result['error_log']}")

    _print_section("전체 결과 JSON")
    full_json = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    print(full_json)

    # ──────────────────────────────────────────────
    # Step 6. 결과 파일 저장
    # ──────────────────────────────────────────────
    results_dir = os.path.join(os.path.dirname(__file__), "test_results")
    os.makedirs(results_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = os.path.join(results_dir, f"result_{SESSION_ID}_{timestamp}.json")

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)

    print(f"\n결과 저장 완료: {output_path}")


if __name__ == "__main__":
    asyncio.run(main())
