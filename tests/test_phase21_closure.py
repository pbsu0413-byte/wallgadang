"""
Phase 21 Tests: allow_indexing 색인 제어, $web 안전 삭제 동기화, 환율 출처/폴백 문구, 비귀속 라벨 검증
"""

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from src.blob_storage import sync_directory_to_blob
from src.build_static_site import PROJECT_ROOT, build_static_site


def test_21_01_allow_indexing_false_blocks_all_pages_and_robots(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """allow_indexing이 false면 is_staging이 false여도 모든 페이지에 noindex와 Disallow가 적용된다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    cfg_path = tmp_path / "cfg.yaml"
    base_cfg = yaml.safe_load((PROJECT_ROOT / "config" / "site_config.yaml").read_text(encoding="utf-8"))
    base_cfg["site"] = {**base_cfg["site"], "is_staging": False, "allow_indexing": False}
    cfg_path.write_text(yaml.safe_dump(base_cfg, allow_unicode=True), encoding="utf-8")

    out_dir = tmp_path / "site"
    info = build_static_site(output_dir=out_dir, site_config_path=cfg_path, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for page in info["pages"]:
        html = (out_dir / page).read_text(encoding="utf-8")
        assert '<meta name="robots" content="noindex, nofollow">' in html
    assert "Disallow: /" in (out_dir / "robots.txt").read_text(encoding="utf-8")


def test_21_02_sync_skips_deletion_when_validation_fails(tmp_path):
    """빌드 검증 실패(validation_passed=False) 시 오래된 파일 삭제가 일어나지 않는다."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    for i in range(6):
        (site_dir / f"page{i}.html").write_text("ok", encoding="utf-8")

    store = {"$web/old_stale.html": b"old"}
    fake_blob = MagicMock()
    fake_blob.list_blobs.side_effect = lambda c: [k.split("/", 1)[1] for k in store if k.startswith(f"{c}/")]
    fake_blob.get_blob.side_effect = lambda c, b: store.get(f"{c}/{b}")
    fake_blob.put_blob.side_effect = lambda c, b, d, **kw: store.__setitem__(f"{c}/{b}", d)
    fake_blob.delete_blob.side_effect = lambda c, b: store.pop(f"{c}/{b}", None) is not None

    res = sync_directory_to_blob(fake_blob, site_dir, "$web", validation_passed=False)
    assert res["skipped_reason"] == "validation_failed"
    assert res["deleted"] == []
    assert "$web/old_stale.html" in store


def test_21_03_sync_skips_deletion_below_threshold_and_notifies_and_deletes_when_ok(tmp_path):
    """파일 수가 임계값 미만이면 삭제를 건너뛰고 알림이 발생하며, 정상 시 오래된 테스트 파일만 삭제된다."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("ok", encoding="utf-8")

    store = {f"$web/old_{i}.html": b"old" for i in range(6)}
    fake_blob = MagicMock()
    fake_blob.list_blobs.side_effect = lambda c: [k.split("/", 1)[1] for k in store if k.startswith(f"{c}/")]
    fake_blob.get_blob.side_effect = lambda c, b: store.get(f"{c}/{b}")
    fake_blob.put_blob.side_effect = lambda c, b, d, **kw: store.__setitem__(f"{c}/{b}", d)
    fake_blob.delete_blob.side_effect = lambda c, b: store.pop(f"{c}/{b}", None) is not None
    alerts = []

    res_low = sync_directory_to_blob(
        fake_blob,
        site_dir,
        "$web",
        validation_passed=True,
        min_file_ratio=0.5,
        min_file_count=5,
        notify_fn=lambda lvl, msg: alerts.append((lvl, msg)),
    )
    assert res_low["skipped_reason"] == "below_threshold"
    assert res_low["deleted"] == []
    assert len(alerts) == 1
    assert any(k.startswith("ops-state/site-backup/") for k in store)

    # Now provide enough files -> stale file deleted
    for i in range(6):
        (site_dir / f"old_{i}.html").write_text("new", encoding="utf-8")
    store["$web/stale_extra.html"] = b"stale"
    res_ok = sync_directory_to_blob(
        fake_blob,
        site_dir,
        "$web",
        validation_passed=True,
        min_file_ratio=0.5,
        min_file_count=5,
    )
    assert res_ok["skipped_reason"] is None
    assert "stale_extra.html" in res_ok["deleted"]
    assert "$web/stale_extra.html" not in store


def test_21_04_sync_rejects_non_web_container(tmp_path):
    """$web 밖의 컨테이너는 삭제 동기화 대상에서 거부되어 영향받지 않는다."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    fake_blob = MagicMock()
    with pytest.raises(ValueError, match=r"\$web"):
        sync_directory_to_blob(fake_blob, site_dir, "ops-state", validation_passed=True)
    fake_blob.delete_blob.assert_not_called()


def test_21_05_fx_disclaimer_and_fallback_label(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """환산 값 옆에 출처·기준일·참고값 문구가 있고, 폴백 환율에는 '고정 참고 환율' 표시가 붙는다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    out_dir = tmp_path / "site_offline"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "고정 참고 환율 (실시간 아님)" in index_html
    assert "거래액(달러)을 기준 환율로 환산한 참고값(거래 당시 환율 아님)" in index_html


def test_21_06_no_personal_portfolio_attribution_in_ui(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """필터·카드에 '[인물]의 포트폴리오' 형태의 개인 귀속 표현이 없다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for p in out_dir.glob("*.html"):
        html = p.read_text(encoding="utf-8")
        assert not re.search(r"(버핏|달리오|드러켄밀러|애커먼|소로스|테퍼|로브|버리|그리핀|시몬스)의\s*(포트폴리오|보유|주식)", html)
        assert "투자자별 주식 포트폴리오" not in html
