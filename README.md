# tuning_performance_agent

> LangGraph-based Oracle SQL performance tuning agent — LLM candidate generation with 7-layer hallucination prevention
>
> LangGraph 기반 Oracle SQL 성능 튜닝 에이전트 — 7계층 환각 방어 구조를 갖춘 LLM SQL 후보 생성·실행·평가 파이프라인

---

## Overview | 개요

This agent automatically optimizes slow Oracle SQL queries through a **3-node LangGraph pipeline**: generating tuned SQL candidates via LLM, executing them against a real Oracle instance, and evaluating results against performance objectives — with a retry feedback loop until targets are met or the attempt budget is exhausted.

느린 Oracle SQL 쿼리를 자동으로 최적화하는 에이전트입니다. **LangGraph 3-노드 파이프라인**(Planner → Runner → Evaluator)으로 LLM 기반 SQL 후보를 생성하고, 실제 Oracle에서 실행하여 성능 목표 달성 여부를 평가하며, 미달 시 피드백을 생성해 재시도합니다.

Supported tuning strategies | 지원 튜닝 전략:
- **Hint injection** | 힌트 삽입 — `/*+ INDEX / LEADING / USE_NL / ... */`
- **SQL rewriting** | SQL 재작성 — remove index-blocking functions, convert to range conditions
- **Subquery rewriting** | 서브쿼리 재작성 — IN/EXISTS → INNER JOIN or CTE
- **Partition pruning** | 파티션 프루닝 — explicit partition key conditions

---

## Pipeline Architecture | 파이프라인 구조

```
START
  │
  ▼
┌─────────────────────────────────────┐
│  Planner                            │
│  ① Preprocessor  (rule-based)       │
│     SQL parsing, schema binding,    │
│     index matching                  │
│  ② LLM Planner   (GPT-4o, temp=0)  │
│     Multi-strategy candidate gen    │
│  ③ Validator     (rule-based)       │
│     MR-1~6 semantic checks          │
│     + safety / dedup guards         │
└──────────────┬──────────────────────┘
               │ candidate_sqls
               ▼
┌─────────────────────────────────────┐
│  Runner                             │
│  Execute each candidate on Oracle   │
│  SELECT → direct                    │
│  DML    → SAVEPOINT + ROLLBACK      │
│  DDL    → blocked                   │
│  Collect: elapsed / cpu /           │
│           logical_reads / phy_reads │
└──────────────┬──────────────────────┘
               │ runner_results
               ▼
┌─────────────────────────────────────┐
│  Evaluator                          │
│  Score candidates (weighted by      │
│  priority), classify verdict        │
│  PASS / PARTIAL / FAIL / None       │
└──────┬───────────────────┬──────────┘
       │ PASS / budget done│ FAIL + retry available
       ▼                   ▼
   final_candidates    eval_feedback ──▶ Planner (loop)
       │
      END
```

---

## Hallucination Prevention | 환각 방어 7계층

A core challenge in LLM-based SQL generation is that the model may hallucinate non-existent tables/columns, generate DDL that alters the database, or produce SQL that silently changes result set semantics. This agent addresses it with **7 layered defenses**.

LLM 기반 SQL 생성의 핵심 과제는 존재하지 않는 테이블·컬럼 참조, DB를 변경하는 DDL 생성, 결과 셋 의미가 달라지는 SQL 생성 등 다양한 환각입니다. 이를 **7계층 방어 구조**로 처리합니다.

### Layer 1 — Input Schema Binding | 입력 스키마 바인딩

Before calling the LLM, the preprocessor extracts all tables and columns from the original SQL and pins them as constraints in the system prompt. The validator (MR-1) rejects any candidate referencing a new table not present in the original.

LLM 호출 전, 전처리기가 원본 SQL에서 실제 테이블·컬럼을 추출하여 시스템 프롬프트에 고정합니다. 검증기(MR-1)는 원본에 없는 새 테이블 참조 시 해당 후보를 즉시 거부합니다.

### Layer 2 — DDL/DML Prohibition | DDL/DML 명시적 금지

The system prompt explicitly forbids all DDL and DML keywords. The validator double-blocks with a regex pattern (`CREATE / DROP / ALTER / TRUNCATE / INSERT / UPDATE / DELETE / MERGE / GRANT / REVOKE`).

시스템 프롬프트에 DDL/DML 금지 목록을 명시하고, 검증기에서 정규식으로 이중 차단합니다.

### Layer 3 — 6 Semantic Mutation Rules (MR-1 ~ MR-6) | 의미적 변이 규칙

| Rule | Check |
|------|-------|
| MR-1 | No new tables referenced |
| MR-2 | SELECT columns not removed |
| MR-3 | No new OUTER JOIN added (Oracle `(+)` syntax included) |
| MR-4 | WHERE clause not entirely removed |
| MR-5 | GROUP BY columns not removed |
| MR-6 | Aggregate functions not removed |

Additional: HAVING removal forbidden, JOIN ON condition count reduction forbidden, Oracle quoted identifier case consistency enforced.

구현 방식: SQL 파서 라이브러리 없이 Oracle 고유 문법(`(+)`, 힌트 주석 등)에 유연하게 대응하는 정규식 기반 SQL 구조 추출로 검사합니다.

### Layer 4 — SQL Equality & Deduplication | 동등성 검사 및 중복 제거

Candidates identical to the original SQL (whitespace-normalized, case-insensitive) are rejected. Within a single LLM batch, duplicate candidates are also rejected.

원본 SQL과 정규화 후 동일한 후보, 또는 같은 배치 내 중복 후보를 모두 거부합니다.

### Layer 5 — Validator-Dedicated Retry Budget | 검증기 전용 재시도 루프

If all candidates in a batch fail validation, the LLM is re-invoked (up to 3 times) with an explicit hint describing **why** validation failed — discouraging the same mistake.

배치 내 모든 후보가 검증 실패 시, 실패 사유를 명시한 힌트와 함께 최대 3회 LLM을 재호출합니다. 같은 실수 반복을 줄이기 위해 실패 이유를 구체적으로 전달합니다.

### Layer 6 — Execution Plan Change Detection | 실행 계획 무변경 감지

The evaluator compares the execution plan signature (id, operation, object_name tuples) of each candidate against the baseline. Candidates with unchanged plans are flagged and excluded from the retry feedback, with a note to avoid similar hints.

후보 SQL의 실행 계획 시그니처를 베이스라인과 비교합니다. 계획이 바뀌지 않은 후보를 감지하여 재시도 피드백에 "이 방향 힌트는 실행 계획을 바꾸지 못했으므로 피하라"는 정보로 포함합니다.

### Layer 7 — Contextual LLM Retry Feedback | LLM 구조화 피드백

When performance objectives are not met, the evaluator generates LLM-based natural language feedback including:
- Already-tried strategies (avoid repetition)
- Unchanged-plan candidates and their reasons
- Per-metric improvement gap: current rate vs. required rate
- Priority distinction: critical (priority=1) vs. auxiliary metrics

성능 목표 미달 시, Evaluator가 GPT-4o로 구체적인 피드백을 생성합니다. 이미 시도한 전략 목록, 실행 계획 미변경 사실, 지표별 현재 개선율 vs 필요 개선율을 포함하여 단순 재시도가 아닌 실질적인 방향 전환을 유도합니다.

---

## Evaluator Verdict & Scoring | 평가 및 판정

**Weighted scoring** (exponential priority weights):

```
weight(priority) = 2^(max_priority - priority)
score = Σ(weight × improvement_rate) / Σ(weight)
```

Priority-1 metrics carry ~50%+ of the total weight, ensuring critical targets are not sacrificed for secondary metrics.

**3-tier verdict**:

| Verdict | Condition |
|---------|-----------|
| PASS | All objective `max_value` targets achieved |
| PARTIAL | Priority-1 (critical) target achieved; others may be unmet |
| FAIL | Priority-1 target not achieved |
| None | No `tuning_objective` set → adopt immediately, no retry |

**Decision tree**:
1. PASS candidates exist → adopt top 5 by score, end
2. Unverified (None verdict) candidates exist → adopt immediately, end
3. Retry budget remaining → generate feedback, loop to Planner
4. Budget exhausted → adopt best FAIL candidate (graceful degradation), end

---

## Runner: Safe Execution | 안전 실행 계층

| SQL Type | Execution Strategy |
|----------|--------------------|
| SELECT / WITH | Direct execution |
| DML (INSERT/UPDATE/DELETE/MERGE) | SAVEPOINT → execute → **ROLLBACK** |
| DDL | **Blocked** (Oracle DDL causes implicit COMMIT, cannot be isolated) |

Metrics collected per candidate: `elapsed_time` (ms), `cpu_time` (ms), `logical_reads` (blocks), `physical_reads` (blocks), execution plan rows.

---

## State Channels | 상태 채널

```python
# Key fields in TuningState (TypedDict)
sql_query             # original SQL
tuning_points         # list[str] — e.g., ["힌트 삽입", "SQL 재작성 (기존 인덱스 활용)"]
tuning_objective      # list[dict] — metric / priority / max_value / unit
max_try               # int — max Planner-Evaluator retry rounds
schema_meta           # SchemaMeta — tables, columns, indexes
baseline_result       # dict — before metrics for comparison
normalized_bottleneck_type  # str — FULL_TABLE_SCAN / BAD_JOIN_ORDER / ...

candidate_sqls        # Planner → Runner
runner_results        # Runner → Evaluator
final_candidates      # Evaluator → caller
eval_feedback         # Evaluator → Planner (retry trigger, None = end)
retry_count           # incremented by Evaluator each round
```

---

## Key Design Principles | 설계 원칙

**No silent defaults** — Any missing input or processing failure raises an explicit error or warning. No implicit fallback values.

**Graceful degradation** — If `max_try` is exhausted without a PASS/PARTIAL candidate, the best available FAIL candidate is returned rather than an empty result.

**DB state preservation** — DML candidates are always rolled back after measurement. DDL is blocked at the runner level. The database is never modified as a side effect of tuning.

**Deterministic LLM** — Both Planner and Evaluator use `temperature=0` to minimize variance across retry rounds.

---

## File Structure | 파일 구조

```
agents/tuning_performance/
├── graph.py                 # LangGraph StateGraph (3 nodes + routing)
├── state.py                 # TuningState TypedDict
├── planner.py               # PlannerAgent (preprocessor → LLM → validator)
├── planner_prompt.py        # LLM system prompt for candidate generation
├── planner_tools.py         # SQL parsing, MR validation utilities
├── runner.py                # SQL execution + Oracle metrics collection
├── runner_prompt.py         # LLM template for teardown SQL (DML scaffolding)
├── evaluator.py             # EvaluatorAgent (scoring, verdict, feedback)
├── evaluator_prompt.py      # LLM system prompt for retry feedback
├── bottleneck_classifier.py # Normalize bottleneck type → tuning point mapping
└── test.py                  # Integration test
```
