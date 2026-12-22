"""
Phase 49 Tests: claude-seo 5종(meta description, Open Graph/Twitter, canonical, sitemap.xml, JSON-LD)
및 security-audit 2종(</script> 이스케이프, URL 스킴 검증 + referrer 메타) 및 연락처 제거 검증
"""

import json
import re
import xml.etree.ElementTree as ET

from src.build_static_site import (
    _render_news_cards,
    _safe_http_url,
    _safe_json_for_script,
    build_static_site,
    validate_rendered_html_directory,
)


def test_49_01_all_pages_have_seo_meta_og_canonical_jsonld_and_referrer(tmp_path, synth_facts_dir, synth_alerts_path):
    """전 페이지에 meta description, canonical, Open Graph, Twitter Card, JSON-LD, referrer 메타가 포함되어야 한다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)

    for page in ("index.html", "form4.html", "13f.html", "about.html", "characters.html", "contact.html", "privacy.html"):
        html = (out_dir / page).read_text(encoding="utf-8")
        assert '<meta name="referrer" content="strict-origin-when-cross-origin">' in html, page
        assert re.search(r'<meta name="description" content="[^"]{20,}"', html), page
        assert re.search(r'<link rel="canonical" href="[^"]+"', html), page
        assert 'property="og:title"' in html and 'property="og:description"' in html and 'property="og:image"' in html, page
        assert 'name="twitter:card"' in html, page
        ld_matches = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
        assert len(ld_matches) == 1, page
        parsed_ld = json.loads(ld_matches[0])
        assert parsed_ld.get("@context") == "https://schema.org", page

    # 금지 표현/검증도 0건 통과
    assert validate_rendered_html_directory(out_dir) == []


def test_49_02_sitemap_xml_valid_and_contains_all_pages(tmp_path, synth_facts_dir, synth_alerts_path):
    """sitemap.xml이 유효한 XML이며 주요 페이지와 분기 13F 페이지를 포함해야 한다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)

    sm = out_dir / "sitemap.xml"
    assert sm.exists()
    root = ET.fromstring(sm.read_text(encoding="utf-8"))
    locs = [el.text for el in root.iter() if el.tag.endswith("loc")]
    assert any(u.endswith("/index.html") for u in locs)
    assert any(u.endswith("/form4.html") for u in locs)
    assert any(u.endswith("/13f.html") for u in locs)
    assert any("/13f/2026Q3.html" in u for u in locs)
    assert any(u.endswith("/about.html") for u in locs)


def test_49_03_script_json_escapes_closing_script_tag_and_blocks_javascript_urls():
    """<script> 내부 JSON의 </script> 시퀀스가 이스케이프되고 javascript: URL이 차단되어야 한다."""
    escaped = _safe_json_for_script({"name": "</script><script>alert(1)</script>"})
    assert "</script>" not in escaped
    assert "<\\/script>" in escaped

    assert _safe_http_url("https://www.sec.gov/Archives/edgar/data/1/a.htm") == "https://www.sec.gov/Archives/edgar/data/1/a.htm"
    assert _safe_http_url("javascript:alert(1)") == "#"
    assert _safe_http_url("data:text/html,<script>alert(1)</script>") == "#"

    cards_html = _render_news_cards(
        [{"topic": "t", "topic_label": "L", "source": "S", "pub_date": "2026-11-25", "title": "T", "link": "javascript:alert(1)"}]
    )
    assert "javascript:" not in cards_html
    assert 'href="#"' in cards_html
    assert 'rel="noopener noreferrer"' in cards_html


def test_49_04_contact_placeholder_removed_when_email_unset(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """SITE_CONTACT_EMAIL 미설정 시 contact.html과 privacy.html에 [운영자 확정 필요]가 노출되지 않아야 한다."""
    monkeypatch.delenv("SITE_CONTACT_EMAIL", raising=False)
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)

    for page in ("contact.html", "privacy.html"):
        txt = (out_dir / page).read_text(encoding="utf-8")
        assert "[운영자 확정 필요]" not in txt
        assert "운영자 이메일" not in txt


def test_49_05_cloudflare_pages_headers_and_site_base_url_override(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """Cloudflare Pages용 _headers 보안 헤더 6종이 생성되고 SITE_BASE_URL 환경변수가 canonical/sitemap에 반영되어야 한다."""
    monkeypatch.setenv("SITE_BASE_URL", "https://wallgadang.pages.dev")
    out_dir = tmp_path / "site_cf"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)

    headers_txt = (out_dir / "_headers").read_text(encoding="utf-8")
    for hdr in (
        "Strict-Transport-Security:",
        "X-Content-Type-Options: nosniff",
        "X-Frame-Options: DENY",
        "Referrer-Policy: strict-origin-when-cross-origin",
        "Permissions-Policy:",
        "Content-Security-Policy:",
    ):
        assert hdr in headers_txt

    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="https://wallgadang.pages.dev/index.html"' in index_html
    assert 'content="https://wallgadang.pages.dev/assets/characters/crew_banner.jpg"' in index_html
    sitemap_txt = (out_dir / "sitemap.xml").read_text(encoding="utf-8")
    assert "<loc>https://wallgadang.pages.dev/index.html</loc>" in sitemap_txt

