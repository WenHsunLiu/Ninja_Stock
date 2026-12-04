from datetime import date, timedelta
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import Mock

from postgrest.exceptions import APIError
import pytest
from streamlit.testing.v1 import AppTest

from src.db import client as db_client

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture(autouse=True)
def set_public_configuration(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://db.example.invalid")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_synthetic")


def test_connection_error_displays_only_safe_setup_guidance(monkeypatch):
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_secret_synthetic")
    connect = Mock()
    monkeypatch.setattr(db_client, "get_supabase_client", connect)

    app = AppTest.from_file(APP_PATH, default_timeout=20).run()

    assert not app.exception
    assert app.error
    guidance = " ".join(element.value for element in [*app.error, *app.info])
    assert "sb_secret_synthetic" not in guidance
    assert "supabase.co" not in guidance
    assert not app.button
    connect.assert_not_called()


@pytest.mark.parametrize("role", [None, "market_sync"])
def test_login_rejects_non_owner_before_opening_the_ledger(monkeypatch, role):
    client, _ = fake_portfolio_client(monkeypatch)
    client.rpc.return_value.execute.return_value = SimpleNamespace(data=role)

    app = AppTest.from_file(APP_PATH, default_timeout=20).run()
    client.auth.sign_in_with_password.assert_not_called()
    client.table.assert_not_called()
    enter_login(app)

    assert not app.exception
    assert app.error
    assert not app.sidebar.radio
    client.table.assert_not_called()


def test_expired_session_is_denied_before_database_access(monkeypatch):
    client, _ = fake_portfolio_client(monkeypatch)
    app = AppTest.from_file(APP_PATH, default_timeout=20)
    app.session_state["owner_access"] = db_client.AccessSession("expired", int(time()) - 1)
    app.run()

    assert app.warning
    assert not app.sidebar.radio
    client.rpc.assert_not_called()
    client.table.assert_not_called()


def test_logout_removes_access_to_trade_form(monkeypatch):
    client, _ = fake_portfolio_client(monkeypatch)
    app = enter_login(AppTest.from_file(APP_PATH, default_timeout=20).run())
    assert app.sidebar.radio
    client.table.reset_mock()

    next(button for button in app.sidebar.button if button.label == "登出").click().run()

    assert not app.exception
    assert not app.sidebar.radio
    assert app.text_input[1].label == "密碼"
    client.table.assert_not_called()


def test_trade_provider_error_does_not_expose_provider_details(monkeypatch):
    client, trade = fake_portfolio_client(monkeypatch)
    trade.execute.side_effect = ValueError("synthetic-credential in upstream response")
    app = submit_trade()
    assert not app.exception
    assert "synthetic-credential" not in app.error[0].value
    assert "請先檢查交易帳本" in app.error[0].value
    assert app.sidebar.text_input[0].value == "2330"
    draft = app.query_params["trade"]
    trade.execute.side_effect = None
    submit_button(app).click().run()
    assert app.sidebar.success and app.query_params["trade"] == draft
    requests = [c.args[1]["p_request_id"] for c in client.rpc.call_args_list if c.args[0] == "ninja_record_trade"]
    assert requests == [draft, draft]
    assert trade.execute.call_count == 2


@pytest.mark.parametrize(("code", "message"), [
    ("NS001", "目前並未持有 2330"), ("NS002", "超過目前在庫持股數"),
    ("NS003", "已用其他內容入帳"),
])
def test_sell_validation_still_explains_why_trade_was_rejected(monkeypatch, code, message):
    _, trade = fake_portfolio_client(monkeypatch)
    trade.execute.side_effect = APIError({"code": code, "message": "ignored", "details": "", "hint": ""})
    app = submit_trade("賣出 (SELL)")
    assert not app.exception
    assert message in app.error[0].value


@pytest.mark.parametrize(("choice", "action"), [("買進 (BUY)", "BUY"), ("賣出 (SELL)", "SELL")])
def test_form_receipt_and_next_trade_have_separate_identities(monkeypatch, choice, action):
    client, trade = fake_portfolio_client(monkeypatch)
    app = submit_trade(choice)
    assert not app.exception and not app.error
    calls = [c.args[1] for c in client.rpc.call_args_list if c.args[0] == "ninja_record_trade"]
    assert len(calls) == 1
    assert calls[0]["p_action"] == action and calls[0]["p_stock_id"] == "2330"
    assert app.sidebar.success and not app.sidebar.radio
    app.run()
    assert trade.execute.call_count == 1
    next(b for b in app.sidebar.button if b.label == "建立下一筆交易").click().run()
    assert app.sidebar.radio and app.query_params["trade"] != calls[0]["p_request_id"]


def fake_portfolio_client(monkeypatch):
    tables = {name: Mock() for name in ("holdings", "transactions", "daily_quotes")}
    empty = SimpleNamespace(data=[])
    for table in tables.values():
        table.select.return_value.execute.return_value = empty
        filtered = table.select.return_value.eq.return_value
        filtered.execute.return_value = empty
        filtered.order.return_value.limit.return_value.execute.return_value = empty
        table.select.return_value.order.return_value.limit.return_value.execute.return_value = empty
    client = Mock()
    client.table.side_effect = tables.__getitem__
    client.auth.sign_in_with_password.return_value = SimpleNamespace(
        session=SimpleNamespace(access_token="synthetic-access", expires_at=int(time()) + 600)
    )
    client.rpc.return_value.execute.return_value = SimpleNamespace(data="owner")
    auth_rpc = client.rpc.return_value
    trade = Mock()
    trade.execute.return_value = SimpleNamespace(data={"status": "success", "realized_pnl": 0, "realized_roi": 0})
    client.rpc.side_effect = lambda name, *args: trade if name == "ninja_record_trade" else auth_rpc
    monkeypatch.setattr(db_client, "get_supabase_client", lambda: client)
    return client, trade


def submit_trade(action="買進 (BUY)"):
    app = enter_login(AppTest.from_file(APP_PATH, default_timeout=20).run())
    app.sidebar.radio[0].set_value(action)
    app.sidebar.text_input[0].set_value("2330")
    return submit_button(app).click().run()


def submit_button(app):
    return next(b for b in app.sidebar.button if b.label.startswith("確認送出"))


def enter_login(app):
    app.text_input[0].set_value("owner@example.invalid")
    app.text_input[1].set_value("synthetic-password")
    return app.button[0].click().run()


def test_chart_uses_latest_sixty_sessions_in_chronological_order(monkeypatch):
    import pandas as pd
    import streamlit as st

    client, _ = fake_portfolio_client(monkeypatch)
    start = date(2026, 1, 1)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(65)]
    quote_query = client.table("daily_quotes").select().eq()

    def order_by_date(field, desc):
        assert field == "date"
        ordered = sorted(dates, reverse=desc)
        rows = [dict(date=day, open=10, high=12, low=9, close=11, volume=3) for day in ordered]
        result = Mock()
        result.limit.side_effect = lambda n: SimpleNamespace(execute=lambda: SimpleNamespace(data=rows[:n]))
        return result

    quote_query.order.side_effect = order_by_date
    draw = Mock()
    monkeypatch.setattr(st, "plotly_chart", draw)
    app = enter_login(AppTest.from_file(APP_PATH, default_timeout=20).run())

    assert not app.exception
    figure = draw.call_args.args[0]
    assert [pd.Timestamp(point).date().isoformat() for point in figure.data[0].x] == dates[-60:]
    assert figure.data[2].y[-1] == 11
