"""含費加權成本與未實現口徑（T-01 D1–D9）。假 RPC 依 007_fee_inclusive_cost.sql 的部位與檢核邏輯。"""
from decimal import Decimal
import random

import pytest

from src.services.portfolio_service import PortfolioService, TradeValidationError


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, rows):
        self.rows = list(rows)

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.rows = [r for r in self.rows if r.get(col) == val]
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    def execute(self):
        return _Resp(self.rows)


class LedgerClient:
    def __init__(self):
        self.holdings, self.transactions, self.quotes, self.rebates = {}, [], {}, []

    def table(self, name):
        rows = {
            "holdings": lambda: self.holdings.values(),
            "stocks": lambda: [{"stock_id": s, "stock_name": s, "industry_category": "合成"} for s in self.holdings],
            "daily_quotes": lambda: [{"stock_id": s, "date": "2026-12-12", "close": p} for s, p in self.quotes.items()],
            "institutional_investors": lambda: [],
            "transactions": lambda: self.transactions,
            "fee_rebates": lambda: self.rebates,
        }[name]()
        return _Query(rows)

    def rpc(self, name, p):
        handler = {"ninja_record_trade": self._record, "ninja_record_fee_rebate": self._rebate}[name]
        return type("Call", (), {"execute": lambda _self: _Resp(handler(p))})()

    def _rebate(self, p):
        """依 007 ninja_record_fee_rebate：持有中沖減成本，已出清計入已實現。"""
        from postgrest.exceptions import APIError
        amount = Decimal(str(p["p_amount"]))
        pos = self.holdings.get(p["p_stock_id"])
        if pos is not None:
            total = Decimal(str(pos["cost_total"]))
            if amount >= total:
                raise APIError({"code": "NS004", "message": "rebate exceeds cost", "details": "", "hint": ""})
            new_total = total - amount
            pos.update(cost_total=float(new_total),
                       cost_price=float((new_total / pos["shares"]).quantize(Decimal("0.0001"))))
            applied = "cost"
        else:
            applied = "realized"
        self.rebates.append({"stock_id": p["p_stock_id"], "amount": float(amount), "applied_to": applied})
        return {"status": "success", "stock_id": p["p_stock_id"], "applied_to": applied, "amount": float(amount)}

    def _record(self, p):
        D = lambda x: None if x is None else Decimal(str(x))
        pos = self.holdings.get(p["p_stock_id"])
        if p["p_action"] == "SELL" and (pos is None or p["p_shares"] > pos["shares"]):
            raise AssertionError("oversell in synthetic ledger")
        cur_total = D(pos["cost_total"]) if pos else None
        if (pos["shares"] if pos else 0) != p["p_expected_shares"] or cur_total != D(p["p_expected_cost_total"]):
            return {"status": "requote", "shares": pos["shares"] if pos else None,
                    "cost_total": pos["cost_total"] if pos else None}
        # 007 的帳務恆等式檢核
        if p["p_action"] == "BUY":
            assert D(p["p_cost_total"]) == (cur_total or 0) + D(p["p_total"])
        else:
            assert D(p["p_cost_total"]) == cur_total - D(p["p_cost_removed"])
            assert D(p["p_pnl"]) == D(p["p_total"]) - D(p["p_cost_removed"])
            if p["p_shares"] == pos["shares"]:
                assert D(p["p_cost_total"]) == 0
        self.transactions.append({**p, "action": p["p_action"], "realized_pnl": p["p_pnl"]})
        sid = p["p_stock_id"]
        if p["p_action"] == "BUY":
            if pos is None:
                self.holdings[sid] = {"id": sid, "stock_id": sid, "shares": 0, "stop_loss_price": p["p_stop"]}
            h = self.holdings[sid]
            h.update(shares=h["shares"] + p["p_shares"], cost_price=p["p_cost"], cost_total=p["p_cost_total"])
        else:
            remaining = pos["shares"] - p["p_shares"]
            if remaining == 0:
                del self.holdings[sid]
            else:
                pos.update(shares=remaining, cost_price=p["p_cost"], cost_total=p["p_cost_total"])
        out = {"status": "success", "stock_id": sid, "action": p["p_action"]}
        if p["p_action"] == "SELL":
            out.update(realized_pnl=p["p_pnl"], realized_roi=p["p_roi"])
        return out


def service():
    client = LedgerClient()
    return PortfolioService(client=client), client


def test_prd_example_one_total_680():
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 100, 100, actual_fee=0)
    res = svc.record_sell("2330", "2026-12-02", 110, 40, actual_fee=20, actual_tax=0)
    assert res["realized_pnl"] == 380
    assert client.holdings["2330"]["cost_total"] == 6000
    client.quotes["2330"] = 105
    h = svc.get_holdings_summary()[0]
    assert h["unrealized_pnl"] == 300
    assert res["realized_pnl"] + h["unrealized_pnl"] == 680


def test_prd_example_two_avg_110_1_realized_965():
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 100, 100, actual_fee=10)
    svc.record_buy("2330", "2026-12-01", 120, 100, actual_fee=10)
    assert client.holdings["2330"]["cost_total"] == 22020
    assert client.holdings["2330"]["cost_price"] == 110.1
    res = svc.record_sell("2330", "2026-12-02", 130, 50, actual_fee=30, actual_tax=0)
    assert res["realized_pnl"] == 965
    assert client.holdings["2330"]["cost_total"] == 16515


def test_unrealized_excludes_estimated_exit_costs():
    """NS-10：60 股、成本 6,000、現價 105 → 未實現 300；預估出清費稅另列。"""
    svc, client = service()
    client.holdings["2330"] = {"id": 1, "stock_id": "2330", "shares": 60,
                               "cost_price": 100.0, "cost_total": 6000.0}
    client.quotes["2330"] = 105
    h = svc.get_holdings_summary()[0]
    assert h["unrealized_pnl"] == 300
    # 零股 6,300 元：費 8.98 → 8（全額、捨去）、稅 18.9 → 18
    assert (h["est_exit_fee"], h["est_exit_tax"], h["est_net_pnl"]) == (8.0, 18.0, 274)


def test_buy_fees_enter_cost_concurrency_example():
    """隔離併發例改為含費：(500 + 525 + 40) / 10 = 106.50。"""
    svc, client = service()
    svc.record_buy("BOTH", "2026-01-02", 100, 5, actual_fee=20)
    svc.record_buy("BOTH", "2026-01-02", 105, 5, actual_fee=20)
    assert client.holdings["BOTH"]["cost_price"] == 106.5
    assert client.holdings["BOTH"]["cost_total"] == 1065


def test_actual_fee_validation():
    svc, _ = service()
    with pytest.raises(TradeValidationError):
        svc.record_buy("2330", "2026-12-01", 100, 10, actual_fee=-1)
    with pytest.raises(TradeValidationError):
        svc.record_buy("2330", "2026-12-01", 100, 10, actual_fee=1.005)
    with pytest.raises(TradeValidationError):
        svc.record_buy("2330", "2026-12-01", 100, 10, fee_discount=0)


def test_fee_source_recorded():
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 100, 10)
    svc.record_buy("2330", "2026-12-01", 100, 10, actual_fee=3)
    assert [t["p_fee_source"] for t in client.transactions] == ["estimated", "actual"]


def test_thousand_odd_lot_sequences_reconcile_to_cash():
    """千次零股隨機序列：全部出清後累積已實現 = 現金淨額，剩餘成本歸零。"""
    rng = random.Random(20261213)
    for run in range(1000):
        svc, client = service()
        sid = "0050" if run % 5 == 0 else "2330"
        shares, cash, realized = 0, Decimal(0), Decimal(0)
        for _ in range(rng.randint(4, 12)):
            price = round(rng.uniform(10, 900), 1)
            if shares == 0 or rng.random() < 0.55:
                q = rng.randint(1, 999)
                svc.record_buy(sid, "2026-12-01", price, q)
                shares += q
                cash -= Decimal(str(client.transactions[-1]["p_total"]))
            else:
                q = rng.randint(1, shares)
                res = svc.record_sell(sid, "2026-12-01", price, q)
                shares -= q
                cash += Decimal(str(client.transactions[-1]["p_total"]))
                realized += Decimal(str(res["realized_pnl"]))
        if shares:
            res = svc.record_sell(sid, "2026-12-02", 100.0, shares)
            cash += Decimal(str(client.transactions[-1]["p_total"]))
            realized += Decimal(str(res["realized_pnl"]))
        assert sid not in client.holdings
        assert realized == cash, run


def test_rebate_reduces_cost_of_open_position():
    """月退沖減成本：零股買 100 股 × 100（全額費 14）→ 退 5 元 → 成本 10,009。"""
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 100, 100)
    assert client.holdings["2330"]["cost_total"] == 10014
    res = svc.record_fee_rebate("2330", "2027-01-20", 5)
    assert res["applied_to"] == "cost"
    assert client.holdings["2330"]["cost_total"] == 10009
    assert client.holdings["2330"]["cost_price"] == 100.09
    # 之後出清：淨收 11,000 − 15 − 33 = 10,952；已實現 = 10,952 − 10,009 = 943
    assert svc.record_sell("2330", "2027-01-21", 110, 100)["realized_pnl"] == 943


def test_rebate_after_exit_counts_as_realized():
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 100, 100)
    sell = svc.record_sell("2330", "2026-12-02", 110, 100)
    assert svc.record_fee_rebate("2330", "2027-01-20", 10)["applied_to"] == "realized"
    assert svc.get_portfolio_kpis()["total_realized_pnl"] == round(sell["realized_pnl"] + 10)


def test_rebate_validation():
    svc, client = service()
    svc.record_buy("2330", "2026-12-01", 10, 1)  # 成本 11
    for bad in (0, -1, 1.005, 11):
        with pytest.raises(TradeValidationError):
            svc.record_fee_rebate("2330", "2027-01-20", bad)


def test_estimate_rebate_for_owner_statement_trades():
    """所有者 10 筆華南零股買進：全額費合計 20，6.5 折後合計 13 → 預估月退 7 元。"""
    from tests.test_portfolio import HUANAN_ODD_LOT_BUYS
    svc, _ = service()
    txs = [{"stock_id": "X", "price": p, "shares": q, "fee": fee} for p, q, fee in HUANAN_ODD_LOT_BUYS]
    assert svc.estimate_fee_rebates(txs) == {"X": 7.0}
