import json
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.blob_storage import sync_directory_to_blob
from src.build_bundle import build_bundle
from src.build_static_site import build_static_site
from src.ops_runner import resolve_sync_dry_run


@pytest.mark.parametrize(
    "env_val, expected_dry_run",
    [
        (None, True),
        ("true", True),
        ("True", True),
        ("false", False),
        ("False", False),
        ("FALSE", False),
        ("0", True),
        ("no", True),
        ("", True),
        ("fales", True),
    ],
)
def test_01_resolve_sync_dry_run_all_10_cases(monkeypatch, env_val, expected_dry_run):
    """정확히 'false'(대소문자 무시)일 때만 삭제(False)를 켜고, 그 외 모든 값은 dry-run(True)이다."""
    if env_val is None:
        monkeypatch.delenv("SYNC_DRY_RUN", raising=False)
    else:
        monkeypatch.setenv("SYNC_DRY_RUN", env_val)
    assert resolve_sync_dry_run({"sync_dry_run": True}) is expected_dry_run


def test_02_contact_email_env_and_placeholder_no_personal_email_in_bundle(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """SITE_CONTACT_EMAIL 미설정 시 연락처 자리표시자 없이 깔끔히 생략하고, 설정 시 노출하며 번들 내 개인 이메일이 없다."""
    monkeypatch.delenv("SITE_CONTACT_EMAIL", raising=False)
    out_dir = tmp_path / "site_default"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    contact_html = (out_dir / "contact.html").read_text(encoding="utf-8")
    privacy_html = (out_dir / "privacy.html").read_text(encoding="utf-8")
    assert "[운영자 확정 필요]" not in contact_html
    assert "[운영자 확정 필요]" not in privacy_html
    assert "pbsu0413@gmail.com" not in contact_html
    assert "pbsu0413@gmail.com" not in privacy_html

    monkeypatch.setenv("SITE_CONTACT_EMAIL", "ops@example.com")
    out_env = tmp_path / "site_env"
    build_static_site(output_dir=out_env, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    assert "ops@example.com" in (out_env / "contact.html").read_text(encoding="utf-8")
    assert "ops@example.com" in (out_env / "privacy.html").read_text(encoding="utf-8")

    b_dir = tmp_path / "dist"
    build_bundle(out_dir=b_dir)
    with tarfile.open(b_dir / "app-bundle.tar.gz", "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                data = tf.extractfile(m).read()
                assert b"pbsu0413@gmail.com" not in data, f"Personal email leaked into bundle: {m.name}"


def test_03_mock_web_dry_run_delete_list_and_backup_preserved(tmp_path):
    """로컬 $web 모의 디렉터리에서 dry-run 시 삭제 대상 목록만 반환하고 실제 삭제하지 않는다."""
    local_site = tmp_path / "site"
    local_site.mkdir()
    (local_site / "index.html").write_text("<html>ok</html>", encoding="utf-8")

    mock_web = tmp_path / "mock_web"
    mock_web.mkdir()
    (mock_web / "index.html").write_text("<html>old</html>", encoding="utf-8")
    (mock_web / "old_legacy_page.html").write_text("<html>stale</html>", encoding="utf-8")

    blob = MagicMock()
    blob.list_blobs.return_value = [p.name for p in mock_web.iterdir() if p.is_file()]
    blob.get_blob.side_effect = lambda cont, name: (mock_web / name).read_bytes()
    blob.put_blob.side_effect = lambda cont, name, data, content_type=None: (mock_web / name).write_bytes(data) if cont == "$web" else None
    blob.delete_blob.side_effect = lambda cont, name: (mock_web / name).unlink()

    res = sync_directory_to_blob(
        blob,
        local_site,
        container="$web",
        validation_passed=True,
        dry_run=True,
        min_file_count=1,
        min_file_ratio=0.1,
    )
    assert res["dry_run"] is True
    assert res["dry_run_delete"] == ["old_legacy_page.html"]
    assert res["deleted"] == []
    assert (mock_web / "old_legacy_page.html").exists()
