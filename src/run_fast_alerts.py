"""
Phase 16: Track 1 Form 4 수집 및 5-섹션 분리 리포트 생성 배치 스크립트 (src/run_fast_alerts.py).
- 섹션 1 (listed_breaking): 상장 주식 시장 거래 속보 (코드 P/S, 기한 내)
- 섹션 2 (non_market): 기타 지분 변동 (비시장 거래: 코드 A, G, M, F, D 등 — 속보 제외)
- 섹션 3 (unlisted): 상장 주식 아님 (티커 없음, 기한 내)
- 섹션 4 (delayed): 지연 제출 (행 단위 법정 기한 2영업일 초과 — 속보 제외)
- 섹션 5 (issuer_insider): 추적 기관 임직원의 개인 거래 (config 기본 비표시 옵션 적용)
- 13D/13G 수집은 보류 상태
"""

import inspect
import json
import os
import uuid
import yaml
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple
from dataclasses import asdict

from src.fast_filings import (
    FastFilingsParser,
    FastAlertBuilder,
    FastFilingAlert,
    FixtureLeakError,
    SCOPE_NOTICE,
    assert_no_test_modules_loaded,
    classify_sec_error,
    load_form4_display_config,
    split_alert_by_row_delay,
    get_section_key,
)
from src.output_validator import OutputValidator

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PERSISTENT_ALERTS_CONTAINER = "ops-state"
PERSISTENT_ALERTS_BLOB = "state/latest_fast_alerts.json"
PERSISTENT_SKIPPED_BLOB = "state/skipped_filings.json"

NON_FAILURE_SKIP_REASONS = {"zero_share", "no_transactions"}
_REASON_NORM_MAP = {
    "skip_404": "not_found",
    "skip_parse_error": "parse_error",
    "transient_failure": "transient_error",
    "zero_share": "zero_share",
    "no_transactions": "no_transactions",
    "parse_error": "parse_error",
    "not_found": "not_found",
    "transient_error": "transient_error",
}


def normalize_skip_reason(reason: str) -> str:
    return _REASON_NORM_MAP.get(str(reason or "").strip(), "parse_error")


def load_previous_skipped(skipped_path: Path, blob_client: Any = None) -> Dict[str, Dict[str, Any]]:
    """이전 실행의 건너뜀 이력(고유 접수번호 기준)을 읽는다."""
    if blob_client is not None:
        try:
            raw = blob_client.get_blob(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_SKIPPED_BLOB)
            if raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed
        except Exception as e:
            logger.warning(f"Failed to read {PERSISTENT_ALERTS_CONTAINER}/{PERSISTENT_SKIPPED_BLOB} ({e}); starting empty.")
        return {}

    if skipped_path.exists():
        try:
            parsed = json.loads(skipped_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except Exception as e:
            logger.warning(f"Failed to load local skipped_filings.json: {e}")
    return {}


def save_skipped_atomic(skipped_map: Dict[str, Dict[str, Any]], skipped_path: Path, blob_client: Any = None) -> None:
    """건너뜀 이력을 로컬 및 Azure 영속 저장소(ops-state/state/skipped_filings.json)에 원자적으로 기록한다."""
    payload_bytes = json.dumps(skipped_map, ensure_ascii=False, indent=2).encode("utf-8")

    skipped_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_local = skipped_path.with_name(f"{skipped_path.name}.tmp.{uuid.uuid4().hex[:8]}")
    tmp_local.write_bytes(payload_bytes)
    os.replace(tmp_local, skipped_path)

    if blob_client is not None:
        tmp_blob = f"{PERSISTENT_SKIPPED_BLOB}.tmp.{uuid.uuid4().hex[:8]}"
        blob_client.put_blob(
            PERSISTENT_ALERTS_CONTAINER,
            tmp_blob,
            payload_bytes,
            content_type="application/json",
        )
        blob_client.put_blob(
            PERSISTENT_ALERTS_CONTAINER,
            PERSISTENT_SKIPPED_BLOB,
            payload_bytes,
            content_type="application/json",
        )
        try:
            blob_client.delete_blob(PERSISTENT_ALERTS_CONTAINER, tmp_blob)
        except Exception as e:
            logger.warning(f"Failed to clean up temp blob {tmp_blob}: {e}")


def load_previous_alerts(json_path: Path, blob_client: Any = None) -> Tuple[List[Dict[str, Any]], str]:
    """이전 실행의 Form 4 카드 기준을 읽는다.

    - Azure(blob_client 있음): ops-state/state/latest_fast_alerts.json 우선 읽기 -> 실패/부재 시 WARN 후 번들 스냅샷 대체
    - 로컬(blob_client 없음): 기존 로컬 json_path 읽기
    """
    if blob_client is not None:
        try:
            raw = blob_client.get_blob(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB)
            if raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, list):
                    return parsed, f"{PERSISTENT_ALERTS_CONTAINER}/{PERSISTENT_ALERTS_BLOB}"
            logger.warning(
                f"Previous alerts not found in {PERSISTENT_ALERTS_CONTAINER}/{PERSISTENT_ALERTS_BLOB}; "
                "falling back to bundle snapshot."
            )
        except Exception as e:
            logger.warning(
                f"Failed to read {PERSISTENT_ALERTS_CONTAINER}/{PERSISTENT_ALERTS_BLOB} ({e}); "
                "falling back to bundle snapshot."
            )
        if json_path.exists():
            try:
                parsed = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    return parsed, "bundle_snapshot_fallback"
            except Exception as e:
                logger.warning(f"Failed to load bundle snapshot fast alerts: {e}")
        return [], "bundle_snapshot_fallback"

    if json_path.exists():
        try:
            parsed = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                return parsed, "local_file"
        except Exception as e:
            logger.warning(f"Failed to load local fast alerts: {e}")
    return [], "local_file"


def save_alerts_atomic(cards_data: List[Dict[str, Any]], json_path: Path, blob_client: Any = None) -> None:
    """Form 4 카드 JSON을 로컬 및 Azure 영속 저장소에 원자적으로 기록한다(임시 이름으로 쓰고 교체)."""
    payload_str = json.dumps(cards_data, ensure_ascii=False, indent=2)
    payload_bytes = payload_str.encode("utf-8")

    json_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_local = json_path.with_name(f"{json_path.name}.tmp.{uuid.uuid4().hex[:8]}")
    tmp_local.write_bytes(payload_bytes)
    os.replace(tmp_local, json_path)

    if blob_client is not None:
        tmp_blob = f"{PERSISTENT_ALERTS_BLOB}.tmp.{uuid.uuid4().hex[:8]}"
        blob_client.put_blob(
            PERSISTENT_ALERTS_CONTAINER,
            tmp_blob,
            payload_bytes,
            content_type="application/json",
        )
        blob_client.put_blob(
            PERSISTENT_ALERTS_CONTAINER,
            PERSISTENT_ALERTS_BLOB,
            payload_bytes,
            content_type="application/json",
        )
        try:
            blob_client.delete_blob(PERSISTENT_ALERTS_CONTAINER, tmp_blob)
        except Exception as e:
            logger.warning(f"Failed to clean up temp blob {tmp_blob}: {e}")


def deduplicate_alerts_by_accession(alerts: List[FastFilingAlert]) -> List[FastFilingAlert]:
    """접수번호(accession_number) 기준 전역 중복 제거 및 공동 보고자 병합"""
    by_acc: Dict[str, FastFilingAlert] = {}
    for alert in alerts:
        acc = alert.accession_number
        if acc not in by_acc:
            by_acc[acc] = alert
        else:
            existing = by_acc[acc]
            for owner in alert.reporting_owners:
                if owner not in existing.reporting_owners:
                    existing.reporting_owners.append(owner)
            if alert.institution_name not in existing.reporting_owners:
                existing.reporting_owners.append(alert.institution_name)
    return list(by_acc.values())


def build_validated_alert_entry(
    alert: FastFilingAlert,
    validator: OutputValidator,
    show_issuer_insider: bool = False,
    alert_log_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Form 4 카드를 생성·검증하고, 검증 실패 시 대사를 제거해 사실 칸만 남긴 뒤 운영자 알림을 기록한다."""
    card = FastAlertBuilder.build_card(alert)
    commentary_text = f"{card.rule_block_hana}\n\n{card.caution_block_sera}\n\n{card.dialogue_lua_yuna}"
    val_res = validator.validate_fast_alert_text(commentary_text, alert, fact_block=card.fact_block)

    if not val_res.is_valid:
        logger.warning(f"Validation failed for alert {alert.accession_number}: {val_res.failure_reasons}")
        card.rule_block_hana = ""
        card.caution_block_sera = ""
        card.dialogue_lua_yuna = ""
        from src.ops_runner import notify_operator

        notify_operator(
            "ERROR",
            f"Form 4 card validation failed for {alert.accession_number}; dialogue stripped: {val_res.failure_reasons}",
            alert_log_path=alert_log_path or (PROJECT_ROOT / "data" / "ops" / "operator_alerts.jsonl"),
        )

    rendered_md = FastAlertBuilder.render_markdown(card)
    section_key = get_section_key(alert)
    return {
        "section": section_key,
        "hidden_by_config": (section_key == "issuer_insider" and not show_issuer_insider),
        "dialogue_origin": "code_template",
        "alert": asdict(alert),
        "card": asdict(card),
        "is_valid": val_res.is_valid,
        "validation_failures": val_res.failure_reasons,
        "markdown": rendered_md,
    }


def run_fast_alerts(
    since_date: str = "2026-10-01",
    blob_client: Any = None,
    preloaded_prev: Optional[Tuple[List[Dict[str, Any]], str]] = None,
) -> Dict[str, Any]:
    parser = FastFilingsParser()
    validator = OutputValidator()
    display_cfg = load_form4_display_config()
    show_issuer_insider = display_cfg.get("display", {}).get("show_issuer_insider_trades", False)

    site_cfg_path = PROJECT_ROOT / "config" / "site_config.yaml"
    consecutive_err_threshold = 3
    if site_cfg_path.exists():
        try:
            site_cfg = yaml.safe_load(site_cfg_path.read_text(encoding="utf-8")) or {}
            consecutive_err_threshold = int(site_cfg.get("ops", {}).get("skipped_consecutive_error_threshold", 3))
        except Exception:
            consecutive_err_threshold = 3

    inst_cfg_path = PROJECT_ROOT / "config" / "institutions.yaml"
    with open(inst_cfg_path, "r", encoding="utf-8") as f:
        inst_cfg = yaml.safe_load(f)

    institutions = inst_cfg.get("institutions", [])
    logger.info(f"Loaded {len(institutions)} institutions from config.")

    out_dir = PROJECT_ROOT / "data" / "processed" / "fast_alerts"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "latest_fast_alerts.json"
    skipped_path = out_dir / "skipped_filings.json"

    if preloaded_prev is not None:
        prev_entries, prev_cards_source = preloaded_prev
    else:
        prev_entries, prev_cards_source = load_previous_alerts(json_path, blob_client=blob_client)

    prev_skipped_state = load_previous_skipped(skipped_path, blob_client=blob_client)

    raw_alerts: List[FastFilingAlert] = []
    failed_institutions: List[Dict[str, Any]] = []
    succeeded_institutions: List[str] = []
    skipped_filings_raw: List[Dict[str, Any]] = []
    listed_accessions: Set[str] = set()

    fetch_params = inspect.signature(parser.fetch_recent_fast_alerts).parameters
    supports_skipped_out = "skipped_out" in fetch_params
    supports_listed_out = "listed_accessions_out" in fetch_params

    for inst in institutions:
        name = inst.get("name", "")
        ciks = [str(c["cik"]) for c in inst.get("ciks", [])]
        try:
            kwargs: Dict[str, Any] = {"since_date": since_date, "raise_on_error": True}
            if supports_skipped_out:
                kwargs["skipped_out"] = skipped_filings_raw
            if supports_listed_out:
                kwargs["listed_accessions_out"] = listed_accessions
            alerts = parser.fetch_recent_fast_alerts(name, ciks, **kwargs)
            succeeded_institutions.append(name)
            if alerts:
                logger.info(f"Found {len(alerts)} Form 4 filings for {name}")
                raw_alerts.extend(alerts)
                for a in alerts:
                    listed_accessions.add(a.accession_number)
        except Exception as e:
            cat = classify_sec_error(e)
            if cat == "transient_failure":
                logger.error(f"SEC Form 4 collection failed for {name} [{cat}]: {e}")
                failed_institutions.append({"name": name, "ciks": ciks, "error": str(e), "category": cat})
            else:
                logger.warning(f"Skipping non-transient error for {name} [{cat}]: {e}")
                skipped_filings_raw.append({"institution": name, "ciks": ciks, "accession": "", "filing_date": "", "reason": cat, "detail": str(e)})
                succeeded_institutions.append(name)

    deduped = deduplicate_alerts_by_accession(raw_alerts)

    # 행 단위 지연 판정으로 혼합 제출 분리
    all_alerts: List[FastFilingAlert] = []
    for a in deduped:
        all_alerts.extend(split_alert_by_row_delay(a))

    all_alerts.sort(key=lambda x: (x.filing_date, x.trade_date), reverse=True)

    cards_data: List[Dict[str, Any]] = []
    seen_keys = set()
    succeeded_accessions: Set[str] = set()
    for alert in all_alerts:
        if alert.is_fixture:
            raise FixtureLeakError(f"Fixture alert blocked in production run: {alert.accession_number}")
        entry = build_validated_alert_entry(alert, validator, show_issuer_insider=show_issuer_insider)
        cards_data.append(entry)
        seen_keys.add((alert.accession_number, entry["section"]))
        succeeded_accessions.add(alert.accession_number)

    # 고유 접수번호 기준 건너뜀 중복 제거 (같은 접수번호가 여러 CIK 아래 나오면 1건, 다른 CIK에서 성공했으면 제외)
    unique_skipped_by_acc: Dict[str, Dict[str, Any]] = {}
    for sk in skipped_filings_raw:
        acc = str(sk.get("accession") or "").strip()
        if not acc:
            continue
        if acc in succeeded_accessions:
            continue
        norm_reason = normalize_skip_reason(sk.get("reason", ""))
        if acc not in unique_skipped_by_acc:
            unique_skipped_by_acc[acc] = {
                "accession": acc,
                "institution": str(sk.get("institution") or ""),
                "filing_date": str(sk.get("filing_date") or ""),
                "reason": norm_reason,
                "detail": str(sk.get("detail") or ""),
            }
        elif unique_skipped_by_acc[acc]["reason"] not in NON_FAILURE_SKIP_REASONS and norm_reason in NON_FAILURE_SKIP_REASONS:
            # 다른 CIK에서 정상 0주/거래없음으로 확인된 경우 해당 사유로 정정
            unique_skipped_by_acc[acc]["reason"] = norm_reason
            unique_skipped_by_acc[acc]["detail"] = str(sk.get("detail") or "")
    unique_skipped_list = list(unique_skipped_by_acc.values())

    # 건너뜀 영속 이력 갱신 (성공한 접수번호 제거, zero_share/no_transactions는 연속 실패 미누적)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    new_skipped_state: Dict[str, Dict[str, Any]] = {}
    for acc, prev_rec in prev_skipped_state.items():
        if acc in succeeded_accessions:
            continue
        if acc in unique_skipped_by_acc:
            continue
        # 제출 목록에 더 이상 없으면 이력에서 정리
        if supports_listed_out and acc in listed_accessions:
            new_skipped_state[acc] = prev_rec

    persistent_skipped_errors: List[Dict[str, Any]] = []
    failure_skipped_accs: List[str] = []
    for acc, cur in unique_skipped_by_acc.items():
        prev_rec = prev_skipped_state.get(acc)
        first_seen = str(prev_rec.get("first_seen_at") or now_iso) if prev_rec else now_iso
        reason = cur["reason"]
        if reason in NON_FAILURE_SKIP_REASONS:
            consec = 0
        else:
            prev_consec = int(prev_rec.get("consecutive_failures", 0)) if prev_rec else 0
            consec = prev_consec + 1
            failure_skipped_accs.append(acc)
        rec = {
            "accession": acc,
            "institution": cur["institution"],
            "filing_date": cur["filing_date"],
            "reason": reason,
            "first_seen_at": first_seen,
            "last_seen_at": now_iso,
            "consecutive_failures": consec,
        }
        new_skipped_state[acc] = rec
        if consec >= consecutive_err_threshold:
            persistent_skipped_errors.append(rec)

    save_skipped_atomic(new_skipped_state, skipped_path, blob_client=blob_client)

    if failure_skipped_accs:
        logger.warning(
            f"Skipped {len(failure_skipped_accs)} unique post-{since_date} Form 4 accession(s) after retries: "
            f"{failure_skipped_accs}"
        )

    # 최종 카드 집합 = 이번 성공 결과 ∪ (실패 기관 이전 카드 ∪ 이전 카드 중 현재 제출 목록에 아직 있는 것)
    failed_inst_names = {fi["name"] for fi in failed_institutions}
    preserved_count = 0
    removed_missing_from_submissions: List[str] = []
    for prev_entry in prev_entries:
        prev_alert = prev_entry.get("alert") or {}
        prev_acc = str(prev_alert.get("accession_number") or "")
        prev_inst = str(prev_alert.get("institution_name") or "")
        prev_sec = prev_entry.get("section", "listed_breaking")
        if (prev_acc, prev_sec) in seen_keys or prev_acc in succeeded_accessions:
            continue
        if prev_inst in failed_inst_names:
            cards_data.append(prev_entry)
            seen_keys.add((prev_acc, prev_sec))
            preserved_count += 1
        elif prev_acc and (prev_acc in listed_accessions or prev_acc in unique_skipped_by_acc):
            cards_data.append(prev_entry)
            seen_keys.add((prev_acc, prev_sec))
            preserved_count += 1
        elif prev_acc and supports_listed_out:
            removed_missing_from_submissions.append(prev_acc)
            logger.warning(
                f"Previous card accession {prev_acc} ({prev_inst}) is no longer present in submissions; removed."
            )

    cards_data.sort(
        key=lambda e: (
            (e.get("alert") or {}).get("filing_date", ""),
            (e.get("alert") or {}).get("trade_date", ""),
        ),
        reverse=True,
    )

    sections: Dict[str, List[str]] = {
        "listed_breaking": [],
        "non_market": [],
        "unlisted": [],
        "delayed": [],
        "issuer_insider": [],
    }
    for entry in cards_data:
        sec_key = entry.get("section", "listed_breaking")
        if sec_key in sections:
            sections[sec_key].append(entry.get("markdown", ""))

    save_alerts_atomic(cards_data, json_path, blob_client=blob_client)

    md_path = out_dir / "fast_alerts_report.md"
    parts = [
        "# [Track 1] 대량 보유 지분 변동 공시 리포트 (Form 4)",
        f"> **조회 기준일**: {since_date} 이후 접수 공시 | **총 건수**: {len(cards_data)}건 "
        f"(시장 거래 속보 {len(sections['listed_breaking'])}건, 기타 비시장 거래 {len(sections['non_market'])}건, "
        f"상장 주식 아님 {len(sections['unlisted'])}건, 지연 제출 {len(sections['delayed'])}건, "
        f"추적 기관 임직원 개인 거래 {len(sections['issuer_insider'])}건 [{'표시' if show_issuer_insider else '기본 비표시'}])",
        f"> **적용 범위**: {SCOPE_NOTICE}",
        "> **수집 범위 안내**: 현재 Track 1은 Form 4만 수집하며, Schedule 13D/13G 수집은 보류 상태입니다. 속보가 없는 주가 자주 있을 수 있습니다.",
        "",
        "---",
        "",
        "## 1. 상장 주식 시장 거래 속보 (코드 P/S, 기한 내: 2영업일 이내)",
        "",
        "\n\n---\n\n".join(sections["listed_breaking"]) if sections["listed_breaking"] else "_해당 기간 내 상장 주식 시장 거래 속보가 없습니다._",
        "",
        "---",
        "",
        "## 2. 기타 지분 변동 (비시장 거래: 코드 A, G, M, F, D 등 — 속보 제외)",
        "",
        "\n\n---\n\n".join(sections["non_market"]) if sections["non_market"] else "_해당 건이 없습니다._",
        "",
        "---",
        "",
        "## 3. 상장 주식 아님 (티커 없음) Form 4 (기한 내)",
        "",
        "\n\n---\n\n".join(sections["unlisted"]) if sections["unlisted"] else "_해당 건이 없습니다._",
        "",
        "---",
        "",
        "## 4. 지연 제출 (행 단위 법정 기한 2영업일 초과 — 속보 제외)",
        "",
        "\n\n---\n\n".join(sections["delayed"]) if sections["delayed"] else "_지연 제출 건이 없습니다._",
        "",
        "---",
        "",
        "## 5. 추적 기관 임직원의 개인 거래 (역할 (b) 발행사 전용)",
        "",
    ]
    if show_issuer_insider:
        parts.append("\n\n---\n\n".join(sections["issuer_insider"]) if sections["issuer_insider"] else "_해당 건이 없습니다._")
    else:
        parts.append(f"_설정에 의해 기본 비표시 처리되었습니다 (`show_issuer_insider_trades: false`, 감지 건수: {len(sections['issuer_insider'])}건)._")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))

    logger.info(
        f"Saved {len(cards_data)} Form 4 entries "
        f"(breaking={len(sections['listed_breaking'])}, non_market={len(sections['non_market'])}, "
        f"unlisted={len(sections['unlisted'])}, delayed={len(sections['delayed'])}, "
        f"issuer_insider={len(sections['issuer_insider'])}, preserved={preserved_count}, "
        f"failed_institutions={len(failed_institutions)}, skipped={len(unique_skipped_list)}, "
        f"persistent_skipped_errors={len(persistent_skipped_errors)}, prev_cards_source={prev_cards_source})"
    )
    return {
        "total_alerts": len(cards_data),
        "sections": {k: len(v) for k, v in sections.items()},
        "show_issuer_insider": show_issuer_insider,
        "json_path": str(json_path),
        "markdown_path": str(md_path),
        "prev_cards_source": prev_cards_source,
        "failed_institutions": failed_institutions,
        "skipped_filings": unique_skipped_list,
        "skipped_state": new_skipped_state,
        "persistent_skipped_errors": persistent_skipped_errors,
        "removed_missing_from_submissions": removed_missing_from_submissions,
        "succeeded_count": len(succeeded_institutions),
        "total_institutions": len(institutions),
        "preserved_count": preserved_count,
        "all_succeeded": (len(failed_institutions) == 0 and len(persistent_skipped_errors) == 0),
    }


if __name__ == "__main__":
    run_fast_alerts()
