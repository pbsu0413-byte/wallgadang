import pytest
from src.risk_engine import RiskEngine, OrderSignal, Position

def test_risk_engine_enforces_max_position_size():
    """
    단일 종목 최대 비중 한도(예: 10%)를 초과하지 않도록 수량을 축소하는지 검증
    """
    portfolio_equity = 100000.0  # $100,000
    engine = RiskEngine(
        initial_equity=portfolio_equity,
        max_position_pct=0.10,  # 종목당 최대 10% = $10,000
        max_open_positions=5,
        stop_loss_pct=0.08,     # 손절 8%
        fee_rate=0.001          # 거래당 편도 0.1% 수수료
    )
    
    # 모델 확률이 매우 높아 $20,000어치를 사고 싶어 하는 신호
    raw_signal = OrderSignal(
        ticker="AAPL",
        target_prob=0.85,
        current_price=200.0,
        desired_value=20000.0
    )
    
    approved_order = engine.evaluate_entry_signal(raw_signal)
    assert approved_order is not None
    # 10% 한도인 $10,000에 맞춰서 최대 50주까지만 승인되어야 함
    assert approved_order.shares * approved_order.price <= 10000.0
    assert approved_order.shares == 50

def test_risk_engine_blocks_when_max_positions_reached():
    """
    최대 오픈 포지션 수(예: 5개) 초과 시 신규 진입 차단 검증
    """
    engine = RiskEngine(
        initial_equity=100000.0,
        max_position_pct=0.10,
        max_open_positions=2,
        stop_loss_pct=0.08,
        fee_rate=0.001
    )
    # 이미 2종목 보유 중
    engine.open_positions["MSFT"] = Position("MSFT", 50, 200.0, 10000.0)
    engine.open_positions["GOOGL"] = Position("GOOGL", 50, 200.0, 10000.0)
    
    raw_signal = OrderSignal("AAPL", 0.80, 150.0, 10000.0)
    approved_order = engine.evaluate_entry_signal(raw_signal)
    
    assert approved_order is None  # 포지션 한도 도달로 진입 기각

def test_risk_engine_triggers_stop_loss():
    """
    손절 기준(-8%) 도달 시 강제 청산 주문 생성 검증
    """
    engine = RiskEngine(
        initial_equity=100000.0,
        max_position_pct=0.10,
        max_open_positions=5,
        stop_loss_pct=0.08,
        fee_rate=0.001
    )
    engine.open_positions["AAPL"] = Position("AAPL", 50, 100.0, 5000.0)
    
    # 주가가 $91.0 (-9% 하락)로 진입
    exit_orders = engine.check_exit_conditions({"AAPL": 91.0})
    assert len(exit_orders) == 1
    assert exit_orders[0].ticker == "AAPL"
    assert exit_orders[0].action == "SELL"
    assert exit_orders[0].reason == "STOP_LOSS"
