"""
@className   : planner
@description : Rule-based Preprocessor → LLM Planner → Rule-based Validator 3단계 PlannerAgent입니다.

@modification : 2026.04.30(Kyungeun Shin) 최초생성
@modification : 2026.05.25(Kyungeun Shin) 3단계 구조(Preprocessor/LLM/Validator) 재구현

@author Kyungeun Shin
@Date 2026.04.30
@version 3.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.04.30      Kyungeun Shin        최초 생성
2026.05.25      Kyungeun Shin        Rule-based Preprocessor, LLM Planner, Rule-based Validator 3단계 구조 재구현
2026-06-07      최지호              ChatOpenAI 제거, init_chat_model 단일화

2026.06.08      최지호              tuning_points 키 통일 + auto-tune 폐기 (D3 갱신)

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from config.llm import PERFORMANCE_PLANNER
from observability import get_logger
from .planner_prompt import NEW_LLM_PLANNER_SYSTEM_PROMPT
from .state import TuningState
from .planner_tools import (
    _extract_json_object,
    _safe_list,
    compute_alignment,
    extract_sql_components,
    match_indexes,
    validate_candidate_sqls,
)

# 병목 유형별 권장 튜닝포인트 매핑 테이블입니다.
# Preprocessor가 normalized_bottleneck_type으로 조회해 recommended_tuning_points를 결정합니다.
BOTTLENECK_TUNING_MAP: dict[str, list[str]] = {
    "FULL_TABLE_SCAN": ["SQL 재작성 (기존 인덱스 활용)", "힌트 삽입"],
    "INDEX_INEFFICIENCY": ["SQL 재작성 (기존 인덱스 활용)", "힌트 삽입"],
    "BAD_JOIN_ORDER": ["힌트 삽입", "서브쿼리 재작성"],
    "EXPENSIVE_SUBQUERY": ["서브쿼리 재작성", "힌트 삽입"],
    "PARTITION_FULL_SCAN": ["파티션 프루닝", "힌트 삽입"],
    "SORT_OPERATION": ["SQL 재작성 (기존 인덱스 활용)", "힌트 삽입"],
    "UNKNOWN_BOTTLENECK": [
        "힌트 삽입",
        "SQL 재작성 (기존 인덱스 활용)",
        "서브쿼리 재작성",
        "파티션 프루닝",
    ],
}

_log = get_logger("tuning_performance.planner")

# Validator 실패 시 LLM을 재호출하는 최대 횟수입니다. API 입력 max_try 와 일원화 —
# 미설정 시 fallback 2(기존 의미 보존).
# validator 내부 재시도 횟수는 max_try(Planner-Evaluator 사이클 수)와 무관하게 고정합니다.
# LLM이 원본 동일/중복/테이블 위반 등으로 rejected 후보를 생성할 때 재시도할 최대 횟수입니다.
_VALIDATOR_RETRY_BUDGET = 3


def _validator_retry_budget(state: dict[str, Any]) -> int:
    return _VALIDATOR_RETRY_BUDGET


def _normalize_bottleneck(bottleneck_type: str) -> str:
    """Analyzer의 raw bottleneck_type 문자열을 BOTTLENECK_TUNING_MAP 키로 정규화합니다."""
    key = (bottleneck_type or "").upper().replace(" ", "_").replace("-", "_")
    return key if key in BOTTLENECK_TUNING_MAP else "UNKNOWN_BOTTLENECK"


class PlannerAgent:
    """3단계 파이프라인(Preprocessor → LLM → Validator)으로 튜닝 후보 SQL을 생성합니다."""

    def __init__(self) -> None:
        pass

    async def plan(self, state: TuningState) -> dict[str, Any]:
        """튜닝 후보 SQL 목록을 생성하는 메인 파이프라인입니다.

        흐름:
          Stage 1 (Preprocessor): SQL 구조 분석, 스키마 필터링, 튜닝포인트 정렬 상태 계산.
                                  eval_feedback이 있으면 스킵합니다 (이미 분석 완료).
          Stage 2 (LLM Planner):  LLM으로 candidate_sqls 생성.
          Stage 3 (Validator):    Rule-based MR 검증. 실패 시 최대 _MAX_VALIDATOR_RETRY회 재시도.

        반환 (state 업데이트):
          성공: candidate_sqls(Validator 통과 SQL), planner_warnings
          실패: candidate_sqls=[], error_log
        """
        session_id = state.get("session_id")
        _log.info(
            "trace.planner.enter",
            session_id=session_id,
            sql_query_head=str(state.get("sql_query") or "")[:80],
            tuning_points=state.get("tuning_points"),
            tuning_objective=state.get("tuning_objective"),
            bottleneck_type=state.get("bottleneck_type"),
            normalized_bottleneck_type=state.get("normalized_bottleneck_type"),
            baseline_present=bool(state.get("baseline_result")),
            schema_meta_tables=len((state.get("schema_meta") or {}).get("tables") or []),
            retry_count=state.get("retry_count"),
            has_eval_feedback=bool(state.get("eval_feedback")),
        )

        sql_query = str(state.get("sql_query", "")).strip()
        if not sql_query:
            _log.warn("trace.planner.exit.empty_sql_query", session_id=session_id)
            return {
                "candidate_sqls": [],
                "error_log": "sql_query is empty. PlannerAgent requires a non-empty sql_query.",
            }

        try:
            llm = self._create_llm()
            # working_state: state를 복사해 Preprocessor 단계 결과를 로컬에만 누적합니다.
            working_state: dict[str, Any] = dict(state)

            # ── Stage 1: Rule-based Preprocessor ─────────────────────────────
            preprocessor_result = self._run_preprocessor(working_state)
            working_state.update(preprocessor_result)
            _log.info(
                "trace.planner.stage1_preprocessor.done",
                session_id=session_id,
                used_tables=preprocessor_result.get("used_tables"),
                recommended_tuning_points=preprocessor_result.get(
                    "recommended_tuning_points"
                ),
                alignment_status=preprocessor_result.get("alignment_status"),
                matched_indexes_count=len(
                    preprocessor_result.get("matched_indexes") or []
                ),
            )

            # ── Stage 2: LLM Planner ──────────────────────────────────────────
            llm_result = await self._run_llm_planner(llm, working_state)
            raw_candidates = llm_result.get("candidate_sqls", [])
            _log.info(
                "trace.planner.stage2_llm.done",
                session_id=session_id,
                raw_candidate_count=len(raw_candidates),
                strategies=[c.get("strategy") for c in raw_candidates if isinstance(c, dict)],
            )

            if not raw_candidates:
                _log.warn(
                    "trace.planner.exit.llm_zero_candidates",
                    session_id=session_id,
                )
                return {
                    "candidate_sqls": [],
                    "planner_warnings": working_state.get("planner_warnings", []),
                    "error_log": "LLM Planner가 candidate_sqls를 생성하지 못했습니다.",
                }

            # ── Stage 3: Rule-based Validator (내부 재시도 포함) ──────────────
            validator_result = self._run_validator(working_state, raw_candidates)
            retry = 0
            _log.info(
                "trace.planner.stage3_validator.first_pass",
                session_id=session_id,
                validator_status=validator_result.get("validator_status"),
                valid_count=len(validator_result.get("valid_candidate_sqls") or []),
                rejected_count=len(validator_result.get("rejected_candidate_sqls") or []),
            )
            validator_budget = _validator_retry_budget(working_state)
            # 전체 실패(FAIL) 외에 일부 rejected가 있는 경우에도 재시도합니다.
            # 원본 SQL과 동일하거나 후보 간 중복으로 rejected된 경우, LLM이 다른 전략으로
            # 재생성하도록 재시도 횟수 내에서 반복합니다.
            while (
                validator_result.get("validator_status") == "FAIL"
                or len(validator_result.get("rejected_candidate_sqls") or []) > 0
            ) and retry < validator_budget:
                retry += 1
                llm_result = await self._run_llm_planner(
                    llm, working_state, validator_retry=retry
                )
                raw_candidates = llm_result.get("candidate_sqls", [])
                validator_result = self._run_validator(working_state, raw_candidates)
                _log.info(
                    "trace.planner.stage3_validator.retry",
                    session_id=session_id,
                    retry=retry,
                    validator_status=validator_result.get("validator_status"),
                    valid_count=len(validator_result.get("valid_candidate_sqls") or []),
                    rejected_count=len(validator_result.get("rejected_candidate_sqls") or []),
                )

            valid_sqls = validator_result.get("valid_candidate_sqls", [])
            planner_warnings = working_state.get("planner_warnings", [])

            if not valid_sqls:
                _log.warn(
                    "trace.planner.exit.validator_all_rejected",
                    session_id=session_id,
                    rejected_reasons=[
                        r.get("reason")
                        for r in (validator_result.get("rejected_candidate_sqls") or [])
                    ],
                )
                return {
                    "candidate_sqls": [],
                    "planner_warnings": planner_warnings,
                    "error_log": "모든 candidate_sql이 Rule-based Validator를 통과하지 못했습니다.",
                }

            _log.info(
                "trace.planner.exit.success",
                session_id=session_id,
                valid_count=len(valid_sqls),
                strategies=[c.get("strategy") for c in valid_sqls if isinstance(c, dict)],
            )
            return {
                "candidate_sqls": valid_sqls,
                "planner_warnings": planner_warnings,
            }

        except Exception as exc:
            _log.error(
                "trace.planner.exit.exception",
                session_id=session_id,
                error=str(exc),
            )
            return {
                "candidate_sqls": [],
                "error_log": f"PlannerAgent failed: {exc}",
            }

    # ── Stage 1: Rule-based Preprocessor ─────────────────────────────────────

    def _run_preprocessor(self, state: dict[str, Any]) -> dict[str, Any]:
        """SQL 구조 분석, 인덱스 매칭, 튜닝포인트 정렬 상태를 계산합니다.

        Analyzer가 sql_query 관련 schema_meta만 반환하므로 별도 스키마 필터링은 수행하지 않습니다.

        결과:
          sql_structure, used_tables, used_columns, cte_names, table_aliases, column_aliases
          matched_indexes
          recommended_tuning_points, alignment_status, alignment_reason, planner_warnings
        """
        sql_query = str(state.get("sql_query", ""))
        schema_meta = state.get("schema_meta") or {}

        # SQL에서 구조 정보(테이블, 컬럼, CTE, alias 등)를 파싱합니다.
        components = extract_sql_components(sql_query)

        # 쿼리에서 사용된 테이블·컬럼과 관련된 기존 인덱스를 필터링합니다.
        matched_indexes = match_indexes(
            used_tables=components["used_tables"],
            used_columns=components["used_columns"],
            schema_meta=schema_meta,
        )

        # analyzer_node가 주입한 normalized_bottleneck_type을 우선 사용합니다.
        # 없으면 raw bottleneck_type을 로컬 정규화로 폴백합니다.
        normalized_bottleneck = state.get(
            "normalized_bottleneck_type"
        ) or _normalize_bottleneck(str(state.get("bottleneck_type") or ""))
        recommended = BOTTLENECK_TUNING_MAP.get(
            normalized_bottleneck,
            BOTTLENECK_TUNING_MAP["UNKNOWN_BOTTLENECK"],
        )

        # 사용자 선택 튜닝포인트와 권장 튜닝포인트의 일치 상태를 계산합니다.
        # tuning_points가 비어있으면 전체 4개를 기본값으로 사용합니다.
        selected = (
            state.get("tuning_points") or BOTTLENECK_TUNING_MAP["UNKNOWN_BOTTLENECK"]
        )
        alignment_info = compute_alignment(selected, recommended, normalized_bottleneck)

        return {
            **components,
            "matched_indexes": matched_indexes,
            "normalized_bottleneck_type": normalized_bottleneck,
            "recommended_tuning_points": recommended,
            **alignment_info,
        }

    # ── Stage 2: LLM Planner ──────────────────────────────────────────────────

    async def _run_llm_planner(
        self,
        llm: BaseChatModel,
        state: dict[str, Any],
        validator_retry: int = 0,
    ) -> dict[str, Any]:
        """LLM을 호출해 candidate_strategies 및 candidate_sqls를 생성합니다.

        validator_retry > 0이면 이전 검증 실패를 알리는 힌트를 payload에 추가합니다.
        """
        eval_feedback = state.get("eval_feedback")

        # LLM에 전달할 전체 컨텍스트 페이로드를 구성합니다.
        payload: dict[str, Any] = {
            "sql_query": state.get("sql_query", ""),
            "normalized_bottleneck_type": state.get(
                "normalized_bottleneck_type", "UNKNOWN_BOTTLENECK"
            ),
            "tuning_points": state.get("tuning_points") or [],
            "tuning_objective": state.get("tuning_objective") or [],
            "schema_meta": state.get("schema_meta") or {},
            "used_tables": state.get("used_tables") or [],
            "used_columns": state.get("used_columns") or {},
            "baseline_result": state.get("baseline_result") or {},
            "eval_feedback": eval_feedback,
        }

        # Validator 재시도 시 이전 실패 이유를 LLM에 전달합니다.
        # 원본 SQL과 동일하거나 중복된 후보가 rejected된 경우에도 이 힌트가 전달됩니다.
        if validator_retry > 0:
            payload["validator_retry_hint"] = (
                f"이전 검증에서 {validator_retry}회 실패했습니다. "
                "원본 SQL의 테이블/컬럼/JOIN 관계만 사용하는 방향으로 수정하십시오. "
                "또한 원본 SQL과 실질적으로 다른 변경(힌트 추가, 조건 재작성 등)이 반드시 포함되어야 하며, "
                "이미 생성한 후보와 동일한 SQL은 절대 생성하지 마십시오."
            )

        response = await llm.ainvoke(
            [
                SystemMessage(content=NEW_LLM_PLANNER_SYSTEM_PROMPT),
                HumanMessage(
                    content=json.dumps(payload, ensure_ascii=False, default=str)
                ),
            ]
        )

        # LLM 응답에서 JSON을 파싱합니다.
        content = str(getattr(response, "content", "")).strip()
        parsed = _extract_json_object(content)

        candidate_sqls = _safe_list(parsed.get("candidate_sqls"))
        candidate_strategies = _safe_list(parsed.get("candidate_strategies"))

        # plan_id를 순번 기반으로 부여합니다 (P001, P002, ...).
        for i, c in enumerate(candidate_sqls):
            if isinstance(c, dict):
                c["plan_id"] = f"P{i + 1:03d}"

        return {
            "candidate_strategies": candidate_strategies,
            "candidate_sqls": [c for c in candidate_sqls if isinstance(c, dict)],
        }

    # ── Stage 3: Rule-based Validator ─────────────────────────────────────────

    def _run_validator(
        self,
        state: dict[str, Any],
        candidate_sqls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """LLM이 생성한 candidate_sqls를 Rule-based MR 검증으로 필터링합니다.

        검증 결과는 valid_candidate_sqls, rejected_candidate_sqls,
        validation_results, mr_validation_results로 반환됩니다.
        """
        return validate_candidate_sqls(
            candidate_sqls=candidate_sqls,
            used_tables=state.get("used_tables") or [],
            cte_names=state.get("cte_names") or [],
            used_columns=state.get("used_columns") or {},
            original_sql=str(state.get("sql_query", "")),
            schema_meta=state.get("schema_meta") or {},
        )

    def _create_llm(self) -> BaseChatModel:
        """LLM 인스턴스를 생성합니다. temperature=0으로 재현 가능한 출력을 보장합니다."""
        return PERFORMANCE_PLANNER.create()
