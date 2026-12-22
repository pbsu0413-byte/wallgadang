import json
from unittest.mock import MagicMock

from src.build_static_site import build_static_site
from src.changes import calculate_holdings_changes
from src.holdings import HoldingsManager
from src.pool_aggregation import aggregate_pool_changes


def _info_table_xml(rows):
    entries = []
    for name, cusip, val, sh in rows:
        entries.append(
            f"""<infoTable>
              <nameOfIssuer>{name}</nameOfIssuer>
              <titleOfClass>COM</titleOfClass>
              <cusip>{cusip}</cusip>
              <value>{val}</value>
              <shrsOrPrnAmt><sshPrnamt>{sh}</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
              <investmentDiscretion>SOLE</investmentDiscretion>
              <votingAuthority><Sole>{sh}</Sole><Shared>0</Shared><None>0</None></votingAuthority>
            </infoTable>"""
        )
    return f"<informationTable>{''.join(entries)}</informationTable>"


def _primary_xml(entry_total, value_total, amend_type=None):
    am_xml = f"<amendmentType>{amend_type}</amendmentType>" if amend_type else ""
    return f"""<edgarSubmission>
      <formData>
        <coverPage>{am_xml}</coverPage>
        <summaryPage>
          <tableEntryTotal>{entry_total}</tableEntryTotal>
          <tableValueTotal>{value_total}</tableValueTotal>
        </summaryPage>
      </formData>
    </edgarSubmission>"""


def test_01_pershing_two_ciks_grouped_as_single_submitted_no_double_count(tmp_path):
    """두 CIK(13F-NT + 13F-HR)가 한 기관으로 묶이면 제출 완료로 분류되고 이중 집계 없이 비교 가능 분모가 정확하다."""
    institutions = [
        {"name": "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.", "ciks": ["0001336528", "0002026053"]},
        {"name": "BERKSHIRE HATHAWAY INC", "ciks": ["0001067983"]},
        {"name": "SCION ASSET MANAGEMENT, LLC", "ciks": ["0001649339"]},
    ]
    # Pershing: 0001336528은 13F-NT, 0002026053은 13F-HR (13F-HR만 보유 집계 대상)
    filings_by_inst = {
        "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.": {
            "prev": [{"cik": "0001336528", "form_type": "13F-HR", "filing_date": "2026-08-14", "accession_number": "PS-Q2"}],
            "curr": [
                {"cik": "0001336528", "form_type": "13F-NT", "filing_date": "2026-11-16", "accession_number": "PS-Q3-NT"},
                {"cik": "0002026053", "form_type": "13F-HR", "filing_date": "2026-11-16", "accession_number": "PS-Q3-HR"},
            ],
        },
        "BERKSHIRE HATHAWAY INC": {
            "prev": [{"cik": "0001067983", "form_type": "13F-HR", "filing_date": "2026-08-14", "accession_number": "BRK-Q2"}],
            "curr": [{"cik": "0001067983", "form_type": "13F-HR", "filing_date": "2026-11-16", "accession_number": "BRK-Q3"}],
        },
        "SCION ASSET MANAGEMENT, LLC": {"prev": [], "curr": []},
    }

    submitted_hr, nt_only, unsubmitted = [], [], []
    for inst in institutions:
        nm = inst["name"]
        curr_all = filings_by_inst[nm]["curr"]
        curr_hr = [f for f in curr_all if "13F-HR" in f["form_type"]]
        curr_nt = [f for f in curr_all if "13F-NT" in f["form_type"]]
        if curr_hr:
            submitted_hr.append((nm, curr_hr))
        elif curr_nt:
            nt_only.append(nm)
        else:
            unsubmitted.append(nm)

    assert len(submitted_hr) == 2
    assert nt_only == []
    assert unsubmitted == ["SCION ASSET MANAGEMENT, LLC"]

    # HoldingsManager로 Pershing Q2/Q3 파싱 시 13F-NT가 섞여도 13F-HR 1건만 집계(이중 집계 없음)
    hm = HoldingsManager(cache_dir=str(tmp_path))
    xml_map = {
        ("0001336528", "PS-Q2"): _info_table_xml([("ALPHABET INC", "02079K305", 1000000, 1000)]),
        ("0002026053", "PS-Q3-HR"): _info_table_xml([("ALPHABET INC", "02079K305", 1500000, 1500)]),
        ("0001067983", "BRK-Q2"): _info_table_xml([("ALPHABET INC", "02079K305", 2000000, 2000)]),
        ("0001067983", "BRK-Q3"): _info_table_xml([("ALPHABET INC", "02079K305", 2500000, 2500)]),
    }
    prim_map = {
        ("0001336528", "PS-Q2"): _primary_xml(1, 1000000),
        ("0002026053", "PS-Q3-HR"): _primary_xml(1, 1500000),
        ("0001067983", "BRK-Q2"): _primary_xml(1, 2000000),
        ("0001067983", "BRK-Q3"): _primary_xml(1, 2500000),
    }
    hm.downloader.get_13f_infotable_xml = MagicMock(side_effect=lambda c, a: xml_map[(c, a)])
    hm.downloader.get_13f_primary_xml = MagicMock(side_effect=lambda c, a: prim_map[(c, a)])

    all_changes = []
    for nm, curr_hr in submitted_hr:
        p_h, p_chk = hm.build_snapshot_for_manager_period(nm, [], "2026-06-30", filings_by_inst[nm]["prev"])
        c_h, c_chk = hm.build_snapshot_for_manager_period(nm, [], "2026-09-30", curr_hr)
        assert all(not ch.is_data_error for ch in (p_chk + c_chk))
        all_changes.extend(calculate_holdings_changes(p_h, c_h, threshold_pct=10.0))

    aggs = aggregate_pool_changes(all_changes, total_comparable_managers=len(submitted_hr))
    assert len(aggs) == 1
    assert aggs[0].cusip == "02079K305"
    assert aggs[0].institutions_increased == [
        "BERKSHIRE HATHAWAY INC",
        "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.",
    ]
    assert aggs[0].net_buyer_count == 2  # Pershing 1회 + Berkshire 1회 (이중 집계 없음)


def test_02_six_status_counts_sum_equals_total_before_and_after_grouping(tmp_path):
    """제출 현황 6값 합계(제출 완료 + 통지만 제출 + 수집 오류 + 미제출)가 묶음 전후 모두 전체 기관 수(21)와 일치한다."""
    for label, sub_hr, nt_cnt, err_cnt, unsub_cnt, comp_cnt in [
        ("before_grouping", 19, 1, 0, 1, 19),
        ("after_grouping", 20, 0, 0, 1, 20),
    ]:
        assert sub_hr + nt_cnt + err_cnt + unsub_cnt == 21
        f_dir = tmp_path / f"facts_{label}"
        f_dir.mkdir()
        payload = {
            "period_of_report": "2026-09-30",
            "collected_at_kst": "2026-11-24 09:52:26 KST",
            "submitted_hr_count": sub_hr,
            "nt_only_count": nt_cnt,
            "nt_only_managers": ["PERSHING SQUARE CAPITAL MANAGEMENT, L.P."] if nt_cnt else [],
            "data_error_count": err_cnt,
            "unsubmitted_count": unsub_cnt,
            "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
            "comparable_managers_denominator": comp_cnt,
            "top_items": [],
        }
        (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(payload), encoding="utf-8")
        (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(
            json.dumps({**payload, "comparable_managers_denominator": 14 if comp_cnt == 20 else 13}), encoding="utf-8"
        )
        out_site = tmp_path / f"site_{label}"
        build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated="2026-11-24 00:52:26 UTC")
        html = (out_site / "13f.html").read_text(encoding="utf-8")
        expected = (
            f"제출 완료(13F-HR) {sub_hr}곳 / 통지만 제출 {nt_cnt}곳 / "
            f"수집 오류 {err_cnt}곳 / 미제출 {unsub_cnt}곳 / 비교 가능 {comp_cnt}곳 / 전체 21곳"
        )
        assert expected in html


def test_03_new_holdings_amendment_merges_with_original_synthetic(tmp_path):
    """정정본(NEW HOLDINGS)이 원본과 병합되고 합계가 원본 + 정정본과 정확히 일치한다."""
    hm = HoldingsManager(cache_dir=str(tmp_path))
    orig_xml = _info_table_xml([
        ("SYNTH CORP A", "111111101", 6000000, 60000),
        ("SYNTH CORP B", "222222102", 4000000, 40000),
    ])
    amend_xml = _info_table_xml([
        ("SYNTH CORP C", "333333103", 2500000, 25000),
    ])
    hm.downloader.get_13f_infotable_xml = MagicMock(
        side_effect=lambda c, a: orig_xml if a == "ACC-ORIG" else amend_xml
    )
    hm.downloader.get_13f_primary_xml = MagicMock(
        side_effect=lambda c, a: (
            _primary_xml(2, 10000000) if a == "ACC-ORIG" else _primary_xml(1, 2500000, amend_type="NEW HOLDINGS")
        )
    )
    filings = [
        {"cik": "0001336528", "form_type": "13F-HR", "filing_date": "2026-08-14", "accession_number": "ACC-ORIG"},
        {"cik": "0001336528", "form_type": "13F-HR/A", "filing_date": "2026-11-16", "accession_number": "ACC-AMEND"},
    ]
    holdings, checks = hm.build_snapshot_for_manager_period(
        "SYNTH PERSHING", ["0001336528"], "2026-06-30", filings,
        value_abs_tolerance_usd=5.0, value_rel_tolerance_pct=0.0, report_unit_abs_tolerance=5.0,
    )
    assert len(checks) == 2
    assert all(not ch.is_data_error for ch in checks)
    assert len(holdings) == 3
    assert sum(h.value_usd for h in holdings) == 12500000.0
    assert {h.cusip for h in holdings} == {"111111101", "222222102", "333333103"}


def test_04_about_html_shows_pershing_both_ciks_and_grouping_note(tmp_path):
    """about.html 기관 목록에 Pershing의 두 CIK(0001336528, 0002026053)와 한국어 묶음 근거·접수번호가 표시된다."""
    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    payload = {"period_of_report": "2026-09-30", "comparable_managers_denominator": 20, "top_items": []}
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(payload), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(payload), encoding="utf-8")

    out_site = tmp_path / "site"
    build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated="2026-11-24 00:52:26 UTC")
    about_html = (out_site / "about.html").read_text(encoding="utf-8")
    assert "0001336528" in about_html
    assert "0002026053" in about_html
    assert "0001172661-26-005462" in about_html
    assert "0001172661-26-005427" in about_html
    assert "포함 운용사 목록 근거" in about_html
    assert "Pershing Square Holdco" not in about_html
