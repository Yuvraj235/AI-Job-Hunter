"""The verifier's own HTTP retrieval: fresh, public-only, bounded, no shared state.

It does not reuse the discovery or research clients: a new client per run, ``no-cache``
headers, no cookies, no redirects to another site, public IP addresses only, bounded size and
time. A transport can be injected for tests (no network in the test suite).
"""

from __future__ import annotations

import hashlib
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

MAX_BYTES = 2_000_000
TIMEOUT = 20.0
USER_AGENT = "YuvrajAIJobHunter-Verifier/1 (independent check; contact via the candidate)"


@dataclass
class Fetched:
    url: str
    status: int  # 0 on a network failure
    body: bytes = b""
    error: str = ""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest() if self.body else ""

    def json(self) -> object | None:
        import json

        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def public_https_url(url: str) -> bool:
    """HTTPS, default port, no credentials, and every address the host resolves to is public."""
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return False
        if parsed.port not in (None, 443):
            return False
        host = parsed.hostname.casefold().rstrip(".")
        if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
            return False
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            addresses = {ipaddress.ip_address(row[4][0].split("%", 1)[0])
                         for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        return bool(addresses) and all(address.is_global and not address.is_multicast for address in addresses)
    except (OSError, ValueError):
        return False


class VerifierFetcher:
    """One per verification run. ``transport`` replaces the network in tests; with a transport
    the public-address check is skipped (the test transport never reaches a real address)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    async def get(self, url: str) -> Fetched:
        if self.transport is None and not public_https_url(url):
            return Fetched(url, 0, error="Refused: not a public HTTPS address.")
        headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache",
                   "Accept": "application/json, text/html;q=0.9"}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=TIMEOUT, follow_redirects=False,
                                         headers=headers, cookies=None) as client:
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        return Fetched(url, response.status_code, error="Redirect not followed.")
                    if int(response.headers.get("content-length") or 0) > MAX_BYTES:
                        return Fetched(url, response.status_code, error="Response too large.")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            return Fetched(url, response.status_code, error="Response too large.")
                    return Fetched(url, response.status_code, bytes(body))
        except httpx.HTTPError as exc:
            return Fetched(url, 0, error=type(exc).__name__)
