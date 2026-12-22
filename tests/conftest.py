"""공용 테스트 픽스처 (tests/conftest.py).

운영 데이터(data/processed/) 변화에 테스트가 흔들리지 않도록
tests/fixtures/facts_mini/ 고정 축약 스냅샷을 제공한다.
"""

from pathlib import Path
import pytest

FIXTURES_MINI_DIR = Path(__file__).resolve().parent / "fixtures" / "facts_mini"


@pytest.fixture
def synth_facts_dir() -> Path:
    """고정 축약 13F 요약(2026-06-30, 2026-09-30) 디렉터리 경로를 반환한다."""
    return FIXTURES_MINI_DIR


@pytest.fixture
def synth_alerts_path() -> Path:
    """고정 축약 Form 4 카드(2건: listed_breaking + issuer_insider) JSON 경로를 반환한다."""
    return FIXTURES_MINI_DIR / "latest_fast_alerts.json"
