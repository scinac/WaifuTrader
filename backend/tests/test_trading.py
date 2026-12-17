from datetime import datetime, timezone
from decimal import Decimal as D
from uuid import uuid4

import pytest
from conftest import bootstrap_admin, code_for, login, register_user

from tt.adapters.base import Quote

IID = "kraken:BTC/EUR"
API = "/api/v1"


def push(client, bid, ask, iid=IID):
    quote = Quote(iid, datetime.now(timezone.utc), D(bid), D(ask), D(ask))
    client.portal.call(client.app.state.trading.on_quote, quote)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def send(client, token, side="buy", qty="0.01", type="market", key=None, **prices):
    headers = {**auth(token), "Idempotency-Key": key or str(uuid4())}
    return client.post(f"{API}/orders", headers=headers,
                       json={"instrument_id": IID, "side": side, "type": type, "qty": qty, **prices})


@pytest.fixture
def trader(client, clock):
    creds = bootstrap_admin(client, clock)
    token = login(client, clock, creds)
    push(client, "50000", "50010")
    return {"creds": creds, "token": token}


def summary(client, token):
    return client.get(f"{API}/accounts", headers=auth(token)).json()[0]


def test_market_buy_updates_cash_position_and_fills(client, trader):
    r = send(client, trader["token"])
    assert r.status_code == 201 and r.json()["status"] == "filled"
    account = summary(client, trader["token"])
    assert D(account["cash"]) == D("10000") - D("500.10") * D("1.004")
    [position] = client.get(f"{API}/positions", headers=auth(trader["token"])).json()
    assert D(position["qty"]) == D("0.01")
    assert len(client.get(f"{API}/fills", headers=auth(trader["token"])).json()) == 1


def test_sell_records_realized_pnl_with_fees(client, trader):
    send(client, trader["token"])
    push(client, "51000", "51010")
    assert send(client, trader["token"], side="sell").status_code == 201
    expected = D("510") - D("510") * D("0.004") - D("500.10") * D("1.004")
    assert abs(D(summary(client, trader["token"])["realized_pnl"]) - expected) < D("0.0001")


def test_same_idempotency_key_creates_one_order(client, trader):
    key = "same-key-123"
    first = send(client, trader["token"], key=key).json()
    second = send(client, trader["token"], key=key).json()
    assert first["id"] == second["id"]
    assert len(client.get(f"{API}/orders", headers=auth(trader["token"])).json()) == 1


def test_max_position_is_rejected_with_limit_name(client, trader):
    r = send(client, trader["token"], qty="0.05")
    assert r.status_code == 422 and r.json()["error"]["code"] == "RISK_MAX_POSITION"
    assert summary(client, trader["token"])["cash"] == "10000"


def test_eleventh_order_in_a_minute_is_rejected(client, trader):
    for _ in range(10):
        assert send(client, trader["token"], qty="0.0001").status_code == 201
    r = send(client, trader["token"], qty="0.0001")
    assert r.json()["error"]["code"] == "RISK_ORDER_RATE"


def test_daily_loss_blocks_entries_but_allows_exits(client, trader):
    send(client, trader["token"], qty="0.03")
    push(client, "48000", "48010")
    blocked = send(client, trader["token"], qty="0.001")
    assert blocked.json()["error"]["code"] == "RISK_DAILY_LOSS"
    assert send(client, trader["token"], side="sell", qty="0.03").status_code == 201


def test_kill_switch_cancels_blocks_and_needs_2fa_to_release(client, clock, trader):
    token = trader["token"]
    send(client, token, qty="0.01")
    send(client, token, side="sell", qty="0.01", type="limit", limit_price="60000")
    result = client.post(f"{API}/killswitch", headers=auth(token), json={}).json()
    assert result["cancelled"] == 1 and result["halted"] is True
    assert send(client, token, qty="0.001").json()["error"]["code"] == "KILL_SWITCH_ACTIVE"
    assert send(client, token, side="sell", qty="0.001").status_code == 201
    assert client.delete(f"{API}/killswitch", headers=auth(token)).status_code == 401
    code = code_for(trader["creds"]["secret"], clock)
    assert client.delete(f"{API}/killswitch", headers={**auth(token), "X-TOTP": code}).status_code == 204
    assert send(client, token, qty="0.001").status_code == 201


def test_flatten_needs_2fa_and_closes_positions(client, clock, trader):
    token = trader["token"]
    send(client, token)
    assert client.post(f"{API}/killswitch", headers=auth(token), json={"close_positions": True}).status_code == 401
    assert client.get(f"{API}/positions", headers=auth(token)).json() != []
    headers = {**auth(token), "X-TOTP": code_for(trader["creds"]["secret"], clock)}
    result = client.post(f"{API}/killswitch", headers=headers, json={"close_positions": True}).json()
    assert result["closed"] == 1 and result["positions_left"] == 0
    assert client.get(f"{API}/positions", headers=auth(token)).json() == []


def test_close_position_releases_resting_sells(client, trader):
    token = trader["token"]
    send(client, token)
    send(client, token, side="sell", type="stop", stop_price="40000")
    r = client.post(f"{API}/positions/{IID}/close", headers=auth(token))
    assert r.status_code == 200 and r.json()["status"] == "filled"
    orders = client.get(f"{API}/orders", headers=auth(token)).json()
    assert {o["status"] for o in orders} == {"filled", "cancelled"}


def test_resting_stop_survives_restart_and_fires(client, trader):
    token = trader["token"]
    send(client, token)
    order = send(client, token, side="sell", type="stop", stop_price="49000").json()
    engine = client.app.state.trading
    engine.sims.clear()
    client.portal.call(engine.start)
    push(client, "48900", "48910")
    orders = client.get(f"{API}/orders", headers=auth(token)).json()
    assert next(o for o in orders if o["id"] == order["id"])["status"] == "filled"
    assert client.get(f"{API}/positions", headers=auth(token)).json() == []


def test_users_cannot_touch_each_others_orders(client, clock, trader):
    other = login(client, clock, register_user(client, clock, trader["token"], "friend"))
    order = send(client, trader["token"], type="limit", limit_price="40000").json()
    assert client.delete(f"{API}/orders/{order['id']}", headers=auth(other)).status_code == 404
    assert client.get(f"{API}/orders", headers=auth(other)).json() == []
    assert client.get(f"{API}/positions", headers=auth(other)).json() == []
    account = summary(client, trader["token"])
    assert client.get(f"{API}/accounts/{account['id']}/summary", headers=auth(other)).status_code == 404


def test_raising_a_limit_needs_2fa_and_waits(client, clock, trader):
    token = trader["token"]
    assert client.put(f"{API}/risk-limits", headers=auth(token), json={"daily_loss_eur": "100"}).status_code == 401
    headers = {**auth(token), "X-TOTP": code_for(trader["creds"]["secret"], clock)}
    limits = client.put(f"{API}/risk-limits", headers=headers, json={"daily_loss_eur": "100"}).json()
    assert D(limits["daily_loss_eur"]) == 50 and limits["pending"] == {"daily_loss_eur": "100"}
    lowered = client.put(f"{API}/risk-limits", headers=auth(token), json={"max_position_pct": "10"}).json()
    assert D(lowered["max_position_pct"]) == 10


def test_preview_changes_nothing(client, trader):
    body = {"instrument_id": IID, "side": "buy", "type": "limit", "qty": "0.01", "limit_price": "40000"}
    preview = client.post(f"{API}/orders/preview", headers=auth(trader["token"]), json=body).json()
    assert preview["ok"] is True and preview["warnings"]
    assert client.get(f"{API}/orders", headers=auth(trader["token"])).json() == []
    assert summary(client, trader["token"])["cash"] == "10000"


def test_watchlists_and_drawings_are_scoped(client, clock, trader):
    token = trader["token"]
    other = login(client, clock, register_user(client, clock, token, "friend"))
    [default] = client.get(f"{API}/watchlists", headers=auth(token)).json()
    assert IID in default["symbols"]
    r = client.patch(f"{API}/watchlists/{default['id']}", headers=auth(token), json={"symbols": [IID]})
    assert r.json()["symbols"] == [IID]
    assert client.patch(f"{API}/watchlists/{default['id']}", headers=auth(other), json={"name": "x"}).status_code == 404
    client.put(f"{API}/drawings/{IID}", headers=auth(token), json={"items": [{"name": "segment"}]})
    assert client.get(f"{API}/drawings/{IID}", headers=auth(token)).json()["items"] == [{"name": "segment"}]
    assert client.get(f"{API}/drawings/{IID}", headers=auth(other)).json()["items"] == []


# --- modifying open orders ------------------------------------------------------
def patch(client, token, order, **changes):
    return client.patch(f"{API}/orders/{order['id']}", headers=auth(token), json=changes)


def open_order(client, token, order_id):
    orders = client.get(f"{API}/orders?status=open", headers=auth(token)).json()
    return next((o for o in orders if o["id"] == order_id), None)


def test_modify_limit_updates_price_qty_and_reservation(client, trader):
    token = trader["token"]
    order = send(client, token, type="limit", limit_price="40000").json()
    r = patch(client, token, order, limit_price="45000", qty="0.02")
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["limit_price"], r.json()["qty"]) == (order["id"], "45000", "0.02")
    assert D(summary(client, token)["buying_power"]) == D("10000") - D("900") * D("1.004")


def test_modified_order_survives_restart_and_fills_at_the_new_price(client, trader):
    token = trader["token"]
    order = send(client, token, type="limit", limit_price="40000").json()
    patch(client, token, order, limit_price="45000")
    engine = client.app.state.trading
    engine.sims.clear()
    client.portal.call(engine.start)
    push(client, "44900", "44910")
    [fill] = client.get(f"{API}/fills", headers=auth(token)).json()
    assert fill["price"] == "45000"


def test_limit_moved_through_the_market_fills_once(client, trader):
    token = trader["token"]
    order = send(client, token, type="limit", limit_price="40000").json()
    assert patch(client, token, order, limit_price="50020").json()["status"] == "filled"
    push(client, "50000", "50010")
    assert len(client.get(f"{API}/fills", headers=auth(token)).json()) == 1
    assert patch(client, token, order, limit_price="41000").json()["error"]["code"] == "ORDER_NOT_OPEN"


@pytest.mark.parametrize(("changes", "code"), [
    ({"qty": "0.06"}, "RISK_MAX_POSITION"),
    ({"stop_price": "39000"}, "FIELD_NOT_ALLOWED"),
    ({"qty": "0"}, "VALIDATION_ERROR"),
    ({"side": "sell"}, "VALIDATION_ERROR"),
    ({}, "NO_CHANGES"),
])
def test_refused_change_leaves_the_order_working(client, trader, changes, code):
    token = trader["token"]
    order = send(client, token, type="limit", limit_price="40000").json()
    r = patch(client, token, order, **changes)
    assert r.status_code == 422 and r.json()["error"]["code"] == code
    assert open_order(client, token, order["id"]) == order
    push(client, "39900", "39910")
    [fill] = client.get(f"{API}/fills", headers=auth(token)).json()
    assert (fill["qty"], fill["price"]) == ("0.01", "40000")


def test_max_position_counts_the_modified_order_once(client, trader):
    token = trader["token"]
    order = send(client, token, qty="0.03", type="limit", limit_price="40000").json()
    assert patch(client, token, order, qty="0.04").status_code == 200


def test_daily_loss_blocks_changed_entries_but_not_exits(client, trader):
    token = trader["token"]
    send(client, token, qty="0.03")
    entry = send(client, token, qty="0.001", type="limit", limit_price="40000").json()
    stop = send(client, token, side="sell", qty="0.03", type="stop", stop_price="45000").json()
    push(client, "48000", "48010")
    assert patch(client, token, entry, limit_price="41000").json()["error"]["code"] == "RISK_DAILY_LOSS"
    assert patch(client, token, stop, stop_price="47000").status_code == 200


def test_stop_cannot_move_past_the_market_or_sell_more_than_held(client, trader):
    token = trader["token"]
    send(client, token)
    stop = send(client, token, side="sell", type="stop", stop_price="45000").json()
    assert patch(client, token, stop, stop_price="51000").json()["error"]["code"] == "STOP_ALREADY_TRIGGERED"
    assert patch(client, token, stop, qty="0.02").json()["error"]["code"] == "INSUFFICIENT_POSITION"
    assert open_order(client, token, stop["id"]) == stop


def test_triggered_stop_limit_keeps_its_trigger(client, trader):
    token = trader["token"]
    send(client, token)
    order = send(client, token, side="sell", type="stop_limit", stop_price="49000", limit_price="48950").json()
    push(client, "48900", "48910")
    assert open_order(client, token, order["id"])["triggered"] is True
    assert patch(client, token, order, stop_price="48000").json()["error"]["code"] == "ORDER_TRIGGERED"
    assert patch(client, token, order, limit_price="48800").json()["status"] == "filled"


def test_trail_switches_unit_and_keeps_the_best_price(client, trader):
    token = trader["token"]
    send(client, token)
    order = send(client, token, side="sell", type="trailing_stop", trail_pct="10").json()
    push(client, "52000", "52010")
    push(client, "51000", "51010")
    changed = patch(client, token, order, trail_amount="2000").json()
    assert (changed["trail_amount"], changed["trail_pct"], changed["trail_anchor"]) == ("2000", None, "52000")
    # 500 below the 52,000 high is above the market: it would sell at once, so it is refused.
    assert patch(client, token, order, trail_amount="500").json()["error"]["code"] == "STOP_ALREADY_TRIGGERED"
    push(client, "49990", "50000")
    assert open_order(client, token, order["id"]) is None


def test_modify_is_not_held_up_by_the_order_rate_limit(client, trader):
    token = trader["token"]
    send(client, token)
    stop = send(client, token, side="sell", type="stop", stop_price="45000").json()
    for _ in range(8):
        send(client, token, qty="0.0001")
    assert send(client, token, qty="0.0001").json()["error"]["code"] == "RISK_ORDER_RATE"
    assert patch(client, token, stop, stop_price="46000").status_code == 200


def test_users_cannot_modify_each_others_orders(client, clock, trader):
    other = login(client, clock, register_user(client, clock, trader["token"], "friend"))
    order = send(client, trader["token"], type="limit", limit_price="40000").json()
    assert patch(client, other, order, limit_price="41000").status_code == 404


def test_invalid_quantity_is_a_clean_validation_error(client, trader):
    r = send(client, trader["token"], qty="0")
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
