import json
import tarfile
from unittest.mock import patch

from src.build_bundle import build_bundle


def test_01_bundle_includes_bundle_info_with_git_commit(tmp_path):
    """번들 내부에 bundle_info.json이 포함되고 manifest의 git_commit과 일치한다."""
    manifest = build_bundle(out_dir=tmp_path)
    with tarfile.open(tmp_path / "app-bundle.tar.gz", "r:gz") as tf:
        member = tf.getmember("bundle_info.json")
        info = json.loads(tf.extractfile(member).read().decode("utf-8"))
    assert info["git_commit"] == manifest["git_commit"]


def test_02_run_e2e_report_includes_commit_reused_by_hash_and_sync_result(tmp_path, monkeypatch):
    """run_e2e 출력에 bundle_git_commit, reused_by_hash, sync_result(dry_run_delete)가 포함된다."""
    import src.run_e2e_azure as e2e
    import src.run_fast_alerts as rfa

    (tmp_path / "bundle_info.json").write_text(json.dumps({"git_commit": "abc1234deadbeef"}), encoding="utf-8")
    alerts_dir = tmp_path / "data" / "processed" / "fast_alerts"
    alerts_dir.mkdir(parents=True)
    (alerts_dir / "latest_fast_alerts.json").write_text("[]", encoding="utf-8")
    facts_dir = tmp_path / "data" / "processed" / "facts"
    facts_dir.mkdir(parents=True)
    (facts_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps({"period_of_report": "2026-09-30", "collected_at_kst": "2026-11-24 09:52:26 KST", "top_items": []}),
        encoding="utf-8",
    )
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "site_config.yaml").write_text("ops:\n  prompt_version: v1\n", encoding="utf-8")

    monkeypatch.setattr(e2e, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(e2e, "SITE_CONFIG_PATH", cfg_dir / "site_config.yaml")

    fake_ops = {
        "status": "published",
        "reused_by_hash": True,
        "sync_result": {"dry_run": True, "dry_run_delete": ["stale.html"], "deleted": []},
    }
    with (
        patch.object(e2e, "load_secrets_from_keyvault_or_env", return_value={"used_keyvault": False, "keys_present": []}),
        patch.object(rfa, "run_fast_alerts", return_value=None),
        patch.object(e2e, "get_pipeline_hash_inputs", return_value=[]),
        patch.object(e2e, "compute_inputs_hash", return_value="h1"),
        patch.object(e2e, "should_reuse_llm_by_input_hash", return_value=True),
        patch.object(e2e, "run_ops_pipeline", return_value=fake_ops),
    ):
        rep = e2e.run_e2e()

    assert rep["bundle_git_commit"] == "abc1234deadbeef"
    assert rep["steps"]["publish"]["reused_by_hash"] is True
    assert rep["steps"]["publish"]["sync_result"]["dry_run_delete"] == ["stale.html"]
