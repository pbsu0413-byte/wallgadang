"""
Phase 23 Tests: unverified/verified 인물 표기, 최신 13F 기간 자동 탐지(2026-09-30 합성), 해시 입력 확장
"""

import json
import shutil
from pathlib import Path

from src.build_static_site import PROJECT_ROOT, _display_inst, _extract_verified_persons, build_static_site, find_latest_13f_period
from src.ops_runner import compute_inputs_hash, get_pipeline_hash_inputs, revalidate_or_regenerate_outputs
from src.output_validator import OutputValidator


def test_23_01_unverified_person_not_rendered(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """현재 모든 기관이 unverified이므로 '관련 인물'과 '확인일' 문구가 렌더링되지 않는다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    out_dir = tmp_path / "site"
    info = build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for page in info["pages"]:
        html = (out_dir / page).read_text(encoding="utf-8")
        assert "관련 인물" not in html
        assert "확인일:" not in html


def test_23_02_verified_person_rendered_only_when_verified():
    """status가 verified일 때만 관련 인물 보조 표기와 확인일이 출력된다."""
    cfg_unverified = {
        "institutions": [
            {
                "name": "BERKSHIRE HATHAWAY INC",
                "person_info": {
                    "person_name": "홍길동",
                    "relation": "대표",
                    "verified_at": "2026-11-16",
                    "status": "unverified",
                },
            }
        ]
    }
    vp0 = _extract_verified_persons(cfg_unverified)
    assert vp0 == {}
    assert "관련 인물" not in _display_inst("BERKSHIRE HATHAWAY INC", vp0)

    cfg_verified = {
        "institutions": [
            {
                "name": "BERKSHIRE HATHAWAY INC",
                "person_info": {
                    "person_name": "홍길동",
                    "relation": "대표",
                    "verified_at": "2026-11-16",
                    "status": "verified",
                },
            }
        ]
    }
    vp1 = _extract_verified_persons(cfg_verified)
    rendered = _display_inst("BERKSHIRE HATHAWAY INC", vp1)
    assert "관련 인물(공개 정보): 홍길동" in rendered
    assert "확인일: 2026-11-16" in rendered


def test_23_03_synthetic_q3_period_auto_detected_and_header_derived(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """합성 2026-09-30 요약 파일이 있으면 최신 기간을 자동 탐지하고 상단 기간·제출 현황을 도출한다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    facts_dir = tmp_path / "facts"
    facts_dir.mkdir()
    shutil.copy2(synth_facts_dir / "top_k_summary_2026-06-30.json", facts_dir / "top_k_summary_2026-06-30.json")

    q3_data = json.loads((synth_facts_dir / "top_k_summary_2026-06-30.json").read_text(encoding="utf-8"))
    q3_data["as_of_date"] = "2026-09-30"
    q3_data["comparable_managers_denominator"] = 19
    q3_data["submitted_hr_count"] = 19
    q3_data["nt_only_count"] = 1
    q3_data["nt_only_managers"] = ["PERSHING SQUARE CAPITAL MANAGEMENT, L.P."]
    (facts_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(q3_data, ensure_ascii=False), encoding="utf-8")
    (facts_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(q3_data, ensure_ascii=False), encoding="utf-8")

    assert find_latest_13f_period(facts_dir) == "2026-09-30"

    out_dir = tmp_path / "site_q3"
    build_static_site(output_dir=out_dir, facts_dir=facts_dir, fast_alerts_path=synth_alerts_path)
    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "2026Q3 (2026-09-30 기준)" in index_html
    assert "제출 완료(13F-HR) 19곳 / 통지만 제출 1곳 / 수집 오류 0곳 / 미제출 1곳 / 비교 가능 19곳 / 전체 21곳" in index_html


def test_23_04_hash_changes_on_prompt_characters_rules_and_deployment(tmp_path):
    """프롬프트 버전, 모델 배포명, characters.yaml, forbidden_patterns.yaml 변경 시 입력 해시가 달라진다."""
    alerts = tmp_path / "alerts.json"
    alerts.write_text("[]", encoding="utf-8")
    facts_dir = tmp_path / "facts"
    facts_dir.mkdir()
    (facts_dir / "top_k_summary_2026-09-30.json").write_text("{}", encoding="utf-8")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    chars = cfg_dir / "characters.yaml"
    rules = cfg_dir / "forbidden_patterns.yaml"
    chars.write_text("v: 1", encoding="utf-8")
    rules.write_text("r: 1", encoding="utf-8")

    paths = get_pipeline_hash_inputs(alerts, facts_dir, config_dir=cfg_dir)
    h_base = compute_inputs_hash(paths, extra_tokens=["phase17-v1.0", "gpt-5-mini"])
    h_prompt = compute_inputs_hash(paths, extra_tokens=["phase17-v1.1", "gpt-5-mini"])
    h_model = compute_inputs_hash(paths, extra_tokens=["phase17-v1.0", "gpt-5"])

    assert h_base != h_prompt
    assert h_base != h_model

    chars.write_text("v: 2", encoding="utf-8")
    h_chars = compute_inputs_hash(paths, extra_tokens=["phase17-v1.0", "gpt-5-mini"])
    assert h_base != h_chars

    chars.write_text("v: 1", encoding="utf-8")
    rules.write_text("r: 2", encoding="utf-8")
    h_rules = compute_inputs_hash(paths, extra_tokens=["phase17-v1.0", "gpt-5-mini"])
    assert h_base != h_rules


def test_23_05_prompt_template_in_src_changes_hash(tmp_path):
    """src 코드 내 프롬프트 본문(character_briefing.py) 및 output_validator 변경 시 해시가 바뀐다."""
    alerts = tmp_path / "alerts.json"
    alerts.write_text("[]", encoding="utf-8")
    facts_dir = tmp_path / "facts"
    facts_dir.mkdir()
    (facts_dir / "top_k_summary_2026-09-30.json").write_text("{}", encoding="utf-8")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "characters.yaml").write_text("v: 1", encoding="utf-8")
    (cfg_dir / "forbidden_patterns.yaml").write_text("r: 1", encoding="utf-8")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    cb = src_dir / "character_briefing.py"
    ov = src_dir / "output_validator.py"
    e2e = src_dir / "run_e2e_azure.py"
    cb.write_text("PROMPT = 'v1'", encoding="utf-8")
    ov.write_text("RULES = 'v1'", encoding="utf-8")
    e2e.write_text("E2E = 'v1'", encoding="utf-8")

    p1 = get_pipeline_hash_inputs(alerts, facts_dir, config_dir=cfg_dir, src_dir=src_dir)
    h1 = compute_inputs_hash(p1, extra_tokens=["phase17-v1.0", "gpt-5-mini"])

    cb.write_text("PROMPT = 'v2'", encoding="utf-8")
    h2 = compute_inputs_hash(get_pipeline_hash_inputs(alerts, facts_dir, config_dir=cfg_dir, src_dir=src_dir), extra_tokens=["phase17-v1.0", "gpt-5-mini"])
    assert h1 != h2

    ov.write_text("RULES = 'v2'", encoding="utf-8")
    h3 = compute_inputs_hash(get_pipeline_hash_inputs(alerts, facts_dir, config_dir=cfg_dir, src_dir=src_dir), extra_tokens=["phase17-v1.0", "gpt-5-mini"])
    assert h2 != h3


def test_23_06_reused_output_revalidation_failure_triggers_regeneration():
    """해시 재사용 시에도 현재 검증 규칙에 걸리면 재생성을 실행한다."""
    validator = OutputValidator()
    cached = ["이 종목은 목표가 상향이 기대되는 유망 종목입니다."]
    regen_calls = []
    res = revalidate_or_regenerate_outputs(
        cached,
        validator,
        regenerate_fn=lambda idx: regen_calls.append(idx) or "버크셔 해서웨이가 Form 4 공시를 제출했습니다.",
    )
    assert res["reused"] is False
    assert res["regenerated"] is True
    assert res["failed_indices"] == [0]
    assert regen_calls == [0]
    assert revalidate_or_regenerate_outputs(res["outputs"], validator, lambda idx: "")["reused"] is True

