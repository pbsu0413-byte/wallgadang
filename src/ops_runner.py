"""
Phase 17: Azure 파이프라인 운영 러너 (src/ops_runner.py)
- 동시 실행 방지 파일 락 (ExecutionLockError)
- 시크릿 환경변수/Key Vault 참조 전용 로드 및 로그·매니페스트·HTML 비노출 검증
- 버전 관리 manifest.json 생성 (input_json_hash, prompt_version, model_deployment, validation_summary, generated_at)
- 검증 실패 시 이전 게시물 롤백("이전 결과 유지") 및 운영자 전용 알람 기록
- 마지막 갱신 시각 초과 시 Stale 데이터 지연 경고 배너 표시
- 빈 LLM 응답 / Azure content_filter 차단 시 재시도 후 사실 기반 폴백
- 선택적 Discord 웹훅 알림 (제목·링크만 전송, LLM 미사용)
"""

import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request
import yaml
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.blob_storage import (
    AzureBlobRestClient,
    DistributedLockError,
    download_prefix_from_blob,
    sync_directory_to_blob,
    upload_directory_to_blob,
)
from src.build_static_site import (
    PROJECT_ROOT,
    SITE_CONFIG_PATH,
    build_static_site,
    validate_rendered_html_directory,
)


class ExecutionLockError(RuntimeError):
    """이미 다른 파이프라인 프로세스가 실행 중일 때 발생하는 예외"""


@contextmanager
def acquire_execution_lock(lock_path: Path):
    """OS 파일 락 + PID 기록으로 동시 중복 실행을 차단한다."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise ExecutionLockError(f"Execution lock already held: {lock_path}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise ExecutionLockError(f"Execution lock already held: {lock_path}") from exc

        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} started_at={datetime.now(timezone.utc).isoformat()}\n")
        fh.flush()
        yield lock_path
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def get_runtime_secrets() -> Dict[str, str]:
    """시크릿은 환경변수(Azure Key Vault 참조)에서만 읽으며 코드/설정 파일에 저장하지 않는다."""
    return {
        "AZURE_OPENAI_API_KEY": os.environ.get("AZURE_OPENAI_API_KEY", ""),
        "SEC_USER_AGENT": os.environ.get("SEC_USER_AGENT", ""),
        "DISCORD_WEBHOOK_URL": os.environ.get("DISCORD_WEBHOOK_URL", ""),
        "AZURE_STORAGE_CONNECTION_STRING": os.environ.get("AZURE_STORAGE_CONNECTION_STRING", ""),
    }


_SANITIZE_INLINE_PATTERNS = (
    (r"sk-[A-Za-z0-9_-]{20,}", "***REDACTED***"),
    (r"AccountKey=[A-Za-z0-9+/=]{16,}", "AccountKey=***REDACTED***"),
    (r"SharedAccess" r"Signature=[^\s;\"']+", "***REDACTED_SAS***"),
    (r"DefaultEndpoints" r"Protocol=[^\s\"']+", "***REDACTED_CONN_STR***"),
    (r"sig=[A-Za-z0-9%+/=]{16,}", "sig=***REDACTED***"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----", "***REDACTED_PRIVATE_KEY***"),
)


def sanitize_text(text: str, secrets: Optional[Dict[str, str]] = None) -> str:
    """로그·알람·매니페스트에서 시크릿 문자열 및 접속 문자열 패턴을 마스킹한다."""
    out = text
    sec_map = secrets if secrets is not None else get_runtime_secrets()
    for _, val in sec_map.items():
        if val and len(val) >= 4:
            out = out.replace(val, "***REDACTED***")
    for pat, repl in _SANITIZE_INLINE_PATTERNS:
        out = re.sub(pat, repl, out)
    return out


def compute_inputs_hash(paths: List[Path], extra_tokens: Optional[List[str]] = None) -> str:
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda x: str(x)):
        if p.exists():
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
    for tok in (extra_tokens or []):
        h.update(str(tok).encode("utf-8"))
    return h.hexdigest()


def get_pipeline_hash_inputs(
    alerts_path: Path,
    facts_dir: Path,
    config_dir: Path = PROJECT_ROOT / "config",
    src_dir: Path = PROJECT_ROOT / "src",
) -> List[Path]:
    from src.build_static_site import find_latest_13f_period

    period = find_latest_13f_period(facts_dir) or "2026-06-30"
    return [
        alerts_path,
        facts_dir / f"top_k_summary_{period}.json",
        config_dir / "characters.yaml",
        config_dir / "forbidden_patterns.yaml",
        src_dir / "character_briefing.py",
        src_dir / "output_validator.py",
        src_dir / "run_e2e_azure.py",
    ]


def revalidate_or_regenerate_outputs(
    cached_texts: List[str],
    validator: Any,
    regenerate_fn: Any,
    cards: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """해시 재사용 시에도 현재 검증 규칙으로 재검증하고, 실패하면 재생성한다."""
    import re as _re

    failed_indices: List[int] = []
    for idx, txt in enumerate(cached_texts):
        if cards is not None and idx < len(cards) and cards[idx] is not None:
            passed = validator.validate_text(txt, cards[idx]).passed
        else:
            passed = not any(
                _re.search(pat, txt)
                for pats in (getattr(validator, "patterns", {}) or {}).values()
                for pat in pats
                if isinstance(pat, str) and pat.strip()
            )
        if not passed:
            failed_indices.append(idx)
    if not failed_indices:
        return {"reused": True, "regenerated": False, "failed_indices": [], "outputs": cached_texts}
    new_outputs = list(cached_texts)
    for idx in failed_indices:
        new_outputs[idx] = regenerate_fn(idx)
    return {"reused": False, "regenerated": True, "failed_indices": failed_indices, "outputs": new_outputs}


def check_is_stale(data_collected_at_iso: str, now_utc: Optional[datetime] = None, threshold_hours: int = 72) -> Tuple[bool, float]:
    """마지막 데이터 수집 성공 시각(data_collected_at)이 임계 시간(기본 72시간)을 초과했는지 판정한다."""
    now = now_utc or datetime.now(timezone.utc)
    clean = data_collected_at_iso.replace(" UTC", "").strip()
    try:
        if "T" in clean:
            dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        else:
            dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        elapsed_hours = (now - dt).total_seconds() / 3600.0
        return elapsed_hours > threshold_hours, round(elapsed_hours, 2)
    except Exception:
        return True, -1.0


MANIFEST_ALLOWED_FIELDS = {
    "status",
    "input_json_hash",
    "dialogue_source",
    "llm_dialogue_calls",
    "prompt_version",
    "model_deployment",
    "validation_summary",
    "generated_at",
    "data_collected_at",
}


def validate_manifest_schema(manifest: Dict[str, Any]) -> List[str]:
    """manifest.json에 허용 목록 외 필드나 내부 경로·리소스 ID가 없는지 검증한다."""
    errors: List[str] = []
    extra = set(manifest.keys()) - MANIFEST_ALLOWED_FIELDS
    if extra:
        errors.append(f"Disallowed manifest fields: {sorted(extra)}")
    serialized = json.dumps(manifest, ensure_ascii=False)
    for bad in ("C:\\", "/subscriptions/", "AccountKey=", "sk-"):
        if bad in serialized:
            errors.append(f"Sensitive/internal pattern in manifest: {bad}")
    return errors


ARTIFACT_SECRET_PATTERNS = (
    r"sk-[A-Za-z0-9]{20,}",
    r"AccountKey=[A-Za-z0-9+/=]{20,}",
    r"DefaultEndpoints" r"Protocol=",
    r"SharedAccess" r"Signature=",
    r"BEGIN [A-Z ]*PRIVATE KEY",
)
PERSONAL_EMAIL_PATTERN = (
    r"\b[A-Za-z0-9._%+-]+@"
    r"(?:gmail|naver|daum|hanmail|yahoo|outlook|hotmail|icloud|protonmail)"
    r"\.[A-Za-z]{2,}\b"
)
FORBIDDEN_SECRET_SUFFIXES = (".pem", ".pfx", ".key")
_SKIP_SCAN_DIRS = {"__pycache__", ".git", ".pytest_cache"}


def validate_production_artifacts(
    facts_dir: Path,
    alerts_path: Path,
    extra_scan_dirs: Optional[List[Path]] = None,
) -> List[str]:
    """게시/번들 생성 전 실제 산출물(Form 4, 13F, 설정/소스)의 출처·픽스처·시크릿·개인정보·메타데이터를 검증한다."""
    from src.build_static_site import FIXTURE_SENTINELS, find_latest_13f_period

    facts_dir = Path(facts_dir)
    alerts_path = Path(alerts_path)
    violations: List[str] = []

    # 1. Form 4 alerts provenance & schema check
    if not alerts_path.exists():
        violations.append(f"alerts_file_missing: {alerts_path.name}")
    else:
        try:
            alerts_raw = alerts_path.read_text(encoding="utf-8")
            alerts_data = json.loads(alerts_raw)
        except Exception as exc:
            violations.append(f"alerts_invalid_json: {exc}")
            alerts_raw = ""
            alerts_data = None

        if not isinstance(alerts_data, list):
            if alerts_data is not None:
                violations.append("alerts_not_list")
        else:
            for idx, entry in enumerate(alerts_data):
                alert = entry.get("alert") if isinstance(entry, dict) else None
                if not isinstance(alert, dict):
                    violations.append(f"alert_missing_object[{idx}]")
                    continue
                src_acc = alert.get("source_accession")
                if not isinstance(src_acc, str) or not src_acc.strip():
                    violations.append(f"alert_missing_source_accession[{idx}]")
                col_at = alert.get("collected_at")
                if not isinstance(col_at, str) or not col_at.strip():
                    violations.append(f"alert_missing_collected_at[{idx}]")
                if alert.get("is_fixture") is not False:
                    violations.append(f"alert_is_fixture_not_false[{idx}]: {alert.get('is_fixture')!r}")

        # 2a. Fixture sentinels in alerts_path
        for sent in FIXTURE_SENTINELS:
            if sent in alerts_raw:
                violations.append(f"fixture_sentinel_in_alerts: {sent}")

    # 2b. Fixture sentinels in facts_dir/*.json
    if facts_dir.exists():
        for fp in sorted(facts_dir.glob("*.json")):
            try:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for sent in FIXTURE_SENTINELS:
                if sent in txt:
                    violations.append(f"fixture_sentinel_in_facts({fp.name}): {sent}")

    # 3. Forbidden secret files, secret patterns, and personal emails
    scan_roots: List[Path] = []
    seen_roots = set()
    for candidate in [facts_dir, alerts_path.parent, *(extra_scan_dirs or [])]:
        if candidate is None:
            continue
        cpath = Path(candidate)
        key = str(cpath.resolve()) if cpath.exists() else str(cpath)
        if key not in seen_roots and cpath.exists():
            seen_roots.add(key)
            scan_roots.append(cpath)

    for root in scan_roots:
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            if any(part in _SKIP_SCAN_DIRS for part in p.parts):
                continue
            if p.name.startswith(".env") or p.suffix.lower() in FORBIDDEN_SECRET_SUFFIXES:
                violations.append(f"forbidden_secret_file: {p.name}")
                continue
            if p.suffix.lower() in (".py", ".yaml", ".yml", ".json", ".md", ".txt"):
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for pat in ARTIFACT_SECRET_PATTERNS:
                    if re.search(pat, txt):
                        violations.append(f"secret_pattern_detected({p.name}): {pat}")
                if re.search(PERSONAL_EMAIL_PATTERN, txt, flags=re.IGNORECASE):
                    violations.append(f"personal_email_detected({p.name})")

    # 4. Latest 13F period file existence and metadata (period_of_report/as_of_date + collected_at_kst)
    latest_period = find_latest_13f_period(facts_dir) if facts_dir.exists() else None
    if not latest_period:
        violations.append("latest_13f_period_missing")
    else:
        top_k_path = facts_dir / f"top_k_summary_{latest_period}.json"
        if not top_k_path.exists():
            violations.append(f"latest_13f_summary_missing: {top_k_path.name}")
        else:
            try:
                summary = json.loads(top_k_path.read_text(encoding="utf-8"))
            except Exception as exc:
                violations.append(f"latest_13f_invalid_json: {exc}")
                summary = None
            if isinstance(summary, dict):
                period_val = summary.get("period_of_report") or summary.get("as_of_date")
                if not isinstance(period_val, str) or not period_val.strip():
                    violations.append(f"latest_13f_missing_period_of_report: {top_k_path.name}")
                col_kst = summary.get("collected_at_kst")
                if not isinstance(col_kst, str) or not col_kst.strip():
                    violations.append(f"latest_13f_missing_collected_at_kst: {top_k_path.name}")
            elif summary is not None:
                violations.append(f"latest_13f_not_dict: {top_k_path.name}")

    return violations


def check_and_consume_llm_quota(
    quota_file: Path,
    daily_limit: int = 100,
    alert_log_path: Optional[Path] = None,
    blob_client: Optional[AzureBlobRestClient] = None,
) -> bool:
    """일일 LLM 호출 상한을 영속 저장소(Blob 또는 로컬 파일)에서 확인하고 1회 차감한다."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    blob_path = f"quota/llm_usage_{today}.json"
    state = {"date": today, "calls": 0}

    if blob_client is not None:
        raw = blob_client.get_blob("ops-state", blob_path)
        if raw is not None:
            try:
                loaded = json.loads(raw.decode("utf-8"))
                if loaded.get("date") == today:
                    state = loaded
            except Exception:
                pass
    else:
        quota_file = Path(quota_file)
        quota_file.parent.mkdir(parents=True, exist_ok=True)
        if quota_file.exists():
            try:
                loaded = json.loads(quota_file.read_text(encoding="utf-8"))
                if loaded.get("date") == today:
                    state = loaded
            except Exception:
                pass

    if int(state.get("calls", 0)) >= daily_limit:
        if alert_log_path is not None:
            record_operator_alert(
                alert_log_path,
                "WARN",
                f"Daily LLM call limit exceeded ({state.get('calls')}/{daily_limit}); preserving previous published site.",
            )
        return False

    state["calls"] = int(state.get("calls", 0)) + 1
    encoded = json.dumps(state, ensure_ascii=False, indent=2)
    if blob_client is not None:
        blob_client.put_blob("ops-state", blob_path, encoded.encode("utf-8"), content_type="application/json")
    else:
        Path(quota_file).write_text(encoded, encoding="utf-8")
    return True


def should_reuse_llm_by_input_hash(current_hash: str, previous_manifest: Optional[Dict[str, Any]]) -> bool:
    """이전 정상 게시본의 input_json_hash와 같으면 LLM을 재호출하지 않는다(호출 0회)."""
    if not previous_manifest:
        return False
    return (
        previous_manifest.get("status") == "published"
        and bool(current_hash)
        and previous_manifest.get("input_json_hash") == current_hash
    )


def decide_on_quota_exceeded(has_previous_published: bool) -> str:
    """일일 상한 도달 시 이전 게시본이 있으면 유지(폴백 덮어쓰기 금지), 최초 게시일 때만 폴백."""
    return "keep_previous" if has_previous_published else "use_fallback"


def fetch_secret_from_keyvault(vault_name: str, secret_name: str) -> str:
    """Container Apps Managed Identity로 Azure Key Vault 시크릿을 읽는다."""
    identity_ep = os.environ.get("IDENTITY_ENDPOINT", "").strip()
    identity_hdr = os.environ.get("IDENTITY_HEADER", "").strip()
    if not identity_ep or not identity_hdr:
        raise RuntimeError("Managed Identity endpoint not available")
    tok_url = f"{identity_ep}?api-version=2019-08-01&resource=https://vault.azure.net"
    tok = json.loads(
        urllib.request.urlopen(urllib.request.Request(tok_url, headers={"X-IDENTITY-HEADER": identity_hdr}), timeout=5).read()
    )["access_token"]
    kv_url = f"https://{vault_name}.vault.azure.net/secrets/{secret_name}?api-version=7.4"
    sec_data = json.loads(
        urllib.request.urlopen(urllib.request.Request(kv_url, headers={"Authorization": f"Bearer {tok}"}), timeout=5).read()
    )
    return sec_data.get("value", "")


def notify_operator(
    level: str,
    message: str,
    alert_log_path: Optional[Path] = None,
    blob_client: Optional[AzureBlobRestClient] = None,
    webhook_sender: Optional[Callable[[Dict[str, str]], None]] = None,
    secrets: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """실패·경고 시 비밀 값을 제거한 운영자 알림을 영속 저장소/웹훅 채널로 전송한다."""
    clean_msg = sanitize_text(message, secrets)
    payload = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "level": level,
        "message": clean_msg,
    }
    if str(level).upper() == "ERROR":
        print(f"[OPERATOR_ALERT][ERROR] {clean_msg}", file=sys.stderr, flush=True)
    if alert_log_path is not None:
        record_operator_alert(alert_log_path, level, clean_msg, secrets)
    if blob_client is not None:
        existing = blob_client.get_blob("ops-state", "alerts/operator_alerts.jsonl") or b""
        updated = existing + (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        blob_client.put_blob("ops-state", "alerts/operator_alerts.jsonl", updated, content_type="application/x-ndjson")
    if webhook_sender is not None:
        webhook_sender({"content": f"[{level}] {clean_msg}"})
    else:
        hook_url = os.environ.get("OPERATOR_ALERT_WEBHOOK_URL", "").strip()
        if hook_url:
            req = urllib.request.Request(
                hook_url,
                data=json.dumps({"content": f"[{level}] {clean_msg}"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10).read()
    return payload


def safe_llm_call_or_fallback(
    llm_callable: Callable[[], str],
    fallback_text: str,
    max_retries: int = 1,
    quota_file: Optional[Path] = None,
    daily_limit: int = 100,
    alert_log_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """재시도 상한(최대 2회) 및 일일 호출 상한을 적용하며, 빈 응답·content_filter·상한 초과 시 사실 폴백한다."""
    capped_retries = min(max_retries, 2)
    attempts = 0
    errors: List[str] = []
    for _ in range(capped_retries + 1):
        if quota_file is not None and not check_and_consume_llm_quota(
            quota_file, daily_limit=daily_limit, alert_log_path=alert_log_path
        ):
            errors.append("daily_llm_limit_exceeded")
            return {
                "text": fallback_text,
                "fallback_applied": True,
                "attempts": attempts,
                "errors": errors,
            }
        attempts += 1
        try:
            res = (llm_callable() or "").strip()
            if not res:
                errors.append("empty_llm_response")
                continue
            return {
                "text": res,
                "fallback_applied": False,
                "attempts": attempts,
                "errors": errors,
            }
        except Exception as exc:
            msg = str(exc)
            if "content_filter" in msg.lower() or "content management policy" in msg.lower():
                errors.append("azure_content_filter_blocked")
            else:
                errors.append(f"llm_error:{type(exc).__name__}")
    return {
        "text": fallback_text,
        "fallback_applied": True,
        "attempts": attempts,
        "errors": errors,
    }


def write_manifest(
    manifest_path: Path,
    input_paths: List[Path],
    prompt_version: str,
    model_deployment: str,
    validation_summary: Dict[str, Any],
    status: str = "published",
    generated_at: Optional[str] = None,
    data_collected_at: Optional[str] = None,
    dialogue_source: str = "code_template",
    llm_dialogue_calls: int = 0,
) -> Dict[str, Any]:
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    eff_prompt = "사용 안 함" if dialogue_source == "code_template" else prompt_version
    eff_model = "사용 안 함" if dialogue_source == "code_template" else model_deployment
    gen_ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    payload = {
        "status": status,
        "input_json_hash": compute_inputs_hash(input_paths, extra_tokens=[eff_prompt, eff_model]),
        "dialogue_source": dialogue_source,
        "llm_dialogue_calls": int(llm_dialogue_calls),
        "prompt_version": eff_prompt,
        "model_deployment": eff_model,
        "validation_summary": validation_summary,
        "generated_at": gen_ts,
        "data_collected_at": data_collected_at if data_collected_at is not None else gen_ts,
    }
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def record_operator_alert(alert_log_path: Path, level: str, message: str, secrets: Optional[Dict[str, str]] = None) -> None:
    """운영자 전용 알람 로그 (공개 HTML에는 절대 노출하지 않음)."""
    alert_log_path = Path(alert_log_path)
    alert_log_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "level": level,
        "message": sanitize_text(message, secrets),
    }
    with open(alert_log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def format_discord_payload(cards: List[Dict[str, str]]) -> Dict[str, Any]:
    """새로 게시된 카드의 제목과 링크만 조합 (LLM 호출 없음)."""
    lines = ["**[SEC 공시 브리핑] 새 Form 4 속보 게시**"]
    for c in cards[:5]:
        lines.append(f"- {c.get('title', '제목 없음')}: {c.get('url', '')}")
    return {"content": "\n".join(lines)}


def send_discord_notification(cards: List[Dict[str, str]], dry_run: bool = True) -> Dict[str, Any]:
    payload = format_discord_payload(cards)
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if dry_run or not webhook_url:
        return {"sent": False, "dry_run": True, "card_count": len(cards), "payload": payload}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return {"sent": True, "status_code": resp.status, "card_count": len(cards)}


def resolve_sync_dry_run(ops_cfg: Dict[str, Any]) -> bool:
    """SYNC_DRY_RUN이 정확히 'false'(대소문자 무시)일 때만 False(실제 삭제)를 반환하고, 그 외 모든 값은 True(dry-run)를 반환한다."""
    env_val = os.environ.get("SYNC_DRY_RUN")
    if env_val is not None:
        if env_val.strip().lower() == "false":
            return False
        return True
    return bool(ops_cfg.get("sync_dry_run", True))


def run_ops_pipeline(
    site_dir: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    lock_file: Optional[Path] = None,
    manifest_file: Optional[Path] = None,
    alert_log_file: Optional[Path] = None,
    fast_alerts_path: Optional[Path] = None,
    facts_dir: Optional[Path] = None,
    last_updated: Optional[str] = None,
    simulate_validation_failure: bool = False,
    blob_client: Optional[AzureBlobRestClient] = None,
    sec_collection_succeeded: bool = True,
    data_collected_at: Optional[str] = None,
) -> Dict[str, Any]:
    with open(SITE_CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    ops_cfg = cfg.get("ops", {})
    out_site = Path(site_dir) if site_dir else (PROJECT_ROOT / cfg.get("site", {}).get("output_dir", "site"))
    bak_dir = Path(backup_dir) if backup_dir else (PROJECT_ROOT / ops_cfg.get("backup_dir", "data/ops/site_backup"))
    lck_path = Path(lock_file) if lock_file else (PROJECT_ROOT / ops_cfg.get("lock_file", "data/ops/pipeline.lock"))
    man_path = Path(manifest_file) if manifest_file else (out_site / "manifest.json")
    alt_log = Path(alert_log_file) if alert_log_file else (PROJECT_ROOT / ops_cfg.get("alert_log_file", "data/ops/operator_alerts.jsonl"))

    f_alerts = Path(fast_alerts_path) if fast_alerts_path else (PROJECT_ROOT / "data" / "processed" / "fast_alerts" / "latest_fast_alerts.json")
    f_facts = Path(facts_dir) if facts_dir else (PROJECT_ROOT / "data" / "processed" / "facts")
    secrets = get_runtime_secrets()
    secret_list = [v for v in secrets.values() if v]

    if blob_client is None:
        sa_name = os.environ.get("AZURE_STORAGE_ACCOUNT_NAME", "").strip()
        if sa_name and not secrets.get("AZURE_STORAGE_CONNECTION_STRING"):
            blob_client = AzureBlobRestClient.from_managed_identity(sa_name)
        elif secrets.get("AZURE_STORAGE_CONNECTION_STRING"):
            blob_client = AzureBlobRestClient.from_connection_string(secrets["AZURE_STORAGE_CONNECTION_STRING"])

    now_utc = datetime.now(timezone.utc)
    build_time_str = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
    threshold_h = int(ops_cfg.get("stale_threshold_hours", 72))

    # 직전 manifest는 새 manifest를 쓰기 전에 읽으며, Azure(blob_client 있음)에서는 반드시 $web/manifest.json만 읽는다.
    if last_updated is not None:
        effective_collected_at = last_updated
        is_stale, elapsed_h = check_is_stale(effective_collected_at, now_utc=now_utc, threshold_hours=threshold_h)
    elif sec_collection_succeeded:
        effective_collected_at = data_collected_at or build_time_str
        is_stale, elapsed_h = check_is_stale(effective_collected_at, now_utc=now_utc, threshold_hours=threshold_h)
    else:
        prev_collected_at: Optional[str] = None
        read_err: Optional[str] = None
        try:
            if blob_client is not None:
                raw_prev_man = blob_client.get_blob("$web", "manifest.json")
                if raw_prev_man:
                    prev_collected_at = str(json.loads(raw_prev_man.decode("utf-8")).get("data_collected_at") or "").strip() or None
            elif man_path.exists():
                prev_collected_at = str(json.loads(man_path.read_text(encoding="utf-8")).get("data_collected_at") or "").strip() or None
        except Exception as exc:
            read_err = str(exc)

        if prev_collected_at:
            effective_collected_at = prev_collected_at
            is_stale, elapsed_h = check_is_stale(prev_collected_at, now_utc=now_utc, threshold_hours=threshold_h)
        else:
            effective_collected_at = ""
            is_stale, elapsed_h = False, 0.0
            warn_msg = (
                f"Previous manifest.json read failed ({read_err}); treating as non-stale."
                if read_err
                else "Previous manifest.json not found or missing data_collected_at; treating as non-stale."
            )
            record_operator_alert(alt_log, "WARN", warn_msg)

    updated_str = effective_collected_at or "미확인"
    stale_banner = (
        f"데이터 갱신 지연 경고: 마지막 데이터 수집 후 {elapsed_h:.1f}시간 경과 (기준 {threshold_h}시간 초과)"
        if is_stale else None
    )

    @contextmanager
    def _combined_lock():
        if blob_client is not None:
            try:
                with blob_client.lease_lock("ops-state", "locks/pipeline.lock", duration=60):
                    with acquire_execution_lock(lck_path):
                        yield
            except DistributedLockError as exc:
                raise ExecutionLockError(str(exc)) from exc
        else:
            with acquire_execution_lock(lck_path):
                yield

    with _combined_lock():
        # 1. Backup existing published site if present (from blob $web or local)
        if blob_client is not None:
            existing_web = blob_client.list_blobs("$web")
            if existing_web:
                if bak_dir.exists():
                    shutil.rmtree(bak_dir)
                download_prefix_from_blob(blob_client, "$web", "", bak_dir)
                upload_directory_to_blob(blob_client, bak_dir, "ops-state", prefix="site-backup")
        elif out_site.exists() and (out_site / "index.html").exists():
            if bak_dir.exists():
                shutil.rmtree(bak_dir)
            shutil.copytree(out_site, bak_dir)

        # 2. Build candidate site
        build_info = build_static_site(
            output_dir=out_site,
            fast_alerts_path=f_alerts,
            facts_dir=f_facts,
            last_updated=updated_str,
            stale_banner=stale_banner,
        )

        # 3. Validate rendered HTML
        html_errors = validate_rendered_html_directory(out_site, secret_values=secret_list)
        if simulate_validation_failure:
            html_errors.append("simulated_validation_failure")

        # 4. Rollback if validation failed
        if html_errors:
            record_operator_alert(alt_log, "ERROR", f"Site validation failed, rolling back: {html_errors}", secrets)
            if blob_client is not None and blob_client.list_blobs("ops-state", prefix="site-backup"):
                if bak_dir.exists():
                    shutil.rmtree(bak_dir)
                download_prefix_from_blob(blob_client, "ops-state", "site-backup", bak_dir)

            if bak_dir.exists() and (bak_dir / "index.html").exists():
                shutil.rmtree(out_site, ignore_errors=True)
                shutil.copytree(bak_dir, out_site)
                rollback_msg = f"이전 결과 유지 · 갱신 시각: {updated_str} (최신 검증 실패로 자동 롤백됨)"
                for html_p in out_site.glob("*.html"):
                    txt = html_p.read_text(encoding="utf-8")
                    if 'data-banner="rollback"' not in txt:
                        txt = txt.replace(
                            '<main class="container">',
                            f'<main class="container">\n<div class="banner-rollback" data-banner="rollback">{rollback_msg}</div>',
                        )
                        html_p.write_text(txt, encoding="utf-8")
                if blob_client is not None:
                    upload_directory_to_blob(blob_client, out_site, "$web")

            manifest = write_manifest(
                man_path,
                [f_alerts, f_facts / "top_k_summary_2026-06-30.json"],
                prompt_version=ops_cfg.get("prompt_version", "phase17-v1.0"),
                model_deployment=os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5-mini"),
                validation_summary={"status": "rolled_back", "html_errors": html_errors},
                status="rolled_back",
                generated_at=build_time_str,
                data_collected_at=effective_collected_at,
            )
            if blob_client is not None:
                ts_tag = now_utc.strftime("%Y%m%dT%H%M%SZ")
                blob_client.put_blob("ops-state", f"manifests/manifest_{ts_tag}_rolled_back.json", man_path.read_bytes(), "application/json")
                blob_client.put_blob("$web", "manifest.json", man_path.read_bytes(), "application/json")
            return {"status": "rolled_back", "errors": html_errors, "manifest": manifest, "azure_blob_used": blob_client is not None}

        # 5. Publish manifest & upload to Azure Blob $web if configured
        manifest = write_manifest(
            man_path,
            get_pipeline_hash_inputs(f_alerts, f_facts),
            prompt_version=ops_cfg.get("prompt_version", "phase17-v1.0"),
            model_deployment=os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5-mini"),
            validation_summary={
                "status": "passed",
                "pages_built": len(build_info["pages"]),
                "form4_count": build_info["form4_count"],
                "13f_all_count": build_info["13f_all_count"],
                "html_errors": [],
                "is_stale": is_stale,
            },
            status="published",
            generated_at=build_time_str,
            data_collected_at=effective_collected_at,
        )
        sync_res = None
        if blob_client is not None:
            sync_res = sync_directory_to_blob(
                blob_client,
                out_site,
                "$web",
                validation_passed=True,
                dry_run=resolve_sync_dry_run(ops_cfg),
                min_file_ratio=float(ops_cfg.get("sync_min_file_ratio", 0.5)),
                min_file_count=int(ops_cfg.get("sync_min_file_count", 5)),
                notify_fn=lambda lvl, msg: notify_operator(
                    lvl,
                    msg,
                    alert_log_path=PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl",
                    blob_client=blob_client,
                ),
            )
            ts_tag = now_utc.strftime("%Y%m%dT%H%M%SZ")
            blob_client.put_blob("ops-state", f"manifests/manifest_{ts_tag}.json", man_path.read_bytes(), "application/json")
        return {"status": "published", "build_info": build_info, "manifest": manifest, "azure_blob_used": blob_client is not None, "sync_result": sync_res}


if __name__ == "__main__":
    result = run_ops_pipeline()
    print(json.dumps(result, ensure_ascii=False, indent=2))
