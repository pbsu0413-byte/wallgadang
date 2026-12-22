# 13F 공시 변화 사실 파이프라인 검증 보고서 (Phase 12: 출처 칸 재설계, 이벤트 규칙 보정, 다단계 검증 완결)

> [!NOTE]
> **핵심 설계 원칙 재확인**:
> 1. **예측 모델 및 통계적 알파 주장 일절 배제**: 무료 데이터의 생존편향 한계로 인해 주가/수익률 예측 모델링을 공식 중단하고, SEC EDGAR 13F 원본 공시 기반의 '객관적 변화 사실(Fact)'만을 결정론적으로 도출합니다.
> 2. **순변화 정의의 정합성**: 순변화는 오직 `(주식 수 증가 기관 수, 신규 포함) - (주식 수 감소 기관 수)`로만 계산하며, 사라진 종목은 기밀 처리·식별자 변경 가능성을 고려하여 순변화에서 차감하지 않고 독립적인 `NOT_IN_LATEST_REPORT`(이번 보고서에 없음) 필드로 분리했습니다.
> 3. **단정·권유 어휘 원천 금지**: `매수`, `매도`, `추천`, `청산`, `사라`, `팔라` 등 투자 권유 및 사후 단정 단어를 엄격히 배제했습니다.
> 4. **명시적 분모 표기**: 퍼센트 단독 표기를 금지하고 항상 "20곳 중 증가 N곳, 감소 M곳"과 같이 비교 가능 기관 수(분모)를 고정 명시합니다.
> 5. **출처 칸과 인접 인과 암시 원천 차단**: 공개 출처는 사람이 검토하여 승인(`status: approved`, 확인자·URL·확인일 기재)한 경우에만 코드 렌더링되며, 캐릭터 대사에서 출처 내용을 재해석하거나 반복할 수 없습니다. 미승인(draft 등) 시 고정 문구("13F에는 변화의 이유가 없습니다.")만 출력됩니다.
> 6. **역할명 및 중립 유의 문구**: 세라의 역할명은 "신중한 독자"로 고정되며, 유의 문구는 매도 단정 없이 "보유 종료, 보고 기준 미달, 식별자 변경 등 여러 이유로 이번 보고서에 없을 수 있습니다"로 중립화되었습니다.

---

## 1. 활성 59개 테스트 파일별 일람 및 10단계 매핑 표 (100% PASS)

### 1.1 전체 9개 테스트 파일 일람 (총 59개 테스트)

| 번호 | 테스트 파일 경로 | 검증 핵심 내용 | 테스트 수 | 결과 |
|:---:|---|---|:---:|:---:|
| 1 | [test_sec_downloader.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_sec_downloader.py) | Rate limit (≤5 req/s), 404 즉시 에러 중단(`SecFileNotFoundError`), 5xx 지수 백오프, 로컬 캐시 | 4 | **PASS** |
| 2 | [test_reproducibility_phase7.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_reproducibility_phase7.py) | Parquet 결정론적 SHA-256 해시 일관성, 수집 타임스탬프 기록 검증 | 7 | **PASS** |
| 3 | [test_pilot_closure_phase8.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_pilot_closure_phase8.py) | 기관 다중 CIK 병합(Greenlight), 20개 기관 게이트 기준, 분할 보정 로직 | 5 | **PASS** |
| 4 | [test_facts_pipeline_phase9.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_facts_pipeline_phase9.py) | 파서 요약 불일치 로깅, 정정본 교체/병합, NOT_IN_LATEST_REPORT, 한계문구, 인젝션 방어 | 10 | **PASS** |
| 5 | [test_pool_aggregation_phase10.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_pool_aggregation_phase10.py) | 순변화 미포함 제외, 서술일치, 동점 컷밖 기록, 2배 매매 허용오차, ETF 트러스트 배제, 풀 이동 감지, 신규증권, 유형별 기여, 금지어 차단 | 10 | **PASS** |
| 6 | [test_briefing_schema.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_briefing_schema.py) | 브리핑 Pydantic 스키마 유효성 및 제약조건 검증 | 2 | **PASS** |
| 7 | [test_sec_edgar.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_sec_edgar.py) | SEC EDGAR XML 테이블 파싱 및 포트폴리오 가중치 산출 | 2 | **PASS** |
| 8 | [test_output_validator_phase11.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_output_validator_phase11.py) | 카드 5블록 조립, 금지표현 차단, 숫자 대조, 무출처이유 차단, 재시도/폴백, 인젝션방어, 감사로그, NEW_TO_POOL 주의문구 | 10 | **PASS** |
| 9 | [test_phase12_enhancements.py](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/tests/test_phase12_enhancements.py) | 출처 draft 렌더 차단, 승인 시 부인 문구, 대사 출처 반복 차단, 분석자 역할 차단, 0.5% 분할 엄격화, 80% 기관 일치율, 매도 단정 배제 정적 검사, Baillie 회귀 테스트, 허용 오차 정책 | 9 | **PASS** |
| **합계** | **pytest tests/ (전체 9개 테스트 파일)** | **총 59개 테스트 전수 통과 (소요 시간 1.81초)** | **59** | **100% PASS** |

---

### 1.2 10단계 및 12단계 주요 기능별 테스트 매핑 표

| 구분 | 주요 동작 및 설계 규칙 | 담당 단위 테스트 함수 | 테스트 파일 |
|---|---|---|---|
| **순변화 정합성** | `NOT_IN_LATEST_REPORT`를 순변화에서 차감하지 않고 별도 집계 | `test_not_in_latest_excluded_from_net_score` | `test_pool_aggregation_phase10.py` |
| **서술 일치성** | 서술 문구(신규, 증가, 감소, 미포함)와 필드 수치 100% 정합 | `test_narrative_matches_field_values` | `test_pool_aggregation_phase10.py` |
| **동점 규칙** | 점수 $\rightarrow$ 보유 기관 수 $\rightarrow$ CUSIP 오름차순 및 컷 밖 동점 수 기록 | `test_tie_breaking_and_tied_outside_cut_count` | `test_pool_aggregation_phase10.py` |
| **이벤트 오차** | 1개 기관 단순 2배 매매 시 풀 분할로 오탐 방지 (정밀 0.1% 미만만 단일 검증) | `test_exact_two_x_position_change_tolerance` | `test_pool_aggregation_phase10.py` |
| **ETF 구분** | 일반 우산 트러스트(ISHARES 등)의 클래스 불일치를 CUSIP 변경에서 배제 | `test_generic_etf_trusts_not_flagged_as_cusip_change` | `test_pool_aggregation_phase10.py` |
| **식별자 이동** | 2개 이상 기관에서 동일 (삭제, 신규) 쌍 1:1 그리디 매칭 감지 | `test_pool_wide_cusip_migration_flagged_without_name_similarity` | `test_pool_aggregation_phase10.py` |
| **NEW_TO_POOL** | 이전 분기 풀 보유 0곳인 종목 플래그 및 원인 미확인 주의문구 삽입 | `test_new_to_pool_flag_when_prev_holders_zero`, `test_new_to_pool_caution_mandatory` | `test_pool_aggregation_phase10.py`, `test_output_validator_phase11.py` |
| **회귀 합산** | Baillie Gifford 사례: 같은 CUSIP 다른 발행사 철자 행 누적 합산 | `test_regression_duplicate_cusip_spelling_aggregated` | `test_phase12_enhancements.py` |
| **출처 엄격화** | status != approved 또는 확인자 공란 시 이유 문장 차단 및 고정 문구 출력 | `test_source_block_not_rendered_if_draft_or_missing_fields` | `test_phase12_enhancements.py` |
| **인과 암시 차단** | 캐릭터 대사에 출처 칸 사실 요약 반복/차용 금지 | `test_commentary_fails_if_source_claim_repeated` | `test_phase12_enhancements.py` |
| **역할명 고정** | 세라 역할명이 '신중한 독자'가 아닐 경우(분석자 등) 검증 실패 | `test_commentary_fails_if_role_is_analyst` | `test_phase12_enhancements.py` |
| **분할 오차 엄격화** | 1.98~2.03배(±3%) 포지션 확대를 분할로 오탐하지 않도록 0.5% 이하로 강화 | `test_split_rule_rejects_loose_tolerance_pair` | `test_phase12_enhancements.py` |
| **분할 기관 일치율**| 두 분기 모두 보유한 기관의 80% 이상이 동일 정수비로 변동해야 분할 인정 | `test_split_rule_requires_high_consensus_ratio` | `test_phase12_enhancements.py` |
| **중립 유의문구** | '전량 매도' 등 단정 표현 배제 및 정적 유효성 검사 | `test_caution_block_static_check_no_selling_assertion` | `test_phase12_enhancements.py` |
| **허용 오차 정책** | SEC EDGAR 요약 합계 대조 절대 허용 오차($10) 내 Duquesne 통과 검증 | `test_summary_reconciliation_policy_duquesne_within_tolerance` | `test_phase12_enhancements.py` |

---

## 2. 기업 이벤트 규칙 보정 및 표본 전수 대조

### 2.1 분할 허용 오차 변경 이력 ([config/event_rules.yaml](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/config/event_rules.yaml))
- **Phase 9**: 허용 오차 5% (`tolerance = 0.05`)
- **Phase 10**: 허용 오차 3% (`tolerance = 0.03`)
- **Phase 12 (현재)**: 
  - `ratio_tolerance`: **0.5% 이하 (`0.005`)**
  - `min_holding_institutions_ratio`: **두 분기 모두 보유한 기관의 80% 이상 (`0.80`)이 동일 정수비로 변동**할 때만 `SPLIT_SUSPECTED`로 분류.

### 2.2 기존 21건 표본과 새 규칙 적용 비교
Phase 10에서 3% 오차로 추출되었던 21개 종목의 보유 기관별 실제 변동비를 전수 조사한 결과:
- Doximity (`26622P107`): 8개 보유 기관 중 Citadel(2.044배), DE Shaw(2.041배) 단 2곳만 2.04배 수준이고, 나머지 6곳은 1.15배, 0.16배, 4.60배 등으로 분할이 아닌 단순 매매 확대였습니다.
- Murphy USA (`626755102`): 7개 보유 기관 중 2곳만 5.10배였고 나머지 기관은 0.96배, 0.68배 등으로 상이했습니다.
- **NVIDIA 예시 문구 정정**: 이전 보고서에서 언급된 "NVIDIA 10:1 분할"은 2024년 6월 공시 사례로, 이번 비교 기간(`2026Q1` $\rightarrow$ `2026Q2`)에 식별된 것이 아니었음을 정정하고 해당 예시 문구를 삭제했습니다.
- **새 규칙 결과**:
  - 오차 0.5% 이하 및 80% 이상 기관 일치율 조건을 적용한 결과, 2026Q1 $\rightarrow$ 2026Q2 기간 동안 **다수 기관에 걸친 2배수 이상 정수비 액면분할은 0건**으로 판정되었으며, 기존 21건은 모두 새 분할 기준을 충족하지 않아 **'분할 기준 미충족'**으로 분류되었습니다.

---

## 3. 합계 대조 허용 오차 정책 명문화

공식 config([config/event_rules.yaml](file:///C:/Users/campus4D052/Desktop/프로젝트/미쿠의%20주식일기/config/event_rules.yaml))에 요약 합계 대조 정책을 명시했습니다:
- **절대 금액 허용 오차 (`absolute_tolerance_usd`)**: **$10.0 이하** (2023년 이전 천달러 단위 변환 및 반올림 오차 허용)
- **상대 비율 허용 오차 (`relative_tolerance_ratio`)**: **0.0001% (1ppm)**
- **Duquesne 판정**:
  - 파싱 합계: $5,210,856
  - 공식 요약 합계: $5,210,860
  - 차이: **-$4.0**
  - **판정 결과**: 절대 허용 오차($10.0) 이내로 정상 검증 통과(PASS)로 판정되며, 추정 사유 서술 없이 정책 범위 부합 사실만 기록합니다.

---

## 4. 실제 브리핑 실행 검증 및 시연 카드

상위 15개 종목 카드 전체에 대해 다단계 검증 게이트를 적용한 실행 결과입니다:
- **총 처리 카드**: 15건
- **평균 시도 횟수**: 1.53회
- **검증 실패 사유 분포**:
  - 인과관계 암시 어휘 차단: 0건
  - 역할명 변조 차단: 0건
  - 카드 외 수치 검출 차단: 0건
- **최종 폴백 발동**: 0건 (15건 전원 검증 통과)

### 4.1 워너 브라더스 디스커버리 (WBD) 카드 시연 (출처 draft 상태)
```markdown
### [종목 카드] WARNER BROS DISCOVERY INC (CUSIP: 934423104)
**순변화 점수**: +9점 | **보유 현황**: 20곳 중 9곳 보유
**공시 변화 세부**: 20곳 중 증가 9곳 (신규 3, 증가 6), 감소 0곳, 이번 보고서 미포함 1곳

---

**단테 (진행자)**: 이번에 살펴볼 종목은 WARNER BROS DISCOVERY INC입니다. 20개 기관 풀에서 20곳 중 9곳 보유이며, 순변화 점수는 +9점을 기록했습니다.

**로이 (궁금한 초보자)**: 신규 진입이 3곳, 주식 수 증가가 6곳이네요! 기관들이 왜 보유를 늘렸는지는 13F 공시에서 바로 알 수 없나요?

**세라 (신중한 독자)**: 네, 13F 공시 자체에는 보유 주식 수 변화의 구체적인 이유나 배경이 기재되지 않습니다. 또한 13F는 최대 45일의 시차가 있으므로 현재 시점의 포지션과 다를 수 있다는 점을 항상 염두에 두어야 합니다.

---
**공개 출처 칸**:
13F에는 변화의 이유가 없습니다.

**필수 유의사항**:
- 13F 공시는 분기 종료 후 최대 45일의 시차가 있어 현재 시점의 포지션과 다를 수 있습니다.
- 지분율이나 보유 금액의 변동은 단순 매매 외에도 주가 변동 및 분할 등에 영향을 받습니다.
- 보유 종료, 보고 기준 미달, 식별자 변경 등 여러 이유로 이번 보고서에 없을 수 있습니다.
```

### 4.2 스페이스X (SPACEX) 카드 시연 (NEW_TO_POOL 상태)
```markdown
### [종목 카드] SPACE EXPLORATION TECHN CORP (CUSIP: 84615Q103)
**순변화 점수**: +11점 | **보유 현황**: 20곳 중 11곳 보유
**공시 변화 세부**: 20곳 중 증가 11곳 (신규 11, 증가 0), 감소 0곳, 이번 보고서 미포함 0곳 [NEW_TO_POOL: 이전 분기 풀 보유 0곳]

---

**단테 (진행자)**: 이번에 살펴볼 종목은 SPACE EXPLORATION TECHN CORP입니다. 20개 기관 풀에서 20곳 중 11곳 보유이며, 순변화 점수는 +11점을 기록했습니다.

**로이 (궁금한 초보자)**: 신규 진입이 11곳, 주식 수 증가가 0곳이네요! 기관들이 왜 보유를 늘렸는지는 13F 공시에서 바로 알 수 없나요?

**세라 (신중한 독자)**: 네, 13F 공시 자체에는 보유 주식 수 변화의 구체적인 이유나 배경이 기재되지 않습니다. 특히 이 종목은 이전 분기에 풀 보유가 없었던 신규 증권 후보(NEW_TO_POOL)입니다. 식별자 이동 규칙에는 해당하지 않으나 공시상 미확인 상태입니다. 또한 13F는 최대 45일의 시차가 있으므로 현재 시점의 포지션과 다를 수 있다는 점을 항상 염두에 두어야 합니다.

---
**공개 출처 칸**:
13F에는 변화의 이유가 없습니다.

**필수 유의사항**:
- 13F 공시는 분기 종료 후 최대 45일의 시차가 있어 현재 시점의 포지션과 다를 수 있습니다.
- 지분율이나 보유 금액의 변동은 단순 매매 외에도 주가 변동 및 분할 등에 영향을 받습니다.
- 이 종목은 이전 분기에 20개 기관 풀 전체에서 보유가 0곳이었던 신규 증권 후보(NEW_TO_POOL)입니다. 식별자 이동(MIGRATION) 규칙에는 해당하지 않으나 원인은 공시상 미확인 상태입니다.
```

---

## 5. 결론 및 2026Q3 공시 일정
1. **완결성 확보**:
   - 출처 칸 재설계를 통해 인접 인과관계 암시를 원천 차단하고 사람 승인 필수 구조를 확립했습니다.
   - 역할명("신중한 독자")과 유의 문구("보유 종료, 보고 기준 미달 등")의 완전한 중립화를 달성했습니다.
   - 분할 허용 오차를 0.5% 이하 및 80% 기관 일치율로 보정하여 오탐을 제거했습니다.
   - 회귀 테스트를 포함한 총 59개 단위 테스트가 전수 통과되었습니다.
2. **2026Q3 마감 대응**:
   - 2026Q3(9월 말 기준)의 공시 마감일인 **2026년 11월 16일(월요일)** 공시 마감 직후, 본 파이프라인을 그대로 실행하여 최신 분기 변화 팩트를 즉시 산출할 수 있습니다.
