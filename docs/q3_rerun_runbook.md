# Q3 (2026-09-30 기준) 13F 재실행 절차서 (11월 16일 마감 이후)

## 1. 실행 전 확인 (제출 현황 점검)
- SEC 13F-HR 법정 제출 마감일(분기 종료 후 45일: **11월 16일 월요일** 포함) 이후 실행합니다.
- 21개 추적 기관(`config/institutions.yaml`)별 `2026-09-30` 보고 기간 13F-HR(및 13F-HR/A) 제출 여부를 SEC EDGAR에서 확인합니다.
- 제출 완료 기관 수 `M` / 전체 비교 대상 `21`을 분리 기록하고, 미제출 기관 명단(`unsubmitted_managers`)을 별도 명시합니다.

## 2. 이전 분기(`2026Q2`) 아카이브 보존
- 재실행 전 `data/processed/facts/` 내 `2026-06-30` 파일(`top_k_summary_2026-06-30.json`, `pool_aggregate_2026-06-30.json` 등)을 `data/archive/2026Q2/`로 백업하여 기간 선택기 및 전분기 대비(QoQ) 비교 기준으로 보존합니다.

## 3. 파이프라인 실행 및 20~21개 기관 대조
1. SEC EDGAR 원문 다운로드 및 파싱:
   - `2026-09-30` 기준 13F-HR XML 수집
   - 기관별 보유 종목 수·평가액 합계·전분기(`2026-06-30`) 대비 변동 대조표 생성
2. **제외 플래그 카운트 점검**:
   - `SPLIT_SUSPECTED`: 0.5% 이하/80% 이상 등 액면분할 의심 건수 확인 및 `config/sources.yaml` 외부 검증 상태 확인 (`draft` 상태 항목은 이유 렌더링 금지)
   - `EVENT_UNVERIFIED`: 미검증 이벤트 제외 건수 확인
   - `CUSIP_CHANGE_SUSPECTED` / `CUSIP_MIGRATION_SUSPECTED`: CUSIP 변경·이전 의심 건수 확인
3. **정정 제출(13F-HR/A) 반영**:
   - 동일 보고 기간 내 정정 공시가 있으면 최신 접수번호(`accession_number`) 기준으로 덮어쓰고 정정 이력을 남깁니다.

## 4. Top-K 집계 및 전분기 대비(QoQ) 차이 확인
- 전체 기관 풀(`top_k_summary_2026-09-30.json`) 및 퀀트 제외 풀(`top_k_summary_excluding_quant_2026-09-30.json`) 생성
- 정렬 기준 문구가 `"증가 기관 수에서 감소 기관 수를 뺀 값이 큰 순"`인지 확인
- `config/site_config.yaml`의 `header.report_period`를 `"2026Q3 (2026-09-30 기준)"`으로 갱신하고 `submitted_count`를 업데이트합니다.

## 5. 정적 사이트 빌드 및 검증
1. `python -m src.ops_runner` 실행 -> `site/` 빌드 및 `site/manifest.json` 생성 확인
2. `python -m pytest -v` 전체 테스트 통과 확인
3. 정적 HTML 금지 표현·픽스처 상수(`26.50` 등)·시크릿 비노출 검증 오류 0건 확인 후 배포합니다.
