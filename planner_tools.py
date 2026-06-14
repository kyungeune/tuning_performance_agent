"""
@className   : planner_tools
@description : PlannerAgent에서 사용하는 SQL 전처리, 스키마 필터링, 후보 SQL 검증 Tool 모듈입니다.

@modification : 2026.05.06(Kyungeun Shin) TuningState 기준 Planner Tool 재정리
@modification : 2026.05.25(Kyungeun Shin) Rule-based Preprocessor/Validator 함수 추가

@author Kyungeun Shin
@Date 2026.05.06
@version 2.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.05.06      Kyungeun Shin        TuningState 기준 Planner Tool 재정리
2026.05.25      Kyungeun Shin        extract_sql_components, match_indexes, build_planner_schema_meta,
                                     compute_alignment, validate_candidate_sqls 추가

Copyright (C) by Miracle All right reserved.
"""

from __future__ import annotations

import json
import re
from typing import Any

# ==============================
# 상수
# ==============================

# agent_id → DBMS 타입·버전 매핑입니다.
# 새 DBMS를 추가할 때는 이 dict에만 항목을 추가하면 됩니다.
_AGENT_DBMS_MAP: dict[int, dict[str, str]] = {
    1: {"dbms_type": "ORACLE", "dbms_version": "19c"},
}


def get_dbms_info(agent_id: int) -> dict[str, str]:
    """agent_id에 해당하는 DBMS 타입과 버전을 반환합니다.

    매핑이 없는 agent_id면 빈 dict를 반환합니다.
    """
    return _AGENT_DBMS_MAP.get(agent_id, {})


# Validator에서 차단할 위험 SQL 키워드 패턴입니다.
# LLM이 생성한 후보 SQL에 이 키워드가 포함되면 즉시 rejected로 분류합니다.
DANGEROUS_SQL_PATTERN = re.compile(
    r"\b(DROP|TRUNCATE|DELETE|UPDATE|MERGE|ALTER|GRANT|REVOKE|INSERT)\b",
    re.IGNORECASE,
)

# 집계 함수 탐지용 패턴입니다 (MR-6 검증에 사용).
_AGG_FUNC_PATTERN = re.compile(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", re.IGNORECASE)

# SQL 키워드 집합입니다. 테이블명/컬럼명 파싱 시 키워드를 오탐 제외하는 데 사용합니다.
_SQL_KEYWORD_SET = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "JOIN",
        "INNER",
        "LEFT",
        "RIGHT",
        "OUTER",
        "FULL",
        "CROSS",
        "ON",
        "AND",
        "OR",
        "NOT",
        "IN",
        "IS",
        "NULL",
        "GROUP",
        "ORDER",
        "BY",
        "HAVING",
        "UNION",
        "ALL",
        "DISTINCT",
        "WITH",
        "AS",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "SET",
        "INTO",
        "VALUES",
        "NATURAL",
    }
)


# ==============================
# 공통 유틸
# ==============================


def _safe_list(value: Any) -> list[Any]:
    """값이 list이면 그대로, 아니면 빈 리스트를 반환합니다."""
    return value if isinstance(value, list) else []


def _safe_dict(value: Any) -> dict[str, Any]:
    """값이 dict이면 그대로, 아니면 빈 dict를 반환합니다."""
    return value if isinstance(value, dict) else {}


def _safe_str(value: Any) -> str:
    """값을 문자열로 변환하고 앞뒤 공백을 제거합니다."""
    return str(value or "").strip()


def _json_dumps(payload: dict[str, Any]) -> str:
    """dict를 ensure_ascii=False JSON 문자열로 직렬화합니다."""
    return json.dumps(payload, ensure_ascii=False, default=str)


def _extract_json_object(text: str) -> dict[str, Any]:
    """LLM 응답 문자열에서 최상위 JSON object를 추출합니다.

    LLM이 응답을 ```json ... ``` 블록으로 감싸는 경우가 많아 먼저 코드블록을 제거합니다.
    이후 json.loads를 시도하고, 실패하면 정규식으로 { ... } 패턴을 찾아 재시도합니다.
    """
    cleaned = text.strip()
    # ```json ... ``` 또는 ``` ... ``` 코드 블록 제거
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"```$", "", cleaned).strip()
    try:
        # 정상적인 JSON이면 바로 파싱합니다.
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        pass
    # JSON 파싱 실패 시 { ... } 패턴을 정규식으로 찾아 재시도합니다.
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


# ==============================
# Stage 1: Rule-based Preprocessor
# ==============================


def extract_sql_components(sql: str) -> dict[str, Any]:
    """SQL 문장에서 구조 정보를 추출합니다.

    추출 항목:
      sql_structure   : SELECT/FROM/JOIN/WHERE/GROUP BY/ORDER BY/HAVING 유무 및 JOIN 수
      used_tables     : FROM/JOIN에서 사용된 실제 테이블명 목록 (CTE 제외)
      used_columns    : 테이블별 사용 컬럼 목록 (alias.column 패턴 기반)
      cte_names       : WITH 절에서 정의된 CTE 이름 목록
      table_aliases   : {alias → table_name} 매핑 dict
      column_aliases  : {alias → 원본 표현식} 매핑 dict
    """
    # ── 1. CTE 이름 추출 ─────────────────────────────────────────────────────
    # WITH ... SELECT 패턴에서 WITH 블록을 추출한 뒤 "name AS (" 패턴으로 CTE명을 파싱합니다.
    with_block_match = re.search(
        r"(?i)\bWITH\b\s+(.*?)\s*(?=\bSELECT\b)",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    cte_names: list[str] = []
    if with_block_match:
        cte_names = [
            m.upper()
            for m in re.findall(
                r"(\w+)\s+AS\s*\(", with_block_match.group(1), re.IGNORECASE
            )
        ]

    # ── 2. FROM/JOIN에서 테이블명과 alias 추출 ───────────────────────────────
    # "FROM table alias" 또는 "JOIN table AS alias" 패턴을 매칭합니다.
    table_alias_pattern = re.compile(
        r"(?:FROM|JOIN)\s+(\w+)\s*(?:AS\s+)?(\w+)?",
        re.IGNORECASE,
    )
    table_aliases: dict[str, str] = {}
    used_tables: list[str] = []

    for m in table_alias_pattern.finditer(sql):
        tbl = m.group(1).upper()
        alias_raw = m.group(2)
        # SQL 키워드(ON, WHERE 등)가 테이블명으로 잘못 매칭되는 것을 방지합니다.
        if tbl in _SQL_KEYWORD_SET:
            continue
        # CTE가 아닌 실제 테이블만 used_tables에 추가합니다.
        if tbl not in cte_names and tbl not in used_tables:
            used_tables.append(tbl)
        # alias가 있고 키워드가 아닌 경우에만 매핑합니다.
        if alias_raw:
            alias = alias_raw.upper()
            if alias not in _SQL_KEYWORD_SET:
                table_aliases[alias] = tbl

    # ── 3. SELECT 절에서 컬럼 alias 추출 ─────────────────────────────────────
    # "expr AS alias" 또는 "expr alias" 패턴으로 SELECT 절의 alias를 파싱합니다.
    select_match = re.search(
        r"(?i)\bSELECT\b(.*?)\bFROM\b", sql, re.DOTALL | re.IGNORECASE
    )
    column_aliases: dict[str, str] = {}
    if select_match:
        select_clause = select_match.group(1)
        for m in re.finditer(
            r"(\w+(?:\.\w+)?|\w+\s*\(.*?\))\s+(?:AS\s+)?(\w+)\s*(?:,|$)",
            select_clause,
            re.IGNORECASE,
        ):
            alias = m.group(2).upper()
            expr = m.group(1).strip()
            # SQL 키워드를 alias로 잘못 파싱하지 않도록 제외합니다.
            if alias not in _SQL_KEYWORD_SET:
                column_aliases[alias] = expr

    # ── 4. "alias.column" 패턴으로 used_columns 수집 ─────────────────────────
    # SQL 전체에서 "qualifier.column" 형태를 찾아 실제 테이블명으로 역매핑합니다.
    used_columns: dict[str, list[str]] = {}
    for m in re.finditer(r"(\w+)\.(\w+)", sql):
        qualifier = m.group(1).upper()
        col = m.group(2).upper()
        # alias → 실제 테이블명으로 역매핑합니다. alias 없으면 qualifier 그대로 사용합니다.
        actual_table = table_aliases.get(qualifier, qualifier)
        if actual_table in _SQL_KEYWORD_SET:
            continue
        if actual_table not in used_columns:
            used_columns[actual_table] = []
        if col not in used_columns[actual_table]:
            used_columns[actual_table].append(col)

    # ── 5. SQL 구조 플래그 계산 ───────────────────────────────────────────────
    # 각 절의 유무를 bool로 저장해 LLM Planner가 SQL 복잡도를 판단하는 데 사용합니다.
    sql_upper = sql.upper()
    sql_structure: dict[str, Any] = {
        "has_select": bool(re.search(r"\bSELECT\b", sql_upper)),
        "has_from": bool(re.search(r"\bFROM\b", sql_upper)),
        "has_join": bool(re.search(r"\bJOIN\b", sql_upper)),
        "has_where": bool(re.search(r"\bWHERE\b", sql_upper)),
        "has_group_by": bool(re.search(r"\bGROUP\s+BY\b", sql_upper)),
        "has_order_by": bool(re.search(r"\bORDER\s+BY\b", sql_upper)),
        "has_having": bool(re.search(r"\bHAVING\b", sql_upper)),
        "has_subquery": bool(re.search(r"\(\s*SELECT\b", sql_upper)),
        "has_cte": bool(cte_names),
        "join_count": len(re.findall(r"\bJOIN\b", sql_upper)),
    }

    return {
        "sql_structure": sql_structure,
        "used_tables": used_tables,
        "used_columns": used_columns,
        "cte_names": cte_names,
        "table_aliases": table_aliases,
        "column_aliases": column_aliases,
    }


def match_indexes(
    used_tables: list[str],
    used_columns: dict[str, list[str]],
    schema_meta: dict[str, Any],
) -> list[dict[str, Any]]:
    """쿼리에서 사용된 테이블/컬럼과 관련된 기존 인덱스를 필터링합니다.

    인덱스 선택 조건:
      1) 인덱스의 table_name이 used_tables에 포함되어야 합니다.
      2) 인덱스의 컬럼 집합과 used_columns 집합이 교집합을 가져야 합니다.
         (인덱스 컬럼이 비어 있으면 조건 없이 포함합니다.)
    """
    indexes = _safe_list(schema_meta.get("indexes"))
    matched: list[dict[str, Any]] = []
    used_tables_upper = {t.upper() for t in used_tables}

    for idx in indexes:
        if not isinstance(idx, dict):
            continue
        idx_table = str(idx.get("table_name", "")).upper()
        # 쿼리에서 사용하지 않는 테이블의 인덱스는 제외합니다.
        if idx_table not in used_tables_upper:
            continue
        # 인덱스 컬럼과 쿼리 컬럼의 교집합이 있어야 관련 인덱스로 판단합니다.
        idx_cols = {str(c).upper() for c in _safe_list(idx.get("columns"))}
        query_cols = {c.upper() for c in used_columns.get(idx_table, [])}
        if not idx_cols or idx_cols & query_cols:
            matched.append(idx)

    return matched


def compute_alignment(
    selected: list[str],
    recommended: list[str],
    bottleneck_type: str,
) -> dict[str, Any]:
    """사용자가 선택한 튜닝포인트와 병목 기반 추천 튜닝포인트의 정렬 상태를 계산합니다.

    정렬 상태(alignment_status) 분류:
      ALIGNED  : selected가 recommended의 부분집합 (완전 일치)
      PARTIAL  : selected와 recommended가 일부 겹침 (부분 일치)
      MISMATCH : 겹치는 항목 없음 또는 selected가 비어있음

    MISMATCH이면 LLM Planner에게 병목 기반 최우선 포인트를 경고 메시지로 전달합니다.
    """
    selected_set = set(selected)
    recommended_set = set(recommended)
    overlap = selected_set & recommended_set  # 교집합

    warnings: list[str] = []

    if not selected_set or not overlap:
        # 선택 없음 또는 교집합 없음 → MISMATCH
        alignment_status = "MISMATCH"
        alignment_reason = (
            f"선택된 튜닝포인트({', '.join(selected) or '없음'})가 "
            f"{bottleneck_type} 병목의 권장 튜닝포인트에 포함되지 않습니다."
        )
        best_match = recommended[0] if recommended else "힌트 삽입"
        # Planner에게 권장 튜닝포인트를 우선 고려하도록 경고합니다.
        warnings.append(
            f"현재 병목은 {bottleneck_type}으로 분석되었습니다. "
            f"{best_match}을(를) 우선 고려하는 것을 권장합니다."
        )
    elif overlap == selected_set:
        # 선택한 모든 포인트가 권장에 포함 → ALIGNED
        alignment_status = "ALIGNED"
        alignment_reason = f"선택된 튜닝포인트가 {bottleneck_type} 병목의 권장 튜닝포인트에 포함됩니다."
    else:
        # 일부만 겹침 → PARTIAL
        alignment_status = "PARTIAL"
        alignment_reason = (
            f"선택된 튜닝포인트 중 {', '.join(overlap)}이(가) 권장 포인트에 포함됩니다. "
            f"나머지 {', '.join(selected_set - overlap)}은 권장 범위 외입니다."
        )

    return {
        "alignment_status": alignment_status,
        "alignment_reason": alignment_reason,
        "planner_warnings": warnings,
    }


# ==============================
# Stage 3: Rule-based Validator
# ==============================

# ── MR 검증용 헬퍼 ─────────────────────────────────────────────────────────────


def _extract_select_clause(sql: str) -> str:
    """첫 번째 SELECT ... FROM 사이의 절을 추출합니다.

    MR-2 검증에서 SELECT 컬럼 목록을 비교하기 위해 사용합니다.
    """
    m = re.search(r"\bSELECT\b(.*?)\bFROM\b", sql, re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _extract_select_column_names(select_clause: str) -> set[str]:
    """SELECT 절에서 컬럼명/식별자 집합을 추출합니다.

    SELECT *이면 {"*"}를 반환합니다.
    "expr AS alias" 패턴에서는 alias를 제거하고 마지막 식별자를 추출합니다.
    """
    if re.search(r"\*", select_clause):
        return {"*"}
    names: set[str] = set()
    for item in select_clause.split(","):
        # "AS alias" 부분을 제거합니다.
        item = re.sub(r"\bAS\s+\w+\s*$", "", item.strip(), flags=re.IGNORECASE).strip()
        m = re.search(r"(\w+)\s*$", item)
        # SQL 키워드는 컬럼명이 아니므로 제외합니다.
        if m and m.group(1).upper() not in _SQL_KEYWORD_SET:
            names.add(m.group(1).upper())
    return names


def _count_where_and_conditions(sql: str) -> int:
    """WHERE 절의 AND 연결 조건 수를 반환합니다.

    BETWEEN...AND 패턴은 조건 AND가 아니므로 카운트에서 제외합니다.
    WHERE 절이 없으면 0을 반환합니다.
    """
    m = re.search(
        r"\bWHERE\b(.*?)(?:\bGROUP\s+BY\b|\bORDER\s+BY\b|\bHAVING\b|\bUNION\b|$)",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return 0
    # BETWEEN...AND를 플레이스홀더로 치환해 실제 조건 AND만 카운트합니다.
    clause = re.sub(
        r"\bBETWEEN\b.+?\bAND\b",
        "BETWEEN_EXPR",
        m.group(1),
        flags=re.IGNORECASE | re.DOTALL,
    )
    # AND 개수 + 1 = 조건 개수 (A AND B → 조건 2개)
    return len(re.findall(r"\bAND\b", clause, re.IGNORECASE)) + 1


def _extract_group_by_columns(sql: str) -> set[str]:
    """GROUP BY 절에서 컬럼명 집합을 추출합니다.

    GROUP BY 절이 없으면 빈 set을 반환합니다.
    """
    m = re.search(
        r"\bGROUP\s+BY\b(.*?)(?:\bHAVING\b|\bORDER\s+BY\b|\bUNION\b|$)",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return set()
    cols: set[str] = set()
    for item in m.group(1).split(","):
        id_m = re.search(r"(\w+)\s*$", item.strip())
        # SQL 키워드는 컬럼명이 아니므로 제외합니다.
        if id_m and id_m.group(1).upper() not in _SQL_KEYWORD_SET:
            cols.add(id_m.group(1).upper())
    return cols


def _extract_aggregate_functions(sql: str) -> set[str]:
    """SQL에서 사용된 집계 함수 종류(SUM/COUNT/AVG/MIN/MAX)를 추출합니다.

    MR-6 검증에서 집계 함수 변경 여부를 판단할 때 사용합니다.
    """
    return {f.upper() for f in _AGG_FUNC_PATTERN.findall(sql)}


# ── MR 검증 함수 ────────────────────────────────────────────────────────────────


def _mr2_check_select_columns(original_sql: str, candidate_sql: str) -> str | None:
    """MR-2: 후보 SQL은 원본 SQL의 SELECT 결과 컬럼을 삭제하면 안 됩니다.

    원본에 SELECT *가 있거나 SELECT 컬럼이 없으면 검증을 스킵합니다.
    위반 시 제거된 컬럼 목록을 포함하는 에러 메시지를 반환합니다.
    """
    orig_cols = _extract_select_column_names(_extract_select_clause(original_sql))
    # SELECT * 또는 컬럼을 파싱하지 못한 경우 검증 불가 → 통과
    if "*" in orig_cols or not orig_cols:
        return None
    cand_cols = _extract_select_column_names(_extract_select_clause(candidate_sql))
    # 후보가 SELECT *이면 모든 컬럼 포함으로 간주해 통과
    if "*" in cand_cols:
        return None
    removed = orig_cols - cand_cols
    if removed:
        return f"SELECT 컬럼이 제거되었습니다: {', '.join(sorted(removed))}"
    return None


def _mr4_check_where_weakening(original_sql: str, candidate_sql: str) -> str | None:
    """MR-4: 후보 SQL은 원본 SQL의 WHERE 절 자체를 제거하면 안 됩니다.

    WHERE 절이 완전히 제거된 경우만 차단합니다.
    AND 조건 수 감소는 서브쿼리→JOIN 변환 등 의미상 동등한 재작성에서
    오탐이 많아 검사하지 않습니다.
    """
    orig_upper = original_sql.upper()
    cand_upper = candidate_sql.upper()
    if re.search(r"\bWHERE\b", orig_upper) and not re.search(r"\bWHERE\b", cand_upper):
        return "WHERE 절이 제거되었습니다."
    return None


def _mr5_check_group_by_change(original_sql: str, candidate_sql: str) -> str | None:
    """MR-5: 후보 SQL은 원본 SQL의 GROUP BY 기준을 바꾸면 안 됩니다.

    원본 GROUP BY 컬럼이 후보에서 제거된 경우 에러를 반환합니다.
    GROUP BY가 없는 원본 SQL은 검증을 스킵합니다.
    """
    orig_cols = _extract_group_by_columns(original_sql)
    if not orig_cols:
        return None  # 원본에 GROUP BY 없으면 검증 불필요
    removed = orig_cols - _extract_group_by_columns(candidate_sql)
    if removed:
        return f"GROUP BY 컬럼이 제거되었습니다: {', '.join(sorted(removed))}"
    return None


def _mr6_check_aggregate_change(original_sql: str, candidate_sql: str) -> str | None:
    """MR-6: 후보 SQL은 원본 SQL의 집계 함수를 바꾸면 안 됩니다.

    원본에 있던 집계 함수(SUM/COUNT/AVG/MIN/MAX)가 후보에서 제거된 경우 에러를 반환합니다.
    원본에 집계 함수가 없으면 검증을 스킵합니다.
    """
    orig_aggs = _extract_aggregate_functions(original_sql)
    if not orig_aggs:
        return None  # 원본에 집계 함수 없으면 검증 불필요
    removed = orig_aggs - _extract_aggregate_functions(candidate_sql)
    if removed:
        return f"집계 함수가 제거되었습니다: {', '.join(sorted(removed))}"
    return None


def _run_mr_checks(original_sql: str, candidate_sql: str) -> list[dict[str, Any]]:
    """MR-2/4/5/6을 순서대로 실행하고 각 MR별 결과 목록을 반환합니다.

    반환 형식:
      [{"mr_id": "MR-2", "description": "...", "passed": True, "message": ""}, ...]
    """
    checks = [
        (
            "MR-2",
            "SELECT 컬럼 삭제 금지",
            _mr2_check_select_columns(original_sql, candidate_sql),
        ),
        (
            "MR-4",
            "WHERE 조건 완화 금지",
            _mr4_check_where_weakening(original_sql, candidate_sql),
        ),
        (
            "MR-5",
            "GROUP BY 기준 변경 금지",
            _mr5_check_group_by_change(original_sql, candidate_sql),
        ),
        (
            "MR-6",
            "집계 함수 변경 금지",
            _mr6_check_aggregate_change(original_sql, candidate_sql),
        ),
    ]
    # msg가 None이면 통과(passed=True), 문자열이면 실패(passed=False)
    return [
        {
            "mr_id": mr_id,
            "description": desc,
            "passed": msg is None,
            "message": msg or "",
        }
        for mr_id, desc, msg in checks
    ]


def _extract_tables_from_sql(sql: str, cte_names: list[str]) -> set[str]:
    """후보 SQL에서 FROM/JOIN에 사용된 테이블명을 추출합니다.

    schema.table 형태에서 스키마 접두사를 제거하고 테이블명만 추출합니다.
    CTE 이름과 SQL 키워드는 제외합니다.
    MR-1 검증(테이블 범위 준수)에서 신규 테이블 탐지에 사용합니다.
    """
    cte_upper = {c.upper() for c in cte_names}
    tables: set[str] = set()
    for m in re.finditer(r"(?:FROM|JOIN)\s+(?:\w+\.)?(\w+)", sql, re.IGNORECASE):
        tbl = m.group(1).upper()
        if tbl not in _SQL_KEYWORD_SET and tbl not in cte_upper:
            tables.add(tbl)
    return tables


def _count_outer_joins(sql: str) -> int:
    """SQL의 OUTER JOIN 수를 반환합니다.

    명시적 LEFT/RIGHT/FULL OUTER JOIN과 Oracle implicit (+) 문법을 모두 카운트합니다.
    (+) 문법은 explicit LEFT JOIN으로 변환 시 동등한 의미이므로 함께 카운트해야
    MR-3가 의미상 동등한 변환을 오탐하지 않습니다.
    """
    explicit = len(re.findall(
        r"\b(?:LEFT|RIGHT|FULL)\s+(?:OUTER\s+)?JOIN\b", sql, re.IGNORECASE
    ))
    # Oracle (+) outer join: 각 조건에 (+)가 붙은 개수를 카운트합니다.
    implicit = len(re.findall(r"\(\s*\+\s*\)", sql))
    return explicit + implicit


def _check_new_join(original_sql: str, candidate_sql: str) -> bool:
    """후보 SQL에 원본보다 OUTER JOIN이 많아졌는지 확인합니다.

    INNER JOIN 추가는 결과를 제한하므로 허용합니다 (IN 서브쿼리 → JOIN 변환 등).
    LEFT/RIGHT/FULL OUTER JOIN 추가 및 Oracle (+) 문법 변환만 MR-3 위반으로 처리합니다.
    Oracle (+) → explicit LEFT JOIN 변환은 의미상 동등하므로 오탐 방지를 위해
    원본의 (+) 수도 outer join 카운트에 포함합니다.
    """
    return _count_outer_joins(candidate_sql) > _count_outer_joins(original_sql)


def _extract_quoted_identifiers(sql: str) -> set[str]:
    """SQL에서 큰따옴표로 감싸인 식별자를 추출합니다 (원본 대소문자 유지).

    힌트 주석(/*+ ... */) 내부의 따옴표는 Oracle 식별자가 아니므로 제외합니다.
    """
    sql_no_hints = re.sub(r"/\*\+.*?\*/", "", sql, flags=re.DOTALL)
    return set(re.findall(r'"([^"]+)"', sql_no_hints))


def _check_quoted_identifier_case(original_sql: str, candidate_sql: str) -> str | None:
    """Oracle 따옴표 식별자 일관성을 검사합니다.

    Oracle에서 따옴표 없는 식별자는 내부적으로 대문자로 처리되지만,
    큰따옴표 식별자는 대소문자를 그대로 구분합니다.
    두 가지 위반 패턴을 탐지합니다:
      1) 원본의 따옴표 식별자가 후보에서 대소문자가 다른 따옴표 식별자로 변경된 경우
         e.g. 원본 "Orders" → 후보 "ORDERS" 또는 "orders"
      2) 원본의 비대문자 따옴표 식별자에서 따옴표가 제거된 경우
         e.g. 원본 "Orders" → 후보 ORDERS (따옴표 제거 시 Oracle은 다른 객체로 인식)
         단, 순수 대문자 식별자("ORDERS")는 따옴표 제거해도 동일 객체이므로 허용합니다.
    """
    orig_quoted = _extract_quoted_identifiers(original_sql)
    if not orig_quoted:
        return None  # 원본에 따옴표 식별자가 없으면 검증 불필요

    cand_quoted = _extract_quoted_identifiers(candidate_sql)
    violations: list[str] = []

    for ident in orig_quoted:
        if ident in cand_quoted:
            continue  # 동일하게 유지됨 → OK

        # 대소문자만 다른 따옴표 버전이 후보에 있는지 확인
        case_variants = [
            q for q in cand_quoted if q.upper() == ident.upper() and q != ident
        ]
        if case_variants:
            violations.append(
                f'"{ident}" → "{case_variants[0]}" (따옴표 식별자 대소문자 변경)'
            )
            continue

        # 따옴표가 제거됐고 원본이 순수 대문자가 아닌 경우 → 다른 객체가 됨
        if ident != ident.upper():
            violations.append(f'"{ident}"의 따옴표 제거로 대소문자 구분이 소실됩니다.')

    if violations:
        return f"Oracle 따옴표 식별자 불일치: {'; '.join(violations)}"
    return None


def validate_candidate_sqls(
    candidate_sqls: list[dict[str, Any]],
    used_tables: list[str],
    cte_names: list[str],
    used_columns: dict[str, list[str]],
    original_sql: str,
    schema_meta: dict[str, Any],
) -> dict[str, Any]:
    """LLM이 만든 candidate_sqls를 Rule-based 및 MR 기반으로 검증합니다.

    검증 항목:
      안전성 차단: DROP/TRUNCATE/DELETE/UPDATE 등 위험 키워드 포함 시 즉시 차단
      원본 동일 차단: 공백/대소문자 정규화 후 원본 SQL과 동일한 후보 차단
      후보 간 중복 차단: 이미 통과한 후보와 동일한 SQL 차단
      MR-1: 테이블 범위 준수 — 원본 SQL + schema_meta 테이블 외 사용 금지
      MR-2: SELECT 컬럼 삭제 금지
      MR-3: JOIN 신규 생성 금지
      MR-4: WHERE 조건 완화 금지
      MR-5: GROUP BY 기준 변경 금지
      MR-6: 집계 함수 변경 금지
      추가: HAVING 절 제거 금지, JOIN ON 조건 감소 금지, Oracle 따옴표 식별자 대소문자 일관성

    반환:
      validation_results      : 후보별 통과/실패 + 오류 목록
      valid_candidate_sqls    : 모든 검증을 통과한 후보 목록
      rejected_candidate_sqls : 하나 이상의 검증에 실패한 후보 목록
      mr_validation_results   : 후보별 MR 항목별 상세 결과
      validator_status        : "SUCCESS"(통과 후보 ≥ 1) / "FAIL"(0개)
    """
    # 검증에 사용할 허용 테이블 집합 구성
    used_tables_upper = {t.upper() for t in used_tables}
    all_known_tables = used_tables_upper | {c.upper() for c in cte_names}
    # schema_meta의 테이블도 허용 범위에 포함합니다 (LLM이 스키마 내 다른 테이블을 쓸 수 있음).
    schema_tables = {
        str(t.get("table_name", "")).upper()
        for t in _safe_list(schema_meta.get("tables"))
        if isinstance(t, dict)
    }
    # 원본 SQL 전체(서브쿼리 포함)에서 테이블을 추출해 allowed에 추가합니다.
    # 서브쿼리 테이블을 외부 FROM절로 이동(서브쿼리 → JOIN 변환)할 때
    # "새 테이블"로 오탐되는 MR-1 false positive를 방지합니다.
    orig_sql_tables = _extract_tables_from_sql(original_sql, cte_names)
    all_allowed = all_known_tables | schema_tables | orig_sql_tables
    orig_upper = original_sql.upper()

    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    mr_validation_results: list[dict[str, Any]] = []
    # 원본 SQL 정규화 기준값 — 공백/줄바꿈을 단일 스페이스로, 대소문자 무시.
    # 원본 동일 체크와 후보 간 중복 체크에 공통으로 사용합니다.
    seen_sql_norms: set[str] = set()

    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", s.strip()).upper()

    orig_norm = _norm(original_sql)

    for candidate in candidate_sqls:
        if not isinstance(candidate, dict):
            continue
        cid = candidate.get("plan_id", "?")
        tuned_sql = str(candidate.get("tuned_sql", "")).strip()
        errors: list[str] = []
        candidate_mr: list[dict[str, Any]] = []

        # tuned_sql이 비어있으면 즉시 rejected로 분류합니다.
        if not tuned_sql:
            errors.append("tuned_sql이 비어 있습니다.")
            rejected.append(candidate)
            results.append({"plan_id": cid, "passed": False, "errors": errors})
            mr_validation_results.append(
                {"plan_id": cid, "mr_results": [], "passed": False}
            )
            continue

        # ── 원본 SQL과 동일 여부 체크 ─────────────────────────────────────────
        # LLM이 튜닝 없이 원본 SQL을 그대로 반환하는 경우를 차단합니다.
        # 차단된 후보는 planner 재시도 루프에서 LLM이 다른 전략으로 재생성합니다.
        tuned_norm = _norm(tuned_sql)
        if tuned_norm == orig_norm:
            errors.append("tuned_sql이 원본 SQL과 동일합니다. 실질적인 변경이 없습니다.")
            rejected.append(candidate)
            results.append({"plan_id": cid, "passed": False, "errors": errors})
            mr_validation_results.append(
                {"plan_id": cid, "mr_results": [], "passed": False}
            )
            continue

        # ── 후보 간 중복 체크 ─────────────────────────────────────────────────
        # 이미 통과한 후보와 동일한 SQL이 생성된 경우 차단합니다.
        # 여러 전략이 같은 SQL로 수렴하는 경우를 방지합니다.
        if tuned_norm in seen_sql_norms:
            errors.append("tuned_sql이 이미 생성된 다른 후보와 동일합니다.")
            rejected.append(candidate)
            results.append({"plan_id": cid, "passed": False, "errors": errors})
            mr_validation_results.append(
                {"plan_id": cid, "mr_results": [], "passed": False}
            )
            continue
        seen_sql_norms.add(tuned_norm)

        # ── 안전성 차단 (MR 범위 밖) ──────────────────────────────────────────
        # DROP/TRUNCATE/DELETE 등 위험 키워드가 포함된 후보는 즉시 차단합니다.
        if DANGEROUS_SQL_PATTERN.search(tuned_sql):
            matched = DANGEROUS_SQL_PATTERN.search(tuned_sql)
            errors.append(
                f"위험 키워드가 포함되어 있습니다: {matched.group(0) if matched else ''}"
            )

        # ── MR-1: 테이블 범위 준수 ────────────────────────────────────────────
        # 원본 SQL 또는 schema_meta에 없는 새 테이블을 사용하면 MR-1 위반입니다.
        new_tables = _extract_tables_from_sql(tuned_sql, cte_names) - all_allowed
        mr1_msg = (
            f"원본에 없는 테이블이 사용되었습니다: {', '.join(sorted(new_tables))}"
            if new_tables
            else None
        )
        candidate_mr.append(
            {
                "mr_id": "MR-1",
                "description": "테이블 범위 준수",
                "passed": mr1_msg is None,
                "message": mr1_msg or "",
            }
        )
        if mr1_msg:
            errors.append(mr1_msg)

        # ── MR-3: JOIN 신규 생성 금지 ─────────────────────────────────────────
        # 원본보다 JOIN 수가 늘어난 경우 MR-3 위반입니다.
        mr3_msg = None
        if _check_new_join(original_sql, tuned_sql):
            orig_j = len(re.findall(r"\bJOIN\b", original_sql, re.IGNORECASE))
            cand_j = len(re.findall(r"\bJOIN\b", tuned_sql, re.IGNORECASE))
            mr3_msg = f"JOIN이 {cand_j - orig_j}개 추가되었습니다."
        candidate_mr.append(
            {
                "mr_id": "MR-3",
                "description": "JOIN 신규 생성 금지",
                "passed": mr3_msg is None,
                "message": mr3_msg or "",
            }
        )
        if mr3_msg:
            errors.append(mr3_msg)

        # ── MR-2, 4, 5, 6 (공통 MR 검증 함수로 처리) ─────────────────────────
        mr_results = _run_mr_checks(original_sql, tuned_sql)
        candidate_mr.extend(mr_results)
        for mr in mr_results:
            if not mr["passed"]:
                errors.append(mr["message"])

        # ── 추가 의미 보존: HAVING 절 제거 금지 ──────────────────────────────
        # 원본에 HAVING이 있는데 후보에서 제거되면 집계 필터가 사라집니다.
        cand_upper = tuned_sql.upper()
        if re.search(r"\bHAVING\b", orig_upper) and not re.search(
            r"\bHAVING\b", cand_upper
        ):
            errors.append("HAVING 절이 제거되었습니다.")

        # ── 추가 의미 보존: JOIN ON 조건 감소 금지 ────────────────────────────
        # ON 조건 수가 줄면 JOIN 범위가 확대될 수 있습니다.
        orig_on = len(re.findall(r"\bON\b", orig_upper))
        cand_on = len(re.findall(r"\bON\b", cand_upper))
        if orig_on > 0 and cand_on < orig_on:
            errors.append(f"JOIN ON 조건이 {orig_on - cand_on}개 제거되었습니다.")

        # ── Oracle 따옴표 식별자 대소문자 일관성 ─────────────────────────────
        # 따옴표 식별자 대소문자 변경 또는 따옴표 제거로 다른 객체가 참조되는 것을 막습니다.
        quoted_msg = _check_quoted_identifier_case(original_sql, tuned_sql)
        if quoted_msg:
            errors.append(quoted_msg)

        # MR 전체 통과 여부를 candidate 단위로 기록합니다.
        mr_validation_results.append(
            {
                "plan_id": cid,
                "mr_results": candidate_mr,
                "passed": all(mr["passed"] for mr in candidate_mr),
            }
        )

        # errors가 없으면 valid, 있으면 rejected로 분류합니다.
        if errors:
            rejected.append({**candidate, "validation_errors": errors})
            results.append({"plan_id": cid, "passed": False, "errors": errors})
        else:
            valid.append(candidate)
            results.append({"plan_id": cid, "passed": True, "errors": []})

    return {
        "validation_results": results,
        "valid_candidate_sqls": valid,
        "rejected_candidate_sqls": rejected,
        "mr_validation_results": mr_validation_results,
        # valid가 하나라도 있으면 SUCCESS, 없으면 FAIL
        "validator_status": "SUCCESS" if valid else "FAIL",
    }
