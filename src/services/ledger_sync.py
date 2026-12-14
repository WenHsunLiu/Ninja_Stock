"""把網站的真實買賣與持股市值同步到所有者的 Google 帳本。

帳本規則（帳本「02｜交易紀錄」）：
- 買進 → 「投資買入」，來源帳戶 = 交割現金帳戶，金額 = 價×量＋手續費（不算支出）。
- 賣出 → 「投資賣出」，目的帳戶 = 交割現金帳戶，金額 = 價×量−手續費−證交稅。
- 手續費月退 → 「投資賣出」，目的帳戶 = 交割現金帳戶（錢回到銀行，不算收入）。
每列備註以「[網站同步 #xxxxxxxx]」標記，重跑不會重複寫入。

持股市值寫在「07｜股市同步」，由「05｜資產與負債管理」的股票帳戶以公式引用。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Protocol

TRADES_SHEET = "02｜交易紀錄"
SYNC_SHEET = "07｜股市同步"
TRADES_FIRST_ROW = 6
TAG_PREFIX = "[網站同步 #"


class SheetsClient(Protocol):
    def sheet_titles(self) -> list[str]: ...
    def add_sheet(self, title: str) -> None: ...
    def get_values(self, a1: str) -> list[list[str]]: ...
    def update_values(self, a1: str, rows: list[list]) -> None: ...
    def clear(self, a1: str) -> None: ...


def tag_for(kind: str, record_id: str) -> str:
    prefix = "R" if kind == "rebate" else ""
    return f"{TAG_PREFIX}{prefix}{str(record_id).replace('-', '')[:8]}]"


def _date(value: str) -> str:
    return date.fromisoformat(str(value)[:10]).strftime("%Y/%m/%d")


def _num(value) -> Decimal:
    return Decimal(str(value if value is not None else 0))


def _plain(value: Decimal):
    """給試算表的數字：整數就寫整數，否則保留小數。"""
    value = value.normalize()
    return int(value) if value == value.to_integral_value() else float(value)


def _label(item: dict) -> str:
    name = item.get("stock_name") or ""
    return f"{item['stock_id']} {name}".strip()


def ledger_rows(export: dict, cash_account: str) -> list[tuple[str, list]]:
    """依日期排序，回傳 (標記, 02 分頁 A:H 一列) 清單。"""
    rows: list[tuple[str, str, list]] = []
    for t in export.get("trades", []):
        tag = tag_for("trade", t["id"])
        shares, price = int(t["shares"]), _num(t["price"])
        fee, tax = _num(t["fee"]), _num(t["tax"])
        amount = _num(t["total_amount"])
        if t["action"] == "BUY":
            detail = f"買進 {_label(t)} {shares:,} 股 @ {_plain(price)}"
            note = f"{tag} 手續費 {_plain(fee)}"
            row = [_date(t["date"]), "投資買入", "", detail, _plain(amount), cash_account, "", note]
        elif t["action"] == "SELL":
            detail = f"賣出 {_label(t)} {shares:,} 股 @ {_plain(price)}"
            note = (f"{tag} 手續費 {_plain(fee)}、證交稅 {_plain(tax)}、"
                    f"已實現損益 {_plain(_num(t.get('realized_pnl')).quantize(Decimal('0.01')))}")
            row = [_date(t["date"]), "投資賣出", "", detail, _plain(amount), "", cash_account, note]
        else:
            raise ValueError(f"未知的交易動作：{t['action']}")
        rows.append((str(t["date"])[:10], tag, row))
    for r in export.get("rebates", []):
        tag = tag_for("rebate", r["id"])
        row = [_date(r["date"]), "投資賣出", "", f"手續費月退 {_label(r)}",
               _plain(_num(r["amount"])), "", cash_account, f"{tag} 券商退回手續費"]
        rows.append((str(r["date"])[:10], tag, row))
    rows.sort(key=lambda item: item[0])
    return [(tag, row) for _, tag, row in rows]


@dataclass(frozen=True)
class Valuation:
    as_of: str              # 市值日期 YYYY/MM/DD
    market_value: Decimal
    cost_total: Decimal
    rows: list[list]
    missing_price: list[str]


def valuation(export: dict, today: date) -> Valuation:
    rows, missing, dates = [], [], []
    total_value = total_cost = Decimal(0)
    for h in export.get("holdings", []):
        shares, cost = int(h["shares"]), _num(h["cost_total"])
        if h.get("close") is None:
            # 沒有收盤價時以成本暫代，並在表上標示，避免總資產突然少一塊。
            value, close, close_date, status = cost, "", "", "缺收盤價，暫以成本計"
            missing.append(h["stock_id"])
        else:
            close = _num(h["close"])
            value = (close * shares).quantize(Decimal("0.01"))
            close_date = _date(h["close_date"])
            dates.append(date.fromisoformat(str(h["close_date"])[:10]))
            status = "正常"
            close = _plain(close)
        total_value += value
        total_cost += cost
        rows.append([h["stock_id"], h.get("stock_name") or "", shares, close, close_date,
                     _plain(value), _plain(cost.quantize(Decimal("0.01"))),
                     _plain((value - cost).quantize(Decimal("0.01"))), status])
    as_of = min(dates) if dates else today
    return Valuation(as_of.strftime("%Y/%m/%d"), total_value, total_cost, rows, missing)


def existing_tags(values: Iterable[list[str]]) -> set[str]:
    tags = set()
    for row in values:
        note = row[7] if len(row) > 7 else ""
        if note.startswith(TAG_PREFIX):
            tags.add(note.split("]", 1)[0] + "]")
    return tags


def sync(client: SheetsClient, export: dict, cash_account: str,
         now: datetime | None = None) -> dict:
    now = now or datetime.now()
    if SYNC_SHEET not in client.sheet_titles():
        client.add_sheet(SYNC_SHEET)

    # 1. 新的買賣與月退附加到交易紀錄最後一列之後。
    current = client.get_values(f"'{TRADES_SHEET}'!A{TRADES_FIRST_ROW}:H")
    seen = existing_tags(current)
    new_rows = [row for tag, row in ledger_rows(export, cash_account) if tag not in seen]
    if new_rows:
        start = TRADES_FIRST_ROW + len(current)
        end = start + len(new_rows) - 1
        client.update_values(f"'{TRADES_SHEET}'!A{start}:H{end}", new_rows)

    # 2. 重寫同步分頁：摘要＋持股明細。
    v = valuation(export, now.date())
    sheet = [
        ["股市同步（由網站每日自動更新，請勿手動修改）"],
        ["最後更新", now.strftime("%Y/%m/%d %H:%M")],
        ["交割現金帳戶", cash_account],
        ["市值日期", v.as_of],
        ["股票總市值", _plain(v.market_value)],
        ["持股總成本（含手續費）", _plain(v.cost_total)],
        ["未實現損益", _plain(v.market_value - v.cost_total)],
        ["缺收盤價", "、".join(v.missing_price) if v.missing_price else "無"],
        [],
        ["代號", "名稱", "股數", "收盤價", "收盤日期", "市值", "成本", "未實現損益", "狀態"],
        *v.rows,
    ]
    client.clear(f"'{SYNC_SHEET}'!A1:I")
    client.update_values(f"'{SYNC_SHEET}'!A1:I{len(sheet)}", sheet)
    return {"appended": len(new_rows), "market_value": v.market_value,
            "as_of": v.as_of, "missing_price": v.missing_price}


class GoogleSheetsClient:
    """以服務帳戶呼叫 Google Sheets REST API。"""

    SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

    def __init__(self, spreadsheet_id: str, service_account_info: dict):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(
            service_account_info, scopes=self.SCOPES)
        self._http = AuthorizedSession(creds)
        self._base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"

    def _call(self, method: str, path: str, **kw) -> dict:
        res = self._http.request(method, self._base + path, timeout=30, **kw)
        if res.status_code >= 400:
            raise RuntimeError(f"Google Sheets {res.status_code}: {res.text[:300]}")
        return res.json() if res.content else {}

    def sheet_titles(self) -> list[str]:
        data = self._call("GET", "", params={"fields": "sheets.properties.title"})
        return [s["properties"]["title"] for s in data.get("sheets", [])]

    def add_sheet(self, title: str) -> None:
        self._call("POST", ":batchUpdate",
                   json={"requests": [{"addSheet": {"properties": {"title": title}}}]})

    def get_values(self, a1: str) -> list[list[str]]:
        from urllib.parse import quote
        data = self._call("GET", f"/values/{quote(a1)}",
                          params={"valueRenderOption": "FORMATTED_VALUE"})
        return data.get("values", [])

    def update_values(self, a1: str, rows: list[list]) -> None:
        from urllib.parse import quote
        self._call("PUT", f"/values/{quote(a1)}", params={"valueInputOption": "USER_ENTERED"},
                   json={"range": a1, "majorDimension": "ROWS", "values": rows})

    def clear(self, a1: str) -> None:
        from urllib.parse import quote
        self._call("POST", f"/values/{quote(a1)}:clear", json={})
