# Azure 운영 아키텍처 및 영속 저장소·분산 락 가이드

## 1. 영속 저장소 vs 컨테이너 임시 디스크 분리

Container Apps Job의 컨테이너 로컬 디스크는 작업 종료 시 소멸하므로, 상태·캐시·백업·락은 **모두 Azure Blob Storage 영속 저장소**에 둡니다.

| 데이터 구분 | 저장 위치 | 영속성 | 비고 |
| :--- | :--- | :--- | :--- |
| **정적 웹 호스팅 파일** | Azure Blob `$web` 컨테이너 | 영속 | `index.html`, `form4.html`, `13f.html`, `about.html`, `characters.html`, `contact.html`, `privacy.html`, `ads.txt`, `manifest.json` |
| **이전 빌드 백업** | Azure Blob `ops-state/site-backup/` | 영속 | 검증 실패 시 컨테이너 재시작 여부와 무관하게 직전 정상 빌드 복원 |
| **SEC 원본 캐시** | Azure Blob `ops-state/raw-cache/` | 영속 | SEC EDGAR 원본 XML/JSON 재다운로드 방지 |
| **매니페스트 이력** | Azure Blob `ops-state/manifests/` | 영속 | 실행 시점별 `manifest_<UTC>.json` 버전 이력 보존 |
| **분산 실행 락** | Azure Blob `ops-state/locks/pipeline.lock` | 영속 | Blob Lease(60초 배타적 임대)로 다중 인스턴스 동시 실행 차단 |
| **실행 중 임시 작업 디렉토리** | 컨테이너 `/tmp` | 임시(소멸 허용) | 빌드 중간 산출물 생성용이며 종료 후 소멸해도 무방 |

## 2. 동시 실행 방지 (분산 락 + Job 제한 병행)
- **Container Apps Job 설정**: `parallelism: 1`, `replicaCompletionCount: 1`
- **애플리케이션 분산 락 (`src/blob_storage.py`)**: `AzureBlobRestClient.lease_lock("ops-state", "locks/pipeline.lock")`로 Azure Blob Lease를 획득하며, 이미 다른 인스턴스가 Lease를 보유한 상태면 HTTP `409 Conflict` -> `DistributedLockError` / `ExecutionLockError`로 즉시 중단됩니다.

## 3. 시크릿·RBAC 전환·키 재생성 및 비용 안전장치
- **운영 인증 전환**: 운영 환경에서는 `AZURE_STORAGE_CONNECTION_STRING`(계정 키)을 사용하지 않고 **Container Apps Job의 Managed Identity + RBAC(`Storage Blob Data Contributor`, `Key Vault Secrets User`)**로 전환하며, 스토리지 계정 키 기반 접근(`allowSharedKeyAccess: false`)을 비활성화합니다.
- **스테이징 검증 후 키 재생성(사람 수행)**: 스테이징 검증 과정에서 연결 문자열을 사용했으므로 검증 완료 직후 Azure 포털 또는 `az storage account keys renew`로 스테이징 스토리지 계정 키를 반드시 재생성합니다.
- **REST 클라이언트 선택 사유**: `src/blob_storage.py`는 최소 컨테이너 이미지(`python:3.12-slim`)에서 외부 패키지 없이 동작하도록 표준 라이브러리 REST 클라이언트(Managed Identity Bearer + SharedKey 지원)로 구현했으며, 단위 테스트(`test_phase18_closure.py`, `test_phase19_closure.py`)와 실제 스테이징 Blob 업로드·Lease 동시성·롤백 시험으로 검증했습니다. 운영 고도화 시 `azure-storage-blob` 공식 SDK로 교체를 검토할 수 있습니다.
- **비용 안전장치**:
  - **코드 레벨**: `safe_llm_call_or_fallback`에서 재시도 상한(`max_retries <= 2`)과 일일 호출 상한(`daily_limit = 100`)을 강제하며, 초과 시 LLM 호출을 차단하고 사실 기반 폴백 및 운영자 알림(`data/ops/operator_alerts.jsonl`)을 기록합니다.
  - **Azure 레벨**: 구독 예산 알림(Budget Alert)과 Azure OpenAI 배포의 분당 토큰/요청 한도(TPM/RPM)를 설정합니다.
  - **1회 전체 실행 예상 호출량**: Form 4(9건) + 13F 상위 K(15건) 기준 LLM 호출 **24회**, 예상 토큰 약 **60,000~80,000 tokens** (`gpt-5-mini` 기준).
