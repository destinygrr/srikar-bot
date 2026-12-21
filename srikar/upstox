"""Thin Upstox REST client (retries, error classes). Endpoints used are listed in README.md with their sources."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional
from urllib.parse import quote

import requests

log = logging.getLogger("srikar.upstox")

BASE = "https://api.upstox.com"
HFT_BASE = "https://api-hft.upstox.com"  # order placement (V3) endpoint host


class UpstoxError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class AuthError(UpstoxError):
    """401/403: token missing, expired (Upstox tokens expire ~03:30 IST daily) or not allowed for this API."""


class RateLimitError(UpstoxError):
    pass


def enc(key: str) -> str:
    """Instrument keys contain '|' and spaces; they must be percent-encoded when used inside a URL path."""
    return quote(key, safe="")


def _error_text(body: Any) -> str:
    try:
        errs = body.get("errors") if isinstance(body, dict) else None
        if errs:
            e = errs[0]
            return f"{e.get('errorCode') or e.get('error_code') or ''} {e.get('message', '')}".strip()
    except Exception:  # pragma: no cover
        pass
    return str(body)[:200]


class UpstoxClient:
    def __init__(self, token: str, session: Optional[requests.Session] = None, timeout: float = 8.0,
                 retries: int = 2, sleep=time.sleep, algo_name: str = ""):
        self.token = token
        self.session = session or requests.Session()
        self.timeout = timeout
        self.retries = retries
        self.sleep = sleep
        self.algo_name = algo_name

    def request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
                json_body: Optional[Dict[str, Any]] = None, base: str = BASE, order: bool = False) -> Any:
        """Returns the full decoded JSON payload (dict with status/data). Raises UpstoxError subclasses."""
        if not self.token:
            raise AuthError("No Upstox token configured")
        url = base + path
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if order and self.algo_name:
            headers["X-Algo-Name"] = self.algo_name
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            try:
                resp = self.session.request(method, url, params=params, json=json_body, headers=headers,
                                            timeout=self.timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                log.warning("Upstox %s %s network error (attempt %d): %s", method, path, attempt + 1, exc)
                self.sleep(0.5 * (attempt + 1))
                continue
            status = resp.status_code
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
            if status in (401, 403):
                raise AuthError(f"Upstox auth error {status}: {_error_text(body)}", status, body)
            if status == 429:
                last_exc = RateLimitError("Upstox rate limit (429)", status, body)
                self.sleep(1.5 * (attempt + 1))
                continue
            if status >= 500:
                last_exc = UpstoxError(f"Upstox server error {status}", status, body)
                self.sleep(0.5 * (attempt + 1))
                continue
            if status >= 400:
                raise UpstoxError(f"Upstox {method} {path} failed {status}: {_error_text(body)}", status, body)
            if not isinstance(body, dict) or body.get("status") != "success":
                raise UpstoxError(f"Upstox {method} {path}: unexpected reply: {_error_text(body)}", status, body)
            return body
        if isinstance(last_exc, UpstoxError):
            raise last_exc
        raise UpstoxError(f"Upstox {method} {path}: request failed after retries: {last_exc}")

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, base: str = BASE) -> Any:
        return self.request("GET", path, params=params, base=base).get("data")
