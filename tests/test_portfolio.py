from unittest.mock import Mock

from src.services.portfolio_service import PortfolioService


def test_calculate_buy_fee():
    svc = PortfolioService(client=Mock())
    # 1. 整股 10 萬元、全額：100,000 × 0.001425 = 142.5 → 捨去至元 142；6.5 折時 92
    assert svc.calculate_buy_fee(price=100.0, shares=1000, discount=1) == 142.0
    assert svc.calculate_buy_fee(price=100.0, shares=1000, discount=0.65) == 92.0
    # 2. 整股小額：最低 20 元
    assert svc.calculate_buy_fee(price=10.0, shares=1000, discount=0.65) == 20.0
    # 3. 零股：10 元 × 100 股 = 1,000 → 0.926 → 捨去為 0 → 零股最低 1 元
    assert svc.calculate_buy_fee(price=10.0, shares=100, discount=0.65) == 1.0
    # 4. 零股較大金額：600 × 500 = 300,000 → 277.875 → 277
    assert svc.calculate_buy_fee(price=600.0, shares=500, discount=0.65) == 277.0
    # 5. 未指定折數即用全額（華南月退制，成交時不打折）
    assert svc.calculate_buy_fee(price=100.0, shares=1000) == 142.0


# 所有者 2026-12-14 提供的 10 筆華南實際零股買進（成交金額, 對帳單手續費）
HUANAN_ODD_LOT_BUYS = [
    (2120, 1, 3), (152.5, 1, 1), (1005, 1, 1), (90.95, 25, 3), (47.65, 25, 1),
    (158, 5, 1), (2180, 1, 3), (92.85, 20, 2), (46.4, 50, 3), (2005, 1, 2),
]


def test_huanan_statement_fees_match_default():
    """全額 0.1425%、捨去至元、零股最低 1 元，10 筆全部相符（6.5 折只會中 4 筆）。"""
    svc = PortfolioService(client=Mock())
    assert [svc.calculate_buy_fee(p, q) for p, q, _ in HUANAN_ODD_LOT_BUYS] == [
        float(fee) for _, _, fee in HUANAN_ODD_LOT_BUYS]


def test_calculate_sell_fee_and_tax():
    svc = PortfolioService(client=Mock())
    # 股票：手續費 92、證交稅 0.3% = 300
    assert svc.calculate_sell_fee_and_tax(price=100.0, shares=1000, discount=0.65) == (92.0, 300.0)
    # 稅捨去至元：1,125 × 204 × 0.003 = 688.5 → 688
    assert svc.calculate_sell_fee_and_tax(1125.0, 204, 0.65)[1] == 688.0
    # ETF（00 開頭）證交稅 0.1%：50 × 1,000 × 0.001 = 50
    assert svc.calculate_sell_fee_and_tax(50.0, 1000, 0.65, stock_id="0050") == (46.0, 50.0)


def test_trust_trend_calculation():
    svc = PortfolioService(client=Mock())
    # 投信連買測試
    inst_data = [
        {"investor_type": "投信", "net_volume": 500},
        {"investor_type": "外資", "net_volume": -1000},
        {"investor_type": "投信", "net_volume": 200},
        {"investor_type": "投信", "net_volume": 100},
        {"investor_type": "投信", "net_volume": -50},
    ]
    # 應計算前 3 筆投信買超 (500, 200, 100 > 0)
    consecutive = svc._check_trust_trend(inst_data)
    assert consecutive == 3
