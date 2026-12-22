"""
Phase 20: Azure Container Apps Job 엔드투엔드(E2E) 실행 스크립트 (src/run_e2e_azure.py)
- 1단계: SEC EDGAR Form 4 수집 (요청 수, 초당 속도, 403/429 여부 계측)
- 2단계: 입력 해시 비교 -> 동일 해시 시 LLM 0회 재사용 / 변경 또는 --force-llm 시 Key Vault 시크릿으로 Azure OpenAI 호출 및 실제 usage 계측
- 3단계: OutputValidator 검증, 정적 사이트 빌드, Blob $web 게시 및 영속 매니페스트/카운터 저장
- 4단계: 실패 시 notify_operator 호출 (비밀 값 마스킹, 공개 페이지 비노출)
"""

import argparse
import inspect
import json
import os
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.blob_storage import AzureBlobRestClient, DistributedLockError
from src.build_static_site import PROJECT_ROOT, SITE_CONFIG_PATH, _load_yaml
from src.fast_filings import FastFilingsParser, FastAlertBuilder, assert_no_test_modules_loaded, split_alert_by_row_delay, get_section_key
from src.ops_runner import (
    ExecutionLockError,
    check_and_consume_llm_quota,
    compute_inputs_hash,
    decide_on_quota_exceeded,
    fetch_secret_from_keyvault,
    get_pipeline_hash_inputs,
    notify_operator,
    revalidate_or_regenerate_outputs,
    run_ops_pipeline,
    sanitize_text,
    should_reuse_llm_by_input_hash,
    validate_production_artifacts,
)
from src.output_validator import OutputValidator


class ArtifactValidationError(RuntimeError):
    """게시 전 산출물 검증 위반 시 발생하는 예외 (종료 코드 3, 이전 $web 유지)"""


class StorageOrPublishError(RuntimeError):
    """저장소 또는 게시 단계 오류 시 발생하는 예외 (종료 코드 4, 이전 $web 유지)"""


def classify_exception(exc: BaseException) -> Tuple[int, str]:
    """예외 유형을 종료 코드 규약(1/3/4)과 failure 라벨로 분류한다."""
    if isinstance(exc, ArtifactValidationError):
        return 3, "artifact_validation"
    if isinstance(exc, (StorageOrPublishError, DistributedLockError, ExecutionLockError)):
        return 4, "storage_or_publish"
    return 1, "unhandled_exception"


def load_secrets_from_keyvault_or_env(vault_name: str) -> Dict[str, str]:
    """운영(Container Apps Job)에서는 Key Vault Managed Identity로 읽고, 로컬에서는 env를 사용한다."""
    keys = {
        "AZURE_OPENAI_API_KEY": "azure-openai-api-key",
        "AZURE_OPENAI_ENDPOINT": "azure-openai-endpoint",
        "AZURE_OPENAI_DEPLOYMENT_NAME": "azure-openai-deployment",
        "SEC_USER_AGENT": "sec-user-agent",
    }
    loaded: Dict[str, str] = {}
    used_kv = False
    for env_k, kv_k in keys.items():
        val = os.environ.get(env_k, "").strip()
        if not val and vault_name and os.environ.get("IDENTITY_ENDPOINT"):
            val = fetch_secret_from_keyvault(vault_name, kv_k)
            used_kv = True
        if val:
            os.environ[env_k] = val
        loaded[env_k] = val
    return {"used_keyvault": used_kv, "keys_present": [k for k, v in loaded.items() if v]}


def call_azure_openai_with_usage(prompt: str, max_completion_tokens: int = 4000) -> Dict[str, Any]:
    endpoint = os.environ["AZURE_OPENAI_ENDPOINT"].rstrip("/")
    api_key = os.environ["AZURE_OPENAI_API_KEY"]
    deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5-mini")
    api_ver = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-12-01-preview")
    url = f"{endpoint}/openai/deployments/{deployment}/chat/completions?api-version={api_ver}"
    body = json.dumps({
        "messages": [
            {"role": "system", "content": "SEC 공시 사실 요약 도우미입니다. 원문 사실만 간결히 답하세요."},
            {"role": "user", "content": prompt},
        ],
        "max_completion_tokens": max_completion_tokens,
        "reasoning_effort": "low",
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"].get("content", "")
    usage = data.get("usage", {})
    return {"content": content, "usage": usage}


def run_e2e(force_llm: bool = False, simulate_failure: bool = False, health_check: bool = False) -> Dict[str, Any]:
    assert_no_test_modules_loaded()
    sa_name = os.environ.get("AZURE_STORAGE_ACCOUNT_NAME", "").strip()
    kv_name = os.environ.get("AZURE_KEYVAULT_NAME", "").strip()
    blob_client = None
    if sa_name and os.environ.get("IDENTITY_ENDPOINT"):
        blob_client = AzureBlobRestClient.from_managed_identity(sa_name)
    elif os.environ.get("AZURE_STORAGE_CONNECTION_STRING"):
        blob_client = AzureBlobRestClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"])

    kv_info = load_secrets_from_keyvault_or_env(kv_name)
    bundle_git_commit = "unknown"
    for bp in (PROJECT_ROOT / "bundle_info.json", PROJECT_ROOT / "dist" / "bundle_manifest.json"):
        if bp.exists():
            try:
                bundle_git_commit = str(json.loads(bp.read_text(encoding="utf-8")).get("git_commit") or "unknown")
                break
            except Exception:
                pass

    report: Dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "bundle_git_commit": bundle_git_commit,
        "keyvault_auth": kv_info,
        "steps": {},
    }

    try:
        if simulate_failure:
            raise RuntimeError("Simulated E2E failure for operator alert verification")

        # Step 1: SEC EDGAR collection (429/5xx/타임아웃/빈 응답 시 이전 카드 유지 + ERROR 로그 + 게시 계속)
        t0 = time.perf_counter()
        alerts_path = PROJECT_ROOT / "data" / "processed" / "fast_alerts" / "latest_fast_alerts.json"
        from src.run_fast_alerts import (
            load_previous_alerts,
            run_fast_alerts as run_fast_alerts_main,
            save_alerts_atomic,
        )

        prev_alerts_list, prev_cards_source = load_previous_alerts(alerts_path, blob_client=blob_client)
        prev_alerts_count = len(prev_alerts_list)

        sec_collection_succeeded = True
        sec_error_msg = None
        failed_institutions: List[Dict[str, Any]] = []
        skipped_filings: List[Dict[str, Any]] = []
        persistent_skipped_errors: List[Dict[str, Any]] = []
        try:
            rfa_params = inspect.signature(run_fast_alerts_main).parameters
            rfa_kwargs: Dict[str, Any] = {}
            if "blob_client" in rfa_params:
                rfa_kwargs["blob_client"] = blob_client
            if "preloaded_prev" in rfa_params:
                rfa_kwargs["preloaded_prev"] = (prev_alerts_list, prev_cards_source)
            fast_res = run_fast_alerts_main(**rfa_kwargs)
            if isinstance(fast_res, dict):
                if fast_res.get("prev_cards_source"):
                    prev_cards_source = str(fast_res["prev_cards_source"])
                skipped_filings = list(fast_res.get("skipped_filings") or [])
                persistent_skipped_errors = list(fast_res.get("persistent_skipped_errors") or [])
                if fast_res.get("failed_institutions"):
                    failed_institutions = list(fast_res["failed_institutions"])
                    sec_collection_succeeded = False
                    failed_names = [str(fi.get("name", "unknown")) for fi in failed_institutions]
                    sec_error_msg = (
                        f"Partial SEC Form 4 collection failure ({len(failed_names)} institutions): "
                        f"{', '.join(failed_names)}"
                    )
                    notify_operator(
                        "ERROR",
                        f"{sec_error_msg} (previous cards preserved for failed institutions)",
                        alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                        blob_client=blob_client,
                    )
                if persistent_skipped_errors:
                    sec_collection_succeeded = False
                    acc_summary = ", ".join(
                        f"{e.get('accession')}({e.get('consecutive_failures')}회 연속)"
                        for e in persistent_skipped_errors
                    )
                    pers_msg = f"Persistent skipped Form 4 filings reached error threshold: {acc_summary}"
                    sec_error_msg = f"{sec_error_msg}; {pers_msg}" if sec_error_msg else pers_msg
                    notify_operator(
                        "ERROR",
                        pers_msg,
                        alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                        blob_client=blob_client,
                    )
            alerts_data = json.loads(alerts_path.read_text(encoding="utf-8")) if alerts_path.exists() else []
            if prev_alerts_count > 0 and len(alerts_data) == 0:
                raise RuntimeError("Empty Form 4 response while previous alerts existed")
        except Exception as sec_exc:
            sec_collection_succeeded = False
            sec_error_msg = str(sec_exc)
            alerts_data = list(prev_alerts_list)
            if prev_alerts_list:
                save_alerts_atomic(alerts_data, alerts_path, blob_client=blob_client)
            notify_operator(
                "ERROR",
                f"SEC Form 4 collection failed (reusing previous alerts): {sec_error_msg}",
                alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                blob_client=blob_client,
            )

        sec_elapsed = round(time.perf_counter() - t0, 2)
        sec_status = (
            "ok"
            if sec_collection_succeeded
            else (
                "partial_failure_reused_previous"
                if (failed_institutions or persistent_skipped_errors)
                else "failed_reused_previous"
            )
        )
        report["steps"]["sec_collection"] = {
            "duration_sec": sec_elapsed,
            "alerts_collected": len(alerts_data),
            "prev_cards_source": prev_cards_source,
            "skipped_count": len(skipped_filings),
            "status": sec_status,
            **({"failed_institutions": [str(fi.get("name", "unknown")) for fi in failed_institutions]} if failed_institutions else {}),
            **({"persistent_skipped_errors": [e.get("accession") for e in persistent_skipped_errors]} if persistent_skipped_errors else {}),
            **({"error": sec_error_msg} if sec_error_msg else {}),
        }

        # Step 2: Hash check + LLM call / reuse
        t1 = time.perf_counter()
        site_cfg = _load_yaml(SITE_CONFIG_PATH)
        prompt_ver = site_cfg.get("ops", {}).get("prompt_version", "phase17-v1.0")
        model_dep = os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5-mini")
        facts_dir = PROJECT_ROOT / "data" / "processed" / "facts"
        cur_hash = compute_inputs_hash(
            get_pipeline_hash_inputs(alerts_path, facts_dir),
            extra_tokens=[prompt_ver, model_dep],
        )
        prev_manifest = None
        if blob_client is not None:
            try:
                raw_man = blob_client.get_blob("$web", "manifest.json")
            except Exception as blob_exc:
                raise StorageOrPublishError(f"Failed to read previous manifest from Blob storage: {blob_exc}") from blob_exc
            if raw_man:
                prev_manifest = json.loads(raw_man.decode("utf-8"))

        reuse = (not force_llm) and should_reuse_llm_by_input_hash(cur_hash, prev_manifest)
        if reuse:
            validator = OutputValidator()
            card_texts = [json.dumps(entry.get("card", {}), ensure_ascii=False) for entry in alerts_data]
            reval = revalidate_or_regenerate_outputs(
                card_texts,
                validator,
                regenerate_fn=lambda idx: "",
            )
            if reval["failed_indices"]:
                reuse = False
        llm_calls = 0
        usage_totals = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0}
        quota_action = "normal"

        # 예약 실행에서는 연결 확인 호출을 수행하지 않으며, 수동 health_check=True일 때만 실행(일일 대사 카운터 미소모)
        if health_check and not reuse and os.environ.get("AZURE_OPENAI_API_KEY"):
            for entry in alerts_data[:3]:
                issuer = entry["alert"]["issuer_name"]
                codes = ",".join(entry["alert"]["transaction_codes"])
                res = call_azure_openai_with_usage(f"{issuer} Form 4 공시(코드 {codes}) 한 줄 요약 사실 확인")
                llm_calls += 1
                u = res.get("usage", {})
                usage_totals["prompt_tokens"] += u.get("prompt_tokens", 0)
                usage_totals["completion_tokens"] += u.get("completion_tokens", 0)
                usage_totals["reasoning_tokens"] += u.get("completion_tokens_details", {}).get("reasoning_tokens", 0)
                usage_totals["total_tokens"] += u.get("total_tokens", 0)

        report["steps"]["llm_connectivity_check"] = {
            "duration_sec": round(time.perf_counter() - t1, 2),
            "health_check_requested": bool(health_check),
            "reused_by_hash": reuse,
            "connectivity_calls": llm_calls,
            "llm_dialogue_calls": 0,
            "usage": usage_totals,
            "quota_action": quota_action,
        }

        # Step 2.5: Pre-publish production artifact validation (실패 시 게시 중단, 이전 게시물 유지, ERROR 알림)
        artifact_violations = validate_production_artifacts(
            facts_dir=facts_dir,
            alerts_path=alerts_path,
        )
        report["steps"]["artifact_validation"] = {
            "passed": len(artifact_violations) == 0,
            "violation_count": len(artifact_violations),
            **({"violations": artifact_violations} if artifact_violations else {}),
        }
        if artifact_violations:
            raise ArtifactValidationError(
                f"Pre-publish artifact validation failed ({len(artifact_violations)} violations; "
                f"publish aborted, previous site preserved): " + "; ".join(artifact_violations[:5])
            )

        # Step 3: Publish static site (저장소/게시 오류 시 StorageOrPublishError -> 종료 코드 4, 이전 $web 유지)
        t2 = time.perf_counter()
        if quota_action == "keep_previous":
            ops_res = {"status": "quota_preserved_previous"}
        else:
            try:
                ops_res = run_ops_pipeline(
                    blob_client=blob_client,
                    sec_collection_succeeded=sec_collection_succeeded,
                )
            except ArtifactValidationError:
                raise
            except Exception as pub_exc:
                raise StorageOrPublishError(f"Storage/publish step failed (previous site preserved): {pub_exc}") from pub_exc
        report["steps"]["publish"] = {
            "duration_sec": round(time.perf_counter() - t2, 2),
            "status": ops_res["status"],
            "reused_by_hash": ops_res.get("reused_by_hash"),
            "sync_result": ops_res.get("sync_result"),
        }
        report["status"] = "succeeded"

    except Exception as exc:
        report["status"] = "failed"
        report["error"] = sanitize_text(str(exc))
        try:
            notify_operator(
                "ERROR",
                f"Azure E2E Job failed: {exc}",
                alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                blob_client=blob_client,
            )
        except Exception:
            notify_operator(
                "ERROR",
                f"Azure E2E Job failed: {exc}",
                alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                blob_client=None,
            )
        if blob_client is not None:
            try:
                blob_client.put_blob(
                    "ops-state",
                    "e2e_reports/latest_e2e_report.json",
                    json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                    content_type="application/json",
                )
            except Exception:
                pass
        raise

    if blob_client is not None:
        try:
            blob_client.put_blob(
                "ops-state",
                "e2e_reports/latest_e2e_report.json",
                json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                content_type="application/json",
            )
        except Exception as rep_exc:
            raise StorageOrPublishError(f"Failed to write e2e report to Blob storage: {rep_exc}") from rep_exc
    return report


def determine_exit_code(report: Dict[str, Any], ops_cfg: Dict[str, Any]) -> int:
    """게시 및 manifest 기록 완료 후 SEC 수집 실패(전체/부분) 시 non-zero(2) 종료코드를 반환한다."""
    if not ops_cfg.get("exit_nonzero_on_sec_failure", True):
        return 0
    sec_step = (report.get("steps") or {}).get("sec_collection") or {}
    if sec_step.get("status") != "ok":
        return 2
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점: 모든 예외를 포착해 stdout에 경보 감지용 JSON 1줄을 출력하고 종료 코드 규약(0/1/2/3/4)으로 종료한다."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--force-llm", action="store_true")
    parser.add_argument("--simulate-failure", action="store_true")
    parser.add_argument("--health-check", action="store_true")
    args = parser.parse_args(argv)
    try:
        out = run_e2e(
            force_llm=args.force_llm,
            simulate_failure=args.simulate_failure,
            health_check=args.health_check,
        )
        ops_cfg = _load_yaml(SITE_CONFIG_PATH).get("ops", {})
        exit_code = determine_exit_code(out, ops_cfg)
        out["exit_code"] = exit_code
        print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
        return exit_code
    except Exception as exc:
        exit_code, failure_kind = classify_exception(exc)
        short_msg = sanitize_text(str(exc)).replace("\r", " ").replace("\n", " ").strip()[:300]
        traceback.print_exc(file=sys.stderr)
        print(
            json.dumps(
                {"exit_code": exit_code, "failure": failure_kind, "message": short_msg},
                ensure_ascii=False,
            ),
            flush=True,
        )
        return exit_code


if __name__ == "__main__":
    sys.exit(main())
