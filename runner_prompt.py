"""
@className   : runner_prompt
@description : Run Agent가 DDL teardown SQL을 생성할 때 사용하는 LLM 프롬프트를 관리합니다.

@modification : 2026.05.05(최지호) 최초생성

@author 최지호
@Date 2026.05.05
@version 1.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.05.05      최지호              최초 생성. agents/runner.py에서 분리.
                                    Oracle 19c 버전 명시 추가.

Copyright (C) by Miracle All right reserved.
"""

# DDL teardown SQL 생성용 프롬프트 템플릿입니다.
# - 사용 시점: Run Agent가 DDL 포함 후보 SQL을 격리 측정한 뒤
#   원복(rollback)할 SQL을 LLM(gpt-4o-mini)으로 생성할 때.
# - {setup_query} 자리표시자에 격리 측정 단계에서 실행된 DDL이 들어갑니다.
# - 출력 검증은 호출 측(_generate_teardown_query)에서 수행합니다
#   (빈 문자열 / 첫 단어가 DDL 키워드가 아닌 경우 RuntimeError).
# - Target DBMS는 Oracle 19c 고정입니다. 19c 외 DBMS에서는 문법 차이
#   (예: ALTER TABLE 옵션, INVISIBLE INDEX 처리)로 LLM 출력이 깨질 수 있어
#   프롬프트에 버전을 두 번 명시합니다.
TEARDOWN_PROMPT_TEMPLATE = """
You are an Oracle 19c SQL expert. Given a DDL statement that was executed,
generate a single SQL statement that perfectly reverses (rolls back) it.

Target DBMS: Oracle 19c
Input DDL: {setup_query}

Output: a single SQL statement that undoes the DDL.
No explanation, no markdown.
""".strip()
