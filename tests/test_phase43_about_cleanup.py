import json
from unittest.mock import patch

import yaml

from src.build_static_site import build_static_site


FORBIDDEN_PERSON_NAMES = [
    "워런 버핏",
    "레이 달리오",
    "마이클 버리",
    "짐 시몬스",
    "켄 그리핀",
    "이즈라엘 잉글랜더",
    "클리프 애스니스",
    "빌 애커먼",
    "데이비드 테퍼",
    "댄 로브",
    "조지 소로스",
    "데이비드 아인혼",
    "스탠리 드러켄밀러",
]

FORBIDDEN_STYLE_EVALS = [
    "고집중 행동주의",
    "역발상 딥밸류",
    "초장기 펀더멘털",
    "타이거 컵",
    "리서치 집약형",
    "올웨더/퓨어알파",
    "고빈도 헤지",
    "이벤트 드리븐",
    "Pershing Square Holdco",
]


def _make_synth_facts(tmp_path):
    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    payload = {
        "period_of_report": "2026-09-30",
        "collected_at_kst": "2026-11-24 09:52:26 KST",
        "submitted_hr_count": 20,
        "nt_only_count": 0,
        "data_error_count": 0,
        "unsubmitted_count": 1,
        "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
        "comparable_managers_denominator": 20,
        "top_items": [],
    }
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(payload), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(
        json.dumps({**payload, "comparable_managers_denominator": 14}), encoding="utf-8"
    )
    return f_dir


def test_01_about_html_has_no_person_names_or_style_evaluations(tmp_path):
    """about.html 기관 목록에는 인물 이름과 출처 없는 운용 스타일 평가 문구가 없어야 한다."""
    f_dir = _make_synth_facts(tmp_path)
    out_site = tmp_path / "site"
    build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated="2026-11-24 00:52:26 UTC")
    about_html = (out_site / "about.html").read_text(encoding="utf-8")

    for name in FORBIDDEN_PERSON_NAMES:
        assert name not in about_html, f"Unverified person name leaked into about.html: {name}"
    for phrase in FORBIDDEN_STYLE_EVALS:
        assert phrase not in about_html, f"Unverified style evaluation leaked into about.html: {phrase}"

    # 검증 가능한 사실(제출 현황 + Pershing 한국어 묶음 근거·접수번호)은 포함
    assert "2026Q3 13F-HR 제출 완료" in about_html
    assert "2026Q3 미제출" in about_html
    assert "13F-NT(0001336528, 접수번호 0001172661-26-005462)" in about_html
    assert "0002026053의 13F-HR(접수번호 0001172661-26-005427)" in about_html


def test_02_about_html_does_not_render_unverified_person_info(tmp_path, monkeypatch):
    """person_info.status가 unverified인 인물 정보는 about.html에 렌더링되지 않는다."""
    import src.build_static_site as bss

    f_dir = _make_synth_facts(tmp_path)
    inst_cfg = yaml.safe_load(bss.INSTITUTIONS_PATH.read_text(encoding="utf-8"))
    inst_cfg["institutions"][0]["person_info"] = {
        "person_name": "미검증인물테스트",
        "relation": "대표",
        "source_url": "https://example.com",
        "verified_at": "2026-11-24",
        "status": "unverified",
    }
    synth_inst_path = tmp_path / "institutions.yaml"
    synth_inst_path.write_text(yaml.safe_dump(inst_cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(bss, "INSTITUTIONS_PATH", synth_inst_path)

    out_site = tmp_path / "site"
    build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated="2026-11-24 00:52:26 UTC")
    about_html = (out_site / "about.html").read_text(encoding="utf-8")
    assert "미검증인물테스트" not in about_html
