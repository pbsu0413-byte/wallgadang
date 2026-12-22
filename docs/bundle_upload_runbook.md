# 배포 번들 포털 업로드 Runbook (Phase 23)

> 원칙: 에이전트 CLI 계정에 스토리지 데이터 접근 역할을 추가하지 않고, 운영자가 Azure 포털에서 직접 업로드·검증합니다.

## 1. 포털 업로드 절차 (`stsecbriefing43757` / `ops-state`)
1. **임시 역할 부여**: Azure 포털 → `stsecbriefing43757` → 액세스 제어(IAM)에서 본인 계정에 `ops-state` 컨테이너 범위로 **Storage Blob Data Contributor** 임시 부여
2. **기존 번들 백업**: `ops-state` 컨테이너의 기존 `app-bundle.tar.gz`를 **`app-bundle.prev.tar.gz`** 로 복사(롤백용)
3. **새 번들 업로드 (Entra 인증 필수)**: 스토리지 계정 키 접근(`allowSharedKeyAccess: false`)이 비활성화되어 있으므로, 포털 업로드 창에서 인증 방식을 반드시 **"계정 키" → "Microsoft Entra 사용자 계정"** 으로 전환한 뒤 로컬 `dist/app-bundle.tar.gz`를 `ops-state/app-bundle.tar.gz`로 업로드
4. **SHA-256 일치 확인**: 로컬 `dist/bundle_manifest.json`의 `bundle_sha256` 값과 업로드된 파일의 해시가 일치하는지 확인
5. **역할 즉시 회수**: 업로드 완료 직후 본인 계정의 **Storage Blob Data Contributor** 역할을 제거

> **삭제 동기화(`SYNC_DRY_RUN`) 운영 원칙**: 예약 실행(`0 */6 * * 1-5`)이 수동 실행보다 먼저 돌 수 있으므로 번들 내 `sync_dry_run` 기본값은 반드시 `true`여야 합니다. 첫 실행 콘솔 로그의 `dry_run_delete` 목록을 사람이 확인해 이상이 없으면, 번들을 재생성하지 않고 Azure 포털의 Job 환경변수에 **`SYNC_DRY_RUN=false`** 만 설정하면 됩니다.

## 0. 폐기된 번들 (업로드 금지)
- `def5505bfa20fda1218bfa44dc3b8ff9af9060d562130965aeab81ff5f73d71f`: `sync_dry_run: false`가 포함된 34단계 번들로 폐기됨. **절대 업로드하지 마세요.**

## 2. 업로드 후 검증 보고 표

| 단계 | 실행 방법 | 콘솔 로그 / 확인 항목 | 기대 결과 |
| :--- | :--- | :--- | :--- |
| **1) 수동 실행 1회** | 포털/CLI에서 `job-sec-briefing-stg` 수동 시작 | ① `llm_calls` 및 호출별 토큰<br>② 카드별 `OutputValidator` 통과/실패<br>③ `$web` `sync_result` (`uploaded`, `dry_run_delete`)<br>④ `manifest.json` 갱신 및 라이브 페이지 문구 반영 | 새 번들 기준 빌드·게시 성공, `dry_run=true`로 삭제 `0`건 |
| **2) 연속 2회 실행** | 1회 완료 직후 동일 입력으로 1회 더 수동 시작 | ① 2회차 로그의 `reused_by_hash`<br>② 2회차 `llm_calls` | `reused_by_hash: true`, `llm_calls: 0` |
| **3) dry-run 삭제 목록 확인** | 1회차 `sync_result.dry_run_delete` 확인 | 삭제 예정 파일 목록(예: 옛 파일) 검토 | 의도치 않은 삭제가 없음을 사람 확인 후 `sync_dry_run: false` 전환 승인 |

## 3. 13F 분기 데이터 갱신 절차 (로컬 재집계 필수)

> **주의**: Azure Container Apps Job(`job-sec-briefing-stg`)은 **Form 4 속보만 자동 수집**하며, **13F 분기 데이터는 갱신하지 않습니다** (번들 내부의 `data/processed/facts/`를 그대로 읽음). 2026-11-24 늦은 제출·정정본 반영이나 새로운 13F 분기 기간이 생겼을 때는 반드시 아래 순서로 로컬에서 재집계해 새 번들을 업로드해야 라이브에 반영됩니다.

1. **재수집**: 로컬에서 EDGAR 21개 기관 `submissions` 갱신 및 신규/정정(`13F-HR/A`) XML 증분 다운로드 (`DATA_ERROR`·합계 대조·단위 점검 게이트 통과 확인)
2. **재집계**: 동결된 식별자 규칙으로 `data/processed/facts/top_k_summary_*.json` 및 기간별 아카이브 스냅샷 갱신, `pytest -q` 전수 통과 확인
3. **커밋 및 번들 생성**: 변경 커밋(`git status` 클린) → `python -m src.build_bundle` 실행 (`sync_dry_run: true`, `secret_scan_hits: []` 확인)
4. **해시 확인**: `Get-FileHash dist\app-bundle.tar.gz -Algorithm SHA256` 결과가 `dist/bundle_manifest.json`의 `bundle_sha256`과 일치하는지 확인
5. **포털 업로드**: 기존 `app-bundle.tar.gz`를 `app-bundle.prev.tar.gz`로 백업 → Entra 인증으로 새 번들 업로드 → 임시 역할 회수
6. **수동 실행 검증**: `job-sec-briefing-stg` 수동 실행 1회 후 콘솔 로그(`bundle_git_commit`, `dry_run_delete`)와 라이브 페이지(상단 기준 기간·제출 현황) 확인

## 4. 백업 수명 주기 관리 규칙 (포털 설정)
- **대상 접두사**: `ops-state/site-backup/` (블록 Blob, 기본 Blob, 필터로 제한)
- **보존 기간**: 마지막 수정 후 **30일 경과 시 자동 삭제**
- **제외 범위**: `$web` 컨테이너 및 `ops-state`의 `app-bundle*.tar.gz`·`manifests`·`e2e_reports`는 삭제 대상이 아닙니다. 규칙 적용은 운영자가 Azure 포털에서 직접 설정합니다.

## 5. 번들 해시 재현성 안내
- `build_bundle.py`가 번들 내부에 포함하는 `bundle_info.json`의 `created_at` 시각(및 gzip 헤더 타임스탬프) 때문에 **같은 커밋에서도 빌드 시각이 다르면 `bundle_sha256`은 달라질 수 있습니다**.
- 동일성 비교 기준은 `bundle_manifest.json`의 **`git_commit`** 과 개별 파일 목록 해시(**`files[].sha256`**)입니다.

## 6. Job 실행 실패 경보 규칙 (Azure Monitor 로그 검색 경보)
- **경보 규칙 이름**: `job-sec-briefing-exit-nonzero` (심각도 2, 작업 그룹 `ag-sec-briefing-ops`)
- **대상 범위**: Log Analytics 작업 영역 `workspace-rgsecbriefingstagingqMKf`
- **확정 KQL 쿼리**:
  ```kusto
  ContainerAppConsoleLogs_CL
  | where ContainerJobName_s == "job-sec-briefing-stg"
  | where Log_s matches regex @"""exit_code"":\s*[1-9]"
  ```
- **평가 주기 및 조건**: 평가 빈도 **5분**, 조회 기간 **15분**, 측정값 **행 수(Table rows)** · 집계 유형 **개수** · 임계값 **`> 0`**
- **`exit_code` JSON 출력 형태**: `src/run_e2e_azure.py`는 정상·SEC 실패 시 pretty-printed JSON의 최상위 키로, 예외 종료 시에도 최상위 `main()`이 예외를 포착해 `stdout`에 단일 JSON 줄(`{"exit_code": N, "failure": "...", "message": "..."}`)을 출력하고 트레이스백은 `stderr`에만 남깁니다. 운영자 `ERROR` 알림(`[OPERATOR_ALERT][ERROR] ...`)도 콘솔 로그(`stderr`)에 함께 출력됩니다.
- **종료 코드 규약 및 대응 방법 (48단계 확정)**:

| 종료 코드 | `failure` / 의미 | `$web` 게시 상태 | 경보 발생 | 운영자 대응 방법 |
| :---: | :--- | :--- | :---: | :--- |
| **`0`** | 정상 완료 | 최신 빌드 게시 | 미발생 | 조치 불필요 |
| **`1`** | `unhandled_exception` (기타 미처리 예외, Key Vault 인증 오류 등) | 게시 중단 · 이전 `$web` 유지 | **발생** | 콘솔 `stderr` 트레이스백 및 Key Vault/Managed Identity 권한 확인 후 수동 재실행 |
| **`2`** | SEC 수집 실패 (재시도 소진 429/5xx/타임아웃, 또는 `skipped_filings.json` 연속 3회 실패) | 이전 카드 유지 후 게시 완료 | **발생** | `ops-state/state/skipped_filings.json`과 콘솔 로그의 실패 기관/접수번호 확인 후 EDGAR 상태 정상화 시 재실행 |
| **`3`** | `artifact_validation` (게시 전 산출물 검사 위반: 출처 누락, `is_fixture`, 픽스처 상수, 시크릿/개인 이메일, 최신 13F 메타 누락) | **게시 중단 · 이전 `$web` 유지** | **발생** | `stdout` JSON `message` 및 `[OPERATOR_ALERT][ERROR]`에서 위반 항목 확인, 번들/산출물 수정 및 재빌드 전까지 게시 금지 |
| **`4`** | `storage_or_publish` (Azure Blob 저장소·분산 락·게시 단계 오류) | **게시 중단 · 이전 `$web` 유지** | **발생** | 스토리지 계정 상태, Managed Identity RBAC, `ops-state/locks/pipeline.lock` 리스 상태 확인 후 수동 재실행 |
- **경보의 한계 및 보완책**:
  - 이 경보는 스크립트가 정상적으로 종료 코드를 JSON으로 출력한 경우만 감지합니다. **프로세스 비정상 종료(OOM, 강제 종료), 이미지 시작 실패, 컨테이너 기동 실패**처럼 해당 줄이 출력되지 않는 장애는 잡지 못합니다.
  - 위 한계는 사이트의 **72시간 `stale` 경고 배너**와 페이지 상단 **마지막 데이터 수집 시각** 표시로 보완하며, 기존 활동 로그 경보(`alert-job-activity-stg`)는 ARM 제어 평면 오류 감시용으로 그대로 유지합니다.
- **시험 방법**:
  1. 포털에서 `job-sec-briefing-stg` 수동 실행 시 시작 명령 덮어쓰기가 가능하면 `python -c "import sys; print('  \"exit_code\": 2'); sys.exit(2)"`로 1회 실행해 5~10분 내 이메일 수신을 확인합니다(번들과 `$web` 미변경).
  2. 덮어쓰기가 불가한 경우 Log Analytics 쿼리 편집 화면에서 시간 범위를 지난 7일로 조회해 구문 오류 없이 실행되는지 확인하고, 작업 그룹(`ag-sec-briefing-ops`)의 **"테스트 작업 그룹"** 기능으로 이메일 수신 경로를 별도 확인합니다.

## 7. SEC 수집 오류 분류 및 등재 서류 일시적 404 보완 (41·45단계)
- **즉시 실패 (`ERROR` + 종료 코드 `2`)**: 재시도를 모두 소진한 HTTP `429`, `5xx`, `Timeout`, `ConnectionError`.
- **등재 서류의 일시적 404 (45단계 보완)**: 2026-11-24 1차 수동 실행에서 `submissions` 등재 최근 Form 4 `index.json` 4건이 일시적 404 후 5분 뒤 복구됨을 관찰했습니다. 이에 따라 등재된 `filingDate >= since_date` 서류의 404는 **2회 제한 재시도(3초, 10초)** 후 건너뛰기 + 이전 카드 유지 + `WARN`(종료 코드 `0`)으로 처리하며, 고유 접수번호 기준 `ops-state/state/skipped_filings.json`에 기록해 **연속 3회 이상 실패 시 `ERROR` + 종료 코드 `2`** 로 승격합니다. (목록 미등재 URL의 404는 기존대로 즉시 건너뜀)
