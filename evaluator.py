"""
@className   : evaluator
@description : 후보 SQL 실행 결과를 평가하고 최종 후보 또는 retry feedback을 생성하는 Evaluator Agent입니다.

@modification : 2026.04.30(박병주) 최초생성

@author 박병주
@Date 2026.04.30
@version 1.1
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.04.30      박병주              최초 생성
2026.05.04      박병주              LLM 기반 평가 및 metrics enrichment 구현,
                                    목표 미달성 시 Planner 재시도용 eval_feedback 생성
2026.05.25      신경은              지수 가중치 기반 점수 계산 추가 (elapsed_time 중심),
                                    critical 지표(priority ≤ 2)만 retry 조건으로 처리

2026.06.08      최지호              tuning_points 키 통일 + auto-tune 폐기 (D3 갱신)

Copyright (C) by Miracle All right reserved.
"""

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from config.llm import PERFORMANCE_EVALUATOR
from observability import get_logger
from .evaluator_prompt import EVALUATOR_SYSTEM_PROMPT
from .state import TuningState

_log = get_logger("tuning_performance.evaluator")

# baseline_result에서 읽어올 성능 지표 키 목록입니다.
_BASELINE_METRICS = ("elapsed_time", "cpu_time", "logical_reads", "physical_reads")


def _plan_signature(plan_rows: list[dict[str, Any]]) -> tuple:
    """실행계획 행 목록에서 비교용 시그니처를 생성합니다.

    (id, operation, object_name) 튜플 목록으로 정규화합니다.
    cost/elapsed 등 측정값은 제외해 플랜 구조만 비교합니다.
    """
    return tuple(
        (r.get("id"), r.get("operation"), r.get("object_name"))
        for r in plan_rows
    )

# priority 이 값 이하인 지표만 retry 조건으로 처리합니다.
# elapsed_time(1), logical_reads(2)가 해당되며, cpu_time·physical_reads는 보조 지표입니다.
_CRITICAL_PRIORITY_THRESHOLD = 2


class EvaluatorAgent:
    """후보 SQL 실행 결과를 평가하고 최종 추천 또는 Planner 재시도 피드백을 생성합니다."""

    def __init__(self) -> None:
        """Evaluator가 분석/피드백 문장을 만들 때 사용할 LLM을 초기화합니다."""
        self.llm = PERFORMANCE_EVALUATOR.create()

    async def evaluate(self, state: TuningState) -> dict[str, Any]:
        """후보 SQL 실행 결과를 3-tier 판정으로 평가합니다.

        판정 기준:
            PASS    — 모든 tuning_objective max_value 달성 → 즉시 final_candidates 채택.
            PARTIAL — priority=1 metric max_value 달성, 나머지 미달 → retry. max_try 소진 시 승격.
            FAIL    — priority=1 metric max_value 미달 → 폐기 + retry.

        종료 조건:
            - PASS 후보 존재 → eval_feedback=None (루프 종료).
            - verdict 불가 (objective 미설정) → 모든 valid 후보 즉시 final 승격, retry X.
            - max_try 소진 → 현재 라운드 partial_list 상위 5건 승격 (없으면 빈 리스트).
        """
        session_id = state.get("session_id")
        candidate_results = state.get("candidate_results", [])
        baseline_result = state.get("baseline_result", {})
        tuning_objective = state.get("tuning_objective", [])
        retry_count = state.get("retry_count", 0)
        max_try = state.get("max_try")

        can_retry = max_try is not None and retry_count < max_try
        valid_results = [r for r in candidate_results if not r.get("timed_out", False)]

        _log.info(
            "trace.evaluator.enter",
            session_id=session_id,
            runner_results_in=len(candidate_results),
            valid_results=len(valid_results),
            timed_out=len(candidate_results) - len(valid_results),
            retry_count=retry_count,
            max_try=max_try,
            can_retry=can_retry,
            tuning_objective_count=len(tuning_objective),
        )

        # ── 모든 후보가 타임아웃 ──────────────────────────────────────────────
        if not valid_results:
            if can_retry:
                feedback = await self._generate_retry_feedback(
                    candidate_results=candidate_results,
                    baseline_result=baseline_result,
                    tuning_objective=tuning_objective,
                    unmet_objectives=[],
                    all_timed_out=True,
                )
                # 이번 라운드 결과 0건이지만 기존 누적은 유지.
                accumulated = self._accumulate_final(state, [])
                _log.info(
                    "trace.evaluator.exit.empty_runner_results_retry",
                    session_id=session_id,
                    next_retry_count=retry_count + 1,
                    accumulated_final=len(accumulated),
                    feedback_preview=str(feedback)[:200],
                )
                return {
                    "final_candidates": accumulated,
                    "eval_feedback": feedback,
                    "retry_count": retry_count + 1,
                    "error_log": None,  # SQL 실행 에러는 retry 전 초기화 — LLM이 다른 전략 재시도
                }
            _log.warn(
                "trace.evaluator.exit.empty_runner_results_no_retry",
                session_id=session_id,
            )
            return {
                "final_candidates": [],
                "eval_feedback": None,
                "retry_count": retry_count,
            }

        # ── metrics enrichment + verdict 분류 ────────────────────────────────
        baseline_plan_sig = _plan_signature(
            (baseline_result.get("explain_plan") or {}).get("plan_rows") or []
        )

        scored_all: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        pass_list: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        partial_list: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        unverified_list: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        # 실행계획이 baseline과 동일한 후보 목록 — retry feedback에 전달해 LLM이 같은 전략을 반복하지 않도록 합니다.
        plan_unchanged_results: list[dict[str, Any]] = []

        for result in valid_results:
            metrics = self._enrich_metrics(result, baseline_result, tuning_objective)
            score = self._compute_score(metrics, tuning_objective)

            # 실행계획이 baseline과 동일하면 SQL 구조 변화 없이 측정 편차일 가능성이 높으므로
            # FAIL로 처리해 retry를 유도합니다.
            tuned_plan_sig = _plan_signature(
                (result.get("explain_plan") or {}).get("plan_rows") or []
            )
            if baseline_plan_sig and tuned_plan_sig and baseline_plan_sig == tuned_plan_sig:
                _log.info(
                    "trace.evaluator.plan_unchanged",
                    session_id=session_id,
                    plan_id=result.get("plan_id"),
                )
                plan_unchanged_results.append(result)
                scored_all.append((score, result, metrics))
                continue  # FAIL로 처리 (pass_list/partial_list에 추가 안 함)

            verdict = self._compute_verdict(metrics, tuning_objective)
            scored_all.append((score, result, metrics))
            if verdict == "PASS":
                pass_list.append((score, result, metrics))
            elif verdict == "PARTIAL":
                partial_list.append((score, result, metrics))
            elif verdict is None:
                # tuning_objective 미설정 / max_value 없음 → 검증 불가. 즉시 final 승격 대상.
                unverified_list.append((score, result, metrics))
            # FAIL: scored_all에만 포함, 폐기

        fail_count = len(scored_all) - len(pass_list) - len(partial_list) - len(unverified_list)
        _log.info(
            "trace.evaluator.verdict_distribution",
            session_id=session_id,
            pass_count=len(pass_list),
            partial_count=len(partial_list),
            unverified_count=len(unverified_list),
            fail_count=fail_count,
        )

        # ── PASS 후보 존재 → 즉시 채택 (누적된 partial 도 함께 표시) ─────────
        if pass_list:
            pass_list.sort(key=lambda x: x[0], reverse=True)
            this_round_built = self._build_final_candidates(pass_list[:5])
            accumulated = self._accumulate_final(state, this_round_built)
            _log.info(
                "trace.evaluator.exit.pass_adopted",
                session_id=session_id,
                pass_added=len(this_round_built),
                accumulated_final=len(accumulated),
            )
            return {
                "final_candidates": accumulated,
                "eval_feedback": None,
                "retry_count": retry_count,
            }

        # ── verdict 불가 (objective 미설정) → 즉시 final 승격 (누적과 합산) ──
        if unverified_list:
            unverified_list.sort(key=lambda x: x[0], reverse=True)
            this_round_built = self._build_final_candidates(unverified_list[:5])
            accumulated = self._accumulate_final(state, this_round_built)
            _log.info(
                "trace.evaluator.exit.unverified_adopted",
                session_id=session_id,
                unverified_added=len(this_round_built),
                accumulated_final=len(accumulated),
            )
            return {
                "final_candidates": accumulated,
                "eval_feedback": None,
                "retry_count": retry_count,
            }

        if can_retry:
            best_metrics = max(scored_all, key=lambda x: x[0])[2]
            unmet = self._find_unmet_objectives(
                best_metrics, baseline_result, tuning_objective
            )
            feedback = await self._generate_retry_feedback(
                candidate_results=valid_results,
                baseline_result=baseline_result,
                tuning_objective=tuning_objective,
                unmet_objectives=unmet,
                all_timed_out=False,
                plan_unchanged_results=plan_unchanged_results,
            )
            # 이번 라운드 partial 을 final_candidates 에 누적.
            partial_list.sort(key=lambda x: x[0], reverse=True)
            this_round_built = self._build_final_candidates(partial_list[:5])

            # 마지막 라운드(retry_count + 1 >= max_try)이고 누적 후보가 없으면
            # 점수 최상위 FAIL 후보를 best-effort 로 승격합니다 (사용자에게 최선 결과 제공).
            is_last_round = max_try is not None and retry_count + 1 >= max_try
            accumulated = self._accumulate_final(state, this_round_built)
            if is_last_round and not accumulated and scored_all:
                scored_all.sort(key=lambda x: x[0], reverse=True)
                best_effort = self._build_final_candidates(scored_all[:1])
                accumulated = self._accumulate_final(state, best_effort)
                _log.info(
                    "trace.evaluator.exit.best_effort_adopted",
                    session_id=session_id,
                    best_effort_count=len(accumulated),
                )

            _log.info(
                "trace.evaluator.exit.no_pass_retry",
                session_id=session_id,
                next_retry_count=retry_count + 1,
                partial_added=len(this_round_built),
                accumulated_final=len(accumulated),
                unmet_objectives=unmet,
                feedback_preview=str(feedback)[:200],
            )
            return {
                "final_candidates": accumulated,
                "eval_feedback": feedback,
                "retry_count": retry_count + 1,
            }

        # ── max_try 소진 → 누적된 final_candidates 유지 ─────────────────────
        partial_list.sort(key=lambda x: x[0], reverse=True)
        this_round_built = self._build_final_candidates(partial_list[:5])
        accumulated = self._accumulate_final(state, this_round_built)
        # 누적 후보가 없으면 점수 최상위 FAIL 후보를 best-effort 로 승격합니다.
        if not accumulated and scored_all:
            scored_all.sort(key=lambda x: x[0], reverse=True)
            best_effort = self._build_final_candidates(scored_all[:1])
            accumulated = self._accumulate_final(state, best_effort)
            _log.info(
                "trace.evaluator.exit.best_effort_adopted",
                session_id=session_id,
                best_effort_count=len(accumulated),
            )
        return {
            "final_candidates": accumulated,
            "eval_feedback": None,
            "retry_count": retry_count,
        }

    # ── 내부 로직 ────────────────────────────────────────────────────────────

    def _enrich_metrics(
        self,
        result: dict[str, Any],
        baseline_result: dict[str, Any],
        tuning_objective: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """후보 SQL의 원시 metrics를 baseline 대비 개선율 형태로 정규화합니다.

        tuning_objective에 포함된 metric만 대상으로 before, after,
        improvement_rate, unit을 계산하여 evaluator 내부 점수 계산과
        최종 응답에서 공통으로 사용할 구조를 만듭니다.
        """
        # baseline_result에서 각 metric의 기준값을 추출합니다.
        # Oracle Adapter가 elapsed_time·cpu_time을 ms 단위로 반환하므로 변환 없이 사용합니다.
        baseline_map: dict[str, float] = {}
        for k in _BASELINE_METRICS:
            baseline_map[k] = float(baseline_result.get(k) or 0)

        raw_metrics = result.get("metrics") or {}
        enriched: dict[str, Any] = {}

        for obj in tuning_objective:
            metric = obj["metric"]
            before = baseline_map.get(metric, 0)
            after_data = raw_metrics.get(metric) or {}
            after = after_data.get("after", 0)
            unit = after_data.get("unit", "")
            # 개선율: (baseline - after) / baseline. baseline이 0이면 0.0으로 처리합니다.
            improvement_rate = (
                round((before - after) / before, 3) if before > 0 else 0.0
            )
            enriched[metric] = {
                "before": before,
                "after": after,
                "improvement_rate": improvement_rate,
                "unit": unit,
            }

        return enriched

    def _compute_score(
        self,
        metrics: dict[str, Any],
        tuning_objective: list[dict[str, Any]],
    ) -> float:
        """튜닝 목표 priority를 반영해 후보 SQL의 종합 점수를 계산합니다.

        지수 가중치 2^(max_p - priority)를 사용해 상위 priority 지표에
        훨씬 큰 비중을 부여합니다. priority [1,2,3,4] 기준 비중:
          elapsed_time   (p=1): 8/15 ≈ 53 %
          logical_reads  (p=2): 4/15 ≈ 27 %
          cpu_time       (p=3): 2/15 ≈ 13 %
          physical_reads (p=4): 1/15 ≈  7 %
        """
        if not tuning_objective:
            return 0.0

        # 지수 가중치: 가장 높은 priority(max_p)를 기준으로 2^(max_p - priority) 계산
        max_p = max(obj["priority"] for obj in tuning_objective)
        weights = [2 ** (max_p - obj["priority"]) for obj in tuning_objective]
        total_weight = sum(weights)
        if total_weight == 0:
            return 0.0

        # 가중 평균 개선율을 종합 점수로 반환합니다.
        return (
            sum(
                w * metrics.get(obj["metric"], {}).get("improvement_rate", 0.0)
                for obj, w in zip(tuning_objective, weights)
            )
            / total_weight
        )

    def _compute_verdict(
        self,
        metrics: dict[str, Any],
        tuning_objective: list[dict[str, Any]],
    ) -> str | None:
        """3-tier 판정: PASS / PARTIAL / FAIL / None(검증불가).

        PASS    — 모든 objective max_value 달성.
        PARTIAL — priority=1 metric max_value 달성, 나머지 미달.
        FAIL    — priority=1 metric max_value 미달.
        None    — tuning_objective 가 비어있거나 primary max_value 없음
                  → 검증 불가, 호출자가 별도 경로(즉시 final 승격)로 처리.
        """
        if not tuning_objective:
            return None
        primary = min(tuning_objective, key=lambda o: o.get("priority", 99))
        target_max = primary.get("max_value")
        if target_max is None:
            return None
        after = metrics.get(primary["metric"], {}).get("after", float("inf"))
        if after > target_max:
            return "FAIL"
        all_met = all(
            obj.get("max_value") is None
            or metrics.get(obj["metric"], {}).get("after", float("inf"))
            <= obj["max_value"]
            for obj in tuning_objective
        )
        if all_met:
            return "PASS"

        # logical_reads는 캐시 독립적 지표이므로 다른 objective 미달이어도
        # baseline 대비 개선(improvement_rate > 0)이면 PASS로 간주합니다.
        lr_improvement = metrics.get("logical_reads", {}).get("improvement_rate", 0.0)
        if lr_improvement > 0:
            return "PASS"

        return "PARTIAL"

    def _find_unmet_objectives(
        self,
        best_metrics: dict[str, Any],
        baseline_result: dict[str, Any],
        tuning_objective: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """최우수 후보가 충족하지 못한 튜닝 목표를 찾습니다.

        각 objective의 max_value를 baseline 대비 필요한 개선율로 환산한 뒤,
        best_metrics의 실제 개선율과 비교하여 미달 metric 목록을 반환합니다.
        이 목록이 있으면 retry feedback 생성 조건이 됩니다.
        """
        baseline_map = {k: baseline_result.get(k, 0) for k in _BASELINE_METRICS}
        unmet = []

        for obj in tuning_objective:
            metric = obj["metric"]
            target_max = obj.get("max_value")
            baseline_val = baseline_map.get(metric, 0)

            # max_value가 없거나 baseline이 0이면 목표 검증이 불가능하므로 스킵합니다.
            if target_max is None or baseline_val <= 0:
                continue

            # 필요 개선율: (baseline - target_max) / baseline
            required_rate = (baseline_val - target_max) / baseline_val
            actual_rate = best_metrics.get(metric, {}).get("improvement_rate", 0.0)

            # 실제 개선율이 목표에 미치지 못한 경우 unmet 목록에 추가합니다.
            if actual_rate < required_rate:
                unmet.append(
                    {
                        "metric": metric,
                        "priority": obj["priority"],
                        "unit": obj.get("unit", ""),
                        "target_max": target_max,
                        "required_improvement_rate": round(required_rate, 3),
                        "actual_improvement_rate": actual_rate,
                        "after": best_metrics.get(metric, {}).get(
                            "after", baseline_val
                        ),
                        # critical: priority ≤ _CRITICAL_PRIORITY_THRESHOLD인 지표만 retry 원인으로 처리
                        "is_critical": obj["priority"] <= _CRITICAL_PRIORITY_THRESHOLD,
                    }
                )

        return unmet

    def _build_final_candidates(self, scored: list[tuple]) -> list[dict[str, Any]]:
        """(score, result, metrics) 튜플 리스트에서 final_candidates 구조를 생성합니다."""
        return [
            {
                "plan_id": result.get("plan_id"),
                "strategy": result.get("strategy", ""),
                "reason": result.get("reason", ""),
                "tuning_points": result.get("tuning_points", ""),
                "risk_level": result.get("risk_level", ""),
                "tuned_sql": result.get("tuned_sql", ""),
                "metrics": metrics,
            }
            for _, result, metrics in scored
        ]

    def _accumulate_final(
        self,
        state: dict[str, Any],
        this_round_built: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """매 라운드의 빌드 결과를 기존 누적과 합쳐 dedup 후 상위 5건만 남깁니다.

        매 라운드 partial/PASS/unverified 후보를 final_candidates 에 누적하기 위한
        헬퍼. dedup 키는 plan_id (없으면 strategy+tuned_sql prefix). this_round 가
        먼저 들어가 같은 plan_id 면 최신 라운드 결과로 갱신됩니다. PASS 채택 분기는
        PASS 후보가 앞에 들어가므로 자연스레 위쪽을 차지합니다.
        """
        existing = state.get("final_candidates") or []
        merged: list[dict[str, Any]] = list(this_round_built) + list(existing)
        by_key: dict[str, dict[str, Any]] = {}
        for c in merged:
            key = c.get("plan_id") or (
                f"{c.get('strategy', '')}::{c.get('tuned_sql', '')[:60]}"
            )
            if key not in by_key:
                by_key[key] = c
        return list(by_key.values())[:5]

    async def _generate_retry_feedback(
        self,
        candidate_results: list[dict[str, Any]],
        baseline_result: dict[str, Any],
        tuning_objective: list[dict[str, Any]],
        unmet_objectives: list[dict[str, Any]],
        all_timed_out: bool,
        plan_unchanged_results: list[dict[str, Any]] | None = None,
    ) -> str:
        """Planner가 다음 후보를 만들 때 참고할 retry feedback을 생성합니다.

        이미 시도한 전략, baseline 성능, 튜닝 목표, 미달 지표 또는 전체
        타임아웃 여부를 LLM에 전달합니다. plan_unchanged_results가 있으면
        실행계획이 변경되지 않은 SQL과 그 이유도 함께 전달합니다.
        반환값은 state.eval_feedback에 저장되는 자연어 문자열입니다.
        """
        # 이미 시도한 전략 목록 (중복 제안 방지용)
        tried_strategies = "\n".join(
            f"  - [{r.get('plan_id', '')}] {r.get('strategy', '')}: {r.get('tuned_sql', '')[:80]}..."
            for r in candidate_results
        )
        # 튜닝 목표 요약 문자열
        objectives_summary = "\n".join(
            f"  - {obj.get('metric', '')}: 목표 {obj.get('max_value', '')} {obj.get('unit', '')} "
            f"(priority {obj.get('priority', '')})"
            for obj in tuning_objective
        )

        # 성능 미달 원인 섹션 구성
        if all_timed_out:
            # 모든 후보가 타임아웃된 경우 별도 메시지 사용
            performance_gap = (
                "모든 후보 SQL이 타임아웃 발생으로 성능 측정에 실패하였습니다."
            )
        else:
            # critical/non-critical 미달 지표를 구분해서 섹션 구성합니다.
            critical = [u for u in unmet_objectives if u.get("is_critical")]
            non_critical = [u for u in unmet_objectives if not u.get("is_critical")]

            def _fmt(u: dict) -> str:
                return (
                    f"  - {u['metric']}: 현재 개선율 {u['actual_improvement_rate'] * 100:.1f}% "
                    f"/ 필요 개선율 {u['required_improvement_rate'] * 100:.1f}% "
                    f"(목표 {u['target_max']} {u['unit']}에 미달)"
                )

            sections = []
            if critical:
                sections.append("[필수 달성 지표 — retry 원인]")
                sections.extend(_fmt(u) for u in critical)
            if non_critical:
                sections.append("[보조 지표 — 참고용]")
                sections.extend(_fmt(u) for u in non_critical)
            performance_gap = "\n".join(sections)

        # 실행계획 미변경 섹션: plan_unchanged_results가 있으면 구체적인 SQL과 함께 전달합니다.
        plan_unchanged_section = ""
        if plan_unchanged_results:
            unchanged_items = "\n".join(
                f"  - [{r.get('plan_id', '')}] {r.get('strategy', '')}\n"
                f"    SQL: {r.get('tuned_sql', '')[:120]}..."
                for r in plan_unchanged_results
            )
            plan_unchanged_section = f"""
[실행계획 미변경 후보 — 이 방향은 피하십시오]
아래 SQL들은 Oracle 실행계획이 원본과 동일하여 실질적인 구조 변경이 없었습니다.
같은 힌트나 유사한 접근 방식을 반복하지 마십시오.
{unchanged_items}
→ Oracle이 이미 해당 실행계획을 최적으로 판단하고 있으므로,
  완전히 다른 접근(서브쿼리 재작성, 조인 방식 변경, CTE 도입 등)이 필요합니다.
"""

        messages = [
            SystemMessage(content=EVALUATOR_SYSTEM_PROMPT),
            HumanMessage(
                content=f"""아래는 이번 튜닝 시도 결과입니다. 목표 성능 기준을 충족하지 못했습니다.
Planner가 다음 튜닝 전략을 수립할 수 있도록 구체적인 방향을 제시하십시오.

[튜닝 목표]
{objectives_summary}

[원본 SQL 성능 지표 (baseline)]
  - elapsed_time : {baseline_result.get("elapsed_time", "N/A")}
  - cpu_time     : {baseline_result.get("cpu_time", "N/A")}
  - logical_reads: {baseline_result.get("logical_reads", "N/A")}
  - physical_reads: {baseline_result.get("physical_reads", "N/A")}

[이미 시도한 전략 목록 — 중복 제안 금지]
{tried_strategies}
{plan_unchanged_section}
[미달성 성능 지표]
{performance_gap}

위 정보를 바탕으로 다음을 포함하는 피드백을 작성하십시오:
1. 기존 전략이 효과적이지 않은 이유 분석
2. 아직 시도하지 않은 유망한 튜닝 전략 2~3가지 제안 (구체적인 SQL 힌트, 인덱스 설계, 파티셔닝 전략 등 포함)
3. 우선적으로 집중해야 할 성능 지표와 그 이유"""
            ),
        ]

        response = await self.llm.ainvoke(messages)
        return response.content
