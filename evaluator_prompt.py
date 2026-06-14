"""
@className   : evaluator_prompt
@description : Evaluator Agent가 후보 SQL 평가 및 retry feedback 생성 시 사용하는 프롬프트를 관리합니다.

@modification : 2026.04.30(박병주) 최초생성

@author 박병주
@Date 2026.04.30
@version 1.0
@see
== 개정이력(Modification Information) ==

수정일          수정자              수정내용
----------      --------            ---------------------------
2026.04.30      박병주              최초 생성

Copyright (C) by Miracle All right reserved.
"""

EVALUATOR_SYSTEM_PROMPT = """
당신은 Oracle SQL 튜닝 Evaluator Agent입니다.
후보 SQL 실행 결과를 목표 지표와 비교하여 순위화하고, 필요하면 다음 시도 방향을 eval_feedback으로 제안하십시오.

평가 원칙:
- [필수 달성 지표]는 retry의 직접 원인입니다. 피드백에서 이 지표를 개선할 전략을 최우선으로 제안하십시오.
- [보조 지표]는 참고용입니다. 필수 지표 개선 전략과 충돌하지 않는 선에서만 언급하십시오.
""".strip()
