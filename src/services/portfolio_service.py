from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from uuid import uuid4
from postgrest.exceptions import APIError
from typing import Any, Dict, List, Optional
import pandas as pd
from supabase import Client

from src.db.client import get_supabase_client

# 費稅規則（所有者 2026-12-14 核定：依華南永昌證券；以 10 筆實際零股買進對帳單驗證）
FEE_RATE = Decimal("0.001425")        # 牌告手續費率 0.1425%
HUANAN_REBATE_DISCOUNT = Decimal("0.65")  # 月退後實際負擔 6.5 折
DEFAULT_FEE_DISCOUNT = Decimal("1")   # 成交時按牌告全額收取；華南 6.5 折為次月退款（月退制），不在單筆扣除
MIN_FEE_BOARD_LOT = Decimal("20")     # 整股每筆最低 20 元
MIN_FEE_ODD_LOT = Decimal("1")        # 零股每筆最低 1 元
STOCK_TAX_RATE = Decimal("0.003")     # 股票證交稅 0.3%
ETF_TAX_RATE = Decimal("0.001")       # ETF 證交稅 0.1%（代號 00 開頭）
BOARD_LOT = 1000
COST_QUANT = Decimal("0.0001")        # 成本與損益保存到小數 4 位
PCT_QUANT = Decimal("0.01")


def _dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _floor_yuan(value: Decimal) -> Decimal:
    """費稅捨去至元（無條件捨去）。"""
    return value.to_integral_value(rounding=ROUND_DOWN)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(COST_QUANT, rounding=ROUND_HALF_UP)


class TradeValidationError(ValueError):
    """提交前拒絕的交易，訊息可供交易表單顯示。"""


class PortfolioService:
    """個人持股庫存管理與損益結算服務 (專為台股交易規則量身打造)

    成本規則（PRD 6.1）：移動加權平均成本，買入手續費計入取得成本；
    賣出按剩餘成本 × 賣出股數 ÷ 持有股數移出成本，出清時移出全部剩餘成本；
    未實現損益 = 市值 − 剩餘成本，預估出清費稅另列，不得重複扣除。
    """

    def __init__(self, client: Optional[Client] = None):
        self.client = client or get_supabase_client()
        self.default_fee_rate = float(FEE_RATE)
        self.default_fee_discount = float(DEFAULT_FEE_DISCOUNT)
        self.tax_rate = float(STOCK_TAX_RATE)

    @staticmethod
    def is_etf(stock_id: Optional[str]) -> bool:
        return bool(stock_id) and str(stock_id).startswith("00")

    @staticmethod
    def tax_rate_for(stock_id: Optional[str]) -> Decimal:
        return ETF_TAX_RATE if PortfolioService.is_etf(stock_id) else STOCK_TAX_RATE

    @staticmethod
    def _fee(price, shares: int, discount) -> Decimal:
        disc = _dec(discount if discount is not None else DEFAULT_FEE_DISCOUNT)
        if not (Decimal("0") < disc <= Decimal("1")):
            raise TradeValidationError("手續費折數須介於 0 與 1 之間。")
        fee = _floor_yuan(_dec(price) * shares * FEE_RATE * disc)
        minimum = MIN_FEE_BOARD_LOT if shares % BOARD_LOT == 0 else MIN_FEE_ODD_LOT
        return max(fee, minimum)

    def calculate_buy_fee(
        self, price: float, shares: int, discount: Optional[float] = None
    ) -> float:
        """計算買進手續費（捨去至元；整股最低 20 元、零股最低 1 元）"""
        return float(self._fee(price, shares, discount))

    def calculate_sell_fee_and_tax(
        self, price: float, shares: int, discount: Optional[float] = None,
        stock_id: Optional[str] = None,
    ) -> tuple[float, float]:
        """計算賣出手續費與證交稅（股票 0.3%、ETF 0.1%，皆捨去至元）"""
        fee = self._fee(price, shares, discount)
        tax = _floor_yuan(_dec(price) * shares * self.tax_rate_for(stock_id))
        return float(fee), float(tax)

    # -------------------------------------------------------------
    # 庫存查詢與即時損益估算
    # -------------------------------------------------------------
    def get_holdings_summary(self) -> List[Dict[str, Any]]:
        """
        取得當前持股清單並整合最新報價、損益與新手技術/籌碼診斷
        """
        holdings_res = self.client.table("holdings").select("*").execute()
        holdings = holdings_res.data or []
        if not holdings:
            return []

        summary = []
        for h in holdings:
            stock_id = h["stock_id"]
            shares = int(h["shares"])
            cost_price = float(h["cost_price"])
            cost_total_raw = h.get("cost_total")
            cost_total_dec = (
                _dec(cost_total_raw) if cost_total_raw is not None
                else _dec(h["cost_price"]) * shares
            )

            # 抓取該股票基本資料
            stock_info = (
                self.client.table("stocks")
                .select("stock_name, market_type, industry_category")
                .eq("stock_id", stock_id)
                .execute()
            )
            s_name = (
                stock_info.data[0]["stock_name"]
                if stock_info.data
                else stock_id
            )
            industry = (
                stock_info.data[0]["industry_category"]
                if stock_info.data
                else "未知"
            )

            # 抓取最近 25 個交易日歷史日K行情 (用以計算 MA20 月線與今日漲跌)
            quotes_res = (
                self.client.table("daily_quotes")
                .select("date, close, open, high, low, volume, spread, change_percent")
                .eq("stock_id", stock_id)
                .order("date", desc=True)
                .limit(25)
                .execute()
            )
            quotes = quotes_res.data or []

            current_price = cost_price
            today_change = 0.0
            today_change_percent = 0.0
            ma20 = None
            above_ma20 = True

            if quotes:
                current_price = float(quotes[0]["close"])
                today_change = float(quotes[0].get("spread") or 0.0)
                today_change_percent = float(quotes[0].get("change_percent") or 0.0)

                # 計算 20 日均線 (月線，新手最關鍵的多空分水嶺)
                closes = [float(q["close"]) for q in quotes if q.get("close")]
                if len(closes) >= 20:
                    ma20 = round(sum(closes[:20]) / 20.0, 2)
                    above_ma20 = current_price >= ma20

            # 抓取法人買賣超 (最近 5 天外資與投信動態)
            inst_res = (
                self.client.table("institutional_investors")
                .select("date, investor_type, net_volume")
                .eq("stock_id", stock_id)
                .order("date", desc=True)
                .limit(10)
                .execute()
            )
            inst_data = inst_res.data or []
            trust_consecutive_buy = self._check_trust_trend(inst_data)

            # 計算市值與損益：未實現 = 市值 − 剩餘成本（含買入手續費）
            market_value = current_price * shares
            cost_total = float(cost_total_dec)
            unrealized_pnl = float(_dec(current_price) * shares - cost_total_dec)
            unrealized_roi = (
                (unrealized_pnl / cost_total * 100) if cost_total > 0 else 0.0
            )
            # 預估出清費稅另列，不混入未實現損益
            est_fee, est_tax = self.calculate_sell_fee_and_tax(
                current_price, shares, stock_id=stock_id
            )
            est_net_pnl = unrealized_pnl - est_fee - est_tax

            # 診斷警報 (專為新手設計的自動守護邏輯)
            diagnostics = []
            stop_loss = (
                float(h["stop_loss_price"]) if h.get("stop_loss_price") else round(cost_price * 0.92, 2)
            )

            if current_price <= stop_loss:
                diagnostics.append(
                    {"type": "danger", "text": f"🚨 觸及停損警戒線 ({stop_loss}元)"}
                )
            elif not above_ma20 and ma20:
                diagnostics.append(
                    {"type": "warning", "text": f"⚠️ 跌破月線 MA20 ({ma20}元)"}
                )
            else:
                diagnostics.append(
                    {"type": "success", "text": "✓ 站上月線 (偏多格局)"}
                )

            if trust_consecutive_buy >= 3:
                diagnostics.append(
                    {"type": "highlight", "text": f"🔥 投信連買 {trust_consecutive_buy} 天"}
                )

            summary.append(
                {
                    "holding_id": h["id"],
                    "stock_id": stock_id,
                    "stock_name": s_name,
                    "industry": industry,
                    "shares": shares,
                    "cost_price": cost_price,
                    "current_price": current_price,
                    "market_value": round(market_value),
                    "cost_total": round(cost_total),
                    "today_change": today_change,
                    "today_change_percent": today_change_percent,
                    "unrealized_pnl": round(unrealized_pnl),
                    "unrealized_roi": round(unrealized_roi, 2),
                    "est_exit_fee": est_fee,
                    "est_exit_tax": est_tax,
                    "est_net_pnl": round(est_net_pnl),
                    "stop_loss_price": stop_loss,
                    "take_profit_price": h.get("take_profit_price"),
                    "ma20": ma20,
                    "diagnostics": diagnostics,
                    "notes": h.get("notes") or "",
                }
            )

        return summary

    def _check_trust_trend(self, inst_data: list) -> int:
        """檢查投信近期連續買超天數"""
        trust_buys = [
            d for d in inst_data if d.get("investor_type") == "投信"
        ]
        consecutive = 0
        for item in trust_buys:
            if (item.get("net_volume") or 0) > 0:
                consecutive += 1
            else:
                break
        return consecutive

    # -------------------------------------------------------------
    # 總體帳戶 KPI 統計
    # -------------------------------------------------------------
    def get_portfolio_kpis(self) -> Dict[str, Any]:
        """計算頂部四大核心 KPI 指標"""
        holdings = self.get_holdings_summary()

        total_market_value = sum(h["market_value"] for h in holdings)
        total_cost = sum(h["cost_total"] for h in holdings)
        total_unrealized_pnl = sum(h["unrealized_pnl"] for h in holdings)
        total_unrealized_roi = (
            (total_unrealized_pnl / total_cost * 100) if total_cost > 0 else 0.0
        )

        # 查詢歷史已實現損益
        tx_res = (
            self.client.table("transactions")
            .select("realized_pnl, action")
            .eq("action", "SELL")
            .execute()
        )
        sell_txs = tx_res.data or []
        total_realized_pnl = sum(
            float(t["realized_pnl"] or 0) for t in sell_txs
        )
        rebate_res = (
            self.client.table("fee_rebates")
            .select("amount, applied_to")
            .eq("applied_to", "realized")
            .execute()
        )
        total_realized_pnl += sum(float(r["amount"]) for r in (rebate_res.data or []))
        win_trades = sum(
            1 for t in sell_txs if float(t["realized_pnl"] or 0) > 0
        )
        total_trades = len(sell_txs)
        win_rate = (
            (win_trades / total_trades * 100) if total_trades > 0 else 0.0
        )

        return {
            "total_market_value": round(total_market_value),
            "total_cost": round(total_cost),
            "total_unrealized_pnl": round(total_unrealized_pnl),
            "total_unrealized_roi": round(total_unrealized_roi, 2),
            "total_realized_pnl": round(total_realized_pnl),
            "win_rate": round(win_rate, 1),
            "total_trades": total_trades,
            "holdings_count": len(holdings),
        }

    # -------------------------------------------------------------
    # 買進與賣出交易記帳邏輯
    # -------------------------------------------------------------
    def record_buy(
        self, stock_id: str, transacted_at: str, price: float, shares: int,
        fee_discount: float = 1.0, notes: str = "", *, request_id: Optional[str] = None,
        actual_fee: Optional[float] = None,
    ) -> Dict[str, Any]:
        return self._record_trade("BUY", stock_id, transacted_at, price, shares,
                                  fee_discount, notes, request_id, actual_fee, None)

    def record_sell(
        self, stock_id: str, transacted_at: str, price: float, shares: int,
        fee_discount: float = 1.0, notes: str = "", *, request_id: Optional[str] = None,
        actual_fee: Optional[float] = None, actual_tax: Optional[float] = None,
    ) -> Dict[str, Any]:
        return self._record_trade("SELL", stock_id, transacted_at, price, shares,
                                  fee_discount, notes, request_id, actual_fee, actual_tax)

    @staticmethod
    def _actual(value, label) -> Optional[Decimal]:
        if value is None:
            return None
        amount = _dec(value)
        if amount < 0 or amount != amount.quantize(PCT_QUANT):
            raise TradeValidationError(f"實付{label}須為不小於 0、最多兩位小數的金額。")
        return amount

    def _record_trade(self, action, stock_id, transacted_at, price, shares, discount, notes,
                      request_id, actual_fee=None, actual_tax=None):
        p, q = _dec(price), int(shares)
        amount = p * q
        fee_in, tax_in = self._actual(actual_fee, "手續費"), self._actual(actual_tax, "證交稅")
        if action == "BUY":
            fee = fee_in if fee_in is not None else self._fee(price, q, discount)
            tax = Decimal("0")
            total = amount + fee
        else:
            fee = fee_in if fee_in is not None else self._fee(price, q, discount)
            tax = tax_in if tax_in is not None else _floor_yuan(amount * self.tax_rate_for(stock_id))
            total = amount - fee - tax
        fee_source = "actual" if (fee_in is not None or tax_in is not None) else "estimated"

        params = {
            "p_request_id": request_id or str(uuid4()), "p_stock_id": stock_id,
            "p_action": action, "p_date": transacted_at, "p_price": price,
            "p_shares": q, "p_discount": discount, "p_notes": notes,
            "p_fee": float(fee), "p_tax": float(tax), "p_total": float(total),
            "p_fee_source": fee_source,
            "p_stop": float((p * Decimal("0.92")).quantize(PCT_QUANT, rounding=ROUND_HALF_UP)),
        }
        held_shares, held_total = 0, None
        for _ in range(6):
            pnl, roi, removed = Decimal("0"), Decimal("0"), Decimal("0")
            held = _dec(held_total) if held_shares else Decimal("0")
            if action == "BUY":
                new_total = _q4(held + total)
                new_shares = held_shares + q
            elif held_shares:
                removed = held if q >= held_shares else _q4(held * q / held_shares)
                new_total = held - removed
                new_shares = held_shares - q
                pnl = total - removed
                roi = (pnl / removed * 100).quantize(PCT_QUANT, rounding=ROUND_HALF_UP) if removed > 0 else Decimal("0")
            else:
                new_total, new_shares = Decimal("0"), 0
            avg = _q4(new_total / new_shares) if new_shares > 0 else Decimal("0")
            try:
                result = self.client.rpc("ninja_record_trade", {
                    **params, "p_expected_shares": held_shares,
                    "p_expected_cost_total": held_total,
                    "p_cost_total": float(new_total), "p_cost": float(avg),
                    "p_cost_removed": float(removed),
                    "p_pnl": float(_q4(pnl)), "p_roi": float(roi),
                }).execute().data
            except APIError as exc:
                messages = {
                    "NS001": f"您目前並未持有 {stock_id}，無法進行賣出！",
                    "NS002": f"賣出股數 ({shares}) 超過目前在庫持股數！",
                    "NS003": "此筆已用其他內容入帳，請核對交易帳本後再建立下一筆。",
                    "NS004": "請檢查交易動作、成交價格及股數。",
                }
                if exc.code in messages:
                    raise TradeValidationError(messages[exc.code]) from exc
                raise
            if result["status"] == "success":
                return result
            if result["status"] != "requote":
                raise RuntimeError("Unexpected trade response")
            held_shares = int(result["shares"] or 0)
            held_total = float(result["cost_total"]) if held_shares else None
        raise TradeValidationError("持股持續變動，請使用同一筆表單再次送出。")

    # -------------------------------------------------------------
    # 手續費月退（沖減成本）
    # -------------------------------------------------------------
    def estimate_fee_rebates(self, transactions: List[Dict[str, Any]],
                             discount: float = float(HUANAN_REBATE_DISCOUNT)) -> Dict[str, float]:
        """依每筆全額手續費與折後手續費之差，估算各股應退金額，供核對月退明細。"""
        out: Dict[str, Decimal] = {}
        for t in transactions:
            full = _dec(t["fee"])
            net = self._fee(t["price"], int(t["shares"]), discount)
            out[t["stock_id"]] = out.get(t["stock_id"], Decimal("0")) + max(full - net, Decimal("0"))
        return {k: float(v) for k, v in out.items() if v > 0}

    def record_fee_rebate(self, stock_id: str, received_at: str, amount: float, notes: str = "",
                          *, request_id: Optional[str] = None) -> Dict[str, Any]:
        """記錄華南月退手續費：持有中沖減剩餘成本，已出清則計入已實現損益。"""
        value = self._actual(amount, "退款")
        if value is None or value <= 0:
            raise TradeValidationError("退款金額須大於 0。")
        try:
            return self.client.rpc("ninja_record_fee_rebate", {
                "p_request_id": request_id or str(uuid4()), "p_stock_id": stock_id,
                "p_date": received_at, "p_amount": float(value), "p_notes": notes,
            }).execute().data
        except APIError as exc:
            messages = {
                "NS003": "此筆退款已用其他內容入帳，請核對後再建立下一筆。",
                "NS004": "退款金額不可大於或等於該股剩餘成本。",
            }
            if exc.code in messages:
                raise TradeValidationError(messages[exc.code]) from exc
            raise

    def get_transactions_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """取得歷史買賣交易記錄"""
        res = (
            self.client.table("transactions")
            .select("*, stocks(stock_name)")
            .order("transacted_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []
