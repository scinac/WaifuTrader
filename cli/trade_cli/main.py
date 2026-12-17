"""`trade`: quotes, orders, positions and the kill switch from the terminal.

  trade login --url https://my-pi.tailnet.ts.net
  trade quote BTC/EUR
  trade buy BTC/EUR 50eur --limit 61000
  trade modify 3f2a --limit 60500
  trade cancel --all
"""
from __future__ import annotations

import functools
import os
import uuid
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Annotated
from zoneinfo import ZoneInfo

import typer

from trade_cli.api import DEFAULT_URL, Api, CliError, forget_login, load_login, save_login

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Trading terminal CLI (paper accounts).")
VIENNA = ZoneInfo("Europe/Vienna")
QTY_STEP = Decimal("0.00000001")

Symbol = Annotated[str, typer.Argument(help="For example BTC/EUR")]
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Send without asking.")]
Limit = Annotated[str | None, typer.Option("--limit", help="Limit price.")]
Stop = Annotated[str | None, typer.Option("--stop", help="Stop price. With --limit: a stop-limit order.")]
Target = Annotated[str | None, typer.Option("--target", help="Take-profit price.")]
Trail = Annotated[str | None, typer.Option("--trail", help="Trailing distance: 2% or 500 (EUR).")]


# --- helpers ------------------------------------------------------------------
def command(name: str):
    """Register a command that reports CliError as one line and exit code 1."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except CliError as e:
                typer.secho(str(e), fg="red", err=True)
                raise typer.Exit(1) from e
        app.command(name)(run)
        return fn
    return wrap


def number(text: str, what: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal(0)
    if not value.is_finite() or value <= 0:
        raise CliError(f"{what} must be a number above zero, not '{text}'.")
    return value


def plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def instrument(symbol: str) -> str:
    return symbol if ":" in symbol else f"kraken:{symbol.upper()}"


def short(instrument_id: str) -> str:
    return instrument_id.split(":", 1)[-1]


def money(value: str | None, signed: bool = False) -> str:
    return "n/a" if value is None else f"{Decimal(value):{'+' if signed else ''},.2f} EUR"


def when(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(VIENNA).strftime("%d %b %H:%M:%S")


def table(headers: list[str], rows: list[list[str]], empty: str) -> None:
    if not rows:
        typer.echo(empty)
        return
    widths = [max(len(row[i]) for row in (headers, *rows)) for i in range(len(headers))]
    for row in (headers, *rows):
        typer.echo("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())


def trail_fields(trail: str) -> dict[str, str]:
    if trail.endswith("%"):
        return {"trail_pct": plain(number(trail[:-1], "Trail"))}
    return {"trail_amount": plain(number(trail, "Trail"))}


def price_fields(limit: str | None, stop: str | None, target: str | None, trail: str | None) -> dict[str, str]:
    fields = {}
    if limit is not None:
        fields["limit_price"] = plain(number(limit, "Limit price"))
    if stop is not None:
        fields["stop_price"] = plain(number(stop, "Stop price"))
    if target is not None:
        fields["take_profit"] = plain(number(target, "Target price"))
    if trail is not None:
        fields |= trail_fields(trail)
    return fields


def order_type(limit: str | None, stop: str | None, target: str | None, trail: str | None) -> str:
    given = tuple(name for name, value in
                  (("limit", limit), ("stop", stop), ("target", target), ("trail", trail)) if value is not None)
    types = {(): "market", ("limit",): "limit", ("stop",): "stop", ("limit", "stop"): "stop_limit",
             ("target",): "take_profit", ("trail",): "trailing_stop"}
    if given not in types:
        raise CliError("Those price options don't go together. Only --limit and --stop can be combined.")
    return types[given]


def order_price(o: dict) -> str:
    if o["type"] == "stop_limit":
        return f"{o['stop_price']} -> {o['limit_price']}"
    if o["trail_pct"]:
        return f"{o['trail_pct']}%"
    return o["limit_price"] or o["stop_price"] or o["take_profit"] or o["trail_amount"] or "market"


def outcome(o: dict) -> str:
    if o["status"] == "filled":
        return f"Filled: {o['side']} {o['filled_qty']} {short(o['instrument_id'])} at {o['avg_fill_price']}"
    return f"Order {o['id'][:8]} is open: {o['side']} {o['qty']} {short(o['instrument_id'])} at {order_price(o)}"


def find_open(api: Api, prefix: str) -> dict:
    """Open order by id or by the start of it, as shown in `trade orders`."""
    matches = [o for o in api.request("GET", "/orders", params={"status": "open", "limit": 500})
               if o["id"].startswith(prefix.lower())]
    if len(matches) != 1:
        raise CliError(f"{'Several open orders start' if matches else 'No open order starts'} with '{prefix}'.")
    return matches[0]


# --- login --------------------------------------------------------------------
@command("login")
def login(url: Annotated[str | None, typer.Option(help="Server address. Remembered for next time.")] = None,
          username: Annotated[str | None, typer.Option("--username", "-u")] = None):
    """Sign in and save an API token on this machine."""
    url = url or os.environ.get("TRADE_URL") or load_login().get("url") or DEFAULT_URL
    username = username or typer.prompt("Username")
    password = typer.prompt("Password", hide_input=True)
    code = typer.prompt("2FA code")
    api = Api(url)
    result = api.request("POST", "/auth/login", body={"username": username, "password": password,
                                                      "totp": code, "client": "cli"})
    save_login(api.url, result["token"])
    typer.echo(f"Signed in to {api.url} as {result['user']['username']}.")


@command("logout")
def logout():
    """Revoke the token on the server and delete it here."""
    api = Api.from_login()
    try:
        api.request("POST", "/auth/logout")
    finally:
        forget_login()
    typer.echo("Signed out.")


# --- looking ------------------------------------------------------------------
@command("quote")
def quote(symbols: Annotated[list[str], typer.Argument(help="One or more symbols, e.g. BTC/EUR")]):
    """Show live prices."""
    api = Api.from_login()
    rows = []
    for symbol in symbols:
        detail = api.request("GET", f"/instruments/{instrument(symbol)}")
        q = detail["quote"] or {}
        change = q.get("change_pct_24h")
        state = "no price" if not q else "STALE" if detail["stale"] else "live"
        rows.append([detail["symbol"], q.get("bid") or "n/a", q.get("ask") or "n/a", q.get("last") or "n/a",
                     f"{Decimal(change):+.2f}%" if change is not None else "n/a", state])
    table(["SYMBOL", "BID", "ASK", "LAST", "24H", "FEED"], rows, "")


@command("account")
def account():
    """Show cash, equity and today's result."""
    a = Api.from_login().request("GET", "/accounts")[0]
    for label, value in (("Account", a["mode"]), ("Equity", money(a["equity"])), ("Cash", money(a["cash"])),
                         ("Available", money(a["buying_power"])), ("Today", money(a["daily_pnl"], True)),
                         ("Total P&L", money(a["total_pnl"], True)), ("Open orders", str(a["open_orders"])),
                         ("Kill switch", "ON" if a["halted"] else "off")):
        typer.echo(f"{label:<12} {value}")


@command("positions")
def positions():
    """List open positions."""
    rows = [[short(p["instrument_id"]), p["qty"], money(p["avg_price"]), money(p["mark"]),
             money(p["market_value"]), money(p["unrealized_pnl"], True)]
            for p in Api.from_login().request("GET", "/positions")]
    table(["SYMBOL", "QTY", "AVG COST", "MARK", "VALUE", "UNREALIZED"], rows, "No open positions.")


@command("orders")
def orders(everything: Annotated[bool, typer.Option("--all", "-a", help="Include finished orders.")] = False,
           limit: Annotated[int, typer.Option("--max", min=1, max=500, help="How many to show.")] = 50):
    """List open orders."""
    params = {"limit": limit} | ({} if everything else {"status": "open"})
    rows = [[o["id"][:8], short(o["instrument_id"]), o["side"], o["type"], o["qty"], order_price(o),
             o["status"] + (f" ({o['reason']})" if o["reason"] else ""), when(o["created_at"])]
            for o in Api.from_login().request("GET", "/orders", params=params)]
    table(["ID", "SYMBOL", "SIDE", "TYPE", "QTY", "PRICE", "STATUS", "PLACED"], rows,
          "No orders yet." if everything else "No open orders.")


# --- trading ------------------------------------------------------------------
def place(side: str, symbol: str, size: str, limit, stop, target, trail, yes: bool) -> None:
    kind = order_type(limit, stop, target, trail)
    prices = price_fields(limit, stop, target, trail)
    api = Api.from_login()
    iid = instrument(symbol)

    if size.lower().endswith("eur"):
        euros = number(size[:-3], "Size")
        basis = prices.get("limit_price") or prices.get("stop_price") or prices.get("take_profit")
        if basis is None:
            q = api.request("GET", f"/instruments/{iid}")["quote"] or {}
            basis = q.get("ask" if side == "buy" else "bid")
        if basis is None:
            raise CliError("No live price yet, so a EUR size can't be converted. Give a quantity instead.")
        qty = (euros / Decimal(basis)).quantize(QTY_STEP, ROUND_DOWN)
        if qty <= 0:
            raise CliError("That size is too small.")
    else:
        qty = number(size, "Size")

    draft = {"instrument_id": iid, "side": side, "type": kind, "qty": plain(qty), **prices}
    if not yes:
        p = api.request("POST", "/orders/preview", body=draft)
        if not p["ok"]:
            raise CliError(p["message"] or p["code"])
        typer.echo(f"Paper {kind.replace('_', ' ')} {side}: {draft['qty']} {short(iid)} at about "
                   f"{money(p['estimated_price'])}")
        typer.echo(f"{'Total cost' if side == 'buy' else 'You receive'} {money(p['total'])}, "
                   f"including a fee of {money(p['fee'])}")
        for warning in p["warnings"]:
            typer.secho(warning, fg="yellow")
        if not typer.confirm("Send this order?"):
            raise CliError("Nothing was sent.")

    # One key for every attempt, so a retry after a lost answer can't create a second order.
    key = str(uuid.uuid4())
    try:
        order = api.request("POST", "/orders", body=draft, key=key, retry=True)
    except CliError as e:
        if str(e).startswith("Can't reach"):
            raise CliError(f"{e} The order may have arrived: check `trade orders --all` before "
                           "sending it again.") from e
        raise
    typer.echo(outcome(order))


@command("buy")
def buy(symbol: Symbol, size: Annotated[str, typer.Argument(help="Quantity (0.01) or euros (50eur)")],
        limit: Limit = None, stop: Stop = None, target: Target = None, trail: Trail = None, yes: Yes = False):
    """Buy at market, or with --limit, --stop, --target or --trail."""
    place("buy", symbol, size, limit, stop, target, trail, yes)


@command("sell")
def sell(symbol: Symbol, size: Annotated[str, typer.Argument(help="Quantity (0.01) or euros (50eur)")],
         limit: Limit = None, stop: Stop = None, target: Target = None, trail: Trail = None, yes: Yes = False):
    """Sell at market, or with --limit, --stop, --target or --trail."""
    place("sell", symbol, size, limit, stop, target, trail, yes)


@command("modify")
def modify(order_id: Annotated[str, typer.Argument(help="Order id, or the start of it")],
           qty: Annotated[str | None, typer.Option("--qty", help="New quantity.")] = None,
           limit: Limit = None, stop: Stop = None, target: Target = None, trail: Trail = None):
    """Change the price or quantity of an open order."""
    changes = price_fields(limit, stop, target, trail)
    if qty is not None:
        changes["qty"] = plain(number(qty, "Quantity"))
    if not changes:
        raise CliError("Nothing to change. Use --qty, --limit, --stop, --target or --trail.")
    api = Api.from_login()
    order = find_open(api, order_id)
    typer.echo(outcome(api.request("PATCH", f"/orders/{order['id']}", body=changes, retry=True)))


@command("cancel")
def cancel(order_id: Annotated[str | None, typer.Argument(help="Order id, or the start of it")] = None,
           everything: Annotated[bool, typer.Option("--all", help="Cancel every open order.")] = False,
           symbol: Annotated[str | None, typer.Option("--symbol", help="Cancel all orders for one symbol.")] = None):
    """Cancel one order, all orders for a symbol, or everything."""
    if sum((order_id is not None, everything, symbol is not None)) != 1:
        raise CliError("Give one order id, --symbol or --all.")
    api = Api.from_login()
    if order_id is not None:
        targets = [find_open(api, order_id)]
    else:
        targets = [o for o in api.request("GET", "/orders", params={"status": "open", "limit": 500})
                   if everything or o["instrument_id"] == instrument(symbol)]
    failed = 0
    for o in targets:
        try:
            api.request("DELETE", f"/orders/{o['id']}")
        except CliError as e:  # for example filled in the meantime: keep cancelling the rest
            failed += 1
            typer.secho(f"{o['id'][:8]}: {e}", fg="red", err=True)
    typer.echo(f"Cancelled {len(targets) - failed} of {len(targets)} orders." if targets else "No open orders.")
    if failed:
        raise typer.Exit(1)


@command("close")
def close(symbol: Symbol, yes: Yes = False):
    """Sell a whole position at market."""
    api = Api.from_login()
    if not yes and not typer.confirm(f"Close your whole {symbol.upper()} position at market?"):
        raise CliError("Nothing was sent.")
    typer.echo(outcome(api.request("POST", f"/positions/{instrument(symbol)}/close")))


# --- kill switch --------------------------------------------------------------
@command("kill")
def kill(close_positions: Annotated[bool, typer.Option("--close", help="Also sell all positions (needs 2FA).")] = False):
    """Kill switch: cancel all orders and block new entries. Acts at once, without asking."""
    api = Api.from_login()
    code = typer.prompt("2FA code") if close_positions else None
    r = api.request("POST", "/killswitch", body={"close_positions": close_positions}, totp=code)
    typer.echo(f"Trading halted. Cancelled {r['cancelled']} orders" +
               (f", closed {r['closed']} positions." if close_positions else "."))
    if r["positions_left"]:
        typer.secho(f"{r['positions_left']} positions could not be closed because they have no live price.",
                    fg="red", err=True)
        raise typer.Exit(1)


@command("resume")
def resume():
    """Turn the kill switch off (needs 2FA)."""
    Api.from_login().request("DELETE", "/killswitch", totp=typer.prompt("2FA code"))
    typer.echo("Kill switch is off.")


if __name__ == "__main__":
    app()
