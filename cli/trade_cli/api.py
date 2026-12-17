"""REST client and the saved login. The CLI holds a revocable API token, never broker keys."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

DEFAULT_URL = "http://127.0.0.1:8000"
RETRY_DELAYS = (0.5, 1.5)


class CliError(Exception):
    """Shown to the user as one line, without a traceback."""


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "trade-cli" / "login.json"


def load_login() -> dict[str, str]:
    try:
        return json.loads(config_path().read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise CliError(f"{config_path()} is damaged. Run `trade login` again.") from e


def save_login(url: str, token: str) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.unlink(missing_ok=True)  # so the new file always gets the private mode below
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump({"url": url, "token": token}, f)


def forget_login() -> None:
    config_path().unlink(missing_ok=True)


def open_http(url: str) -> httpx.Client:
    return httpx.Client(base_url=url, timeout=15)


class Api:
    def __init__(self, url: str, token: str | None = None):
        self.url = url.rstrip("/")
        self.token = token
        self.http = open_http(self.url)

    @classmethod
    def from_login(cls) -> Api:
        saved = load_login()
        if not saved.get("token"):
            raise CliError("Not signed in. Run `trade login` first.")
        # The token belongs to the server it came from, so it is never sent to another one.
        return cls(saved["url"], saved["token"])

    def request(self, method: str, path: str, *, body: Any = None, params: dict | None = None,
                totp: str | None = None, key: str | None = None, retry: bool = False) -> Any:
        """`retry` is only for requests that are safe to repeat, like an order with its key."""
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if totp:
            headers["X-TOTP"] = totp
        if key:
            headers["Idempotency-Key"] = key
        for delay in (*(RETRY_DELAYS if retry else ()), None):
            try:
                r = self.http.request(method, f"/api/v1{path}", json=body, params=params, headers=headers)
                break
            except httpx.TransportError as e:
                if delay is None:
                    raise CliError(f"Can't reach {self.url} ({type(e).__name__}).") from e
                time.sleep(delay)
        if r.status_code == 204:
            return None
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.is_success and data is not None:
            return data
        error = data.get("error", {}) if isinstance(data, dict) else {}
        if error.get("code") == "UNAUTHENTICATED":
            raise CliError("Your login has expired or was revoked. Run `trade login` again.")
        raise CliError(error.get("message") or f"The server answered with an error ({r.status_code}).")
