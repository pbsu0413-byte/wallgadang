import json
from dataclasses import dataclass

import pytest
import yaml

from src.build_bundle import build_bundle
from src.ops_runner import resolve_sync_dry_run
from src.pool_aggregation import annotate_similar_prev_cusips


@dataclass
class _Snap:
    cusip: str
    name_of_issuer: str
    shares: float
    title_of_class: str = "COM"
    put_call: str = ""


def test_01_build_bundle_rejects_sync_dry_run_false_without_flag(tmp_path):
    """sync_dry_run: false인 설정으로는 --allow-sync-delete 없이 번들을 만들 수 없다."""
    cfg_p = tmp_path / "site_config.yaml"
    cfg_p.write_text(yaml.safe_dump({"site": {"is_staging": True}, "ops": {"sync_dry_run": False}}), encoding="utf-8")
    with pytest.raises(ValueError, match="sync_dry_run: false"):
        build_bundle(out_dir=tmp_path / "dist", allow_sync_delete=False, config_path=cfg_p)

    manifest = build_bundle(out_dir=tmp_path / "dist_ok", allow_sync_delete=True, config_path=cfg_p)
    assert manifest["site_config"]["sync_dry_run"] is False


def test_02_sync_dry_run_env_priority_and_default(monkeypatch):
    """SYNC_DRY_RUN 환경변수가 우선 적용되고, 미설정 시 기본값은 True다."""
    monkeypatch.delenv("SYNC_DRY_RUN", raising=False)
    assert resolve_sync_dry_run({}) is True
    assert resolve_sync_dry_run({"sync_dry_run": True}) is True

    monkeypatch.setenv("SYNC_DRY_RUN", "false")
    assert resolve_sync_dry_run({"sync_dry_run": True}) is False

    monkeypatch.setenv("SYNC_DRY_RUN", "true")
    assert resolve_sync_dry_run({"sync_dry_run": False}) is True


def test_03_soft_annotation_shows_all_tied_candidates_up_to_3_brc_case():
    """동점 후보(예: BRC INC 05601U105 vs BRC GROUP 05580M108)를 최대 3개까지 모두 표시한다."""
    prev_snap = {
        "INST_1": [_Snap("05601U105", "BRC INC", 100, "COM CL A"), _Snap("05580M108", "BRC GROUP HOLDINGS INC", 200, "COM")],
        "INST_2": [_Snap("05601U105", "BRC INC", 100, "COM CL A"), _Snap("05580M108", "BRC GROUP HOLDINGS INC", 200, "COM")],
        "INST_3": [_Snap("05601U105", "BRC INC", 100, "COM CL A"), _Snap("05580M108", "BRC GROUP HOLDINGS INC", 200, "COM")],
        "INST_4": [_Snap("05601U105", "BRC INC", 100, "COM CL A")],
    }
    curr_snap = {
        "INST_1": [_Snap("05601U204", "BRC INC", 50, "COM SHS CL A")],
        "INST_2": [_Snap("05601U204", "BRC INC", 50, "COM SHS CL A")],
        "INST_3": [_Snap("05601U204", "BRC INC", 50, "COM SHS CL A")],
    }
    items = [{"cusip": "05601U204", "name_of_issuer": "BRC INC", "institutions_new": ["INST_1", "INST_2", "INST_3"]}]
    annotate_similar_prev_cusips(items, prev_snap, curr_snap)
    soft = items[0]["soft_similar_prev_cusip"]
    cands = soft["candidates"]
    assert len(cands) == 2
    assert cands[0]["old_cusip"] == "05601U105"
    assert cands[0]["prev_holders_count"] == 4
    assert cands[0]["institutions_count"] == 3
    assert cands[1]["old_cusip"] == "05580M108"
    assert "05601U105" in soft["note"] and "전 분기 이 후보 보유 4곳 중 3곳이 신 CUSIP 신규 편입" in soft["note"]
    assert "05580M108" in soft["note"] and "COM" in soft["note"]


def test_04_bundle_excludes_secrets_and_includes_latest_period_files(tmp_path):
    """번들에 비밀 파일이 없고 sync_dry_run=True 및 최신 13F 기간(2026-09-30) 파일이 포함된다."""
    manifest = build_bundle(out_dir=tmp_path)
    assert manifest["secret_scan_hits"] == []
    assert manifest["site_config"]["sync_dry_run"] is True
    paths = [f["path"] for f in manifest["files"]]
    assert "data/processed/facts/top_k_summary_2026-09-30.json" in paths
    assert "data/processed/facts/top_k_summary_excluding_quant_2026-09-30.json" in paths
    assert not any(p.startswith((".env", ".git", "data/raw/")) or p.endswith((".pem", ".key")) for p in paths)


def test_05_ads_txt_has_no_active_fake_publisher_id():
    """ads.txt 설정에 활성화된 임시 퍼블리셔 ID 줄이 없다."""
    cfg = yaml.safe_load(open("config/site_config.yaml", "r", encoding="utf-8"))
    ads_txt = cfg.get("ad_slots", {}).get("ads_txt_content", "")
    active_lines = [ln.strip() for ln in ads_txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert not any("pub-0000000000000000" in ln for ln in active_lines)
