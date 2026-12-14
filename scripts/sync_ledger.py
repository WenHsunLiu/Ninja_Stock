#!/usr/bin/env python3
"""把網站的真實買賣、手續費月退與持股市值同步到 Google 帳本（每日排程在行情同步後執行）。

需要的環境變數：
  SUPABASE_URL、SUPABASE_PUBLISHABLE_KEY、SUPABASE_SYNC_EMAIL、SUPABASE_SYNC_PASSWORD（沿用行情排程帳號）
  LEDGER_SPREADSHEET_ID：帳本試算表 ID
  GOOGLE_SERVICE_ACCOUNT_JSON：Google 服務帳戶金鑰（JSON 全文），帳本需共用給此服務帳戶「編輯者」
  LEDGER_CASH_ACCOUNT：交割現金帳戶名稱（選填，預設「華南銀行＋中國信託」）
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db.client import get_market_sync_client
from src.services.ledger_sync import GoogleSheetsClient, sync

TAIPEI = timezone(timedelta(hours=8))
DEFAULT_CASH_ACCOUNT = "華南銀行＋中國信託"


def main() -> int:
    sheet_id = os.getenv("LEDGER_SPREADSHEET_ID", "").strip()
    key_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not sheet_id or not key_json:
        print("ℹ️ 未設定 LEDGER_SPREADSHEET_ID 或 GOOGLE_SERVICE_ACCOUNT_JSON，略過帳本同步。")
        return 0
    cash_account = os.getenv("LEDGER_CASH_ACCOUNT", "").strip() or DEFAULT_CASH_ACCOUNT

    export = get_market_sync_client().rpc("ninja_ledger_export").execute().data
    client = GoogleSheetsClient(sheet_id, json.loads(key_json))
    result = sync(client, export, cash_account, now=datetime.now(TAIPEI).replace(tzinfo=None))

    print(f"📒 帳本同步完成：新增 {result['appended']} 筆買賣／月退；"
          f"股票市值 {result['market_value']:,}（{result['as_of']}）")
    if result["missing_price"]:
        print(f"⚠️ 缺收盤價、暫以成本計：{'、'.join(result['missing_price'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
