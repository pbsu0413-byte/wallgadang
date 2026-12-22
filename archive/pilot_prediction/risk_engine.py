"""
규칙 기반 리스크 관리 엔진 모듈:
LLM이나 모델의 확률 예측값과 상관없이 하드코딩된 규칙으로
단일 종목 최대 비중 한도, 최대 보유 종목 수, 손절(Stop-Loss), 수수료 반영을 집행합니다.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class OrderSignal:
    ticker: str
    target_prob: float
    current_price: float
    desired_value: float


@dataclass
class ApprovedOrder:
    ticker: str
    action: str  # "BUY" or "SELL"
    shares: int
    price: float
    reason: str


@dataclass
class Position:
    ticker: str
    shares: int
    entry_price: float
    cost_basis: float


class RiskEngine:
    def __init__(
        self,
        initial_equity: float,
        max_position_pct: float = 0.10,
        max_open_positions: int = 5,
        stop_loss_pct: float = 0.08,
        fee_rate: float = 0.001
    ):
        self.equity = initial_equity
        self.max_position_pct = max_position_pct
        self.max_open_positions = max_open_positions
        self.stop_loss_pct = stop_loss_pct
        self.fee_rate = fee_rate
        self.open_positions: Dict[str, Position] = {}

    def evaluate_entry_signal(self, signal: OrderSignal) -> Optional[ApprovedOrder]:
        """
        신규 매수 신호 심사:
        1. 이미 보유 중인 종목인지 확인
        2. 최대 동시 보유 종목 수 초과 시 차단
        3. 1회/단일 종목 최대 투자 비중(equity * max_position_pct)으로 주문 금액 제한
        """
        if signal.ticker in self.open_positions:
            return None

        if len(self.open_positions) >= self.max_open_positions:
            return None

        max_alloc = self.equity * self.max_position_pct
        allocated_val = min(signal.desired_value, max_alloc)
        
        if signal.current_price <= 0:
            return None

        shares = int(allocated_val // signal.current_price)
        if shares <= 0:
            return None

        return ApprovedOrder(
            ticker=signal.ticker,
            action="BUY",
            shares=shares,
            price=signal.current_price,
            reason="MODEL_SIGNAL_APPROVED"
        )

    def check_exit_conditions(self, current_prices: Dict[str, float]) -> List[ApprovedOrder]:
        """
        보유 종목에 대한 가격을 검사하여 손절(Stop-loss) 주문 발행.
        """
        orders: List[ApprovedOrder] = []
        for ticker, pos in list(self.open_positions.items()):
            if ticker in current_prices:
                cur_price = current_prices[ticker]
                ret = (cur_price - pos.entry_price) / pos.entry_price
                if ret <= -self.stop_loss_pct:
                    orders.append(
                        ApprovedOrder(
                            ticker=ticker,
                            action="SELL",
                            shares=pos.shares,
                            price=cur_price,
                            reason="STOP_LOSS"
                        )
                    )
        return orders
