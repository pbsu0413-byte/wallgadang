import json
from unittest.mock import MagicMock, patch

from src.fast_filings import FastFilingsParser
from src.run_e2e_azure import determine_exit_code
from src.run_fast_alerts import (
    PERSISTENT_ALERTS_CONTAINER,
    PERSISTENT_SKIPPED_BLOB,
    run_fast_alerts,
)


class InMemoryBlobClient:
    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def get_blob(self, container, blob_path):
        return self.store.get((container, blob_path))

    def put_blob(self, container, blob_path, data, content_type="application/octet-stream"):
        self.store[(container, blob_path)] = data

    def delete_blob(self, container, blob_path):
        return self.store.pop((container, blob_path), None) is not None


# 0001140361-26-042135 공개 Form 4 XML 구조를 바탕으로 개인 정보 없이 축약한 합성 픽스처
PERSHING_ZERO_SHARE_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <periodOfReport>2026-11-03</periodOfReport>
  <issuer>
    <issuerCik>0001895582</issuerCik>
    <issuerName>Pershing Square SPARC Holdings, Ltd./DE</issuerName>
    <issuerTradingSymbol>N/A</issuerTradingSymbol>
  </issuer>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerCik>0001336528</rptOwnerCik>
      <rptOwnerName>Pershing Square Capital Management, L.P.</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>1</isDirector>
      <isTenPercentOwner>1</isTenPercentOwner>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-03</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>0</value></transactionShares>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>0</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-03</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>0</value></transactionShares>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>0</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <derivativeTable>
    <derivativeTransaction>
      <securityTitle><value>Sponsor Warrants</value></securityTitle>
      <transactionDate><value>2026-11-03</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>0</value></transactionShares>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>0</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
    </derivativeTransaction>
  </derivativeTable>
</ownershipDocument>"""


MIXED_ZERO_AND_NONZERO_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <periodOfReport>2026-11-17</periodOfReport>
  <issuer>
    <issuerCik>0000999999</issuerCik>
    <issuerName>SYNTH MIXED CORP</issuerName>
    <issuerTradingSymbol>SMIX</issuerTradingSymbol>
  </issuer>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerCik>0001336528</rptOwnerCik>
      <rptOwnerName>Pershing Square Capital Management, L.P.</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship><isTenPercentOwner>1</isTenPercentOwner></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-17</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>0</value></transactionShares>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-17</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>500</value></transactionShares>
        <transactionPricePerShare><value>20.0</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1500</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


DERIVATIVE_HOLDING_ONLY_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <periodOfReport>2026-11-17</periodOfReport>
  <issuer>
    <issuerCik>0000888888</issuerCik>
    <issuerName>SYNTH HOLDING ONLY CORP</issuerName>
    <issuerTradingSymbol>SHLD</issuerTradingSymbol>
  </issuer>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerCik>0001336528</rptOwnerCik>
      <rptOwnerName>Pershing Square Capital Management, L.P.</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship><isTenPercentOwner>1</isTenPercentOwner></reportingOwnerRelationship>
  </reportingOwner>
  <derivativeTable>
    <derivativeHolding>
      <securityTitle><value>Warrants</value></securityTitle>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>10000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
    </derivativeHolding>
  </derivativeTable>
</ownershipDocument>"""


def _setup_project(tmp_path, monkeypatch):
    import src.run_fast_alerts as rfa

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    (cfg_dir / "institutions.yaml").write_text(
        json.dumps({
            "institutions": [
                {"name": "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.", "ciks": [{"cik": "0001336528"}, {"cik": "0002026053"}]}
            ]
        }),
        encoding="utf-8",
    )
    (cfg_dir / "site_config.yaml").write_text(
        "ops:\n  skipped_consecutive_error_threshold: 3\n  exit_nonzero_on_sec_failure: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rfa, "PROJECT_ROOT", tmp_path)
    return rfa


def test_01_all_zero_share_filing_is_zero_share_no_card_no_failure_and_corrects_prior_parse_error(tmp_path, monkeypatch):
    """모든 거래가 0주인 서류(0001140361-26-042135 구조) -> zero_share(카드 없음, 연속 실패 0, 종료 코드 0), 이전 parse_error 사유 정정."""
    rfa = _setup_project(tmp_path, monkeypatch)

    # 이전 실행에서 잘못 "parse_error"로 2회 기록되어 있던 상태
    prior_skipped = {
        "0001140361-26-042135": {
            "accession": "0001140361-26-042135",
            "institution": "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.",
            "filing_date": "2026-11-05",
            "reason": "parse_error",
            "first_seen_at": "2026-11-24 08:15:47 UTC",
            "last_seen_at": "2026-11-24 08:20:46 UTC",
            "consecutive_failures": 2,
        }
    }
    blob = InMemoryBlobClient(
        initial={(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_SKIPPED_BLOB): json.dumps(prior_skipped).encode("utf-8")}
    )

    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["4"],
                    "filingDate": ["2026-11-05"],
                    "accessionNumber": ["0001140361-26-042135"],
                    "acceptanceDateTime": ["2026-11-05T22:08:32Z"],
                }
            }
        }
    )
    parser.get_form4_xml_url = MagicMock(return_value="https://www.sec.gov/form4.xml")
    parser._downloader_get = MagicMock(return_value=PERSHING_ZERO_SHARE_XML)

    # 4회 연속 실행해도 zero_share는 실패 누적 0, 종료 코드 0
    for _ in range(4):
        with patch.object(rfa, "FastFilingsParser", return_value=parser):
            res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)

    assert res["total_alerts"] == 0
    assert res["all_succeeded"] is True
    assert res["persistent_skipped_errors"] == []
    saved_skip = json.loads(blob.store[(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_SKIPPED_BLOB)].decode("utf-8"))
    rec = saved_skip["0001140361-26-042135"]
    assert rec["reason"] == "zero_share"
    assert rec["consecutive_failures"] == 0
    assert determine_exit_code({"steps": {"sec_collection": {"status": "ok"}}}, {"exit_nonzero_on_sec_failure": True}) == 0


def test_02_mixed_zero_and_nonzero_rows_builds_card_from_nonzero_rows():
    """일부 행만 0주인 서류는 0이 아닌 행으로 정상 카드를 생성한다."""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        MIXED_ZERO_AND_NONZERO_XML,
        "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.",
        "0001336528",
        "2026-11-18",
        "0001-26-MIX001",
    )
    assert alert is not None
    assert alert.transaction_codes == ["P"]
    assert alert.code_summaries["P"]["total_shares"] == 500.0
    assert parser.last_parse_skip_reason is None


def test_03_broken_xml_is_parse_error_and_accumulates_to_exit_2(tmp_path, monkeypatch):
    """깨진 XML(ET.ParseError)은 parse_error로 분류되어 연속 3회 시 종료 코드 2를 유발한다."""
    rfa = _setup_project(tmp_path, monkeypatch)
    blob = InMemoryBlobClient()
    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["4"],
                    "filingDate": ["2026-11-18"],
                    "accessionNumber": ["0001-26-BADXML"],
                    "acceptanceDateTime": ["2026-11-18T10:00:00Z"],
                }
            }
        }
    )
    parser.get_form4_xml_url = MagicMock(return_value="https://www.sec.gov/bad.xml")
    parser._downloader_get = MagicMock(return_value="<ownershipDocument><broken")

    for i in (1, 2, 3):
        with patch.object(rfa, "FastFilingsParser", return_value=parser):
            res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)
        assert res["skipped_state"]["0001-26-BADXML"]["reason"] == "parse_error"
        assert res["skipped_state"]["0001-26-BADXML"]["consecutive_failures"] == i

    assert len(res["persistent_skipped_errors"]) == 1
    assert res["all_succeeded"] is False


def test_04_derivative_holding_only_is_no_transactions_and_not_failure(tmp_path, monkeypatch):
    """거래 행 없이 파생증권 보유만 있는 서류는 no_transactions로 분류되고 실패로 세지 않는다."""
    rfa = _setup_project(tmp_path, monkeypatch)
    blob = InMemoryBlobClient()
    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["4"],
                    "filingDate": ["2026-11-18"],
                    "accessionNumber": ["0001-26-HOLD01"],
                    "acceptanceDateTime": ["2026-11-18T10:00:00Z"],
                }
            }
        }
    )
    parser.get_form4_xml_url = MagicMock(return_value="https://www.sec.gov/hold.xml")
    parser._downloader_get = MagicMock(return_value=DERIVATIVE_HOLDING_ONLY_XML)

    for _ in range(3):
        with patch.object(rfa, "FastFilingsParser", return_value=parser):
            res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)

    assert res["all_succeeded"] is True
    assert res["persistent_skipped_errors"] == []
    assert res["skipped_state"]["0001-26-HOLD01"]["reason"] == "no_transactions"
    assert res["skipped_state"]["0001-26-HOLD01"]["consecutive_failures"] == 0
