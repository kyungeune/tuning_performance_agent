"""
tuning_performance 전체 플로우 통합 테스트입니다.
AnalyzerAgent → TuningGraph (Planner → Runner → Evaluator) 순으로 실행합니다.

Supervisor가 TuningGraph에 전달하는 필드를 그대로 재현합니다.
  - 섹션 1: 외부 입력값 (session_id, agent_id, sql_query, oracle, max_try,
              tuning_points, tuning_objective)
  - 섹션 2: Analyzer 결과 (schema_meta, baseline_result, bottleneck_type,
              normalized_bottleneck_type)

실행 방법 (프로젝트 루트에서):
    python -m agents.tuning_performance.test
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
SESSION_ID = "001"
AGENT_ID = 1
SQL_QUERY = """
SELECT /*+ GATHER_PLAN_STATISTICS FULL(zios) USE_HASH(zios zbpl) */
       zios.acnt_num,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'B', zbpl.btv_pmth_accum_pt, 0)) AS btv_pmth_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'B', zbpl.btv_pmth_use_pt, 0)) AS btv_pmth_use_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'B', zbpl.btv_accum_pt, 0)) AS btv_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'B', zbpl.btv_expir_schd_pt, 0)) AS btv_expir_schd_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'T', zbpl.btv_pmth_accum_pt, 0)) AS tb_pmth_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'T', zbpl.btv_pmth_use_pt, 0)) AS tb_pmth_use_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'T', zbpl.btv_accum_pt, 0)) AS tb_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'T', zbpl.btv_expir_schd_pt, 0)) AS tb_expir_schd_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'N', zbpl.btv_pmth_accum_pt, 0)) AS new_btv_pmth_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'N', zbpl.btv_pmth_use_pt, 0)) AS new_btv_pmth_use_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'N', zbpl.btv_accum_pt, 0)) AS new_btv_accum_pt,
       SUM(DECODE(zbpl.skb_dtl_co_cl_cd, 'N', zbpl.btv_expir_schd_pt, 0)) AS new_btv_expir_schd_pt
FROM ZINV.ZINV_INV_OBJ_SVC zios,
     ZINV.ZINV_BTV_PT_LST zbpl
WHERE zios.inv_oper_cycl_cd IN ('01', '03')
  AND TO_CHAR(zios.acnt_num) = '3'
  AND TO_CHAR(zios.svc_mgmt_num) = TO_CHAR(zbpl.svc_mgmt_num)
  AND TO_CHAR(zbpl.use_ym) = TO_CHAR(ADD_MONTHS(LAST_DAY(SYSDATE), -1), 'YYYYMM')
  AND zbpl.skb_dtl_co_cl_cd IN ('B', 'T', 'N')
GROUP BY zios.acnt_num
"""  # 테스트할 SQL 쿼리를 여기에 입력하세요.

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


def _print_result(label: str, value: object) -> None:
    print(f"  {label}: {json.dumps(value, ensure_ascii=False, indent=4, default=str)}")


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
    # (Supervisor가 AnalyzerAgent 결과를 받아 TuningGraph에 넘기기 전에 수행)
    # ──────────────────────────────────────────────
    normalized_bottleneck_type = classify_bottleneck_from_plan_rows(plan_rows, AGENT_ID)
    print(f"\n  normalized_bottleneck_type: {normalized_bottleneck_type}")

    # ──────────────────────────────────────────────
    # Step 3. TuningState 구성
    # Supervisor가 TuningGraph에 전달하는 필드를 명시적으로 구성합니다.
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
        "user_role": "DBA",
        "tuning_points": [
            "SQL 재작성 (기존 인덱스 활용)",
            "힌트 삽입",
            "서브쿼리 재작성",
            "파티션 프루닝",
        ],
        "tuning_objective": [
            {
                "metric": "elapsed_time",
                "max_value": round(elapsed_base_ms * 0.9, 3)
                if elapsed_base_ms
                else None,
                "priority": 2,
                "unit": "ms",
            },
            {
                "metric": "logical_reads",
                "max_value": int(logical_base * 0.9) if logical_base else None,
                "priority": 1,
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

    # ──────────────────────────────────────────────
    # Step 4. TuningGraph 실행 (Planner → Runner → Evaluator)
    # ──────────────────────────────────────────────
    _print_section("Step 4. TuningGraph 실행")

    config = {"configurable": {"thread_id": SESSION_ID}}
    result = await tuning_graph.ainvoke(tuning_state, config=config)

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
    runner_results = result.get("candidate_results", [])
    print(f"  실행된 후보 SQL: {len(runner_results)}개")
    for i, r in enumerate(runner_results, 1):
        metrics = r.get("metrics", {})
        print(f"\n  [{i}] plan_id      : {r.get('plan_id')}")
        print(f"       strategy     : {r.get('strategy')}")
        print(f"       elapsed_time : {metrics.get('elapsed_time', {}).get('after')} ms")
        print(f"       logical_reads: {metrics.get('logical_reads', {}).get('after')}")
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
