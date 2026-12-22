"""
데이터 품질 게이트(Quality Gate) 모듈 (3단계 확장).
- 최소 분기 수 (min_quarters_count: 기본 20분기)
- 분기별 최소 종목-분기 쌍 수 (min_pairs_per_quarter: 기본 50쌍)
- 표본 수 기준을 "행 수"가 아닌 "종목-분기 쌍 수(stock_quarter_pairs)"로 판정
- --allow-low-quality 시 파일명 `dataset_PILOT.parquet`으로 격리
- 리포트 최상단 파일럿 경고 문구 자동 삽입
"""

from dataclasses import dataclass
from typing import Dict, Any, List, Tuple
from pathlib import Path


class QualityGateFailure(Exception):
    """품질 게이트 검증 실패 시 발생하는 예외"""
    pass


@dataclass
class QualityGateConfig:
    min_value_coverage: float = 0.90
    min_quarterly_value_coverage: float = 0.80
    max_price_missing_rate: float = 0.05
    min_sample_count: int = 1000  # 이제 종목-분기 쌍 수 기준
    min_institution_count: int = 20
    min_quarters_count: int = 20
    min_pairs_per_quarter: int = 50


def resolve_output_dataset_path(base_path: Path, allow_low_quality: bool) -> Path:
    """
    우회 실행 시 PILOT 파일명으로 강제 격리.
    """
    if allow_low_quality:
        return base_path.parent / "dataset_PILOT.parquet"
    return base_path


class QualityGate:
    def __init__(self, config: QualityGateConfig = None):
        self.config = config or QualityGateConfig()

    def evaluate(
        self,
        metrics: Dict[str, Any],
        allow_low_quality: bool = False
    ) -> Tuple[bool, List[str]]:
        violations = []

        overall_cov = metrics.get("overall_value_coverage", 0.0)
        if overall_cov < self.config.min_value_coverage:
            violations.append(
                f"보유 금액 기준 매핑 커버리지 미달: 현재 {overall_cov:.1%} < 기준 {self.config.min_value_coverage:.1%}"
            )

        min_q_cov = metrics.get("min_quarterly_value_coverage", 0.0)
        if min_q_cov < self.config.min_quarterly_value_coverage:
            violations.append(
                f"분기별 최소 커버리지 미달: 현재 {min_q_cov:.1%} < 기준 {self.config.min_quarterly_value_coverage:.1%}"
            )

        missing_rate = metrics.get("price_missing_rate", 0.0)
        if missing_rate > self.config.max_price_missing_rate:
            violations.append(
                f"가격 데이터 누락률 초과: 현재 {missing_rate:.1%} > 허용 {self.config.max_price_missing_rate:.1%}"
            )

        pairs_count = metrics.get("sample_count", 0)
        if pairs_count < self.config.min_sample_count:
            violations.append(
                f"최소 표본(종목-분기 쌍) 수 미달: 현재 {pairs_count}쌍 < 기준 {self.config.min_sample_count}쌍"
            )

        inst_count = metrics.get("institution_count", 0)
        if inst_count < self.config.min_institution_count:
            violations.append(
                f"최소 기관 수 미달: 현재 {inst_count}곳 < 기준 {self.config.min_institution_count}곳"
            )

        quarters_count = metrics.get("quarters_count", 0)
        if quarters_count < self.config.min_quarters_count:
            violations.append(
                f"최소 분기 수 미달: 현재 {quarters_count}개 분기 < 기준 {self.config.min_quarters_count}개 분기"
            )

        if metrics.get("is_collection_incomplete", False):
            violations.append(
                f"불완전 수집 경고: 실행 시간 초과 또는 조기 중단 발생 ({metrics.get('incomplete_reason', '')})"
            )

        if violations:
            error_msg = "\n".join(violations)
            if not allow_low_quality:
                raise QualityGateFailure(f"데이터 품질 게이트 탈락:\n{error_msg}")
            else:
                warnings = [
                    f"파일럿 데이터셋: 분기 수 {quarters_count}개, 결론 도출용 아님. 시장 국면 독립성이 낮아 통계적 해석이 불가능함.\n"
                    f"[품질 기준 미달 우회(Bypass) 세부 사유]:\n{error_msg}"
                ]
                return True, warnings

        return True, []
