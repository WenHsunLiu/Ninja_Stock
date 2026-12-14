from datetime import date, datetime
from decimal import Decimal

from src.services import ledger_sync as ls

CASH = "華南銀行＋中國信託"

EXPORT = {
    "trades": [
        {"id": "aaaaaaaa-1111-2222-3333-444444444444", "date": "2026-12-10", "action": "BUY",
         "stock_id": "2330", "stock_name": "台積電", "shares": 5, "price": "1000.00",
         "fee": "7.00", "tax": "0", "total_amount": "5007.00", "realized_pnl": "0"},
        {"id": "bbbbbbbb-1111-2222-3333-444444444444", "date": "2026-12-12", "action": "SELL",
         "stock_id": "2330", "stock_name": "台積電", "shares": 2, "price": "1100.00",
         "fee": "3.00", "tax": "6.00", "total_amount": "2191.00", "realized_pnl": "188.2000"},
        {"id": "cccccccc-1111-2222-3333-444444444444", "date": "2026-12-11", "action": "BUY",
         "stock_id": "00878", "stock_name": "國泰永續高股息", "shares": 100, "price": "22.35",
         "fee": "3.00", "tax": "0", "total_amount": "2238.00", "realized_pnl": "0"},
    ],
    "rebates": [
        {"id": "dddddddd-1111-2222-3333-444444444444", "date": "2026-12-20",
         "stock_id": "2330", "stock_name": "台積電", "amount": "2.00"},
    ],
    "holdings": [
        {"stock_id": "00878", "stock_name": "國泰永續高股息", "shares": 100,
         "cost_total": "2238.0000", "close": "22.50", "close_date": "2026-12-12"},
        {"stock_id": "2330", "stock_name": "台積電", "shares": 3,
         "cost_total": "3002.8000", "close": "1080.00", "close_date": "2026-12-13"},
    ],
}


class FakeSheets:
    def __init__(self, trades_rows):
        self.titles = ["02｜交易紀錄", "05｜資產與負債管理"]
        self.trades = [list(r) for r in trades_rows]   # 02!A6:H
        self.sync = []
        self.writes = []

    def sheet_titles(self):
        return list(self.titles)

    def add_sheet(self, title):
        self.titles.append(title)

    def get_values(self, a1):
        assert a1 == "'02｜交易紀錄'!A6:H"
        return [list(r) for r in self.trades]

    def update_values(self, a1, rows):
        self.writes.append(a1)
        if a1.startswith("'02｜交易紀錄'"):
            start = int(a1.split("!A")[1].split(":")[0])
            assert start == 6 + len(self.trades), "必須接在最後一列之後"
            self.trades.extend(rows)
        else:
            self.sync = rows

    def clear(self, a1):
        self.sync = []


MANUAL = [["2026/12/01", "支出", "飲食", "早餐", "85", CASH, "", ""]] * 3


def test_rows_map_buys_sells_and_rebates_to_cash_movements():
    rows = [row for _, row in ls.ledger_rows(EXPORT, CASH)]
    assert [r[0] for r in rows] == ["2026/12/10", "2026/12/11", "2026/12/12", "2026/12/20"]
    buy, _, sell, rebate = rows
    assert buy[:7] == ["2026/12/10", "投資買入", "", "買進 2330 台積電 5 股 @ 1000", 5007, CASH, ""]
    assert sell[:7] == ["2026/12/12", "投資賣出", "", "賣出 2330 台積電 2 股 @ 1100", 2191, "", CASH]
    assert "已實現損益 188.2" in sell[7]
    assert rebate[1] == "投資賣出" and rebate[4] == 2 and rebate[6] == CASH
    assert rows[1][4] == 2238 and "@ 22.35" in rows[1][3]
    assert all(r[2] == "" for r in rows), "投資買賣不選收支分類"


def test_sync_appends_once_and_writes_market_value():
    sheets = FakeSheets(MANUAL)
    now = datetime(2026, 12, 14, 17, 40)
    result = ls.sync(sheets, EXPORT, CASH, now=now)
    assert result["appended"] == 4
    assert len(sheets.trades) == 7 and sheets.trades[:3] == MANUAL
    assert "07｜股市同步" in sheets.titles

    # 22.5×100 + 1080×3 = 2250 + 3240
    assert result["market_value"] == Decimal("5490.00")
    summary = {r[0]: r[1] for r in sheets.sync if len(r) == 2}
    assert summary["股票總市值"] == 5490
    assert summary["市值日期"] == "2026/12/12"
    assert summary["持股總成本（含手續費）"] == 5240.8
    assert summary["缺收盤價"] == "無"

    # 第二次執行（例如隔天）不重複寫入
    again = ls.sync(sheets, EXPORT, CASH, now=now)
    assert again["appended"] == 0 and len(sheets.trades) == 7


def test_new_trade_after_existing_sync_is_appended_only():
    sheets = FakeSheets(MANUAL)
    ls.sync(sheets, EXPORT, CASH, now=datetime(2026, 12, 14))
    more = dict(EXPORT, trades=EXPORT["trades"] + [
        {"id": "eeeeeeee-1111-2222-3333-444444444444", "date": "2026-12-15", "action": "BUY",
         "stock_id": "2330", "stock_name": "台積電", "shares": 1, "price": "1050",
         "fee": "1", "tax": "0", "total_amount": "1051", "realized_pnl": "0"}])
    assert ls.sync(sheets, more, CASH, now=datetime(2026, 12, 15))["appended"] == 1
    assert sheets.trades[-1][4] == 1051


def test_missing_close_uses_cost_and_is_flagged():
    export = {"holdings": [{"stock_id": "6547", "stock_name": "高端疫苗", "shares": 10,
                            "cost_total": "500.5", "close": None, "close_date": None}]}
    v = ls.valuation(export, date(2026, 12, 14))
    assert v.market_value == Decimal("500.5") and v.missing_price == ["6547"]
    assert v.as_of == "2026/12/14"


def test_no_holdings_means_zero_value_today():
    v = ls.valuation({"holdings": []}, date(2026, 12, 14))
    assert v.market_value == 0 and v.as_of == "2026/12/14" and v.rows == []


def test_tags_are_recognised_in_existing_notes():
    tag = ls.tag_for("trade", "aaaaaaaa-1111")
    assert tag == "[網站同步 #aaaaaaaa]"
    assert ls.tag_for("rebate", "aaaaaaaa-1111") == "[網站同步 #Raaaaaaaa]"
    assert ls.existing_tags([["x"] * 7 + [tag + " 手續費 7"], ["a"], ["b"] * 8]) == {tag}
