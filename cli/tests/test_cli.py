"""Runs the CLI against the real backend app (in process, temporary database)."""
import stat
from datetime import datetime, timezone
from decimal import Decimal as D

import httpx
import pytest
from conftest import bootstrap_admin, client, clock, code_for, settings  # noqa: F401  (backend fixtures)
from typer.testing import CliRunner

from tt.adapters.base import Quote
from trade_cli import api as api_module
from trade_cli.main import app

IID = "kraken:BTC/EUR"


@pytest.fixture
def push(client):  # noqa: F811
    def send(bid, ask):
        quote = Quote(IID, datetime.now(timezone.utc), D(bid), D(ask), D(ask))
        client.portal.call(client.app.state.trading.on_quote, quote)
    return send


@pytest.fixture
def trade(client, clock, push, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("TRADE_URL", raising=False)
    monkeypatch.setattr(api_module, "open_http", lambda url: client)
    monkeypatch.setattr(api_module, "RETRY_DELAYS", (0, 0))
    creds = bootstrap_admin(client, clock)

    def run(*args, input=None, ok=True):
        result = CliRunner().invoke(app, list(args), input=input)
        assert (result.exit_code == 0) is ok, result.output
        return result.output

    run.creds = creds
    run.code = lambda: code_for(creds["secret"], clock)
    run("login", input=f"{creds['username']}\n{creds['password']}\n{run.code()}\n")
    clock.advance()
    push("50000", "50010")
    return run


def order_id(trade):
    return trade("orders").splitlines()[1].split()[0]


def test_login_saves_a_private_token_and_logout_revokes_it(trade, client):  # noqa: F811
    path = api_module.config_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    token = api_module.load_login()["token"]
    assert trade.creds["password"] not in path.read_text()
    trade("logout")
    assert not path.exists()
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert "trade login" in trade("positions", ok=False)


def test_buy_shows_a_preview_and_asks(trade):
    out = trade("buy", "btc/eur", "0.01", input="n\n", ok=False)
    assert "Total cost 502.10 EUR, including a fee of 2.00 EUR" in out
    assert "Nothing was sent" in out and trade("positions") == "No open positions.\n"
    assert "Filled: buy 0.01 BTC/EUR at 50010" in trade("buy", "btc/eur", "0.01", input="y\n")
    assert "BTC/EUR" in trade("positions")


def test_euro_size_uses_the_limit_price(trade):
    trade("buy", "BTC/EUR", "50eur", "--limit", "40000", "-y")
    row = trade("orders").splitlines()[1].split()
    assert row[1:6] == ["BTC/EUR", "buy", "limit", "0.00125", "40000"]


@pytest.mark.parametrize(("options", "kind", "price"), [
    (["--stop", "45000"], "stop", "45000"),
    (["--stop", "45000", "--limit", "44900"], "stop_limit", "45000 -> 44900"),
    (["--target", "60000"], "take_profit", "60000"),
    (["--trail", "5%"], "trailing_stop", "5%"),
    (["--trail", "900"], "trailing_stop", "900"),
])
def test_order_types(trade, options, kind, price):
    trade("buy", "BTC/EUR", "0.01", "-y")
    trade("sell", "BTC/EUR", "0.01", *options, "-y")
    row = trade("orders").splitlines()[1]
    assert f" {kind} " in row and f" {price} " in row


def test_modify_by_short_id(trade):
    trade("buy", "BTC/EUR", "0.01", "--limit", "40000", "-y")
    assert "0.02 BTC/EUR at 41000" in trade("modify", order_id(trade), "--limit", "41000", "--qty", "0.02")
    assert "maximum position" in trade("modify", order_id(trade), "--qty", "0.2", ok=False)
    assert "No open order" in trade("modify", "zzz", "--qty", "1", ok=False)


def test_cancel_one_symbol_and_all(trade):
    for price in ("40000", "41000", "42000"):
        trade("buy", "BTC/EUR", "0.001", "--limit", price, "-y")
    assert "1 of 1" in trade("cancel", order_id(trade))
    assert "No open orders" in trade("cancel", "--symbol", "ETH/EUR")
    assert "2 of 2" in trade("cancel", "--all")
    assert "one order id" in trade("cancel", ok=False)


def test_kill_and_resume(trade, clock):  # noqa: F811
    trade("buy", "BTC/EUR", "0.01", "-y")
    trade("buy", "BTC/EUR", "0.001", "--limit", "40000", "-y")
    assert "Cancelled 1 orders, closed 1 positions" in trade("kill", "--close", input=f"{trade.code()}\n")
    clock.advance()
    assert "kill switch is on" in trade("buy", "BTC/EUR", "0.01", "-y", ok=False)
    trade("resume", input="000000\n", ok=False)
    trade("resume", input=f"{trade.code()}\n")
    trade("buy", "BTC/EUR", "0.01", "-y")


def test_lost_answer_is_retried_without_a_second_order(trade, client, monkeypatch):  # noqa: F811
    real, lost = client.request, []

    def flaky(method, url, **kwargs):
        response = real(method, url, **kwargs)
        if method == "POST" and url.endswith("/orders") and not lost:
            lost.append(url)
            raise httpx.ReadTimeout("answer lost")
        return response

    monkeypatch.setattr(client, "request", flaky)
    trade("buy", "BTC/EUR", "0.01", "-y")
    assert lost and len(trade("orders", "--all").splitlines()) == 2


@pytest.mark.parametrize("args", [
    ["buy", "BTC/EUR", "-1eur"], ["buy", "BTC/EUR", "nan"], ["buy", "BTC/EUR", "0"],
    ["buy", "BTC/EUR", "0.01", "--trail", "2%", "--limit", "5"], ["buy", "DOGE/EUR", "1", "-y"],
])
def test_bad_input_is_one_clear_line(trade, args):
    trade(*args, ok=False)
    assert trade("orders", "--all") == "No orders yet.\n"


def test_quote_and_account(trade):
    assert "no price" in trade("quote", "BTC/EUR")  # market data is off in tests
    assert "10,000.00 EUR" in trade("account")
