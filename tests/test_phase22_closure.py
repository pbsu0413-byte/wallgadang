"""
Phase 22 Tests: 재현 가능한 번들 생성, dry-run 삭제 동기화, 환율 출처 표기, 관련 인물 확인일, 이미지 alt 텍스트
"""

import re
import tarfile
from unittest.mock import MagicMock

from src.blob_storage import sync_directory_to_blob
from src.build_bundle import build_bundle
from src.build_static_site import build_static_site


def test_22_01_bundle_excludes_secrets_git_cache_and_records_hashes(tmp_path):
    """번들에 .env/.git/캐시/data/raw가 없고, manifest에 커밋 해시와 파일 해시가 기록된다."""
    manifest = build_bundle(out_dir=tmp_path)
    assert manifest["git_commit"] != "unknown"
    assert len(manifest["git_commit"]) >= 7
    assert manifest["secret_scan_hits"] == []
    assert manifest["site_config"]["allow_indexing"] is False
    assert manifest["file_count"] > 0

    tar_path = tmp_path / "app-bundle.tar.gz"
    with tarfile.open(tar_path, "r:gz") as tf:
        names = tf.getnames()
    for n in names:
        assert ".git" not in n.split("/")
        assert "__pycache__" not in n.split("/")
        assert not n.startswith("tests/")
        assert not n.startswith("data/raw/")
        assert not n.split("/")[-1].startswith(".env")
        assert not n.endswith("news_cache.json")
    for entry in manifest["files"]:
        assert len(entry["sha256"]) == 64


def test_22_02_sync_dry_run_logs_stale_without_deleting(tmp_path):
    """dry-run 모드에서 delete_blob 호출이 0회이고 삭제 대상 목록(dry_run_delete)이 남는다."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    for i in range(6):
        (site_dir / f"page{i}.html").write_text("ok", encoding="utf-8")

    store = {"$web/old_unused.html": b"old"}
    fake_blob = MagicMock()
    fake_blob.list_blobs.side_effect = lambda c: [k.split("/", 1)[1] for k in store if k.startswith(f"{c}/")]
    fake_blob.get_blob.side_effect = lambda c, b: store.get(f"{c}/{b}")
    fake_blob.put_blob.side_effect = lambda c, b, d, **kw: store.__setitem__(f"{c}/{b}", d)

    res = sync_directory_to_blob(
        fake_blob,
        site_dir,
        "$web",
        validation_passed=True,
        dry_run=True,
    )
    assert res["dry_run"] is True
    assert res["skipped_reason"] == "dry_run"
    assert res["dry_run_delete"] == ["old_unused.html"]
    assert res["deleted"] == []
    fake_blob.delete_blob.assert_not_called()


def test_22_03_fx_source_and_img_alt(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """환율 출처 표기와 모든 캐릭터 이미지 alt 텍스트가 렌더링된다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    out_dir = tmp_path / "site"
    info = build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    index_html = (out_dir / "index.html").read_text(encoding="utf-8")

    assert "고정 참고 환율 (실시간 아님)" in index_html
    assert "거래액(달러)을 기준 환율로 환산한 참고값(거래 당시 환율 아님)" in index_html

    for page in info["pages"]:
        html = (out_dir / page).read_text(encoding="utf-8")
        for img_tag in re.findall(r"<img\b[^>]*>", html):
            m = re.search(r'alt="([^"]*)"', img_tag)
            assert m is not None and m.group(1).strip() != "", f"Missing alt in {page}: {img_tag}"
