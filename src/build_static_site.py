"""
Phase 17: 정적 웹 사이트 빌더 (src/build_static_site.py)
- 모바일 반응형 정적 HTML 페이지 생성 (index.html, form4.html, 13f.html, about.html, characters.html, contact.html)
- 모든 페이지 상단에 코드 삽입 공통 헤더 출력 (기준 보고 기간, 제출 현황 N/M, 마지막 갱신 시각, 기관 목록 링크, 범위 한계 문구, 투자 권유 아님, AI 해설 고지)
- 광고 슬롯은 기본 비활성(enabled: false)이며 Fact 블록과 원문 링크 사이에 절대 배치하지 않음
- 롤백 배너("이전 결과 유지") 및 Stale 데이터 지연 경고 배너 지원
- 렌더링된 HTML 전체에 대해 금지 표현·픽스처 상수·시크릿 유출 정적 검사 제공
"""

import html
import json
import os
import re
import shutil
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import yaml
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SITE_CONFIG_PATH = PROJECT_ROOT / "config" / "site_config.yaml"
INSTITUTIONS_PATH = PROJECT_ROOT / "config" / "institutions.yaml"
CHARACTERS_PATH = PROJECT_ROOT / "config" / "characters.yaml"
FORM4_CODES_PATH = PROJECT_ROOT / "config" / "form4_codes.yaml"
FORBIDDEN_PATTERNS_PATH = PROJECT_ROOT / "config" / "forbidden_patterns.yaml"

FIXTURE_SENTINELS = ["FIXTURE-", "FIXTURE_SENTINEL", "999999.99", "FIXTURE TEST CORP"]


class FixtureLeakError(RuntimeError):
    """정적 사이트 빌드 중 픽스처 데이터가 감지되었을 때 발생하는 예외"""


def fetch_live_usd_krw_rate(fallback_rate: float = 1400.0, timeout: float = 3.0) -> Tuple[float, str, str]:
    """공개 환율 API에서 최신 USD/KRW 환율을 조회하고 실패 시 고정 참고 환율로 폴백합니다."""
    if os.environ.get("WALLGADANG_OFFLINE") == "1":
        return float(fallback_rate), "고정 참고 환율 (실시간 아님)", "-"
    endpoints = [
        ("https://open.er-api.com/v6/latest/USD", "open.er-api.com"),
        ("https://api.frankfurter.app/latest?from=USD&to=KRW", "api.frankfurter.app"),
    ]
    for url, src_name in endpoints:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "WallgadangBot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rate = float((data.get("rates") or {}).get("KRW", 0))
            if 800.0 < rate < 3000.0:
                fx_date = str(data.get("date") or data.get("time_last_update_utc") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))[:16]
                return round(rate, 2), src_name, fx_date
        except Exception:
            continue
    return float(fallback_rate), "고정 참고 환율 (실시간 아님)", "-"


_NEWS_TOPICS = [
    ("buffett", "워런 버핏", "워런 버핏 OR 버크셔 해서웨이"),
    ("dalio", "레이 달리오", "레이 달리오 OR 브리지워터"),
    ("druckenmiller", "스탠리 드러켄밀러", "드러켄밀러 OR 듀케인 패밀리오피스"),
    ("ackman", "빌 애커먼", "빌 애커먼 OR 퍼싱 스퀘어"),
    ("burry", "마이클 버리", "마이클 버리 OR 사이언 에셋"),
    ("soros", "조지 소로스", "조지 소로스 OR 소로스 펀드"),
    ("quant", "시타델 · 퀀트", "켄 그리핀 시타델 OR 르네상스 테크놀로지"),
]


def fetch_institution_news(
    cache_path: Path,
    forbidden_cfg: Dict[str, Any],
    timeout: float = 3.0,
) -> List[Dict[str, Any]]:
    """구글 뉴스 RSS에서 추적 투자자·기관 관련 최신 뉴스를 수집하고 금지 표현을 필터링한다."""
    forbidden_terms: List[str] = []
    for key in (
        "legacy_name_patterns",
        "role_patterns",
        "price_and_prediction_patterns",
        "personal_attribution_patterns",
        "recommendation_patterns",
        "prediction_patterns",
    ):
        for item in forbidden_cfg.get(key, []):
            if isinstance(item, str) and item.strip():
                forbidden_terms.append(item.strip())

    def _is_safe_headline(text: str) -> bool:
        return not any(re.search(pat, text) for pat in forbidden_terms)

    if os.environ.get("WALLGADANG_OFFLINE") == "1":
        cached = _load_json(cache_path)
        return cached if isinstance(cached, list) else []

    if cache_path.exists():
        try:
            age_sec = datetime.now(timezone.utc).timestamp() - cache_path.stat().st_mtime
            if age_sec < 900:
                cached = _load_json(cache_path)
                if isinstance(cached, list) and cached:
                    return cached
        except Exception:
            pass

    collected: List[Dict[str, Any]] = []
    seen_titles = set()
    for topic_key, topic_label, query in _NEWS_TOPICS:
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ko&gl=KR&ceid=KR:ko"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "WallgadangBot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            count_for_topic = 0
            for it in root.findall("./channel/item"):
                raw_title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub_raw = (it.findtext("pubDate") or "").strip()
                src_el = it.find("source")
                source_name = (src_el.text or "").strip() if src_el is not None else "언론사"
                if not raw_title or not link or raw_title in seen_titles:
                    continue
                if not _is_safe_headline(raw_title):
                    continue
                pub_date = pub_raw[:16]
                try:
                    dt = parsedate_to_datetime(pub_raw)
                    pub_date = dt.strftime("%Y-%m-%d")
                except Exception:
                    pass
                seen_titles.add(raw_title)
                collected.append({
                    "topic": topic_key,
                    "topic_label": topic_label,
                    "title": raw_title,
                    "link": link,
                    "source": source_name,
                    "pub_date": pub_date,
                })
                count_for_topic += 1
                if count_for_topic >= 4:
                    break
        except Exception:
            continue

    if collected:
        collected.sort(key=lambda x: x.get("pub_date", ""), reverse=True)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(collected, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return collected

    cached = _load_json(cache_path)
    return cached if isinstance(cached, list) else []


def _safe_http_url(url: Any, fallback: str = "#") -> str:
    """http/https 스킴만 허용해 javascript:/data: URL 삽입을 차단한다."""
    raw = str(url or "").strip()
    if not raw:
        return fallback
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return raw
    return fallback


def _safe_json_for_script(obj: Any) -> str:
    """<script> 내부에 JSON을 안전하게 삽입하기 위해 </ 시퀀스를 이스케이프한다."""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def _render_news_cards(news_items: List[Dict[str, Any]], limit: Optional[int] = None) -> str:
    items = news_items[:limit] if limit else news_items
    if not items:
        return '<p style="color:var(--muted);">현재 표시할 최신 뉴스가 없습니다.</p>'
    cards: List[str] = []
    for n in items:
        safe_link = _safe_http_url(n.get("link", "#"))
        cards.append(
            f'<article class="news-card" data-topic="{_esc(n.get("topic", ""))}">'
            f'<div class="news-meta">'
            f'<span class="pill-code">{_esc(n.get("topic_label", ""))}</span>'
            f'<span>{_esc(n.get("source", "언론사"))} · {_esc(n.get("pub_date", "-"))}</span>'
            f'</div>'
            f'<h3 class="news-title"><a href="{_esc(safe_link)}" target="_blank" rel="noopener noreferrer">{_esc(n.get("title", ""))}</a></h3>'
            f'</article>'
        )
    return f'<div class="news-grid">{"".join(cards)}</div>'


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _format_multiline_text(text: str) -> str:
    """간단한 마크다운 볼드/코드/줄바꿈을 안전한 HTML로 변환"""
    escaped = _esc(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped.replace("\n", "<br>\n")


def _base_css() -> str:
    return """
    /* hallmark-floor: all colors and fonts via :root tokens */
    :root {
      --bg: #f2f4f6;
      --card: #ffffff;
      --surface: #f8fafc;
      --surface-hover: #f1f5f9;
      --text: #191f28;
      --muted: #6b7684;
      --border: #e5e8eb;
      --accent: #0f5132;
      --accent-hover: #146c43;
      --accent-soft: #e8f5ee;
      --neg: #d93025;
      --neg-soft: #fdecea;
      --warn-bg: #fff8e6;
      --warn-border: #eab308;
      --alert-bg: #fef2f2;
      --alert-border: #dc2626;
      --shadow: 0 2px 12px rgba(15, 23, 42, 0.04);
      --font-sans: "Pretendard", -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
      --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }
    *, *::before, *::after { box-sizing: border-box; }
    [hidden] { display: none !important; }
    html, body {
      margin: 0; padding: 0;
      overflow-x: clip;
      font-family: var(--font-sans);
      font-size: 15px;
      background: var(--bg);
      color: var(--text);
      line-height: 1.65;
      -webkit-font-smoothing: antialiased;
    }
    .skip-link {
      position: absolute; left: -9999px; top: 0;
      background: var(--accent); color: var(--card);
      padding: 8px 14px; font-weight: 600; z-index: 100;
    }
    .skip-link:focus { left: 12px; top: 12px; }
    :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    h1, h2, h3 {
      font-family: var(--font-sans);
      letter-spacing: -0.025em;
      color: var(--text);
      overflow-wrap: break-word;
      min-width: 0;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    code { font-family: var(--font-mono); font-size: 0.86em; }
    .container { max-width: 1180px; margin: 0 auto; padding: 28px 20px 56px; }

    /* Header & Nav */
    .top-header {
      background: var(--card);
      border-bottom: 1px solid var(--border);
      padding: 16px 20px 12px;
    }
    .header-inner { max-width: 1180px; margin: 0 auto; }
    .brand-row {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 8px 16px;
    }
    .brand-left { display: flex; flex-wrap: wrap; align-items: baseline; gap: 12px; }
    .site-title { margin: 0; font-size: 1.55rem; font-weight: 800; color: var(--text); }
    .site-subtitle { margin: 0; font-size: 0.92rem; color: var(--muted); font-weight: 500; }
    .meta-bar {
      display: flex; flex-wrap: wrap; gap: 6px 16px;
      font-size: 0.81rem; color: var(--muted);
      margin-top: 8px;
    }
    .meta-bar strong { color: var(--text); font-weight: 600; }
    details.notice-box { margin-top: 6px; font-size: 0.8rem; color: var(--muted); }
    details.notice-box summary {
      cursor: pointer; color: var(--muted); font-weight: 500;
      display: inline-block; padding: 2px 0;
    }
    details.notice-box summary:hover { color: var(--accent); }
    details.notice-box .notice-inner {
      margin-top: 8px; padding: 12px 14px;
      background: var(--surface); border-radius: 10px;
    }
    details.notice-box p { margin: 3px 0; }

    nav.main-nav {
      background: var(--card);
      border-bottom: 1px solid var(--border);
      padding: 0 20px;
      position: sticky; top: 0; z-index: 20;
    }
    nav.main-nav .nav-inner {
      max-width: 1180px; margin: 0 auto;
      display: flex; flex-wrap: nowrap; overflow-x: auto; gap: 8px;
    }
    nav.main-nav a {
      padding: 12px 14px; white-space: nowrap;
      color: var(--muted); font-weight: 600; font-size: 0.92rem;
      border-bottom: 2.5px solid transparent;
    }
    nav.main-nav a:hover { color: var(--text); text-decoration: none; }
    nav.main-nav a.active { color: var(--accent); border-bottom-color: var(--accent); }

    .banner-warn {
      background: var(--warn-bg); border-left: 4px solid var(--warn-border);
      padding: 12px 16px; border-radius: 10px; margin-bottom: 18px; font-size: 0.88rem;
    }
    .banner-rollback {
      background: var(--alert-bg); border-left: 4px solid var(--alert-border);
      padding: 12px 16px; border-radius: 10px; margin-bottom: 18px; font-size: 0.88rem; font-weight: 600;
    }

    /* Modern Elevated Cards */
    .section-block, .card {
      background: var(--card);
      border-radius: 16px;
      padding: 24px 26px;
      margin-bottom: 20px;
      box-shadow: var(--shadow);
    }
    .section-head {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 8px 16px; margin-bottom: 6px;
    }
    .section-head h2 { margin: 0; font-size: 1.22rem; font-weight: 700; }
    .section-desc { margin: 0 0 16px 0; font-size: 0.88rem; color: var(--muted); }
    .card h2 { margin: 0 0 12px 0; font-size: 1.18rem; }
    .card h3 { margin: 0 0 12px 0; font-size: 1.06rem; line-height: 1.45; }

    /* Hero Crew Showcase */
    .hero-card {
      background: var(--card);
      border-radius: 18px;
      padding: 22px 24px;
      margin-bottom: 20px;
      box-shadow: var(--shadow);
      display: grid;
      grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
      gap: 24px;
      align-items: center;
    }
    .crew-banner-img {
      width: 100%; height: auto; border-radius: 12px;
      display: block; object-fit: cover;
    }
    .crew-tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
    .crew-tab {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 13px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--card);
      color: var(--text); font-size: 0.85rem; font-weight: 600; cursor: pointer;
    }
    .crew-tab:hover { background: var(--surface); }
    .crew-tab.active {
      background: var(--accent); color: var(--card); border-color: var(--accent);
    }
    .crew-active-box {
      display: flex; align-items: flex-start; gap: 14px;
      padding: 16px; background: var(--surface);
      border-radius: 12px; margin-bottom: 12px;
    }
    .crew-active-img {
      width: 112px; height: 156px; border-radius: 14px; object-fit: cover; object-position: center 15%;
      background: var(--bg); flex-shrink: 0;
    }
    .section-guide {
      display: flex; align-items: center; gap: 16px;
      padding: 14px 18px; margin-bottom: 18px;
      background: var(--surface); border-radius: 14px;
    }
    .section-guide-img {
      width: 96px; height: 132px; border-radius: 14px; object-fit: cover; object-position: center 15%;
      background: var(--bg); flex-shrink: 0;
    }
    .section-guide-name { font-weight: 700; font-size: 0.95rem; color: var(--text); }
    .section-guide-role { font-size: 0.78rem; color: var(--accent); font-weight: 700; margin-left: 6px; }
    .section-guide-msg { margin: 4px 0 0; font-size: 0.9rem; color: var(--text); line-height: 1.55; }
    .bar-row {
      display: grid;
      grid-template-columns: minmax(180px, 1.35fr) minmax(0, 2fr) auto;
      gap: 12px; align-items: center;
      padding: 8px 10px; border-radius: 10px; cursor: pointer;
    }
    .bar-row:hover { background: var(--surface-hover); }
    tr.clickable-row { cursor: pointer; }
    .crew-hero-name { font-weight: 700; font-size: 0.98rem; color: var(--text); }
    .crew-hero-role { font-size: 0.78rem; color: var(--accent); font-weight: 700; margin-left: 6px; }
    .crew-hero-quote { margin: 5px 0 0; font-size: 0.92rem; color: var(--text); line-height: 1.55; }
    .quick-qs { display: flex; flex-wrap: wrap; gap: 6px; }
    .quick-q-btn {
      padding: 6px 11px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--card); color: var(--muted); font-size: 0.81rem;
      font-weight: 600; cursor: pointer;
    }
    .quick-q-btn:hover { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }

    /* KPI Snapshot Strip & Novelpia-style 3:4 Crew Cover Grid */
    .kpi-strip {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px; margin-bottom: 20px;
    }
    .kpi-card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 14px; padding: 14px 16px;
    }
    .kpi-label { font-size: 0.78rem; color: var(--muted); font-weight: 600; margin-bottom: 4px; }
    .kpi-value {
      font-size: 1.08rem; font-weight: 700; color: var(--text);
      font-variant-numeric: tabular-nums; line-height: 1.3;
    }
    .kpi-sub { font-size: 0.76rem; color: var(--accent); font-weight: 600; margin-top: 3px; }

    .crew-cover-grid {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px; margin-bottom: 20px;
    }
    .crew-cover-card {
      position: relative; aspect-ratio: 3 / 4; border-radius: 16px;
      overflow: hidden; cursor: pointer; border: 2px solid transparent;
      background: #101418; padding: 0; text-align: left;
      transition: transform 0.18s ease, border-color 0.18s ease;
    }
    .crew-cover-card:hover { transform: translateY(-3px); }
    .crew-cover-card.active { border-color: var(--accent); }
    .crew-cover-card img {
      width: 100%; height: 100%; object-fit: cover; object-position: center 12%;
      display: block;
    }
    .crew-cover-badge {
      position: absolute; top: 10px; left: 10px;
      padding: 3px 9px; border-radius: 999px;
      background: rgba(16, 20, 24, 0.72); color: #ffffff;
      font-size: 0.72rem; font-weight: 700; letter-spacing: 0.02em;
    }
    .crew-cover-overlay {
      position: absolute; inset: auto 0 0 0; padding: 36px 14px 14px;
      background: linear-gradient(to top, rgba(16, 20, 24, 0.92) 0%, rgba(16, 20, 24, 0.45) 60%, transparent 100%);
      color: #ffffff;
    }
    .crew-cover-name { font-size: 1.02rem; font-weight: 700; line-height: 1.2; }
    .crew-cover-role { font-size: 0.76rem; color: #7ee2b8; font-weight: 600; margin-left: 6px; }
    .crew-cover-cap { font-size: 0.78rem; color: rgba(255,255,255,0.86); margin-top: 4px; line-height: 1.35; }

    .f4-toolbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 10px; margin-bottom: 14px;
    }
    .f4-search-input {
      padding: 7px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--card); color: var(--text); font-size: 0.86rem; min-width: 260px;
    }
    .f4-search-input:focus { outline: 2px solid var(--accent); border-color: var(--accent); }
    .bar-row.is-selected, tr.clickable-row.is-selected {
      background: var(--accent-soft);
    }
    @media (max-width: 820px) {
      .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .crew-cover-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .pf-grid-2 { grid-template-columns: 1fr; }
    }

    /* Investor Portfolio Terminal (Investing-style 2-col + scrollable ranking table) */
    .pf-topbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; margin-bottom: 16px;
    }
    .pf-select {
      padding: 8px 14px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--card); color: var(--text); font-size: 0.92rem; font-weight: 700;
      cursor: pointer; min-width: 240px;
    }
    .pf-quick-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 16px; }
    .pf-grid-2 {
      display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
      gap: 16px; margin-bottom: 18px;
    }
    .pf-subcard {
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 14px; padding: 18px 20px;
    }
    .pf-subcard h3 { margin: 0 0 10px; font-size: 1.02rem; }
    .pf-meta-3 {
      display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px; margin-top: 14px;
    }
    .pf-mini-box {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 10px 12px;
    }
    .pf-mini-label { font-size: 0.74rem; color: var(--muted); font-weight: 600; }
    .pf-mini-val { font-size: 0.95rem; font-weight: 700; color: var(--text); margin-top: 2px; font-variant-numeric: tabular-nums; }
    .pf-stat-4 {
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px; margin-bottom: 14px;
    }
    .pf-top-bars { display: flex; flex-direction: column; gap: 7px; }
    .pf-top-bar-row {
      display: grid; grid-template-columns: minmax(110px, 1fr) minmax(0, 1.8fr) 54px;
      gap: 8px; align-items: center; font-size: 0.82rem;
    }
    .pf-top-bar-track { height: 10px; background: var(--card); border-radius: 999px; overflow: hidden; }
    .pf-top-bar-fill { height: 100%; background: #2563eb; border-radius: 999px; }
    .pf-table-scroll {
      max-height: 430px; overflow-y: auto; border: 1px solid var(--border); border-radius: 12px;
    }
    .pf-table-scroll thead th { position: sticky; top: 0; background: var(--card); z-index: 2; }
    .pf-weight-wrap { display: inline-flex; align-items: center; gap: 6px; }
    .pf-weight-track { width: 52px; height: 6px; background: var(--bg); border-radius: 999px; overflow: hidden; display: inline-block; }
    .pf-weight-fill { height: 100%; background: #2563eb; border-radius: 999px; }
    @media (max-width: 820px) {
      .pf-stat-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .pf-meta-3 { grid-template-columns: 1fr; }
    }

    /* Clean Visual Bar Chart (13F) */
    .bar-chart-list { display: flex; flex-direction: column; gap: 10px; }
    .bar-row-old-unused { display: none; }
    .bar-label { font-weight: 600; font-size: 0.88rem; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .bar-track {
      height: 12px; background: var(--bg); border-radius: 999px;
      overflow: hidden; display: flex; gap: 2px;
    }
    .bar-fill-pos { height: 100%; background: var(--accent); border-radius: 999px; }
    .bar-fill-neg { height: 100%; background: var(--neg); border-radius: 999px; }
    .bar-stat {
      font-size: 0.84rem; font-weight: 700; font-variant-numeric: tabular-nums;
      white-space: nowrap; min-width: 96px; text-align: right;
    }
    .chart-legend { display: flex; gap: 14px; font-size: 0.82rem; color: var(--muted); }
    .legend-dot-pos {
      display: inline-block; width: 10px; height: 10px; border-radius: 3px;
      background: var(--accent); margin-right: 5px; vertical-align: middle;
    }
    .legend-dot-neg {
      display: inline-block; width: 10px; height: 10px; border-radius: 3px;
      background: var(--neg); margin-right: 5px; vertical-align: middle;
    }

    /* Avatars & Form 4 Details */
    .crew-avatar-sm {
      width: 40px; height: 48px; border-radius: 10px; object-fit: cover; object-position: center 15%;
      background: var(--surface); flex-shrink: 0;
    }
    .crew-portrait-lg {
      width: 128px; height: 180px; border-radius: 14px; object-fit: cover; object-position: center 15%;
      background: var(--surface); flex-shrink: 0;
    }
    .role-badge { font-size: 0.8rem; font-weight: 600; color: var(--accent); }
    .origin-badge-code { font-size: 0.78rem; font-weight: 700; color: var(--accent); margin-bottom: 8px; }
    .origin-badge-ai { font-size: 0.78rem; font-weight: 700; color: var(--muted); margin-bottom: 8px; }
    .fact-block {
      border-left: 3px solid var(--accent);
      padding: 2px 0 2px 16px;
      margin-bottom: 14px; font-size: 0.92rem; line-height: 1.7;
    }
    .source-block {
      background: var(--surface); padding: 10px 14px; border-radius: 10px;
      font-size: 0.83rem; color: var(--muted); margin-bottom: 12px;
    }
    .source-block a { font-weight: 600; }
    .footnote-block, .scope-block {
      padding: 10px 0; border-top: 1px solid var(--border);
      font-size: 0.85rem; color: var(--muted); line-height: 1.65;
    }
    .crew-block { border-top: 1px solid var(--border); padding-top: 14px; margin-top: 6px; }
    .crew-line { display: flex; align-items: flex-start; gap: 12px; padding: 10px 0; }
    .crew-line + .crew-line { border-top: 1px solid var(--surface); }
    .crew-line-text { flex: 1; min-width: 0; font-size: 0.92rem; line-height: 1.65; }

    /* Controls */
    .btn {
      display: inline-block; padding: 7px 14px; border-radius: 8px;
      border: 1px solid var(--border); background: var(--card); color: var(--text);
      cursor: pointer; font-weight: 600; font-size: 0.86rem; text-decoration: none;
    }
    .btn:hover { background: var(--surface); text-decoration: none; }
    .btn.active, .btn-primary {
      background: var(--accent); color: var(--card); border-color: var(--accent);
    }
    .btn-primary:hover { background: var(--accent-hover); color: var(--card); }
    .section-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
    .section-pills a {
      font-size: 0.83rem; padding: 6px 12px; border-radius: 8px;
      background: var(--surface); color: var(--text); font-weight: 600;
    }
    .section-pills a:hover { background: var(--accent-soft); color: var(--accent); text-decoration: none; }

    /* Tables */
    .table-wrap { width: 100%; overflow-x: auto; }
    table {
      width: 100%; border-collapse: collapse; font-size: 0.89rem;
      font-variant-numeric: tabular-nums;
    }
    th, td {
      border-bottom: 1px solid var(--border);
      padding: 12px 10px; text-align: left; vertical-align: middle;
    }
    th {
      color: var(--muted); font-weight: 600; font-size: 0.8rem;
      background: var(--surface); white-space: nowrap;
    }
    tbody tr:hover { background: var(--surface-hover); }
    td.num, th.num { text-align: right; white-space: nowrap; }
    .score-pos { color: var(--accent); font-weight: 700; }
    .score-neg { color: var(--neg); font-weight: 700; }
    .pill-code {
      display: inline-block; padding: 3px 8px; border-radius: 6px;
      background: var(--accent-soft); color: var(--accent);
      font-weight: 700; font-size: 0.78rem; white-space: nowrap;
    }
    .pill-code.sell { background: var(--neg-soft); color: var(--neg); }
    .pill-code.neutral { background: var(--surface); color: var(--muted); }
    .krw-sub { font-size: 0.78rem; color: var(--muted); font-weight: 400; }
    .lag-sub { font-size: 0.78rem; color: var(--muted); }
    .fact-kv-grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 10px 16px; margin-bottom: 12px; font-size: 0.88rem;
    }
    .fact-kv-item strong { color: var(--muted); font-weight: 600; font-size: 0.78rem; display: block; }
    details.raw-fact-details { margin-top: 8px; font-size: 0.82rem; color: var(--muted); }
    details.raw-fact-details summary { cursor: pointer; font-weight: 600; }
    .ad-slot {
      border: 1px dashed var(--border); padding: 12px; text-align: center;
      color: var(--muted); font-size: 0.82rem; margin: 16px 0;
    }
    footer {
      text-align: center; font-size: 0.82rem; color: var(--muted);
      padding: 24px 20px; border-top: 1px solid var(--border); margin-top: 28px;
      background: var(--card);
    }
    .news-grid {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }
    .news-card {
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 12px; padding: 14px 16px;
      display: flex; flex-direction: column; gap: 8px;
    }
    .news-card:hover { border-color: var(--accent); }
    .news-meta {
      display: flex; align-items: center; justify-content: space-between;
      gap: 8px; font-size: 0.78rem; color: var(--muted);
    }
    .news-title { margin: 0; font-size: 0.96rem; line-height: 1.45; font-weight: 700; }
    .news-title a { color: var(--text); text-decoration: none; }
    .news-title a:hover { color: var(--accent); text-decoration: underline; }
    @media (max-width: 860px) {
      .hero-card { grid-template-columns: minmax(0, 1fr); }
      .news-grid { grid-template-columns: 1fr; }
    }
    @media (max-width: 560px) {
      .container { padding: 16px 12px; }
      .section-block, .card, .hero-card { padding: 18px 16px; border-radius: 12px; }
      .bar-row { grid-template-columns: minmax(0, 1fr) auto; }
      .bar-track { grid-column: 1 / -1; order: 3; }
      .meta-bar { flex-direction: column; gap: 3px; }
      .crew-portrait-lg { width: 84px; height: 84px; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { animation: none !important; transition: none !important; }
    }
    """


KST_TZ = timezone(timedelta(hours=9))


def _format_kst_display(ts_str: str) -> str:
    """UTC 문자열('YYYY-MM-DD HH:MM:SS UTC')을 화면 표시용 KST('YYYY-MM-DD HH:MM:SS KST')로 변환한다."""
    s = (ts_str or "").strip()
    if not s:
        return "미확인"
    if s.endswith(" UTC"):
        try:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            return dt.astimezone(KST_TZ).strftime("%Y-%m-%d %H:%M:%S KST")
        except ValueError:
            return s
    return s


def _render_common_header(
    cfg: Dict[str, Any],
    active_page: str,
    last_updated: str,
    rollback_banner: Optional[str] = None,
    stale_banner: Optional[str] = None,
    base_prefix: str = "",
    collected_13f_kst: Optional[str] = None,
) -> str:
    site = cfg.get("site", {})
    hdr = cfg.get("header", {})
    nav_items = [
        ("index.html", "홈"),
        ("form4.html", "최근 큰손 매매"),
        ("13f.html", "분기 보유 변화"),
        ("about.html", "기관·기준 안내"),
        ("characters.html", "크루 소개"),
    ]
    nav_links = "\n".join(
        f'<a href="{base_prefix}{href}" class="{"active" if href == active_page else ""}">{_esc(label)}</a>'
        for href, label in nav_items
    )
    banners = ""
    if rollback_banner:
        banners += f'<div class="banner-rollback" data-banner="rollback">{_esc(rollback_banner)}</div>\n'
    if stale_banner:
        banners += f'<div class="banner-warn" data-banner="stale">{_esc(stale_banner)}</div>\n'

    sub_hr = hdr.get("submitted_count", 0)
    nt_cnt = hdr.get("nt_only_count", 0)
    err_cnt = hdr.get("data_error_count", 0)
    unsub_cnt = hdr.get("unsubmitted_count", 0)
    comp_cnt = hdr.get("comparable_count", sub_hr)
    tot_cnt = hdr.get("total_institutions", 0)
    inst_link = hdr.get("institutions_link", "about.html#institutions")
    if base_prefix and not inst_link.startswith(("http://", "https://", "/")):
        inst_link = f"{base_prefix}{inst_link}"

    form4_kst = _format_kst_display(last_updated)
    f13_kst = _format_kst_display(collected_13f_kst) if collected_13f_kst else "미확인"
    if active_page == "form4.html":
        time_spans_html = f'      <span>Form 4 마지막 수집 시각 <strong>{_esc(form4_kst)}</strong></span>'
    elif active_page == "13f.html":
        time_spans_html = f'      <span>13F 수집 기준 시각 <strong>{_esc(f13_kst)}</strong></span>'
    else:
        time_spans_html = (
            f'      <span>Form 4 마지막 수집 시각 <strong>{_esc(form4_kst)}</strong></span>\n'
            f'      <span>13F 수집 기준 시각 <strong>{_esc(f13_kst)}</strong></span>'
        )

    return f"""<a class="skip-link" href="#main-content">본문 바로가기</a>
<header class="top-header">
  <div class="header-inner">
    <div class="brand-left">
      <h1 class="site-title">{_esc(site.get("title", "월가당"))}</h1>
      {f'<p class="site-subtitle">{_esc(site.get("subtitle", ""))}</p>' if site.get("subtitle") else ''}
    </div>
    <div class="meta-bar">
      <span>기준 기간 <strong>{_esc(hdr.get("report_period", ""))}</strong></span>
      <span>제출 현황 <strong>제출 완료(13F-HR) {_esc(sub_hr)}곳 / 통지만 제출 {_esc(nt_cnt)}곳 / 수집 오류 {_esc(err_cnt)}곳 / 미제출 {_esc(unsub_cnt)}곳 / 비교 가능 {_esc(comp_cnt)}곳 / 전체 {_esc(tot_cnt)}곳</strong></span>
{time_spans_html}
      <span><a href="{_esc(inst_link)}">추적 기관 목록</a></span>
    </div>
    <details class="notice-box">
      <summary>공시 범위, 투자 권유 아님, 안내 문구 고지</summary>
      <div class="notice-inner">
        <p><strong>범위 한계:</strong> {_esc(hdr.get("scope_notice", ""))}</p>
        <p><strong>투자 권유 아님:</strong> {_esc(hdr.get("non_advice_notice", ""))}</p>
        <p><strong>안내 문구 고지:</strong> {_esc(hdr.get("ai_notice", ""))}</p>
      </div>
    </details>
  </div>
</header>
<nav class="main-nav" aria-label="주요 메뉴">
  <div class="nav-inner">
    {nav_links}
  </div>
</nav>
<main class="container">
<div id="main-content"></div>
{banners}"""


def _render_common_footer(cfg: Dict[str, Any]) -> str:
    ad_cfg = cfg.get("ad_slots", {})
    ad_html = ""
    if ad_cfg.get("enabled", False):
        ad_html = '<div class="ad-slot" data-ad-slot="list_bottom">광고 영역 (Fact·원문 블록 하단)</div>'
    cookie_html = ""
    if ad_cfg.get("cookie_notice_enabled", False):
        cookie_html = f'<div class="banner-warn" data-banner="cookie-consent">{_esc(ad_cfg.get("cookie_notice_text", ""))}</div>'
    return f"""{ad_html}
{cookie_html}
</main>
<footer>
  <p>{_esc(cfg.get("header", {}).get("non_advice_notice", ""))} | <a href="privacy.html">개인정보 처리방침</a> | <a href="contact.html">정정·문의</a></p>
  <p>{_esc(cfg.get("header", {}).get("ai_notice", ""))}</p>
</footer>"""


def _wrap_page(
    title: str,
    body_inner: str,
    is_staging: bool = True,
    allow_indexing: bool = False,
    canonical_url: Optional[str] = None,
    description: Optional[str] = None,
    og_image_url: Optional[str] = None,
    site_name: str = "월가당",
    json_ld: Optional[Dict[str, Any]] = None,
) -> str:
    noindex_tag = '\n  <meta name="robots" content="noindex, nofollow">' if (is_staging or not allow_indexing) else ""
    desc_tag = f'\n  <meta name="description" content="{_esc(description)}">' if description else ""
    canonical_tag = f'\n  <link rel="canonical" href="{_esc(canonical_url)}">' if canonical_url else ""
    og_lines = [
        f'  <meta property="og:type" content="website">',
        f'  <meta property="og:site_name" content="{_esc(site_name)}">',
        f'  <meta property="og:locale" content="ko_KR">',
        f'  <meta property="og:title" content="{_esc(title)}">',
    ]
    if description:
        og_lines.append(f'  <meta property="og:description" content="{_esc(description)}">')
    if canonical_url:
        og_lines.append(f'  <meta property="og:url" content="{_esc(canonical_url)}">')
    if og_image_url:
        og_lines.append(f'  <meta property="og:image" content="{_esc(og_image_url)}">')
    og_lines.append('  <meta name="twitter:card" content="summary_large_image">')
    og_lines.append(f'  <meta name="twitter:title" content="{_esc(title)}">')
    if description:
        og_lines.append(f'  <meta name="twitter:description" content="{_esc(description)}">')
    if og_image_url:
        og_lines.append(f'  <meta name="twitter:image" content="{_esc(og_image_url)}">')
    og_block = "\n" + "\n".join(og_lines)
    ld_block = (
        f'\n  <script type="application/ld+json">{_safe_json_for_script(json_ld)}</script>'
        if json_ld
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="referrer" content="strict-origin-when-cross-origin">{noindex_tag}{desc_tag}{canonical_tag}{og_block}{ld_block}
  <title>{_esc(title)}</title>
  <link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard-dynamic-subset.min.css">
  <style>{_base_css()}</style>
</head>
<body>
{body_inner}
</body>
</html>
"""


def _crew_line_html(avatar_key: str, alt_name: str, content_html: str) -> str:
    return (
        f'<div class="crew-line">'
        f'<img class="crew-avatar-sm" src="assets/characters/{_esc(avatar_key)}.jpg" alt="{_esc(alt_name)}" width="40" height="40" loading="lazy">'
        f'<div class="crew-line-text">{content_html}</div>'
        f'</div>'
    )


_INST_KO_MAP = {
    "BERKSHIRE HATHAWAY INC": "버크셔 해서웨이",
    "BRIDGEWATER ASSOCIATES, LP": "브리지워터",
    "SCION ASSET MANAGEMENT, LLC": "사이언 에셋",
    "RENAISSANCE TECHNOLOGIES LLC": "르네상스 테크놀로지스",
    "TWO SIGMA INVESTMENTS, LP": "투 시그마",
    "CITADEL ADVISORS LLC": "시타델",
    "MILLENNIUM MANAGEMENT LLC": "밀레니엄",
    "D. E. SHAW & CO., INC.": "D.E. 쇼",
    "AQR CAPITAL MANAGEMENT LLC": "AQR",
    "TIGER GLOBAL MANAGEMENT LLC": "타이거 글로벌",
    "COATUE MANAGEMENT LLC": "코투 매니지먼트",
    "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.": "퍼싱 스퀘어",
    "APPALOOSA LP": "아팔루사",
    "THIRD POINT LLC": "서드 포인트",
    "BAILLIE GIFFORD & CO": "베일리 기포드",
    "SOROS FUND MANAGEMENT LLC": "소로스 펀드",
    "GREENLIGHT CAPITAL INC": "그린라이트 캐피탈",
    "BAKER BROS. ADVISORS LP": "베이커 브라더스",
    "DUQUESNE FAMILY OFFICE LLC": "듀케인 패밀리오피스",
    "VIKING GLOBAL INVESTORS LP": "바이킹 글로벌",
    "LONE PINE CAPITAL LLC": "론 파인 캐피탈",
}

_PERSON_FOCUSED_INSTS = {
    "BERKSHIRE HATHAWAY INC",
    "BRIDGEWATER ASSOCIATES, LP",
    "SCION ASSET MANAGEMENT, LLC",
    "RENAISSANCE TECHNOLOGIES LLC",
    "CITADEL ADVISORS LLC",
    "MILLENNIUM MANAGEMENT LLC",
    "AQR CAPITAL MANAGEMENT LLC",
    "TIGER GLOBAL MANAGEMENT LLC",
    "COATUE MANAGEMENT LLC",
    "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.",
    "APPALOOSA LP",
    "THIRD POINT LLC",
    "SOROS FUND MANAGEMENT LLC",
    "GREENLIGHT CAPITAL INC",
    "DUQUESNE FAMILY OFFICE LLC",
}

_CODE_KO_MAP = {
    "P": ("장내 매수 (P)", ""),
    "S": ("장내 매도 (S)", "sell"),
    "A": ("보상 수령 (A)", "neutral"),
    "G": ("증여 (G)", "neutral"),
    "M": ("옵션 행사 (M)", "neutral"),
    "F": ("세금 납부 (F)", "neutral"),
    "D": ("회사 반환 (D)", "neutral"),
}


_ISSUER_KO_MAP = {
    "SPACE EXPLORATION TECHN CORP": "스페이스X",
    "CARVANA CO": "카바나",
    "WARNER BROS DISCOVERY INC": "워너브라더스 디스커버리",
    "SEAGATE TECHNOLOGY HLDNGS PL": "씨게이트 테크놀로지",
    "INTERCONTINENTAL EXCHANGE IN": "인터컨티넨탈 익스체인지",
    "SCHWAB CHARLES CORP": "찰스 슈왑",
    "VERSIGENT PLC": "버시전트",
    "AMAZON COM INC": "아마존",
    "HERTZ GLOBAL HLDGS INC": "허츠 글로벌",
    "MICROCHIP TECHNOLOGY INC.": "마이크로칩 테크놀로지",
    "MADRIGAL PHARMACEUTICALS, INC.": "마드리갈 파마슈티컬스",
    "KODIAK SCIENCES INC.": "코디악 사이언스",
    "SIRIUS XM HOLDINGS INC.": "시리우스 XM",
    "DAVITA INC.": "다비타",
    "LENNAR CORP /NEW/": "레나",
    "INCYTE CORP": "인사이트",
    "APPLE INC": "애플",
    "AMERICAN EXPRESS CO": "아메리칸 익스프레스",
    "COCA COLA CO": "코카콜라",
    "BANK AMERICA CORP": "뱅크오브아메리카",
    "CHEVRON CORP NEW": "쉐브론",
    "CHEVRON CORP": "쉐브론",
    "OCCIDENTAL PETE CORP": "옥시덴탈 페트롤리움",
    "MOODYS CORP": "무디스",
    "CHUBB LIMITED": "처브",
    "KRAFT HEINZ CO": "크래프트 하인즈",
    "ALPHABET INC": "알파벳 (구글)",
    "MICROSOFT CORP": "마이크로소프트",
    "NVIDIA CORP": "엔비디아",
    "META PLATFORMS INC": "메타 플랫폼스",
    "TAIWAN SEMICONDUCTOR MFG LTD": "TSMC",
    "UBER TECHNOLOGIES INC": "우버",
    "CHIPOTLE MEXICAN GRILL INC": "치폴레",
    "BROOKFIELD CORP": "브룩필드",
    "VISA INC": "비자",
    "MASTERCARD INCORPORATED": "마스터카드",
    "ELI LILLY & CO": "일라이 릴리",
    "UNITEDHEALTH GROUP INC": "유나이티드헬스",
    "BROADCOM INC": "브로드컴",
    "NETFLIX INC": "넷플릭스",
    "TESLA INC": "테슬라",
}


_ISSUER_KO_BY_CUSIP = {
    "84615Q103": "스페이스X",
    "146869102": "카바나",
    "934423104": "워너브라더스 디스커버리",
    "G7997R103": "씨게이트 테크놀로지",
    "G9600F104": "버시전트",
    "023135106": "아마존",
    "42806J700": "허츠 글로벌",
    "595017104": "마이크로칩 테크놀로지",
    "037833100": "애플",
    "025816109": "아메리칸 익스프레스",
    "191216100": "코카콜라",
    "060505104": "뱅크오브아메리카",
    "166764100": "쉐브론",
    "674599105": "옥시덴탈 페트롤리움",
    "615369105": "무디스",
    "H1467J104": "처브",
    "500754106": "크래프트 하인즈",
    "02079K305": "알파벳 (구글, Class A)",
    "02079K107": "알파벳 (구글, Class C)",
    "594918104": "마이크로소프트",
    "67066G104": "엔비디아",
    "30303M102": "메타 플랫폼스",
    "874039100": "TSMC",
    "90353T100": "우버",
    "169656105": "치폴레",
    "11271J107": "브룩필드",
    "92826C839": "비자",
    "57636Q104": "마스터카드",
    "532457108": "일라이 릴리",
    "91324P102": "유나이티드헬스",
    "11135F101": "브로드컴",
    "64110L106": "넷플릭스",
    "88160R101": "테슬라",
    "458140100": "인텔",
}


def _display_issuer(name: str, inline: bool = False, cusip: Optional[str] = None) -> str:
    if cusip is not None:
        ko = _ISSUER_KO_BY_CUSIP.get(cusip.upper())
    else:
        ko = _ISSUER_KO_MAP.get((name or "").upper())
    if not ko:
        return _esc(name)
    if inline:
        return f"<strong>{_esc(ko)}</strong> <span class=\"krw-sub\">({_esc(name)})</span>"
    return f"<strong>{_esc(ko)}</strong><br><span class=\"krw-sub\">{_esc(name)}</span>"


def _extract_verified_persons(institutions_cfg: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """status가 verified인 기관의 관련 인물 보조 정보만 추출한다."""
    out: Dict[str, Dict[str, str]] = {}
    for inst in institutions_cfg.get("institutions", []):
        name = str(inst.get("name") or "").upper()
        pinfo = inst.get("person_info") or {}
        if (
            isinstance(pinfo, dict)
            and pinfo.get("status") == "verified"
            and str(pinfo.get("person_name") or "").strip()
            and str(pinfo.get("verified_at") or "").strip()
        ):
            out[name] = {
                "person_name": str(pinfo.get("person_name", "")).strip(),
                "relation": str(pinfo.get("relation", "")).strip(),
                "verified_at": str(pinfo.get("verified_at", "")).strip(),
                "source_url": str(pinfo.get("source_url", "")).strip(),
            }
    return out


def _display_inst(name: str, verified_persons: Optional[Dict[str, Dict[str, str]]] = None) -> str:
    upper = (name or "").upper()
    ko = _INST_KO_MAP.get(upper)
    base = f"{ko}<br><span class=\"krw-sub\">{_esc(name)}</span>" if ko else _esc(name)
    if verified_persons and upper in verified_persons:
        vp = verified_persons[upper]
        rel = f" · {_esc(vp['relation'])}" if vp.get("relation") else ""
        base += f"<br><span class=\"krw-sub\">관련 인물(공개 정보): {_esc(vp['person_name'])}{rel} (확인일: {_esc(vp['verified_at'])})</span>"
    return base


def _display_code_pill(codes: List[str]) -> str:
    if not codes:
        return '<span class="pill-code neutral">-</span>'
    first = codes[0]
    label, cls = _CODE_KO_MAP.get(first, (first, "neutral"))
    return f'<span class="pill-code {cls}">{_esc(label)}</span>'


def _format_krw(usd_amount: float, rate: float) -> str:
    krw = usd_amount * rate
    if krw >= 100_000_000:
        return f"약 {krw / 100_000_000:,.1f}억원"
    if krw >= 10_000:
        return f"약 {int(round(krw / 10_000)):,}만원"
    return f"약 {int(round(krw)):,}원"


def _render_form4_summary_table(
    alerts_data: List[Dict[str, Any]],
    include_sections: Tuple[str, ...] = ("listed_breaking", "non_market", "unlisted", "delayed"),
    usd_krw_rate: float = 1400.0,
) -> str:
    rows: List[str] = []
    for entry in alerts_data:
        sec = entry.get("section", "listed_breaking")
        if sec not in include_sections:
            continue
        alert = entry.get("alert", {})
        raw_ticker = (alert.get("issuer_ticker") or "").strip()
        ticker = "비상장" if (not raw_ticker or raw_ticker.upper() == "NONE" or alert.get("is_unlisted_no_ticker")) else raw_ticker
        issuer = alert.get("issuer_name") or "-"
        inst = alert.get("institution_name") or "-"
        codes = alert.get("transaction_codes") or []
        code_str = ", ".join(codes) if codes else "-"
        summaries = alert.get("code_summaries") or {}
        total_shares = sum(float(v.get("total_shares", 0) or 0) for v in summaries.values()) if isinstance(summaries, dict) else 0.0
        shares_str = f"{int(round(total_shares)):,}주" if total_shares else "-"
        prices = [float(v.get("weighted_avg_price")) for v in summaries.values() if isinstance(v, dict) and v.get("weighted_avg_price")]
        if prices:
            p_usd = prices[0]
            price_html = f"${p_usd:,.2f}<br><span class=\"krw-sub\">약 {int(round(p_usd * usd_krw_rate)):,}원</span>"
            if total_shares:
                amt_usd = p_usd * total_shares
                shares_str += f"<br><span class=\"krw-sub\">{_format_krw(amt_usd, usd_krw_rate)}</span>"
        else:
            price_html = "미기재"
        t_date = alert.get("trade_date") or "-"
        f_date = alert.get("filing_date") or "-"
        lag = alert.get("business_lag_days")
        lag_badge = f"{lag}영업일" if lag is not None else "-"
        if alert.get("is_delayed_filing"):
            lag_badge += " (지연)"
        lag_html = f"{_esc(t_date)} → {_esc(f_date)}<br><span class=\"lag-sub\">{_esc(lag_badge)}</span>"
        src_url = alert.get("source_url", "")
        link_html = f'<a href="{_esc(src_url)}" target="_blank" rel="noopener">원문</a>' if src_url else "-"
        is_market = any(c in ("P", "S") for c in codes)
        is_delayed = bool(alert.get("is_delayed_filing"))
        entity_kind = "investor" if inst.upper() in _PERSON_FOCUSED_INSTS else "firm"
        kind_badge = '<span class="pill-code" style="margin-right:4px;">패밀리·개인법인</span>' if entity_kind == "investor" else '<span class="pill-code neutral" style="margin-right:4px;">운용사·기관</span>'
        inst_ko = _INST_KO_MAP.get(inst.upper(), inst)
        issuer_ko = _ISSUER_KO_MAP.get(issuer.upper(), issuer)
        shares_only = shares_str.split("<br>")[0]
        krw_note = f"({_format_krw(prices[0] * total_shares, usd_krw_rate)})" if (prices and total_shares) else ""
        c0 = codes[0] if codes else ""
        if c0 == "P":
            brief_note = f"{inst_ko}가 {issuer_ko}({ticker}) 주식을 {shares_only}{krw_note} 규모로 시장에서 직접 사들였어요! (장내 매수 = 스톡옵션·증여가 아닌 실제 현금 매수). {t_date} 거래 → {f_date} 공시({lag_badge})."
        elif c0 == "S":
            brief_note = f"{inst_ko}가 {issuer_ko}({ticker}) 주식을 {shares_only}{krw_note} 규모로 시장에 팔았어요. (장내 매도 = 실제 시장 매각). {t_date} 거래 → {f_date} 공시({lag_badge})."
        else:
            c_label = _CODE_KO_MAP.get(c0, (c0, ""))[0]
            brief_note = f"{inst_ko}의 {issuer_ko}({ticker}) {shares_only} {c_label} 공시예요. 시장에서 직접 사고판 매매가 아니라 보상·증여·세금 등에 따른 지분 변동입니다. ({t_date} → {f_date})"
        if ticker == "비상장":
            brief_note += " (상장 주식이 아닌 비상장·사모 펀드 지분 변동입니다.)"
        if is_delayed:
            brief_note += " 다만 법정 기한(2영업일)을 넘긴 지연 공시라 최근 시점과 시차가 큽니다."
        rows.append(
            f"<tr class=\"clickable-row\" data-entity-kind=\"{entity_kind}\" data-market=\"{str(is_market).lower()}\" data-delayed=\"{str(is_delayed).lower()}\" onclick=\"showForm4Note(this)\" data-note=\"{_esc(brief_note)}\">"
            f"<td><strong>{_esc(ticker)}</strong><br><span class=\"krw-sub\">{_esc(_ISSUER_KO_MAP.get(issuer.upper(), issuer))}</span></td>"
            f"<td>{kind_badge}{_display_inst(inst)}</td>"
            f"<td>{_display_code_pill(codes)}</td>"
            f"<td class=\"num\">{shares_str}</td>"
            f"<td class=\"num\">{price_html}</td>"
            f"<td>{lag_html}</td>"
            f"<td>{link_html}</td>"
            f"</tr>"
        )
    if not rows:
        return '<p style="color:var(--muted);">표시할 공시 내역이 없습니다.</p>'
    return (
        '<div class="table-wrap"><table id="form4-summary-table">'
        '<thead><tr><th>종목</th><th>보고 기관</th><th>코드</th><th class="num">수량 (환산액)</th><th class="num">단가 (원화 참고)</th><th>거래일 → 공시일 (시차)</th><th>원문</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody>'
        '</table></div>'
    )


def _render_13f_bar_chart(topk_data: Dict[str, Any], limit: int = 8) -> str:
    """13F 상위 종목의 증가/감소 기관 수 분포를 선명한 HTML/CSS 막대 차트로 생성한다."""
    items = topk_data.get("top_items", [])[:limit]
    if not items:
        return '<p style="color:var(--muted);">차트에 표시할 데이터가 없습니다.</p>'
    max_val = max(
        max(
            len(it.get("institutions_new", [])) + len(it.get("institutions_increased", [])),
            len(it.get("institutions_decreased", [])),
            1,
        )
        for it in items
    )
    rows: List[str] = []
    for it in items:
        name = str(it.get("name_of_issuer", "-"))
        cusip_it = str(it.get("cusip", "")).upper()
        ko_name = _ISSUER_KO_BY_CUSIP.get(cusip_it)
        label_html = f"<strong>{_esc(ko_name)}</strong> <span class=\"krw-sub\">{_esc(name)}</span>" if ko_name else f"<strong>{_esc(name)}</strong>"
        inc_list = [_INST_KO_MAP.get(x.upper(), x) for x in (it.get("institutions_new", []) + it.get("institutions_increased", []))]
        dec_list = [_INST_KO_MAP.get(x.upper(), x) for x in it.get("institutions_decreased", [])]
        inc_n = len(inc_list)
        dec_n = len(dec_list)
        net = int(it.get("net_change_score", 0))
        inc_pct = round((inc_n / max_val) * 100, 1)
        dec_pct = round((dec_n / max_val) * 100, 1)
        net_cls = "score-pos" if net >= 0 else "score-neg"
        neg_bar = f'<div class="bar-fill-neg" style="width:{dec_pct}%"></div>' if dec_n else ""
        inc_preview = ", ".join(inc_list[:3]) + (f" 외 {len(inc_list) - 3}곳" if len(inc_list) > 3 else "")
        dec_preview = (", ".join(dec_list[:3]) + (f" 외 {len(dec_list) - 3}곳" if len(dec_list) > 3 else "")) if dec_n else "없음"
        detail_msg = (
            f"{ko_name or name}는 직전 분기 대비 지분을 늘린 큰손이 {inc_n}곳({inc_preview}), "
            f"줄인 곳은 {dec_n}곳({dec_preview})이라 순변화가 {net:+d}이에요. "
            f"(분기 마감 기준 공시라 최대 45일 시차가 있는 후행 데이터입니다.)"
        )
        rows.append(
            f'<div class="bar-row" onclick="show13fNote(this)" data-note="{_esc(detail_msg)}">'
            f'<div class="bar-label" title="{_esc(name)}">{label_html}</div>'
            f'<div class="bar-track" aria-label="{_esc(name)} 증가 {inc_n}곳 감소 {dec_n}곳">'
            f'<div class="bar-fill-pos" style="width:{inc_pct}%"></div>'
            f'{neg_bar}'
            f'</div>'
            f'<div class="bar-stat {net_cls}">{net:+d} <span class="krw-sub">(+{inc_n}/-{dec_n})</span></div>'
            f'</div>'
        )
    return f'<div class="bar-chart-list">{"".join(rows)}</div>'


def _render_13f_svg_chart(topk_data: Dict[str, Any], limit: int = 8) -> str:
    """13F 상위 종목의 증가/감소 기관 수 분포를 순수 인라인 SVG 가로 막대 차트로 생성한다."""
    items = topk_data.get("top_items", [])[:limit]
    if not items:
        return '<p style="color:var(--muted);">차트에 표시할 13F 데이터가 없습니다.</p>'

    row_h = 34
    pad_top = 10
    label_w = 215
    bar_max_w = 250
    right_pad = 64
    svg_w = label_w + bar_max_w + right_pad
    svg_h = pad_top + len(items) * row_h + 10

    max_val = max(
        max(
            len(it.get("institutions_new", [])) + len(it.get("institutions_increased", [])),
            len(it.get("institutions_decreased", [])),
            1,
        )
        for it in items
    )

    bars_svg: List[str] = []
    for idx, it in enumerate(items):
        y = pad_top + idx * row_h
        name = str(it.get("name_of_issuer", "-"))
        short_name = (name[:24] + "...") if len(name) > 25 else name
        inc_n = len(it.get("institutions_new", [])) + len(it.get("institutions_increased", []))
        dec_n = len(it.get("institutions_decreased", []))
        net = int(it.get("net_change_score", 0))

        inc_w = round((inc_n / max_val) * (bar_max_w * 0.78), 1) if inc_n else 0
        dec_w = round((dec_n / max_val) * (bar_max_w * 0.78), 1) if dec_n else 0

        bars_svg.append(
            f'<text x="0" y="{y + 16}" font-size="12" font-weight="600" fill="var(--text)">{_esc(short_name)}</text>'
            f'<rect x="{label_w}" y="{y + 4}" width="{inc_w}" height="10" rx="2" fill="var(--accent)" />'
            f'<rect x="{label_w}" y="{y + 17}" width="{dec_w}" height="8" rx="2" fill="var(--neg)" />'
            f'<text x="{label_w + max(inc_w, dec_w) + 8}" y="{y + 16}" font-size="11.5" font-weight="700" '
            f'fill="{"var(--accent)" if net >= 0 else "var(--neg)"}">{net:+d} (+{inc_n}/-{dec_n})</text>'
        )

    return (
        f'<svg class="chart-svg" viewBox="0 0 {svg_w} {svg_h}" role="img" '
        f'aria-label="13F 상위 {len(items)}개 종목 증가 및 감소 기관 수 차트">'
        f'{"".join(bars_svg)}'
        f'</svg>'
    )


def _render_13f_summary_table(topk_data: Dict[str, Any], denominator: int, limit: Optional[int] = None) -> str:
    items = topk_data.get("top_items", [])
    if limit is not None:
        items = items[:limit]
    if not items:
        return '<p style="color:var(--muted);">표시할 13F 집계 종목이 없습니다.</p>'
    rows: List[str] = []
    for idx, it in enumerate(items, 1):
        name = it.get("name_of_issuer", "-")
        cusip = it.get("cusip", "-")
        inc_n = len(it.get("institutions_new", [])) + len(it.get("institutions_increased", []))
        dec_n = len(it.get("institutions_decreased", []))
        net = int(it.get("net_change_score", 0))
        net_cls = "score-pos" if net > 0 else ("score-neg" if net < 0 else "")
        holders = it.get("current_holders_count") or f"{denominator}곳 기준"
        rank_disp = it.get("rank_label") or f"{idx}위"
        rows.append(
            f"<tr>"
            f"<td>{_esc(rank_disp)}</td>"
            f"<td>{_display_issuer(name, cusip=cusip)}</td>"
            f"<td><code>{_esc(cusip)}</code></td>"
            f"<td class=\"num\">+{inc_n}</td>"
            f"<td class=\"num\">-{dec_n}</td>"
            f"<td class=\"num {net_cls}\">{net:+d}</td>"
            f"<td class=\"num\">{_esc(holders)}</td>"
            f"</tr>"
        )
    return (
        '<div class="table-wrap"><table>'
        '<thead><tr><th class="num">#</th><th>발행사</th><th>CUSIP</th><th class="num">신규·증가</th><th class="num">감소</th><th class="num">순변화</th><th class="num">보유 현황</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody>'
        '</table></div>'
    )


def _render_form4_card(entry: Dict[str, Any], usd_krw_rate: float = 1400.0) -> str:
    alert = entry.get("alert", {})
    card = entry.get("card", {})
    acc = alert.get("source_accession") or alert.get("accession_number") or "미기록"
    collected_at = alert.get("collected_at") or "미기록"
    is_fixture = bool(alert.get("is_fixture", False))
    if is_fixture:
        raise FixtureLeakError(f"Fixture alert blocked during static site build: {acc}")
    source_url = alert.get("source_url", "")

    raw_ticker = (alert.get("issuer_ticker") or "").strip()
    ticker = "비상장" if (not raw_ticker or raw_ticker.upper() == "NONE" or alert.get("is_unlisted_no_ticker")) else raw_ticker
    issuer = alert.get("issuer_name") or "-"
    inst = alert.get("institution_name") or "-"
    t_date = alert.get("trade_date") or "-"
    f_date = alert.get("filing_date") or "-"
    acc_dt = alert.get("acceptance_datetime") or "-"
    lag = alert.get("business_lag_days")
    lag_txt = f"{t_date} → {f_date} ({lag}영업일" if lag is not None else f"{t_date} → {f_date} ("
    if lag is not None:
        lag_txt += ", 지연)" if alert.get("is_delayed_filing") else ", 기한 내)"
    else:
        lag_txt = f"{t_date} → {f_date}"

    t1_rows = alert.get("table1_transactions") or []
    t1_html = ""
    if t1_rows:
        tr_list = []
        for row in t1_rows:
            r_date = row.get("transaction_date") or "-"
            r_code = row.get("transaction_code") or "-"
            r_act = row.get("action_type") or ""
            r_shares = row.get("shares")
            r_shares_s = f"{int(round(float(r_shares))):,}주" if r_shares is not None else "-"
            r_price = row.get("price_per_share")
            if r_price is not None and float(r_price) > 0:
                p_f = float(r_price)
                r_price_s = f"${p_f:,.2f}<br><span class=\"krw-sub\">약 {int(round(p_f * usd_krw_rate)):,}원</span>"
            else:
                r_price_s = "미기재"
            r_after = row.get("shares_after_transaction")
            r_after_s = f"{int(round(float(r_after))):,}주" if r_after is not None else "-"
            r_di = row.get("direct_or_indirect") or "-"
            tr_list.append(
                f"<tr>"
                f"<td>{_esc(r_date)}</td>"
                f"<td><span class=\"pill-code\">{_esc(r_code)} ({_esc(r_act)})</span></td>"
                f"<td class=\"num\">{_esc(r_shares_s)}</td>"
                f"<td class=\"num\">{r_price_s}</td>"
                f"<td class=\"num\">{_esc(r_after_s)} ({_esc(r_di)})</td>"
                f"</tr>"
            )
        t1_html = (
            '<div class="table-wrap" style="margin-top:8px;"><table>'
            '<thead><tr><th>거래일</th><th>코드</th><th class="num">수량</th><th class="num">단가 (원화 참고)</th><th class="num">거래 후 보유</th></tr></thead>'
            f'<tbody>{"".join(tr_list)}</tbody></table></div>'
        )

    fact_html = _format_multiline_text(card.get("fact_block", ""))
    fn_block_raw = card.get("footnote_block", "")
    # Preserve <details> HTML in footnote_block if present, escaping everything outside <details>
    if "<details>" in fn_block_raw:
        before, rest = fn_block_raw.split("<details>", 1)
        fn_html = _format_multiline_text(before) + "<details>" + rest
    else:
        fn_html = _format_multiline_text(fn_block_raw)

    scope_html = _format_multiline_text(card.get("fixed_scope_and_code_block", ""))
    hana_raw = str(card.get("rule_block_hana") or "").strip()
    sera_raw = str(card.get("caution_block_sera") or "").strip()
    dialogue_raw = str(card.get("dialogue_lua_yuna") or "").strip()

    crew_lines_html = ""
    if hana_raw:
        crew_lines_html += _crew_line_html("hana", "하나", _format_multiline_text(hana_raw))
    if sera_raw:
        crew_lines_html += _crew_line_html("sera", "세라", _format_multiline_text(sera_raw))
    if dialogue_raw:
        if "\n" in dialogue_raw and ("루아" in dialogue_raw or "유나" in dialogue_raw):
            for line in dialogue_raw.splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                av_key, av_alt = ("lua", "루아") if line_s.startswith("**루아") or line_s.startswith("루아") else ("yuna", "유나")
                crew_lines_html += _crew_line_html(av_key, av_alt, _format_multiline_text(line_s))
        else:
            crew_lines_html += _crew_line_html("yuna", "유나", _format_multiline_text(dialogue_raw))

    origin = str(entry.get("dialogue_origin") or card.get("origin") or "code_template")
    if origin == "llm_generated":
        gen_date = str(entry.get("llm_generated_at") or card.get("llm_generated_at") or (collected_at[:10] if collected_at != "미기록" else "-"))
        badge_cls = "origin-badge-ai"
        badge_txt = f"[AI 생성 대사 · 자동 검증 통과 · 생성일 {gen_date}]"
    else:
        origin = "code_template"
        badge_cls = "origin-badge-code"
        badge_txt = "[고정 문구 · 코드 생성 · 자동 검증]"

    crew_block_html = (
        f'\n  <div class="crew-block" data-origin="{_esc(origin)}">\n'
        f'    <div class="{badge_cls}">{_esc(badge_txt)}</div>\n'
        f'    {crew_lines_html}\n'
        f'  </div>'
        if crew_lines_html
        else ""
    )

    # Notice: Source Block follows Fact Block immediately, NO ad slot in between.
    return f"""<article class="card" data-accession="{_esc(acc)}" data-is-fixture="{str(is_fixture).lower()}">
  <h3>{_esc(card.get("header_block", ""))}</h3>
  <div class="fact-block" data-origin="code-extracted">
    <div class="origin-badge-code">[코드 자동 추출 · 원문 대조 영역]</div>
    <div class="fact-kv-grid">
      <div class="fact-kv-item"><strong>보고 기관</strong>{_esc(inst)}</div>
      <div class="fact-kv-item"><strong>대상 발행사</strong>{_esc(issuer)} ({_esc(ticker)})</div>
      <div class="fact-kv-item"><strong>거래일 → 공시일 (시차)</strong>{_esc(lag_txt)}</div>
      <div class="fact-kv-item"><strong>SEC 접수 시각</strong>{_esc(acc_dt)}</div>
    </div>
    {t1_html}
    <details class="raw-fact-details">
      <summary>원문 추출 상세 내역 보기</summary>
      <div style="margin-top:8px;">{fact_html}</div>
    </details>
  </div>
  <div class="source-block">
    <strong>출처·검증 정보:</strong> 접수번호 <code>{_esc(acc)}</code> | 수집 시각: {_esc(collected_at)} | is_fixture: <code>{str(is_fixture).lower()}</code>
    {f' | <a href="{_esc(source_url)}" target="_blank" rel="noopener">SEC EDGAR 원문 보기</a>' if source_url else ''}
  </div>
  <div class="footnote-block">
    {fn_html}
  </div>
  <div class="scope-block">
    {scope_html}
  </div>{crew_block_html}
</article>"""


def _render_13f_stock_card(item: Dict[str, Any], denominator: int) -> str:
    cusip = item.get("cusip", "")
    name = item.get("name_of_issuer", "")
    title_cls = (item.get("title_of_class") or "").strip()
    net_score = item.get("net_change_score", 0)
    holders = item.get("current_holders_count", "")
    flow = item.get("net_flow_description", "")
    accessions = item.get("source_accessions", [])
    acc_str = ", ".join(accessions[:5]) + (f" 외 {len(accessions)-5}건" if len(accessions) > 5 else "")
    new_list = ", ".join(item.get("institutions_new", [])) or "없음"
    inc_list = ", ".join(item.get("institutions_increased", [])) or "없음"
    dec_list = ", ".join(item.get("institutions_decreased", [])) or "없음"
    not_in = ", ".join(item.get("institutions_not_in_report", [])) or "없음"
    soft_sim = item.get("soft_similar_prev_cusip")
    soft_line = f"<p><strong>유사 이전 CUSIP 참고:</strong> {_esc(soft_sim.get('note', ''))}</p>" if isinstance(soft_sim, dict) and soft_sim.get("note") else ""
    if item.get("in_sec_13f_list") is False:
        sec_list_line = "<p><strong>SEC 13(f) 공식 목록:</strong> SEC 13(f) 목록에서 확인되지 않음</p>"
    elif item.get("is_new_to_sec_list"):
        sec_list_line = "<p><strong>SEC 13(f) 공식 목록:</strong> 이번 분기 목록에 새로 추가됨 (NEW_TO_LIST)</p>"
    else:
        sec_list_line = ""
    title_cls_badge = f" · <code>{_esc(title_cls)}</code>" if title_cls else ""

    return f"""<article class="card" data-cusip="{_esc(cusip)}" data-is-fixture="false">
  <h3>{_esc(name)}{title_cls_badge} · <code>{_esc(cusip)}</code></h3>
  <div class="fact-block">
    <p><strong>증가 기관 수에서 감소 기관 수를 뺀 값:</strong> {net_score:+d} | <strong>보유 기관:</strong> {_esc(holders)} (비교 풀 {denominator}곳)</p>
    <p><strong>세부 변동:</strong> {_esc(flow)}</p>
    <p><strong>신규:</strong> {_esc(new_list)}</p>
    <p><strong>증가:</strong> {_esc(inc_list)}</p>
    <p><strong>감소:</strong> {_esc(dec_list)}</p>
    <p><strong>이번 보고서 미포함:</strong> {_esc(not_in)}</p>
    {soft_line}
    {sec_list_line}
  </div>
  <div class="source-block">
    <strong>출처·검증 정보:</strong> 접수번호 <code>{_esc(acc_str)}</code> | is_fixture: <code>false</code> |
    <a href="https://www.sec.gov/edgar/searchedgar/companysearch" target="_blank" rel="noopener">SEC EDGAR 13F-HR 조회</a>
  </div>
</article>"""


def find_latest_13f_period(f_dir: Path) -> Optional[str]:
    """facts 디렉토리에서 가장 최신 top_k_summary_YYYY-MM-DD.json의 기준일을 반환한다."""
    dates = _find_all_13f_periods(f_dir)
    return max(dates) if dates else None


def _find_all_13f_periods(f_dir: Path) -> List[str]:
    """facts 디렉토리에서 존재하는 모든 top_k_summary_YYYY-MM-DD.json 기준일을 오름차순 반환한다."""
    if not f_dir.exists():
        return []
    dates: List[str] = []
    for p in f_dir.glob("top_k_summary_????-??-??.json"):
        m = re.match(r"top_k_summary_(\d{4}-\d{2}-\d{2})\.json$", p.name)
        if m:
            dates.append(m.group(1))
    return sorted(set(dates))


def _quarter_slug(period_date: str) -> str:
    """YYYY-MM-DD 날짜를 2026Q3 형식의 슬러그로 변환한다."""
    m = re.match(r"(\d{4})-(\d{2})-\d{2}", str(period_date))
    if not m:
        return str(period_date).replace(" ", "_")
    year, month = int(m.group(1)), int(m.group(2))
    q = (month - 1) // 3 + 1
    return f"{year}Q{q}"


def _format_period_label(period_date: str, fallback: str = "") -> str:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", period_date or "")
    if not m:
        return fallback
    yr, mo = int(m.group(1)), int(m.group(2))
    q = (mo - 1) // 3 + 1
    return f"{yr}Q{q} ({period_date} 기준)"


def _load_institution_portfolios(
    f_dir: Path,
    institutions_cfg: Dict[str, Any],
    period: Optional[str] = None,
) -> Dict[str, Any]:
    """개별 기관/투자자 13F 공시 JSON을 읽어 주식창 포트폴리오 뷰용 데이터를 구성한다."""
    if not f_dir.exists():
        return {}
    target_period = period or find_latest_13f_period(f_dir) or "2026-06-30"
    meta_by_name = {
        str(i.get("name", "")).upper(): i
        for i in institutions_cfg.get("institutions", [])
    }
    raw_portfolios: Dict[str, Any] = {}
    for jp in sorted(f_dir.glob(f"*_{target_period}.json")):
        if jp.name.startswith("pool_aggregate_") or jp.name.startswith("top_k_summary_"):
            continue
        data = _load_json(jp)
        if not isinstance(data, dict) or not data.get("institution"):
            continue
        inst_name = str(data["institution"])
        upper_name = inst_name.upper()
        meta = meta_by_name.get(upper_name, {})
        items = data.get("items") or []
        holding_count = sum(1 for it in items if float(it.get("curr_shares") or 0) > 0)
        new_count = sum(1 for it in items if it.get("change_type") == "NEW")
        inc_count = sum(1 for it in items if it.get("change_type") == "INCREASED")
        dec_count = sum(1 for it in items if it.get("change_type") in ("DECREASED", "NOT_IN_LATEST_REPORT"))
        sorted_items = sorted(
            items,
            key=lambda x: max(float(x.get("curr_weight") or 0), float(x.get("prev_weight") or 0)),
            reverse=True,
        )[:40]
        compact_items = [
            {
                "name": str(it.get("name_of_issuer") or "-"),
                "ko": _ISSUER_KO_BY_CUSIP.get(str(it.get("cusip") or "").upper(), ""),
                "type": str(it.get("change_type") or "MAINTAINED"),
                "curr_shares": round(float(it.get("curr_shares") or 0)),
                "shares_diff": round(float(it.get("shares_diff") or 0)),
                "shares_pct": round(float(it.get("shares_change_pct") or 0), 1),
                "curr_weight": round(float(it.get("curr_weight") or 0) * 100, 2),
                "weight_diff": round(float(it.get("weight_diff") or 0) * 100, 2),
            }
            for it in sorted_items
        ]
        raw_portfolios[inst_name] = {
            "name": inst_name,
            "ko_name": _INST_KO_MAP.get(upper_name, inst_name),
            "kind": "investor" if upper_name in _PERSON_FOCUSED_INSTS else "firm",
            "desc": str(meta.get("type_description") or ""),
            "prev_period": str(data.get("prev_period_of_report") or "-"),
            "curr_period": str(data.get("curr_period_of_report") or "-"),
            "curr_filing_date": str(data.get("curr_filing_date") or "-"),
            "lag_days": data.get("filing_lag_days"),
            "holding_count": holding_count,
            "new_count": new_count,
            "inc_count": inc_count,
            "dec_count": dec_count,
            "items": compact_items,
        }
    priority = [
        "BERKSHIRE HATHAWAY INC",
        "DUQUESNE FAMILY OFFICE LLC",
        "BRIDGEWATER ASSOCIATES, LP",
        "PERSHING SQUARE CAPITAL MANAGEMENT, L.P.",
        "SOROS FUND MANAGEMENT LLC",
        "APPALOOSA LP",
        "THIRD POINT LLC",
        "GREENLIGHT CAPITAL INC",
        "CITADEL ADVISORS LLC",
        "RENAISSANCE TECHNOLOGIES LLC",
    ]
    ordered: Dict[str, Any] = {}
    for p in priority:
        if p in raw_portfolios:
            ordered[p] = raw_portfolios[p]
    for k in sorted(raw_portfolios.keys()):
        if k not in ordered:
            ordered[k] = raw_portfolios[k]
    return ordered


def build_static_site(
    output_dir: Optional[Path] = None,
    fast_alerts_path: Optional[Path] = None,
    facts_dir: Optional[Path] = None,
    last_updated: Optional[str] = None,
    rollback_banner: Optional[str] = None,
    stale_banner: Optional[str] = None,
    site_config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg = _load_yaml(Path(site_config_path) if site_config_path else SITE_CONFIG_PATH)
    institutions_cfg = _load_yaml(INSTITUTIONS_PATH)
    characters_cfg = _load_yaml(CHARACTERS_PATH)
    form4_codes_cfg = _load_yaml(FORM4_CODES_PATH)
    forbidden_cfg = _load_yaml(FORBIDDEN_PATTERNS_PATH)

    out_dir = Path(output_dir) if output_dir else (PROJECT_ROOT / cfg.get("site", {}).get("output_dir", "site"))
    out_dir.mkdir(parents=True, exist_ok=True)

    # Copy character portrait assets if present
    src_char_assets = PROJECT_ROOT / "assets" / "characters"
    if src_char_assets.exists():
        dst_char_assets = out_dir / "assets" / "characters"
        dst_char_assets.mkdir(parents=True, exist_ok=True)
        for img_path in src_char_assets.glob("*"):
            if img_path.is_file():
                shutil.copy2(img_path, dst_char_assets / img_path.name)

    f_alerts_path = Path(fast_alerts_path) if fast_alerts_path else (PROJECT_ROOT / "data" / "processed" / "fast_alerts" / "latest_fast_alerts.json")
    f_dir = Path(facts_dir) if facts_dir else (PROJECT_ROOT / "data" / "processed" / "facts")

    alerts_data: List[Dict[str, Any]] = _load_json(f_alerts_path) or []
    latest_period = find_latest_13f_period(f_dir) or "2026-06-30"
    topk_all = _load_json(f_dir / f"top_k_summary_{latest_period}.json") or {}
    topk_exq = _load_json(f_dir / f"top_k_summary_excluding_quant_{latest_period}.json") or {}
    portfolios_map = _load_institution_portfolios(f_dir, institutions_cfg, period=latest_period)
    verified_persons = _extract_verified_persons(institutions_cfg)

    # Unexplained discrepancy gate: fail build if present
    unexplained = topk_all.get("unexplained_discrepancies") or []
    if unexplained:
        raise ValueError(f"Unexplained 13F discrepancies detected: {unexplained}")

    # Derive header period & 6-part submission counts from data when available
    total_inst_cnt = len(institutions_cfg.get("institutions", [])) or int(cfg.get("header", {}).get("total_institutions", 21))
    comparable_cnt = int(topk_all.get("comparable_managers_denominator") or cfg.get("header", {}).get("submitted_count", 19))
    nt_only_list = topk_all.get("nt_only_managers") or []
    data_err_list = topk_all.get("data_error_managers") or []
    unsub_list = topk_all.get("unsubmitted_managers")
    nt_only_cnt = int(topk_all.get("nt_only_count") if topk_all.get("nt_only_count") is not None else len(nt_only_list))
    data_err_cnt = int(topk_all.get("data_error_count") if topk_all.get("data_error_count") is not None else len(data_err_list))
    if isinstance(unsub_list, list):
        unsub_cnt = int(topk_all.get("unsubmitted_count") if topk_all.get("unsubmitted_count") is not None else len(unsub_list))
    else:
        unsub_cnt = max(0, total_inst_cnt - comparable_cnt - nt_only_cnt - data_err_cnt)
    if topk_all.get("submitted_hr_count") is not None:
        submitted_cnt = int(topk_all["submitted_hr_count"])
    else:
        submitted_cnt = max(0, total_inst_cnt - nt_only_cnt - data_err_cnt - unsub_cnt)
    derived_period_str = _format_period_label(
        str(topk_all.get("as_of_date") or topk_all.get("period_of_report") or latest_period),
        fallback=str(cfg.get("header", {}).get("report_period", "")),
    )
    cfg = dict(cfg)
    cfg["header"] = {
        **(cfg.get("header") or {}),
        "report_period": derived_period_str,
        "submitted_count": submitted_cnt,
        "nt_only_count": nt_only_cnt,
        "data_error_count": data_err_cnt,
        "unsubmitted_count": unsub_cnt,
        "comparable_count": comparable_cnt,
        "total_institutions": total_inst_cnt,
    }
    # 뉴스룸 기능은 범위 동결 및 저작권/인과 암시 점검 전까지 기본 비활성화(off)
    enable_newsroom = bool(cfg.get("site", {}).get("enable_newsroom", False))
    news_items: List[Dict[str, Any]] = (
        fetch_institution_news(PROJECT_ROOT / "data" / "processed" / "news_cache.json", forbidden_cfg)
        if enable_newsroom
        else []
    )

    updated_str = last_updated or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    latest_13f_kst = str(topk_all.get("collected_at_kst") or "수집 시각 미기록")
    site_title = cfg.get("site", {}).get("title", "SEC 공시 브리핑")
    is_staging = bool(cfg.get("site", {}).get("is_staging", True))
    allow_indexing = bool(cfg.get("site", {}).get("allow_indexing", False))
    fallback_rate = float(cfg.get("site", {}).get("usd_krw_rate", 1400))
    if cfg.get("site", {}).get("auto_fetch_fx", True):
        usd_krw_rate, fx_source, fx_date = fetch_live_usd_krw_rate(fallback_rate)
    else:
        usd_krw_rate, fx_source, fx_date = fallback_rate, "고정 참고 환율 (실시간 아님)", "-"
    fx_note = f"거래액(달러)을 {fx_date} 환율로 환산한 참고값(거래 당시 환율 아님)" if fx_date != "-" else "거래액(달러)을 기준 환율로 환산한 참고값(거래 당시 환율 아님)"
    fx_disclaimer = (
        f"환율 출처: {fx_source} ({fx_date}) · {fx_note}"
        if fx_date != "-"
        else f"{fx_source} · {fx_note}"
    )
    if fx_source == "open.er-api.com":
        fx_attr_html = f'<a href="https://www.exchangerate-api.com" target="_blank" rel="noopener">Rates By Exchange Rate API</a> ({_esc(fx_date)}) · {_esc(fx_note)}'
    elif fx_source == "api.frankfurter.app":
        fx_attr_html = f'<a href="https://www.frankfurter.app" target="_blank" rel="noopener">Frankfurter (ECB)</a> ({_esc(fx_date)}) · {_esc(fx_note)}'
    else:
        fx_attr_html = _esc(fx_disclaimer)

    # 1. index.html
    section_counts = {"listed_breaking": 0, "non_market": 0, "unlisted": 0, "delayed": 0, "issuer_insider": 0}
    for e in alerts_data:
        sec = e.get("section", "listed_breaking")
        section_counts[sec] = section_counts.get(sec, 0) + 1

    home_body = _render_common_header(cfg, "index.html", updated_str, rollback_banner, stale_banner, collected_13f_kst=latest_13f_kst)
    hdr_cfg = cfg.get("header", {})
    top_items_all = topk_all.get("top_items", [])
    top1_name = top_items_all[0].get("name_of_issuer", "-") if top_items_all else "-"
    top1_net = int(top_items_all[0].get("net_change_score", 0)) if top_items_all else 0
    total_form4_public = (
        section_counts["listed_breaking"]
        + section_counts["non_market"]
        + section_counts["unlisted"]
        + section_counts["delayed"]
    )
    crew_payload = {
        "yuna": {
            "name": "유나",
            "role": "메인 진행자",
            "img": "assets/characters/yuna.jpg",
            "poses": ["assets/characters/yuna.jpg", "assets/characters/yuna_lookback.jpg", "assets/characters/yuna_explain.jpg"],
            "quote": f"안녕하세요! 버크셔 해서웨이 등 추적 대상 21개 법인이 최근 공시한 {total_form4_public}건의 매매와 분기 지분 변화를 한눈에 정리했어요.",
        },
        "sera": {
            "name": "세라",
            "role": "팩트체커",
            "img": "assets/characters/sera.jpg",
            "poses": ["assets/characters/sera.jpg", "assets/characters/sera_check.jpg", "assets/characters/sera_smile.jpg"],
            "quote": f"분기 보유 현황({hdr_cfg.get('report_period', '')})은 마감 후 최대 45일 시차가 있고, 지연 공시({section_counts['delayed']}건)는 따로 표시해 두었으니 날짜를 꼭 확인하세요.",
        },
        "lua": {
            "name": "루아",
            "role": "호기심 막내",
            "img": "assets/characters/lua.jpg",
            "poses": ["assets/characters/lua.jpg", "assets/characters/lua_curious.jpg", "assets/characters/lua_lookback.jpg"],
            "quote": f"달러 가격만 보면 낯설어서 1달러={usd_krw_rate:,.2f}원({fx_disclaimer}) 기준 원화 참고치도 같이 넣었어요! 아래 막대 숫자는 늘린 법인 수에서 줄인 법인 수를 뺀 차이예요.",
        },
        "hana": {
            "name": "하나",
            "role": "규정 안내자",
            "img": "assets/characters/hana.jpg",
            "poses": ["assets/characters/hana.jpg", "assets/characters/hana_guide.jpg", "assets/characters/hana_smile.jpg"],
            "quote": f"실제 장내에서 사고판 매매({section_counts['listed_breaking']}건)와 증여·보상 같은 비시장 거래({section_counts['non_market']}건), 비상장({section_counts['unlisted']}건)을 구분해서 보여드립니다.",
        },
    }
    crew_payload_json = json.dumps(crew_payload, ensure_ascii=False)
    top1_cusip = str((topk_all.get("top_items") or [{}])[0].get("cusip", "")).upper()
    top1_ko = _ISSUER_KO_BY_CUSIP.get(top1_cusip, top1_name)
    home_body += f"""
<section class="kpi-strip" aria-label="핵심 요약">
  <div class="kpi-card">
    <div class="kpi-label">참고 환율 (USD/KRW)</div>
    <div class="kpi-value">1$ = {usd_krw_rate:,.2f}원</div>
    <div class="kpi-sub">{fx_attr_html}</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">최근 추적 법인 공시</div>
    <div class="kpi-value">{total_form4_public}건</div>
    <div class="kpi-sub">장내 매매 {section_counts['listed_breaking']}건</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">분기 최다 순증가</div>
    <div class="kpi-value">{_esc(top1_ko)} (+{top1_net})</div>
    <div class="kpi-sub">{_esc(hdr_cfg.get('report_period', ''))} 기준</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">추적 공시 법인</div>
    <div class="kpi-value">총 21곳</div>
    <div class="kpi-sub">패밀리오피스·1인 운용사 15 · 기관 6</div>
  </div>
</section>

<section class="crew-cover-grid" aria-label="월가당 크루 표지 카드">
  <button type="button" class="crew-cover-card active" data-crew="yuna" onclick="selectCrew('yuna', true)">
    <img id="cover-img-yuna" src="assets/characters/yuna.jpg" alt="유나 표지 일러스트" width="338" height="682">
    <span class="crew-cover-badge">MAIN</span>
    <div class="crew-cover-overlay">
      <div><span class="crew-cover-name">유나</span><span class="crew-cover-role">메인 진행</span></div>
      <div class="crew-cover-cap">최근 큰손 매매 {total_form4_public}건 핵심 브리핑</div>
    </div>
  </button>
  <button type="button" class="crew-cover-card" data-crew="sera" onclick="selectCrew('sera', true)">
    <img id="cover-img-sera" src="assets/characters/sera.jpg" alt="세라 표지 일러스트" width="336" height="682">
    <span class="crew-cover-badge">FACT</span>
    <div class="crew-cover-overlay">
      <div><span class="crew-cover-name">세라</span><span class="crew-cover-role">팩트체커</span></div>
      <div class="crew-cover-cap">공시 시차·지연 제출 날짜 검증</div>
    </div>
  </button>
  <button type="button" class="crew-cover-card" data-crew="lua" onclick="selectCrew('lua', true)">
    <img id="cover-img-lua" src="assets/characters/lua.jpg" alt="루아 표지 일러스트" width="339" height="682">
    <span class="crew-cover-badge">GUIDE</span>
    <div class="crew-cover-overlay">
      <div><span class="crew-cover-name">루아</span><span class="crew-cover-role">쉬운 해설</span></div>
      <div class="crew-cover-cap">원화 환산·초보자 용어 메모</div>
    </div>
  </button>
  <button type="button" class="crew-cover-card" data-crew="hana" onclick="selectCrew('hana', true)">
    <img id="cover-img-hana" src="assets/characters/hana.jpg" alt="하나 표지 일러스트" width="337" height="682">
    <span class="crew-cover-badge">RULES</span>
    <div class="crew-cover-overlay">
      <div><span class="crew-cover-name">하나</span><span class="crew-cover-role">규정 안내</span></div>
      <div class="crew-cover-cap">장내 매매·비시장·제외 기준</div>
    </div>
  </button>
</section>

<section class="hero-card">
  <div>
    <img class="crew-banner-img" src="assets/characters/crew_banner.jpg" alt="월가당 브리핑 크루 유나, 세라, 루아, 하나" width="640" height="360">
  </div>
  <div>
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
      <h2 style="margin:0;font-size:1.15rem;">월가당 오늘의 브리핑</h2>
      <a href="characters.html" style="font-size:0.84rem;font-weight:600;">크루 소개</a>
    </div>
    <div class="crew-tabs" role="tablist" aria-label="브리핑 크루 선택">
      <button type="button" class="crew-tab active" data-crew="yuna" onclick="selectCrew('yuna')">유나</button>
      <button type="button" class="crew-tab" data-crew="sera" onclick="selectCrew('sera')">세라</button>
      <button type="button" class="crew-tab" data-crew="lua" onclick="selectCrew('lua')">루아</button>
      <button type="button" class="crew-tab" data-crew="hana" onclick="selectCrew('hana')">하나</button>
    </div>
    <div class="crew-active-box" aria-live="polite">
      <img id="crew-active-img" class="crew-active-img" src="assets/characters/yuna.jpg" alt="유나" width="116" height="116">
      <div>
        <div><span id="crew-active-name" class="crew-hero-name">유나</span><span id="crew-active-role" class="crew-hero-role">메인 진행자</span></div>
        <p id="crew-active-quote" class="crew-hero-quote">{_esc(crew_payload['yuna']['quote'])}</p>
      </div>
    </div>
    <div class="quick-qs">
      <button type="button" class="quick-q-btn" onclick="selectCrew('hana'); filterForm4('market');">장내 매매만 보기</button>
      <button type="button" class="quick-q-btn" onclick="selectCrew('sera'); filterForm4('delayed');">지연 공시만 보기</button>
      <button type="button" class="quick-q-btn" onclick="selectCrew('lua');">원화 환산 안내</button>
      <button type="button" class="quick-q-btn" onclick="selectCrew('yuna'); filterForm4('all');">전체 보기</button>
    </div>
  </div>
</section>
<script>
var CREW_DATA = {crew_payload_json};
var CREW_POSE_IDX = {{yuna: 0, sera: 0, lua: 0, hana: 0}};
var CURRENT_F4_MODE = 'all';
function selectCrew(k, cyclePose) {{
  var d = CREW_DATA[k]; if (!d) return;
  if (cyclePose && d.poses && d.poses.length > 1) {{
    CREW_POSE_IDX[k] = (CREW_POSE_IDX[k] + 1) % d.poses.length;
  }}
  var imgSrc = (d.poses && d.poses[CREW_POSE_IDX[k]]) || d.img;
  document.getElementById('crew-active-img').src = imgSrc;
  document.getElementById('crew-active-img').alt = d.name;
  var coverImg = document.getElementById('cover-img-' + k);
  if (coverImg) coverImg.src = imgSrc;
  document.getElementById('crew-active-name').textContent = d.name;
  document.getElementById('crew-active-role').textContent = d.role;
  document.getElementById('crew-active-quote').textContent = d.quote;
  document.querySelectorAll('.crew-tab, .crew-cover-card').forEach(function(b) {{
    b.classList.toggle('active', b.getAttribute('data-crew') === k);
  }});
}}
function applyForm4Filters() {{
  var qEl = document.getElementById('f4-search-input');
  var q = (qEl ? qEl.value : '').trim().toLowerCase();
  var rows = document.querySelectorAll('#form4-summary-table tbody tr');
  rows.forEach(function(r) {{
    var okMode = (CURRENT_F4_MODE === 'all')
      || (CURRENT_F4_MODE === 'market' && r.getAttribute('data-market') === 'true')
      || (CURRENT_F4_MODE === 'delayed' && r.getAttribute('data-delayed') === 'true')
      || (CURRENT_F4_MODE === 'investor' && r.getAttribute('data-entity-kind') === 'investor')
      || (CURRENT_F4_MODE === 'firm' && r.getAttribute('data-entity-kind') === 'firm');
    var okQuery = !q || (r.textContent || '').toLowerCase().indexOf(q) !== -1;
    r.hidden = !(okMode && okQuery);
  }});
}}
function filterForm4(mode) {{
  CURRENT_F4_MODE = mode;
  applyForm4Filters();
  document.querySelectorAll('.f4-filter-btn').forEach(function(b) {{
    b.classList.toggle('active', b.getAttribute('data-f4-mode') === mode);
  }});
  var sec = document.getElementById('home-form4-section');
  if (sec && mode !== 'all') sec.scrollIntoView({{behavior: 'smooth', block: 'nearest'}});
}}
function showForm4Note(tr) {{
  document.querySelectorAll('#form4-summary-table tbody tr.is-selected').forEach(function(x) {{ x.classList.remove('is-selected'); }});
  if (tr) tr.classList.add('is-selected');
  var el = document.getElementById('yuna-form4-msg');
  if (el && tr) el.textContent = tr.getAttribute('data-note') || '';
}}
function show13fNote(row) {{
  document.querySelectorAll('.bar-row.is-selected').forEach(function(x) {{ x.classList.remove('is-selected'); }});
  if (row) row.classList.add('is-selected');
  var el = document.getElementById('sera-13f-msg');
  if (el && row) el.textContent = row.getAttribute('data-note') || '';
}}
</script>
{"" if not portfolios_map else f'''
<section id="investor-portfolio-section" class="section-block">
  <div class="pf-topbar">
    <div>
      <h2 style="margin:0;font-size:1.24rem;">기관·법인별 13F 보유 지분 현황</h2>
      <p style="margin:4px 0 0;font-size:0.86rem;color:var(--muted);">제출 법인(기관)을 선택하면 실제 13F 공시 기준 보유 비중과 순위표를 확인할 수 있습니다.</p>
    </div>
    <select id="pf-inst-select" class="pf-select" aria-label="제출 법인 또는 운용사 선택" onchange="renderPortfolio(this.value)">
      {"".join(f'<option value="{_esc(k)}">{_esc(v["ko_name"])}</option>' for k, v in portfolios_map.items())}
    </select>
  </div>
  <div class="pf-quick-chips">
    {"".join(f'<button type="button" class="quick-q-btn" onclick="selectPortfolioChip(this, {_esc(json.dumps(k))})">{_esc(v["ko_name"].split(" (")[0])}</button>' for k, v in list(portfolios_map.items())[:8])}
  </div>
  <div class="pf-grid-2">
    <div class="pf-subcard">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">
        <h3 id="pf-name" style="margin:0;">-</h3>
        <span id="pf-kind-badge" class="pill-code">패밀리·개인법인</span>
      </div>
      <p id="pf-desc" style="margin:0;font-size:0.88rem;color:var(--muted);line-height:1.55;">-</p>
      <div class="pf-meta-3">
        <div class="pf-mini-box"><div class="pf-mini-label">기준 보고일</div><div id="pf-curr-period" class="pf-mini-val">-</div></div>
        <div class="pf-mini-box"><div class="pf-mini-label">서류 제출일</div><div id="pf-filing-date" class="pf-mini-val">-</div></div>
        <div class="pf-mini-box"><div class="pf-mini-label">공시 시차</div><div id="pf-lag-days" class="pf-mini-val">-</div></div>
      </div>
    </div>
    <div class="pf-subcard">
      <h3>보유종목 요약 · TOP 8 비중</h3>
      <div class="pf-stat-4">
        <div class="pf-mini-box"><div class="pf-mini-label">보유종목 수</div><div id="pf-holding-cnt" class="pf-mini-val">-</div></div>
        <div class="pf-mini-box"><div class="pf-mini-label">신규 편입</div><div id="pf-new-cnt" class="pf-mini-val" style="color:var(--accent);">-</div></div>
        <div class="pf-mini-box"><div class="pf-mini-label">비중 확대</div><div id="pf-inc-cnt" class="pf-mini-val">-</div></div>
        <div class="pf-mini-box"><div class="pf-mini-label">축소·매도</div><div id="pf-dec-cnt" class="pf-mini-val" style="color:var(--neg);">-</div></div>
      </div>
      <div id="pf-top-bars" class="pf-top-bars"></div>
    </div>
  </div>
  <div class="section-guide" style="margin-bottom:14px;">
    <img id="pf-crew-img" class="section-guide-img" src="assets/characters/yuna_explain.jpg" alt="유나 포트폴리오 해설" width="96" height="132">
    <div style="flex:1;min-width:0;">
      <div><span id="pf-crew-name" class="section-guide-name">유나</span><span id="pf-crew-role" class="section-guide-role">포트폴리오 브리핑</span></div>
      <p id="pf-crew-msg" class="section-guide-msg">원하는 투자자를 선택하시면 핵심 보유 비중과 분기 변화를 바로 정리해 드릴게요!</p>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;">
        <button type="button" class="quick-q-btn" onclick="pfCrewAction('yuna')">유나 · 최대 비중 TOP</button>
        <button type="button" class="quick-q-btn" onclick="pfCrewAction('lua')">루아 · 신규 편입만 보기</button>
        <button type="button" class="quick-q-btn" onclick="pfCrewAction('sera')">세라 · 축소·매도 점검</button>
        <button type="button" class="quick-q-btn" onclick="pfCrewAction('hana')">하나 · 공시 시차·기준</button>
      </div>
    </div>
  </div>
  <div class="pf-topbar" style="margin-bottom:10px;">
    <div>
      <h3 style="margin:0;font-size:1.05rem;">보유종목 순위표</h3>
      <div id="pf-row-note" style="font-size:0.84rem;color:var(--accent);font-weight:600;margin-top:3px;">아래 종목을 클릭하면 비중과 변동 내역을 바로 짚어드려요.</div>
    </div>
    <select id="pf-sort-select" class="pf-select" style="min-width:170px;" aria-label="보유종목 정렬 기준" onchange="renderPortfolio(document.getElementById('pf-inst-select').value)">
      <option value="weight">최대 보유 비중순</option>
      <option value="inc">비중 확대순</option>
      <option value="new">신규 편입 우선</option>
      <option value="dec">비중 축소·매도순</option>
    </select>
  </div>
  <div class="pf-table-scroll">
    <table>
      <thead><tr><th>종목</th><th>구분</th><th class="num">보유 주식수</th><th class="num">직전 대비 변화</th><th class="num">포트폴리오 비중</th><th class="num">비중 변화</th></tr></thead>
      <tbody id="pf-table-body"></tbody>
    </table>
  </div>
</section>
<script>
var PF_DATA = {_safe_json_for_script(portfolios_map)};
var PF_TYPE_LABEL = {{NEW: '신규 편입', INCREASED: '비중 확대', MAINTAINED: '유지', DECREASED: '비중 축소', NOT_IN_LATEST_REPORT: '전량 매도'}};
function selectPortfolioChip(btn, key) {{
  var sel = document.getElementById('pf-inst-select');
  if (sel) sel.value = key;
  renderPortfolio(key);
}}
function escHtml(s) {{
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}}
function setPfCrew(img, name, role, msg) {{
  var im = document.getElementById('pf-crew-img');
  if (im) {{ im.src = img; im.alt = name; }}
  var nm = document.getElementById('pf-crew-name'); if (nm) nm.textContent = name;
  var rl = document.getElementById('pf-crew-role'); if (rl) rl.textContent = role;
  var ms = document.getElementById('pf-crew-msg'); if (ms) ms.textContent = msg;
}}
function pfCrewAction(who) {{
  var key = (document.getElementById('pf-inst-select') || {{}}).value;
  var d = PF_DATA[key]; if (!d) return;
  var sortSel = document.getElementById('pf-sort-select');
  var top1 = (d.items || []).filter(function(x) {{ return x.curr_weight > 0; }})[0];
  if (who === 'yuna') {{
    if (sortSel) sortSel.value = 'weight';
    renderPortfolio(key);
    var tTxt = top1 ? ((top1.ko || top1.name) + ' (' + top1.curr_weight.toFixed(1) + '%)') : '집계 없음';
    setPfCrew('assets/characters/yuna_explain.jpg', '유나', '최대 보유 브리핑', d.ko_name + '의 1위 보유 종목은 ' + tTxt + '이며 총 ' + d.holding_count + '개 종목을 들고 있어요!');
  }} else if (who === 'lua') {{
    if (sortSel) sortSel.value = 'new';
    renderPortfolio(key);
    setPfCrew('assets/characters/lua_curious.jpg', '루아', '신규 편입 메모', d.ko_name + '에서 이번 분기 새로 담은(NEW) 종목은 ' + d.new_count + '개예요! 표 맨 위로 올려뒀어요.');
  }} else if (who === 'sera') {{
    if (sortSel) sortSel.value = 'dec';
    renderPortfolio(key);
    setPfCrew('assets/characters/sera_check.jpg', '세라', '비중 축소 점검', d.ko_name + '는 이번 분기 ' + d.dec_count + '개 종목의 비중을 줄이거나 보고서에서 뺐어요. 시차(' + (d.lag_days || 45) + '일)를 함께 확인하세요.');
  }} else if (who === 'hana') {{
    setPfCrew('assets/characters/hana_guide.jpg', '하나', '공시 기준 안내', d.ko_name + ' 13F는 ' + d.curr_period + ' 기준 보유분이며 ' + d.curr_filing_date + '에 제출되었습니다. 주식 수·비중은 공시 원문 팩트만 반영합니다.');
  }}
}}
function renderPortfolio(key) {{
  var d = PF_DATA[key]; if (!d) return;
  document.getElementById('pf-name').textContent = d.ko_name;
  var kb = document.getElementById('pf-kind-badge');
  kb.textContent = d.kind === 'investor' ? '패밀리·개인법인' : '운용사·기관';
  kb.className = d.kind === 'investor' ? 'pill-code' : 'pill-code neutral';
  document.getElementById('pf-desc').textContent = d.desc || d.name;
  document.getElementById('pf-curr-period').textContent = d.curr_period;
  document.getElementById('pf-filing-date').textContent = d.curr_filing_date;
  document.getElementById('pf-lag-days').textContent = (d.lag_days !== null && d.lag_days !== undefined) ? (d.lag_days + '일') : '-';
  document.getElementById('pf-holding-cnt').textContent = d.holding_count + '개';
  document.getElementById('pf-new-cnt').textContent = '+' + d.new_count + '개';
  document.getElementById('pf-inc-cnt').textContent = d.inc_count + '개';
  document.getElementById('pf-dec-cnt').textContent = d.dec_count + '개';

  var top8 = (d.items || []).filter(function(x) {{ return x.curr_weight > 0; }}).slice(0, 8);
  var maxW = Math.max.apply(null, top8.map(function(x) {{ return x.curr_weight; }}).concat([1]));
  if (top8.length) {{
    setPfCrew('assets/characters/yuna_explain.jpg', '유나', '포트폴리오 브리핑', d.ko_name + '는 현재 ' + d.holding_count + '개 종목을 보유 중이며, 1위 종목은 ' + (top8[0].ko || top8[0].name) + ' (' + top8[0].curr_weight.toFixed(1) + '%)입니다.');
  }}
  document.getElementById('pf-top-bars').innerHTML = top8.map(function(x) {{
    var pct = Math.min(100, Math.round((x.curr_weight / maxW) * 100));
    var lbl = x.ko || x.name;
    return '<div class="pf-top-bar-row"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600;" title="' + escHtml(x.name) + '">' + escHtml(lbl) + '</div><div class="pf-top-bar-track"><div class="pf-top-bar-fill" style="width:' + pct + '%"></div></div><div style="text-align:right;font-weight:700;font-variant-numeric:tabular-nums;">' + x.curr_weight.toFixed(1) + '%</div></div>';
  }}).join('');

  var sortMode = (document.getElementById('pf-sort-select') || {{value:'weight'}}).value;
  var list = (d.items || []).slice();
  if (sortMode === 'inc') list.sort(function(a,b) {{ return b.weight_diff - a.weight_diff; }});
  else if (sortMode === 'dec') list.sort(function(a,b) {{ return a.weight_diff - b.weight_diff; }});
  else if (sortMode === 'new') list.sort(function(a,b) {{ return (b.type === 'NEW' ? 1 : 0) - (a.type === 'NEW' ? 1 : 0) || (b.curr_weight - a.curr_weight); }});
  else list.sort(function(a,b) {{ return b.curr_weight - a.curr_weight; }});

  var tbody = document.getElementById('pf-table-body');
  tbody.innerHTML = list.map(function(x) {{
    var cls = (x.type === 'NEW' || x.type === 'INCREASED') ? '' : (x.type === 'MAINTAINED' ? 'neutral' : 'sell');
    var tLbl = PF_TYPE_LABEL[x.type] || x.type;
    var diffSign = x.shares_diff > 0 ? '+' : '';
    var wDiffSign = x.weight_diff > 0 ? '+' : '';
    var barPct = Math.min(100, Math.round((x.curr_weight / maxW) * 100));
    var titleHtml = x.ko ? ('<strong>' + escHtml(x.ko) + '</strong><br><span class="krw-sub">' + escHtml(x.name) + '</span>') : ('<strong>' + escHtml(x.name) + '</strong>');
    var note = d.ko_name + ' 공시 기준 ' + (x.ko || x.name) + ' 보유 비중은 ' + x.curr_weight.toFixed(2) + '%(' + x.curr_shares.toLocaleString() + '주)이며 직전 분기 대비 ' + tLbl + '(' + wDiffSign + x.weight_diff.toFixed(2) + '%p)입니다.';
    return '<tr class="clickable-row" onclick="document.getElementById(\\'pf-row-note\\').textContent=this.getAttribute(\\'data-note\\')" data-note="' + escHtml(note) + '">'
      + '<td>' + titleHtml + '</td>'
      + '<td><span class="pill-code ' + cls + '">' + escHtml(tLbl) + '</span></td>'
      + '<td class="num">' + x.curr_shares.toLocaleString() + '주</td>'
      + '<td class="num">' + diffSign + x.shares_diff.toLocaleString() + '주</td>'
      + '<td class="num"><span class="pf-weight-wrap"><span class="pf-weight-track"><span class="pf-weight-fill" style="width:' + barPct + '%"></span></span><strong>' + x.curr_weight.toFixed(2) + '%</strong></span></td>'
      + '<td class="num">' + wDiffSign + x.weight_diff.toFixed(2) + '%p</td>'
      + '</tr>';
  }}).join('');
}}
if (document.getElementById('pf-inst-select')) {{
  renderPortfolio(document.getElementById('pf-inst-select').value);
}}
</script>
'''}
<section id="home-form4-section" class="section-block">
  <div class="section-head">
    <h2>최근 미국 큰손 매매 내역</h2>
    <a class="btn" href="form4.html">상세·각주 전체 보기 ({total_form4_public}건)</a>
  </div>
  <div class="f4-toolbar">
    <div style="display:flex; flex-wrap:wrap; gap:6px;">
      <button type="button" class="btn f4-filter-btn active" data-f4-mode="all" onclick="filterForm4('all')">전체 보기</button>
      <button type="button" class="btn f4-filter-btn" data-f4-mode="investor" onclick="filterForm4('investor')">패밀리·개인법인만</button>
      <button type="button" class="btn f4-filter-btn" data-f4-mode="firm" onclick="filterForm4('firm')">운용사·기관만</button>
      <button type="button" class="btn f4-filter-btn" data-f4-mode="market" onclick="filterForm4('market')">장내 매매만</button>
    </div>
    <input type="search" id="f4-search-input" class="f4-search-input" placeholder="종목·법인명 검색 (예: 버크셔, SIRI)" aria-label="종목 또는 법인명 검색" oninput="applyForm4Filters()">
  </div>
  <div class="section-guide">
    <img class="section-guide-img" src="assets/characters/yuna_explain.jpg" alt="유나 해설 포즈" width="108" height="108">
    <div>
      <div><span class="section-guide-name">유나</span><span class="section-guide-role">표 해설</span></div>
      <p id="yuna-form4-msg" class="section-guide-msg">아래 표에서 아무 종목이나 클릭해 보세요! 거래일·공시일과 원화 환산 금액을 바로 짚어드릴게요. (1$={usd_krw_rate:,.2f}원 · {_esc(fx_disclaimer)})</p>
    </div>
  </div>
  {_render_form4_summary_table(alerts_data, usd_krw_rate=usd_krw_rate)}
</section>

<section class="section-block">
  <div class="section-head">
    <h2>분기별 큰손들이 늘린 종목 TOP 8</h2>
    <div class="chart-legend">
      <span><span class="legend-dot-pos"></span>지분 늘린 기관</span>
      <span><span class="legend-dot-neg"></span>지분 줄인 기관</span>
    </div>
  </div>
  <div class="section-guide">
    <img class="section-guide-img" src="assets/characters/sera_check.jpg" alt="세라 데이터 점검 포즈" width="108" height="108">
    <div>
      <div><span class="section-guide-name">세라</span><span class="section-guide-role">분기 데이터 체크</span></div>
      <p id="sera-13f-msg" class="section-guide-msg">막대를 클릭하면 어떤 큰손 기관이 늘리고 줄였는지 바로 알려드려요. ({_esc(hdr_cfg.get('report_period', ''))} 기준 · 최대 45일 시차)</p>
    </div>
  </div>
  {_render_13f_bar_chart(topk_all, limit=8)}
  <div style="margin-top:16px;">
    <a class="btn" href="13f.html">분기 보유 변화 전체 · 퀀트 제외 비교 보기</a>
  </div>
</section>

<section class="section-block">
  <div class="section-head">
    <h2>분기 보유 변화 상세 표 (상위 10종목)</h2>
    <a class="btn" href="13f.html">전체 15종목 보기</a>
  </div>
  <div class="section-guide">
    <img class="section-guide-img" src="assets/characters/lua_curious.jpg" alt="루아 노트 필기 포즈" width="108" height="108">
    <div>
      <div><span class="section-guide-name">루아</span><span class="section-guide-role">쉬운 용어 메모</span></div>
      <p class="section-guide-msg">정렬 기준은 '{_esc(cfg.get('sorting', {}).get('neutral_13f_label', ''))}'이에요! {total_inst_cnt}곳 중 비교 가능 {comparable_cnt}곳 기준으로 정리했어요.</p>
    </div>
  </div>
  {_render_13f_summary_table(topk_all, topk_all.get('comparable_managers_denominator', 20), limit=10)}
</section>
"""
    home_body += _render_common_footer(cfg)
    base_url = (
        os.environ.get("SITE_BASE_URL", "").strip()
        or str(cfg.get("site", {}).get("base_url", "")).strip()
    ).rstrip("/")
    og_banner_url = f"{base_url}/assets/characters/crew_banner.jpg" if base_url else "assets/characters/crew_banner.jpg"
    home_url = f"{base_url}/index.html" if base_url else "index.html"
    home_desc = f"미국 SEC EDGAR 공식 Form 4 속보와 21개 기관 13F-HR({_quarter_slug(latest_period)}) 분기 보유 변동을 원문 기준으로 정리하는 팩트 브리핑입니다."
    home_ld = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": site_title,
        "url": f"{base_url}/" if base_url else "index.html",
        "inLanguage": "ko",
        "description": home_desc,
    }
    (out_dir / "index.html").write_text(
        _wrap_page(
            f"{site_title} - SEC 13F · Form 4 공시 팩트 브리핑",
            home_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=home_url,
            description=home_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld=home_ld,
        ),
        encoding="utf-8",
    )

    # 2. form4.html
    sections_meta = [
        ("listed_breaking", "1. 상장 주식 시장 거래 속보 (코드 P/S)", False),
        ("non_market", "2. 기타 지분 변동 (비시장 거래: 코드 A/D/G/M/F 등)", False),
        ("unlisted", "3. 비상장·사모 대상 거래 (티커 없음)", False),
        ("delayed", "4. 기한 초과 지연 제출 (2영업일 초과)", False),
        ("issuer_insider", "5. 추적 기관 발행사의 임직원 개인 거래 (기본 비표시)", True),
    ]
    form4_body = _render_common_header(cfg, "form4.html", updated_str, rollback_banner, stale_banner)
    form4_body += f"""
<section class="card">
  <h2>Track 1: 대량 보유 지분 변동 속보 (Form 4)</h2>
  <div class="section-guide">
    <img class="section-guide-img" src="assets/characters/yuna_explain.jpg" alt="유나 해설 포즈" width="108" height="108">
    <div>
      <div><span class="section-guide-name">유나</span><span class="section-guide-role">수시 공시 가이드</span></div>
      <p class="section-guide-msg">실제 장내에서 사고판 매매(P/S)와 증여·보상 같은 비시장 거래를 나눠서 정리했어요. 아래 상세 카드에서 '원문 원시 텍스트 보기'를 누르면 공시 원문도 확인할 수 있습니다.</p>
    </div>
  </div>
  <div class="section-pills">
    <a href="#sec-listed_breaking">상장 시장 거래 ({section_counts['listed_breaking']})</a>
    <a href="#sec-non_market">비시장 거래 ({section_counts['non_market']})</a>
    <a href="#sec-unlisted">비상장·사모 ({section_counts['unlisted']})</a>
    <a href="#sec-delayed">지연 제출 ({section_counts['delayed']})</a>
  </div>
  {_render_form4_summary_table(alerts_data, usd_krw_rate=usd_krw_rate)}
</section>
"""
    for sec_key, sec_title, hidden_default in sections_meta:
        sec_entries = [e for e in alerts_data if e.get("section") == sec_key]
        if hidden_default:
            form4_body += f"""
<div style="margin: 14px 0;">
  <button type="button" class="btn" id="toggle-issuer-insider" onclick="var el=document.getElementById('section-issuer-insider'); el.hidden=!el.hidden;">
    {_esc(sec_title)} 보기/숨기기 ({len(sec_entries)}건)
  </button>
</div>
<section id="section-issuer-insider" data-section="issuer_insider" hidden>
  <h3>{_esc(sec_title)}</h3>
"""
        else:
            form4_body += f'<section id="sec-{_esc(sec_key)}" data-section="{_esc(sec_key)}">\n  <h3>{_esc(sec_title)} ({len(sec_entries)}건)</h3>\n'

        if not sec_entries:
            form4_body += '<div class="card"><p>해당 섹션에 공시가 없습니다.</p></div>\n'
        else:
            for e in sec_entries:
                form4_body += _render_form4_card(e, usd_krw_rate=usd_krw_rate) + "\n"
        form4_body += "</section>\n"

    form4_body += _render_common_footer(cfg)
    form4_url = f"{base_url}/form4.html" if base_url else "form4.html"
    form4_desc = "추적 대상 21개 기관의 SEC EDGAR Form 4·4/A 최근 거래 공시를 장내·비시장·비상장·지연 제출로 구분해 원문 링크와 함께 정리합니다."
    form4_ld = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": f"{site_title} - Form 4 속보",
        "url": form4_url,
        "inLanguage": "ko",
        "description": form4_desc,
    }
    (out_dir / "form4.html").write_text(
        _wrap_page(
            f"{site_title} - Form 4 속보",
            form4_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=form4_url,
            description=form4_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld=form4_ld,
        ),
        encoding="utf-8",
    )

    # 3. 13f.html 및 기간별 정적 페이지 (13f/<YYYYQ#>.html)
    all_periods = _find_all_13f_periods(f_dir) or [latest_period]
    sort_label = cfg.get("sorting", {}).get("neutral_13f_label", "증가 기관 수에서 감소 기관 수를 뺀 값이 큰 순")

    def _build_13f_html(p_date: str, p_topk_all: Dict[str, Any], p_topk_exq: Dict[str, Any], base_prefix: str = "", canonical: Optional[str] = None) -> str:
        p_den_all = p_topk_all.get("comparable_managers_denominator", comparable_cnt)
        p_den_exq = p_topk_exq.get("comparable_managers_denominator", 14)
        p_label = _quarter_slug(p_date)
        p_cfg = dict(cfg)
        p_unsub = p_topk_all.get("unsubmitted_managers") or []
        p_nt = p_topk_all.get("nt_only_managers") or []
        p_nt_details = p_topk_all.get("nt_only_details") or {}
        p_err = p_topk_all.get("data_error_managers") or []
        p_hr_cnt = p_topk_all.get("submitted_hr_count") if p_topk_all.get("submitted_hr_count") is not None else max(0, total_inst_cnt - len(p_nt) - len(p_err) - len(p_unsub))
        p_cfg["header"] = {
            **(cfg.get("header") or {}),
            "report_period": _format_period_label(p_date, fallback=derived_period_str),
            "submitted_count": int(p_hr_cnt),
            "nt_only_count": len(p_nt),
            "data_error_count": len(p_err),
            "unsubmitted_count": len(p_unsub),
            "comparable_count": int(p_den_all),
            "total_institutions": total_inst_cnt,
        }

        period_links_html = " ".join(
            f'<a class="btn{" active" if pd == p_date else ""}" href="{base_prefix}13f/{_quarter_slug(pd)}.html">{_esc(_quarter_slug(pd))}</a>'
            for pd in all_periods
        )
        nt_desc_parts = []
        for nm in p_nt:
            det = p_nt_details.get(nm, {})
            note = det.get("note", "다른 제출자 보고서에 포함")
            nt_desc_parts.append(f"{nm} ({note})")
        nt_line = f"<p><strong>통지만 제출 (13F-NT):</strong> {_esc(', '.join(nt_desc_parts))}</p>" if nt_desc_parts else ""
        err_line = f"<p><strong>수집 오류 제외:</strong> {_esc(', '.join(f'{nm} (수집 오류로 제외(운영자 확인 중))' for nm in p_err))}</p>" if p_err else ""
        p_amend_notes = p_topk_all.get("amendment_notes") or []
        amend_line = f"<p><strong>정정본 반영:</strong> {_esc('; '.join(str(x) for x in p_amend_notes))}</p>" if p_amend_notes else ""

        p_13f_kst = str(p_topk_all.get("collected_at_kst") or "수집 시각 미기록")
        body = _render_common_header(
            p_cfg,
            "13f.html",
            updated_str,
            rollback_banner,
            stale_banner,
            base_prefix=base_prefix,
            collected_13f_kst=p_13f_kst,
        )
        body += f"""
<section class="card">
  <h2>Track 2: 13F 분기 지분 변동 브리핑 ({_esc(p_label)})</h2>
  <nav aria-label="분기별 13F 아카이브" style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
    {period_links_html}
  </nav>
  <div class="section-guide">
    <img class="section-guide-img" src="{base_prefix}assets/characters/sera_check.jpg" alt="세라 데이터 점검 포즈" width="108" height="108">
    <div>
      <div><span class="section-guide-name">세라</span><span class="section-guide-role">분기 공시 팩트체커</span></div>
      <p class="section-guide-msg">13F는 분기 마감 후 최대 45일 시차가 있는 후행 보고서입니다. 단기 매매를 자주 하는 퀀트·멀티전략 기관을 제외한 {p_den_exq}곳 기준 표도 함께 비교해 보세요.</p>
    </div>
  </div>
  <p><strong>정렬 기준:</strong> {_esc(sort_label)}</p>
  <p><strong>미제출 기관:</strong> {_esc(', '.join(p_unsub) or '없음')}</p>
  {nt_line}
  {err_line}
  {amend_line}
  <p><strong>플래그 제외 종목 수 (전체 풀):</strong> {p_topk_all.get('excluded_flagged_stocks_count', 0)}건
     (SPLIT_SUSPECTED: {p_topk_all.get('flagged_exclusion_reasons', {}).get('SPLIT_SUSPECTED', 0)},
      EVENT_UNVERIFIED: {p_topk_all.get('flagged_exclusion_reasons', {}).get('EVENT_UNVERIFIED', 0)},
      CUSIP_SET_REPLACED: {p_topk_all.get('flagged_exclusion_reasons', {}).get('CUSIP_SET_REPLACED', 0)},
      SECURITY_CLASS_CHANGE_SUSPECTED: {p_topk_all.get('flagged_exclusion_reasons', {}).get('SECURITY_CLASS_CHANGE_SUSPECTED', 0)})</p>
  <div style="display:flex; flex-wrap:wrap; gap:8px; margin-top:12px;">
    <button type="button" class="btn active" id="btn-pool-all" onclick="document.getElementById('pool-all').hidden=false; document.getElementById('pool-exq').hidden=true; this.classList.add('active'); document.getElementById('btn-pool-exq').classList.remove('active');">전체 기관 풀 ({p_den_all}곳)</button>
    <button type="button" class="btn" id="btn-pool-exq" onclick="document.getElementById('pool-all').hidden=true; document.getElementById('pool-exq').hidden=false; this.classList.add('active'); document.getElementById('btn-pool-all').classList.remove('active');">멀티전략·퀀트 제외 ({p_den_exq}곳)</button>
  </div>
</section>
"""
        ntp_note = "신규 상장·분사·지주회사 재편·식별자 변경 등으로 처음 나타날 수 있으며 매수 결정과 무관할 수 있습니다."

        def _render_ntp_block(topk_d: Dict[str, Any], den: int) -> str:
            parts = []
            ntp_items = topk_d.get("new_to_pool_items") or []
            if ntp_items:
                cards = "".join(_render_13f_stock_card(it, den) for it in ntp_items)
                parts.append(f"""<section class="card" data-section="new-to-pool">
  <h3>이번 분기 13F 풀에 처음 나타난 CUSIP (풀 보유 기관 수 순 · 비교 모수 {den}곳)</h3>
  <p><strong>안내:</strong> {_esc(ntp_note)}</p>
</section>
{cards}""")
            ntv_items = topk_d.get("new_to_view_items") or []
            if ntv_items:
                ntv_cards = "".join(_render_13f_stock_card(it, den) for it in ntv_items)
                parts.append(f"""<section class="card" data-section="new-to-view">
  <h3>이 보기에서 이전 분기에 보유 기관이 없던 종목 (비교 모수 {den}곳)</h3>
  <p><strong>안내:</strong> {_esc(ntp_note)} (현재 보기 내 직전 분기 보유 기관 0곳, 전체 추적 기관 풀에서는 직전 분기 보유 이력 있음)</p>
</section>
{ntv_cards}""")
            suspect_items = topk_d.get("cusip_change_suspect_items") or []
            if suspect_items:
                def _render_suspect_row(s: Dict[str, Any]) -> str:
                    lbl = s.get("display_label") or s.get("event_flag", "")
                    if s.get("in_sec_13f_list") is False:
                        lbl = f"{lbl} · SEC 13(f) 목록에서 확인되지 않음" if lbl else "SEC 13(f) 목록에서 확인되지 않음"
                    title_cls = (s.get("title_of_class") or "").strip()
                    issuer_cell = _display_issuer(s.get("name_of_issuer", "-"), cusip=str(s.get("cusip", "")))
                    if title_cls:
                        issuer_cell = f"{issuer_cell}<br><code>{_esc(title_cls)}</code>"
                    old_c = s.get("old_cusip", "")
                    new_c = s.get("new_cusip", "")
                    pair_txt = f"{old_c} → {new_c}" if old_c and new_c else "-"
                    old_cat = s.get("old_security_category", "")
                    new_cat = s.get("new_security_category", "")
                    cat_txt = f"{old_cat} → {new_cat}" if old_cat and new_cat else "-"
                    ov = s.get("overlap_institutions")
                    prev_h = s.get("prev_holders_count")
                    mig_txt = f"{ov}/{prev_h}곳" if ov is not None and prev_h is not None else str(s.get("total_active_holders", 0))
                    return (
                        f"<tr><td><code>{_esc(s.get('cusip', ''))}</code></td><td>{issuer_cell}</td>"
                        f"<td>{_esc(lbl)}</td><td><code>{_esc(pair_txt)}</code></td><td>{_esc(cat_txt)}</td><td class=\"num\">{_esc(mig_txt)}</td></tr>"
                    )

                s_rows = "".join(_render_suspect_row(s) for s in suspect_items)
                parts.append(f"""<section class="card" data-section="cusip-change-suspects">
  <h3>식별자·증권 종류 변경 의심 (후보 · 원인 미단정)</h3>
  <p><strong>안내:</strong> 기관 집합 동반 교체(CUSIP_SET_REPLACED) 또는 예탁증서↔보통주 전환 후보(SECURITY_CLASS_CHANGE_SUSPECTED)로 분류되어 기존 변화 및 신규 등장 목록에서 제외된 항목입니다.</p>
  <div class="table-wrap"><table><thead><tr><th>CUSIP</th><th>발행사</th><th>구분</th><th>구→신 CUSIP</th><th>증권 종류</th><th class="num">이행/보유 기관</th></tr></thead><tbody>{s_rows}</tbody></table></div>
</section>""")
            return "\n".join(parts)

        body += f"""
<div id="pool-all">
  <section class="card">
    <h3>전체 기관 풀 — 기존 보유 종목의 변화 (비교 모수 {p_den_all}곳)</h3>
    {_render_13f_summary_table(p_topk_all, p_den_all)}
  </section>
  {''.join(_render_13f_stock_card(it, p_den_all) for it in p_topk_all.get('top_items', []))}
  {_render_ntp_block(p_topk_all, p_den_all)}
</div>
<div id="pool-exq" hidden>
  <section class="card">
    <h3>멀티전략·퀀트 제외 — 기존 보유 종목의 변화 (비교 모수 {p_den_exq}곳)</h3>
    {_render_13f_summary_table(p_topk_exq, p_den_exq)}
  </section>
  {''.join(_render_13f_stock_card(it, p_den_exq) for it in p_topk_exq.get('top_items', []))}
  {_render_ntp_block(p_topk_exq, p_den_exq)}
</div>
"""
        body += _render_common_footer(p_cfg)
        p_desc = f"21개 추적 기관의 {p_label}({p_date} 기준) SEC Form 13F-HR 분기 보유 변동·신규 편입 종목을 원문 공시 기준으로 정리합니다."
        p_ld = {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": f"{site_title} - 13F 브리핑 ({p_label})",
            "url": canonical or (f"{base_url}/13f/{_quarter_slug(p_date)}.html" if base_url else f"13f/{_quarter_slug(p_date)}.html"),
            "inLanguage": "ko",
            "description": p_desc,
            "temporalCoverage": p_date,
        }
        return _wrap_page(
            f"{site_title} - 13F 브리핑 ({p_label})",
            body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=canonical,
            description=p_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld=p_ld,
        )

    f13_archive_dir = out_dir / "13f"
    f13_archive_dir.mkdir(parents=True, exist_ok=True)
    for pd_item in all_periods:
        q_slug = _quarter_slug(pd_item)
        period_html_path = f13_archive_dir / f"{q_slug}.html"
        # 이전 기간 페이지는 이미 존재하면 덮어쓰지 않고, 최신 기간 또는 미생성 기간만 기록
        if pd_item == latest_period or not period_html_path.exists():
            pd_topk_all = topk_all if pd_item == latest_period else (_load_json(f_dir / f"top_k_summary_{pd_item}.json") or {})
            pd_topk_exq = topk_exq if pd_item == latest_period else (_load_json(f_dir / f"top_k_summary_excluding_quant_{pd_item}.json") or {})
            period_html_path.write_text(_build_13f_html(pd_item, pd_topk_all, pd_topk_exq, base_prefix="../"), encoding="utf-8")

    latest_q_slug = _quarter_slug(latest_period)
    base_url = (
        os.environ.get("SITE_BASE_URL", "").strip()
        or str(cfg.get("site", {}).get("base_url", "")).strip()
    ).rstrip("/")
    canonical_13f = f"{base_url}/13f/{latest_q_slug}.html" if base_url else f"13f/{latest_q_slug}.html"
    (out_dir / "13f.html").write_text(_build_13f_html(latest_period, topk_all, topk_exq, base_prefix="", canonical=canonical_13f), encoding="utf-8")

    # 4. about.html
    inst_list = institutions_cfg.get("institutions", [])
    latest_unsub_set = {str(x).upper() for x in (topk_all.get("unsubmitted_managers") or [])}
    latest_nt_set = {str(x).upper() for x in (topk_all.get("nt_only_managers") or [])}
    latest_err_set = {str(x).upper() for x in (topk_all.get("data_error_managers") or [])}

    def _inst_row_html(i: Dict[str, Any]) -> str:
        nm_upper = str(i.get("name", "")).upper()
        raw_ciks = i.get("ciks") or []
        active_ciks = [
            c for c in raw_ciks
            if not any(tok in str(c.get("note", "")).lower() for tok in ("former", "predecessor", "error"))
        ]
        if not active_ciks:
            active_ciks = raw_ciks[:1] or [{"cik": i.get("cik", "")}]
        if len(active_ciks) > 1:
            cik_parts = []
            for c in active_ciks:
                c_code = str(c.get("cik", ""))
                c_note = str(c.get("note", "")).strip()
                if "13f-nt" in c_note.lower():
                    tag = "13F-NT"
                elif "13f-hr" in c_note.lower():
                    tag = "13F-HR 포함 제출"
                else:
                    tag = ""
                cik_parts.append(f"<code>{_esc(c_code)}</code>" + (f" <span class=\"krw-sub\">({_esc(tag)})</span>" if tag else ""))
            cik_cell = "<br>".join(cik_parts)
        else:
            cik_cell = f"<code>{_esc(active_ciks[0].get('cik', i.get('cik', '')))}</code>"

        if nm_upper in latest_unsub_set:
            filing_status = f"{latest_q_slug} 미제출"
        elif nm_upper in latest_nt_set:
            filing_status = f"{latest_q_slug} 통지만 제출 (13F-NT)"
        elif nm_upper in latest_err_set:
            filing_status = f"{latest_q_slug} 수집 오류 제외"
        else:
            filing_status = f"{latest_q_slug} 13F-HR 제출 완료"

        rationale = str(i.get("grouping_rationale", "")).strip()
        status_cell = _esc(filing_status)
        if rationale:
            status_cell += f"<br><span class=\"krw-sub\">{_esc(rationale)}</span>"

        return (
            f"<tr><td>{_display_inst(i.get('name', ''), verified_persons)}</td>"
            f"<td>{cik_cell}</td>"
            f"<td>{_esc(i.get('manager_type'))}</td>"
            f"<td>{status_cell}</td></tr>"
        )
    investor_insts = [i for i in inst_list if (i.get("name") or "").upper() in _PERSON_FOCUSED_INSTS]
    firm_insts = [i for i in inst_list if (i.get("name") or "").upper() not in _PERSON_FOCUSED_INSTS]
    investor_rows = "\n".join(_inst_row_html(i) for i in investor_insts)
    firm_rows = "\n".join(_inst_row_html(i) for i in firm_insts)
    code_rows = "\n".join(
        f"<tr><td><code>{_esc(k)}</code></td><td>{_esc(v.get('label'))}</td><td>{'예 (시장 거래)' if k in ('P', 'S') else '아니오 (비시장)'}</td></tr>"
        for k, v in form4_codes_cfg.get("transaction_codes", {}).items()
    )
    about_body = _render_common_header(cfg, "about.html", updated_str, rollback_banner, stale_banner, collected_13f_kst=latest_13f_kst)
    about_body += f"""
<section class="card">
  <h2>시스템 설명 및 데이터 기준</h2>
  <div class="section-guide">
    <img class="section-guide-img" src="assets/characters/hana_guide.jpg" alt="하나 안내 포즈" width="96" height="132">
    <div>
      <div><span class="section-guide-name">하나</span><span class="section-guide-role">규정 안내자</span></div>
      <p class="section-guide-msg">월가당은 SEC EDGAR 공식 공시(Form 4 · 13F-HR)의 사실 데이터만 집계합니다. 아래 기준표에서 거래 코드와 추적 기관 21곳의 선정 근거를 확인하실 수 있습니다.</p>
    </div>
  </div>
  <ul>
    <li><strong>Track 1 (Form 4 속보):</strong> 임원·이사·지분 10% 초과 보유자의 지분 변동 공시(법정 기한 2영업일). 13F의 분기 45일 시차를 대체하는 전체 시장 흐름이 아니라, 대량 보유자 중심의 속보입니다.</li>
    <li><strong>Track 2 (13F 분기 브리핑):</strong> 운용자산 1억 달러 이상 기관투자자의 분기 말 보유 현황(분기 종료 후 최대 45일 시차).</li>
    <li><strong>13D/13G 수집 현황:</strong> 현재 보류 중입니다.</li>
    <li><strong>데이터 제외 플래그:</strong> SPLIT_SUSPECTED(액면분할 의심), EVENT_UNVERIFIED(외부 이벤트 미검증), CUSIP_SET_REPLACED(식별자 집합 교체 의심), SECURITY_CLASS_CHANGE_SUSPECTED(증권 종류 변경 의심) 종목은 자동 집계에서 제외됩니다. (1:1 CUSIP_CHANGE_SUSPECTED는 감사 로그 전용으로 격하)</li>
    <li><strong>식별자·신규 표시 안내:</strong> 신규·변경 표시는 자동 규칙에 의한 것으로 오류가 있을 수 있습니다.</li>
  </ul>
</section>
<section class="card">
  <h2>Form 4 거래 코드 한국어 기준표</h2>
  <table>
    <thead><tr><th>코드</th><th>한국어 라벨</th><th>시장 매매 여부</th></tr></thead>
    <tbody>{code_rows}</tbody>
  </table>
</section>
<section class="card" id="institutions">
  <h2>추적 대상 법인 목록 ({len(inst_list)}곳) · 법인 유형 구분</h2>
  <p>미국 SEC 공시는 모두 법인·운용사 명의로 제출됩니다. 패밀리오피스·1인 운용사 법인과 일반 운용사·기관으로 나눠서 볼 수 있습니다.</p>
  <div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:16px;">
    <button type="button" class="btn active" id="inst-tab-all" onclick="document.getElementById('inst-investors-wrap').hidden=false; document.getElementById('inst-firms-wrap').hidden=false; this.classList.add('active'); document.getElementById('inst-tab-inv').classList.remove('active'); document.getElementById('inst-tab-firm').classList.remove('active');">전체 보기 ({len(inst_list)})</button>
    <button type="button" class="btn" id="inst-tab-inv" onclick="document.getElementById('inst-investors-wrap').hidden=false; document.getElementById('inst-firms-wrap').hidden=true; this.classList.add('active'); document.getElementById('inst-tab-all').classList.remove('active'); document.getElementById('inst-tab-firm').classList.remove('active');">패밀리오피스·1인 운용사 ({len(investor_insts)})</button>
    <button type="button" class="btn" id="inst-tab-firm" onclick="document.getElementById('inst-investors-wrap').hidden=true; document.getElementById('inst-firms-wrap').hidden=false; this.classList.add('active'); document.getElementById('inst-tab-all').classList.remove('active'); document.getElementById('inst-tab-inv').classList.remove('active');">일반 운용사·기관 ({len(firm_insts)})</button>
  </div>
  <div id="inst-investors-wrap">
    <h3>패밀리오피스 · 1인 운용사 법인 ({len(investor_insts)}곳)</h3>
    <div class="table-wrap"><table>
      <thead><tr><th>제출 법인명</th><th>CIK</th><th>분류</th><th>제출 현황 · 비고</th></tr></thead>
      <tbody>{investor_rows}</tbody>
    </table></div>
  </div>
  <div id="inst-firms-wrap" style="margin-top:20px;">
    <h3>전문 운용사 · 기관 펀드 ({len(firm_insts)}곳)</h3>
    <div class="table-wrap"><table>
      <thead><tr><th>제출 법인명</th><th>CIK</th><th>분류</th><th>제출 현황 · 비고</th></tr></thead>
      <tbody>{firm_rows}</tbody>
    </table></div>
  </div>
</section>
"""
    about_body += _render_common_footer(cfg)
    about_url = f"{base_url}/about.html" if base_url else "about.html"
    about_desc = "월가당의 SEC EDGAR 13F·Form 4 집계 규칙, 21개 추적 법인·CIK 목록, 데이터 범위와 한계를 안내합니다."
    (out_dir / "about.html").write_text(
        _wrap_page(
            f"{site_title} - 설명·기관목록",
            about_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=about_url,
            description=about_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld={"@context": "https://schema.org", "@type": "AboutPage", "name": f"{site_title} - 설명·기관목록", "url": about_url, "inLanguage": "ko", "description": about_desc},
        ),
        encoding="utf-8",
    )

    # 5. characters.html
    crew = characters_cfg.get("characters", {})
    avatar_map = {
        "host": "yuna_explain",
        "prudent_reader": "sera_check",
        "curious_novice": "lua_curious",
        "rule_expert": "hana_guide",
    }
    crew_cards = []
    for role_key, c in crew.items():
        av_key = avatar_map.get(role_key, "yuna_explain")
        desc = c.get("persona") or c.get("description") or ""
        crew_cards.append(f"""<article class="card" style="display:flex; gap:16px; align-items:flex-start;">
  <img class="crew-portrait-lg" src="assets/characters/{av_key}.jpg" alt="{_esc(c.get('name'))} ({_esc(c.get('role'))})" width="128" height="128">
  <div style="flex:1; min-width:0;">
    <h3 style="margin-bottom:6px;">{_esc(c.get('name'))} <span class="role-badge">{_esc(c.get('role'))}</span></h3>
    <p style="margin:0 0 8px 0;">{_esc(desc)}</p>
    <p style="margin:4px 0; font-size:0.86rem;"><strong>허용 역할:</strong> {_esc(', '.join(c.get('allowed_tasks', [])))}</p>
    <p style="margin:4px 0; font-size:0.86rem; color:var(--muted);"><strong>금지 사항:</strong> {_esc(', '.join(c.get('forbidden_tasks', [])))}</p>
  </div>
</article>""")
    char_body = _render_common_header(cfg, "characters.html", updated_str, rollback_banner, stale_banner, collected_13f_kst=latest_13f_kst)
    char_body += f'<h2>크루 소개 (고정 문구로 안내하는 캐릭터)</h2>\n<p class="banner-warn">{_esc(cfg.get("header", {}).get("ai_notice", ""))}</p>\n' + "\n".join(crew_cards)
    char_body += _render_common_footer(cfg)
    char_url = f"{base_url}/characters.html" if base_url else "characters.html"
    char_desc = "월가당 공시 브리핑을 고정 문구로 안내하는 4명의 크루 캐릭터(유나·세라·루아·하나)와 역할·금지 사항을 소개합니다."
    (out_dir / "characters.html").write_text(
        _wrap_page(
            f"{site_title} - 크루 소개",
            char_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=char_url,
            description=char_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld={"@context": "https://schema.org", "@type": "WebPage", "name": f"{site_title} - 크루 소개", "url": char_url, "inLanguage": "ko", "description": char_desc},
        ),
        encoding="utf-8",
    )

    # 6. contact.html (연락처 미설정 시 자리표시자 없이 자동 정정 반영 안내만 표기)
    contact_body = _render_common_header(cfg, "contact.html", updated_str, rollback_banner, stale_banner, collected_13f_kst=latest_13f_kst)
    contact_email = (
        os.environ.get("SITE_CONTACT_EMAIL", "").strip()
        or str(cfg.get("site", {}).get("contact_email") or "").strip()
    )
    is_staging = bool(cfg.get("site", {}).get("is_staging", True))
    contact_email_li = (
        f'    <li><strong>오류 제보 채널:</strong> 운영자 이메일(<code>{html.escape(contact_email)}</code>)로 접수번호(Accession Number)와 함께 제보해 주세요.</li>\n'
        if contact_email
        else ""
    )
    contact_body += f"""
<section class="card">
  <h2>정정·반영 안내</h2>
  <p>본 사이트는 SEC EDGAR 공식 공시(13F-HR, 13F-HR/A, Form 4, Form 4/A)를 기반으로 자동 생성됩니다.</p>
  <ul>
{contact_email_li}    <li><strong>정정 공시 자동 반영:</strong> SEC EDGAR에 정정 서식(Form 4/A, 13F-HR/A)이 접수되면 다음 배치 실행 시 최신 접수번호 기준으로 반영됩니다.</li>
    <li><strong>원문 확인:</strong> 모든 카드와 표에는 SEC EDGAR 공식 원문 링크가 함께 제공되므로 최종 수치는 원문 공시에서 직접 확인하실 수 있습니다.</li>
  </ul>
</section>
<section class="card" id="corrections">
  <h2>정정·반영 이력</h2>
  <table>
    <thead><tr><th>일자</th><th>구분</th><th>내용</th></tr></thead>
    <tbody>
      <tr><td>2026-11-12</td><td>Form 4 귀속 정정</td><td>발행사 임직원 개인 거래(BRK.A 클래스 B 증여 19주)를 (b) 발행사 임직원 거래로 분리 및 기본 비표시 적용</td></tr>
      <tr><td>2026-11-12</td><td>13F 문구 정정</td><td>데이터 변동 리포트 WBD 분할 기준 미충족 상태(draft) 유지 및 이유 비노출 처리</td></tr>
    </tbody>
  </table>
</section>
"""
    contact_body += _render_common_footer(cfg)
    contact_url = f"{base_url}/contact.html" if base_url else "contact.html"
    contact_desc = "SEC EDGAR 정정 공시(Form 4/A, 13F-HR/A) 자동 반영 원칙과 주요 정정 이력을 안내합니다."
    (out_dir / "contact.html").write_text(
        _wrap_page(
            f"{site_title} - 정정·안내",
            contact_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=contact_url,
            description=contact_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld={"@context": "https://schema.org", "@type": "WebPage", "name": f"{site_title} - 정정·안내", "url": contact_url, "inLanguage": "ko", "description": contact_desc},
        ),
        encoding="utf-8",
    )

    # 7. privacy.html (개인정보 처리방침)
    privacy_body = _render_common_header(cfg, "privacy.html", updated_str, rollback_banner, stale_banner, collected_13f_kst=latest_13f_kst)
    privacy_heading = "개인정보 처리방침"
    privacy_lead = "<p>본 서비스는 회원가입·로그인 없이 운영되는 정적 웹 사이트이며, 별도의 개인정보를 수집하거나 저장하지 않습니다.</p>"
    privacy_contact_li = (
        f'    <li><strong>문의처:</strong> <code>{html.escape(contact_email)}</code></li>\n'
        if contact_email
        else ""
    )
    privacy_body += f"""
<section class="card">
  <h2>{privacy_heading}</h2>
  {privacy_lead}
  <ul>
    <li><strong>수집 항목:</strong> 본 정적 웹 사이트는 회원가입이나 로그인을 요구하지 않으며, 별도의 개인정보를 수집하지 않습니다.</li>
    <li><strong>쿠키 및 광고 안내:</strong> 현재 광고 기능은 비활성(<code>enabled: false</code>) 상태입니다. 추후 광고 기능을 활성화할 경우 쿠키 사용 및 동의 안내를 함께 적용합니다.</li>
{privacy_contact_li}  </ul>
</section>
"""
    privacy_body += _render_common_footer(cfg)
    privacy_url = f"{base_url}/privacy.html" if base_url else "privacy.html"
    privacy_desc = "월가당 정적 웹 사이트의 개인정보 비수집 원칙과 쿠키·광고 비활성 상태를 안내합니다."
    (out_dir / "privacy.html").write_text(
        _wrap_page(
            f"{site_title} - 개인정보 처리방침",
            privacy_body,
            is_staging=is_staging,
            allow_indexing=allow_indexing,
            canonical_url=privacy_url,
            description=privacy_desc,
            og_image_url=og_banner_url,
            site_name=site_title,
            json_ld={"@context": "https://schema.org", "@type": "WebPage", "name": f"{site_title} - 개인정보 처리방침", "url": privacy_url, "inLanguage": "ko", "description": privacy_desc},
        ),
        encoding="utf-8",
    )

    # 8. ads.txt, robots.txt & sitemap.xml
    ads_txt = cfg.get("ad_slots", {}).get("ads_txt_content", "# AdSense publisher ID pending policy review\n")
    (out_dir / "ads.txt").write_text(ads_txt, encoding="utf-8")
    is_staging = bool(cfg.get("site", {}).get("is_staging", True))
    sitemap_base = base_url or "https://stsecbriefing43757.z11.web.core.windows.net"
    lastmod_day = updated_str[:10] if len(updated_str) >= 10 else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sitemap_paths = ["index.html", "form4.html", "13f.html"]
    for p_date in all_periods:
        sitemap_paths.append(f"13f/{_quarter_slug(p_date)}.html")
    sitemap_paths.extend(["about.html", "characters.html", "contact.html", "privacy.html"])
    sitemap_entries = "\n".join(
        f"  <url><loc>{_esc(sitemap_base)}/{_esc(sp)}</loc><lastmod>{_esc(lastmod_day)}</lastmod></url>"
        for sp in sitemap_paths
    )
    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{sitemap_entries}\n"
        "</urlset>\n"
    )
    (out_dir / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")

    if is_staging or not allow_indexing:
        robots_txt = "User-agent: *\nDisallow: /\n"
    else:
        robots_txt = f"User-agent: *\nAllow: /\nSitemap: {sitemap_base}/sitemap.xml\n"
    (out_dir / "robots.txt").write_text(robots_txt, encoding="utf-8")

    # 9. Cloudflare Pages _headers (보안 헤더 6종 + 캐시 정책; Azure $web에서는 무해한 정적 텍스트)
    cf_headers = (
        "/*\n"
        "  Strict-Transport-Security: max-age=31536000; includeSubDomains\n"
        "  X-Content-Type-Options: nosniff\n"
        "  X-Frame-Options: DENY\n"
        "  Referrer-Policy: strict-origin-when-cross-origin\n"
        "  Permissions-Policy: camera=(), microphone=(), geolocation=(), interest-cohort=()\n"
        "  Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' https://cdn.jsdelivr.net; script-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'\n"
        "  Cache-Control: public, max-age=300\n"
        "\n"
        "/assets/*\n"
        "  Cache-Control: public, max-age=86400\n"
    )
    (out_dir / "_headers").write_text(cf_headers, encoding="utf-8")

    pages = ["index.html", "form4.html", "13f.html", "about.html", "characters.html", "contact.html", "privacy.html"]
    return {
        "output_dir": str(out_dir),
        "pages": pages,
        "last_updated": updated_str,
        "form4_count": len(alerts_data),
        "13f_all_count": len(topk_all.get("top_items", [])),
        "usd_krw_rate": usd_krw_rate,
        "fx_source": fx_source,
    }


def validate_rendered_html_directory(site_dir: Path, secret_values: Optional[List[str]] = None) -> List[str]:
    """렌더링된 모든 HTML 파일에서 금지 표현, 픽스처 상수, 시크릿 유출, 광고 배치 위반을 검사한다."""
    failures: List[str] = []
    forbidden_cfg = _load_yaml(FORBIDDEN_PATTERNS_PATH)
    cfg = _load_yaml(SITE_CONFIG_PATH)

    # Check ad slot placement rule
    if cfg.get("ad_slots", {}).get("enabled", False):
        failures.append("ad_slots.enabled must be false by default")

    forbidden_terms: List[str] = []
    for key in ("legacy_name_patterns", "role_patterns", "price_and_prediction_patterns", "personal_attribution_patterns"):
        for item in forbidden_cfg.get(key, []):
            if isinstance(item, str) and item.strip():
                forbidden_terms.append(item.strip())

    # Neutral sort check
    forbidden_sort_terms = cfg.get("sorting", {}).get("forbidden_sort_labels", ["인기", "핫", "추천"])

    for html_file in sorted(site_dir.glob("*.html")):
        content = html_file.read_text(encoding="utf-8")
        # 1. Fixture sentinels
        for sent in FIXTURE_SENTINELS:
            if sent in content:
                failures.append(f"{html_file.name}: fixture sentinel detected ({sent})")
        # 2. Forbidden terms (regex or literal)
        for pat in forbidden_terms:
            if re.search(pat, content):
                failures.append(f"{html_file.name}: forbidden pattern matched ({pat})")
        # 3. Forbidden sort labels in 13f.html (check outside the non-advice disclaimer)
        if html_file.name == "13f.html":
            non_advice = cfg.get("header", {}).get("non_advice_notice", "")
            content_no_disclaimer = content.replace(_esc(non_advice), "").replace(non_advice, "")
            for sl in forbidden_sort_terms:
                if sl in content_no_disclaimer:
                    failures.append(f"13f.html: forbidden sort label detected ({sl})")
        # 4. Ad slot between fact-block and source-block
        if re.search(r'class="fact-block".*?data-ad-slot.*?class="source-block"', content, flags=re.DOTALL):
            failures.append(f"{html_file.name}: ad slot placed between fact-block and source-block")
        # 5. Secret leak check
        for sec in (secret_values or []):
            if sec and sec in content:
                failures.append(f"{html_file.name}: secret value leaked into HTML")

    return failures


if __name__ == "__main__":
    summary = build_static_site()
    errs = validate_rendered_html_directory(Path(summary["output_dir"]))
    print(f"Static site built: {summary}")
    print(f"Static HTML validation errors: {len(errs)}")
    if errs:
        for e in errs:
            print("  ERROR:", e)
        raise SystemExit(1)
