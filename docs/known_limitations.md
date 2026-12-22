# 13F 식별자·신규 증권 탐지 알려진 한계 (32단계 최종 동결 기준)

## 1. 휴리스틱 성격 및 동결 원칙
- 본 시스템의 식별자·증권 종류 변경 탐지(`CUSIP_SET_REPLACED`, `SECURITY_CLASS_CHANGE_SUSPECTED`) 및 신규 CUSIP 주석(`soft_similar_prev_cusip`, `is_new_to_sec_list`)은 공시 원문(13F-HR XML)과 SEC 공식 13(f) 증권 목록만으로 동작하는 **자동 휴리스틱 규칙**입니다.
- **32단계를 끝으로 식별자 탐지 규칙을 최종 동결**합니다. 이후에는 데이터 오류 수정 및 Pershing 묶음 결정 반영 외의 규칙 확장을 하지 않으며, 오류가 개별 제보로 들어올 때만 제한적으로 수정합니다.

## 2. 규칙별 정밀도 · 재현율 검증 결과 (Q2 · Q3 실데이터)
- **비율 일정성 단독 이동 규칙 (27단계, 폐기)**: 무작위 30쌍 표본 정밀도 **`0 / 30`** (`29`건 오탐, `1`건 판단 불가).
- **`CUSIP_CHANGE_SUSPECTED` (32단계 감사 로그 전용으로 격하)**:
  - 31단계 잔여 전수 `36`쌍 검증 결과 정밀도 **`5 / 36 (13.9%)`** (`Q2 3/24 = 12.5%`, `Q3 2/12 = 16.7%`). 오탐 `31`건의 대부분은 ETF 트러스트 하위 펀드 간 매칭과 SPAC `UNIT→RIGHT` 또는 로마숫자 시리즈(`XI/XIII`) 매칭이었습니다.
  - 정밀도가 낮아 목록 제외 및 사이트 표시에서 완전히 제거하고 감사 CSV(`phase32_change_audit_only.csv`)에만 기록합니다.
  - *(참고: 28단계 `CHANGE` `138/97`쌍과 31단계 복원 `193/140`쌍, Q2 `"유지 15 vs 최종 24"` 불일치는 규칙 격하에 따라 **"원인 미분리·규칙 격하로 종결"** 처리합니다.)*
- **SEC 13(f) 공식 목록 이름 일치 교체(`sec_list_replaced_from`, UI 제거)**:
  - Q2(`150`쌍) · Q3(`193`쌍) 각 무작위 30쌍 표본 정밀도 **`0 / 30 (0.0%)`**, **`0 / 30 (0.0%)`** (ETF 하위 펀드 간 오매칭). 카드 UI에서 제거했고 `NEW_TO_LIST`(해당 분기 공식 목록 신규 추가)만 유지합니다.
- **기관 집합 기반 교체(`CUSIP_SET_REPLACED`) 및 예탁증서→보통주 전환(`SECURITY_CLASS_CHANGE_SUSPECTED`)**:
  - 조건: 구 CUSIP 이전 분기 보유 기관 ≥ 3, 80% 이상이 구 CUSIP 소멸(0주) + 신 CUSIP 신규, 업종 일반어 제거·첫 핵심 단어·로마숫자/클래스 일치 유사도 ≥ 0.80, 펀드·ETF 제외 (`set_replacement_allow_adr_common: true`로 `{보통주, 예탁증서}` 전환 포함).
  - 32단계 전수 `24`쌍(`Q2 9`, `Q3 15`; 이 중 ADR→보통주 `3`쌍: `Ascendis`, `Teva`, `Criteo`) 중 `23/24`가 SEC 13(f) 공식 목록에서도 해당 분기 `*A*` 신규 추가가 확인되었습니다.

## 3. 놓칠 수 있는 사례 (알려진 재현율 한계)
1. **사명과 CUSIP이 동시에 크게 바뀐 경우**: 핵심 단어·유사도(`>= 0.80`) 기반 규칙으로 탐지 불가 (예: 전혀 다른 사명으로 지주사 전환·합병).
2. **소수 기관 보유 종목**: 이전 분기 보유 기관이 `3곳` 미만인 종목은 집합 규칙에서 제외됩니다. 또한 보유 기관이 적을수록(예: `n=4`) `80%` 임계값이 사실상 전원 이행을 요구해 식별자 변경을 놓칠 수 있습니다(`BRC INC` 사례: `3/4 = 75.0%` 미탐).
3. **80% 미만 부분 이행 또는 잔여 보유**: 일부 기관이 구 CUSIP을 계속 보유해 이행률이 80% 미만이면 제외되지 않으며, 소프트 주석(`soft_similar_prev_cusip`)으로만 참고 표시됩니다.
4. **로마숫자·시리즈 접미가 다른 경우**: SPAC 시리즈(`I/II`, `XI/XIII`)나 주식 클래스(`CL A/B`)가 다르면 별개 증권으로 간주해 매칭하지 않습니다.

## 4. 제외 vs 감사 전용 vs 주석(Soft Flag) 구분
- **집계 제외 및 `"식별자·증권 종류 변경 의심"` 섹션 표시**: `CUSIP_SET_REPLACED`, `SECURITY_CLASS_CHANGE_SUSPECTED` (및 분할/미검증 플래그 `SPLIT_SUSPECTED`, `EVENT_UNVERIFIED`).
- **감사 로그 전용 (제외·사이트 표시 안 함)**: `CUSIP_CHANGE_SUSPECTED` (`phase32_change_audit_only.csv`).
- **제외 없이 주석 표시**: `soft_similar_prev_cusip` (`k >= 2`), `is_new_to_sec_list` (`NEW_TO_LIST`), `in_sec_13f_list=False` (`SEC 13(f) 목록에서 확인되지 않음`).

## 5. 관찰된 특이 사례 (사실 기록 · 원인 미단정)
1. **`BRC INC` (`05601U105` → `05601U204`)**: Q2 풀에서 4곳이 `05601U105` (`COM CL A`)를 보유했고 Q3에는 4곳 모두 `05601U105`가 0주가 되었으나, 그중 3곳(`75.0% < 80%`)만 Q3 `05601U204` (`COM SHS CL A`)를 보유해 `CUSIP_SET_REPLACED` 임계값(`80%`)에 걸리지 않았습니다.
2. **`DAMORA THERAPEUTICS INC` (`36322Q206` → `G2646Y104`)**: 13F 보고상 구·신 CUSIP이 3/3 동반 교체되었으나, 구(`36322Q206`)와 신(`G2646Y104`) 모두 Q1~Q3 SEC 13(f) 공식 목록에서 확인되지 않습니다.
3. **`HONEYWELL AEROSPACE INC` (`43849R105`)**: 2026 Q2 13F 보고서(5곳)에 먼저 보고되었으나, SEC 13(f) 공식 목록에는 Q3(`13flist_2026q3.txt`)에 처음 등장했습니다.
4. **`ALPHABET INC` 예탁증서류 (`02079K602`, `02079K404`)**: 보통주 `02079K305` (`CAP STK CL A`)·`02079K107` (`CAP STK CL C`)과 별개인 `DEP SHS RP1/20 B` / `DEP SHS RP1/20 A` 증권이며, Q1~Q3 SEC 13(f) 공식 목록에서 확인되지 않습니다. 카드에 `titleOfClass`와 CUSIP을 병기해 보통주와 구분합니다.

## 6. SEC EDGAR 등재 서류의 일시적 404 관찰 및 보완 (45단계)
- **관찰 사실**: 2026-11-24 Azure 수동 1차 실행(`job-sec-briefing-stg-ywqiflw`)에서 SEC `submissions` 목록에 등재된 시작일(`2026-10-01`) 이후 Form 4 `index.json` **4건**이 일시적으로 HTTP `404`를 반환해 3개 카드(`INCY`, `Third Point Income Fund`, `Third Point Partners`)가 누락되었다가, 5분 뒤 2차 실행(`job-sec-briefing-stg-re87i4c`)에서 동일 URL이 모두 `200 OK`로 복구되었습니다.
- **보완 규칙**:
  1. `submissions` 목록에 등재되어 있고 `filingDate >= since_date`인 Form 4 `index.json`/XML의 404는 최대 **2회 재시도(3초, 10초 간격, 5 req/s 제한 유지)** 하며, 비밀 값이 없는 404 응답 헤더(`status`, `Date`, `Server`, `Age`/Cache 관련 헤더)를 로그에 남깁니다. (목록에 없는 URL의 404는 기존대로 즉시 건너뜀)
  2. 재시도 후에도 404이면 건너뛰고 `WARN`을 남기되, 이전 상태(`ops-state/state/latest_fast_alerts.json`)에 있던 카드 중 접수번호가 현재 `submissions` 목록에 아직 있는 것은 유지합니다(목록에서 사라진 경우에만 제거 + `WARN`).
  3. 건너뜀 이력은 고유 접수번호 기준으로 `ops-state/state/skipped_filings.json`에 영속 저장하며, 같은 접수번호가 연속 3회(`ops.skipped_consecutive_error_threshold`) 이상 실패하면 `ERROR` + 종료 코드 `2`로 승격합니다. 성공 시 이력에서 자동 제거됩니다.
