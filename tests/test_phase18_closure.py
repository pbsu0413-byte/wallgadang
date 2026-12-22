"""
Phase 18 Tests: 출처 보호 보완, 문장 단위 각주 절단, 공개 전 요소, 분산 락·영속 저장소 검증
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.fast_filings import (
    FastFilingsParser,
    FastAlertBuilder,
    FixtureLeakError,
    assert_no_test_modules_loaded,
)
from src.build_static_site import (
    FixtureLeakError as SiteFixtureLeakError,
    build_static_site,
    validate_rendered_html_directory,
)
from src.blob_storage import AzureBlobRestClient, DistributedLockError


SAMPLE_REAL_PRICE_XML = """<?xml version="1.0"?>
<ownershipDocument>
    <issuer><issuerName>REAL CORP</issuerName><issuerTradingSymbol>REAL</issuerTradingSymbol></issuer>
    <reportingOwner><reportingOwnerId><rptOwnerCik>0001067983</rptOwnerCik><rptOwnerName>BERKSHIRE HATHAWAY INC</rptOwnerName></reportingOwnerId></reportingOwner>
    <nonDerivativeTransaction>
        <securityTitle><value>Common Stock</value></securityTitle>
        <transactionDate><value>2026-10-30</value></transactionDate>
        <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
        <transactionAmounts>
            <transactionShares><value>100</value></transactionShares>
            <transactionPricePerShare><value>26.50</value></transactionPricePerShare>
            <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
        </transactionAmounts>
        <postTransactionAmounts><sharesOwnedFollowingTransaction><value>100</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
        <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
</ownershipDocument>
"""


def test_18_01_real_26_50_price_not_blocked_while_fixture_marker_blocked(tmp_path, synth_facts_dir, synth_alerts_path):
    """실제 $26.50 체결은 차단되지 않고, FIXTURE- 표식만 차단된다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    # Real price 26.50 in HTML should NOT trigger fixture sentinel error
    (out_dir / "real_price_check.html").write_text("<html><p>단가 $26.50</p></html>", encoding="utf-8")
    assert validate_rendered_html_directory(out_dir) == []

    # Fixture marker MUST trigger error
    (out_dir / "fixture_leak.html").write_text("<html><p>FIXTURE-0001</p></html>", encoding="utf-8")
    errs = validate_rendered_html_directory(out_dir)
    assert any("fixture sentinel detected (FIXTURE-)" in e for e in errs)


def test_18_02_is_fixture_derived_and_blocks_site_build(tmp_path, synth_facts_dir):
    """is_fixture는 입력 출처/접수번호에서 도출되며 True인 경우 사이트 빌드를 차단한다."""
    parser = FastFilingsParser()
    real_alert = parser.parse_form4_xml(
        SAMPLE_REAL_PRICE_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-03", "0001193125-26-999999",
        source_origin="edgar_download"
    )
    assert real_alert is not None
    assert real_alert.is_fixture is False

    fix_alert = parser.parse_form4_xml(
        SAMPLE_REAL_PRICE_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-03", "FIXTURE-0001-26-000001",
        source_origin="fixture"
    )
    assert fix_alert is not None
    assert fix_alert.is_fixture is True

    fake_json = tmp_path / "alerts.json"
    fake_json.write_text(json.dumps([{"section": "listed_breaking", "alert": {"source_accession": "FIXTURE-1", "is_fixture": True}, "card": {}}]), encoding="utf-8")
    with pytest.raises(SiteFixtureLeakError):
        build_static_site(output_dir=tmp_path / "site", facts_dir=synth_facts_dir, fast_alerts_path=fake_json)


def test_18_03_assert_no_test_modules_loaded_blocks_tests_import(monkeypatch):
    """tests 모듈이 로드된 상태에서는 실서비스 가드가 FixtureLeakError를 발생시킨다."""
    monkeypatch.setitem(sys.modules, "tests.fake_fixture", object())
    with pytest.raises(FixtureLeakError):
        assert_no_test_modules_loaded()


def test_18_04_footnote_sentence_boundary_truncation():
    """규칙 기반 각주 요약은 중립 라벨과 소유권 부인 조항을 한국어 라벨로 분류한다."""
    text = (
        "First sentence explains the share ownership cleanly across multiple reporting entities. "
        "Second sentence adds extra corporate details about the subsidiary structure, voting power, and allocation rules. "
        "The reporting person disclaims beneficial ownership of these securities."
    )
    summary = FastAlertBuilder._summarize_footnote_one_line("F1", text)
    assert "각주에 명시된 다른 주체 명의 보유분" in summary
    assert "소유권 부인 조항 포함" in summary


def test_18_05_prelaunch_elements_and_visual_distinction(tmp_path, synth_facts_dir, synth_alerts_path):
    """개인정보 처리방침, 정정 이력, ads.txt, 코드/AI 시각 구분 배지가 생성된다."""
    out_dir = tmp_path / "site"
    info = build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    assert "privacy.html" in info["pages"]
    assert (out_dir / "ads.txt").exists()
    privacy_text = (out_dir / "privacy.html").read_text(encoding="utf-8")
    assert "개인정보 처리방침" in privacy_text
    assert "개인정보를 수집하지 않습니다" in privacy_text
    assert "[운영자 확정 필요]" not in privacy_text
    assert 'id="corrections"' in (out_dir / "contact.html").read_text(encoding="utf-8")

    form4_html = (out_dir / "form4.html").read_text(encoding="utf-8")
    assert "[코드 자동 추출 · 원문 대조 영역]" in form4_html
    assert "[고정 문구 · 코드 생성 · 자동 검증]" in form4_html


def test_18_06_distributed_blob_lease_conflict_raises_lock_error():
    """Blob Lease가 이미 점유된 경우(409 Conflict) DistributedLockError가 발생한다."""
    client = AzureBlobRestClient("testacct", "dGVzdGtleQ==")
    client.get_blob = MagicMock(return_value=b"lock")
    client._request = MagicMock(return_value=(409, {}, b"LeaseAlreadyPresent"))
    with pytest.raises(DistributedLockError):
        client.acquire_lease("ops-state", "locks/pipeline.lock", duration=60)
