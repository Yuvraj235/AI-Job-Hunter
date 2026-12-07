"""Network isolation for the assistant-controlled browser.

The form assistant must never transmit an application, so the rule is enforced below the
page rather than by it. A disabled Submit button or a page-level route proves nothing: page
JavaScript, input handlers, timers, dedicated/shared/service workers, speculation-rules
prefetches, pop-ups and redirects can all send requests on their own.

Three independent layers; a byte leaves the machine only if every one of them lets it through:

1. **Egress proxy** (:class:`EgressProxy`). Chromium is launched with all of its traffic,
   loopback included, forced through a proxy owned by this process. Plain HTTP is forwarded only
   for GET/HEAD requests with no body and no protocol upgrade, one request per connection;
   HTTPS only as a tunnel to port 443. Destinations are resolved by the proxy and pinned; private
   and local addresses are refused (so neither a redirect nor DNS rebinding can reach the local
   network), and so are LinkedIn and Indeed. QUIC, DNS prefetch and non-proxied WebRTC UDP are
   disabled so that nothing bypasses the proxy. :meth:`EgressProxy.freeze` aborts every open
   connection and tunnel and refuses every later one.
2. **Browser context** (:class:`LockedBrowser`). Service workers and downloads are blocked. Every
   request of every page, frame and dedicated worker is routed: GET/HEAD only, a main-page
   navigation only for the initial load, and nothing at all after the freeze (a blocked
   navigation is answered locally with ``204 No Content`` so the page stays put). WebSockets are
   always closed, pop-ups are closed, and shared workers, WebRTC and WebTransport are removed from
   every page (best effort: the proxy is the control for anything they would send).
3. **Offline emulation** for the whole context after the freeze.

:meth:`LockedBrowser.freeze` is called after the page has loaded and before anything is
inspected, typed, selected or uploaded. From then on nothing is sent: no write request, no read
request (a URL could carry typed data) and no DNS lookup by the proxy. Before the freeze the
browser holds only the employer's page; the assistant has entered nothing.

Consequently the assistant browser can never submit an application, even if the owner presses
Submit in it: the owner completes the submission in their own browser.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

from job_hunter.policy import is_forbidden_application_url

READ_METHODS = frozenset({"GET", "HEAD"})
#: Chromium switches that close the paths around the proxy and the request router.
CHROMIUM_ARGS = (
    "--disable-quic",
    "--dns-prefetch-disable",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--no-pings",
    "--disable-background-networking",
)
#: Removed from every document before page scripts run (defence in depth; see the module doc).
INIT_SCRIPT = """(() => {
  for (const name of ['SharedWorker', 'RTCPeerConnection', 'webkitRTCPeerConnection', 'RTCDataChannel',
                      'WebTransport']) {
    try { Object.defineProperty(globalThis, name, {value: undefined, writable: false, configurable: false}); }
    catch (e) {}
  }
})();"""
NAVIGATION_TIMEOUT_MS = 30_000
#: How long the page may keep fetching (GET only) after ``load`` before the network is cut.
SETTLE_BEFORE_FREEZE_MS = 5_000
MAX_LOG = 200
_HEAD_LIMIT = 64 * 1024
_IO_TIMEOUT = 30
_REFUSAL = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate", "te",
    "trailer", "upgrade", "transfer-encoding",
}


def describe(method: str, url: str) -> str:
    """``METHOD host[:port]/path`` (never the query string) for the blocked-request log."""
    try:
        parsed = urlsplit(url)
        where = f"{parsed.netloc}{parsed.path or '/'}" if parsed.netloc else url.split("?", 1)[0]
    except ValueError:
        where = "?"
    return f"{method.upper()} {where}"[:200]


def _parse_head(head: bytes) -> tuple[str, str, list[tuple[str, str]]] | None:
    try:
        lines = head.decode("latin-1").split("\r\n")
    except UnicodeDecodeError:
        return None
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        return None
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line or line[0] in " \t":  # obsolete line folding is refused
            return None
        name, value = line.split(":", 1)
        headers.append((name.strip(), value.strip()))
    return parts[0].upper(), parts[1], headers


def _authority(target: str) -> tuple[str, int] | None:
    host, _, port = target.rpartition(":")
    if not host or not port.isdigit():
        return None
    return host.strip("[]"), int(port)


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class EgressProxy:
    """A loopback HTTP proxy that every connection of the assistant browser must go through."""

    def __init__(self, *, allow_private_hosts: bool = False, log: list[str] | None = None):
        #: Tests only: lets the browser reach a fixture server on this machine, on any port.
        self.allow_private_hosts = allow_private_hosts
        self.frozen = False
        self.refused: list[str] = log if log is not None else []
        self.forwarded: list[str] = []
        self._server: asyncio.base_events.Server | None = None
        self._open: set[asyncio.StreamWriter] = set()

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("The egress proxy is not running.")
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def start(self) -> EgressProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, limit=_HEAD_LIMIT)
        return self

    def freeze(self) -> None:
        """Abort every open connection and tunnel; refuse every later one. Irreversible."""
        self.frozen = True
        for writer in list(self._open):
            writer.transport.abort()
        self._open.clear()

    async def close(self) -> None:
        self.freeze()
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 5)
            except (TimeoutError, OSError):
                pass
            self._server = None

    # ----------------------------------------------------------------- policy
    def _refuse_reason(self, method: str, target: str, headers: list[tuple[str, str]]) -> tuple[str, str, int, str]:
        """(reason or "", host, port, origin-form path)."""
        if method == "CONNECT":
            authority = _authority(target)
            if authority is None:
                return "malformed tunnel request", "", 0, ""
            host, port = authority
            path = ""
            if self.frozen:
                return "network frozen", host, port, path
            if not self.allow_private_hosts and port != 443:
                return "tunnels go only to port 443", host, port, path
        else:
            try:
                parsed = urlsplit(target)
                port = parsed.port or 80
            except ValueError:
                return "malformed URL", "", 0, ""
            host = parsed.hostname or ""
            path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
            if parsed.scheme != "http" or not host:
                return "not an absolute http URL", host, port, path
            if self.frozen:
                return "network frozen", host, port, path
            if method not in READ_METHODS:
                return "write method", host, port, path
            if not self.allow_private_hosts and port != 80:
                return "plain HTTP goes only to port 80", host, port, path
            names = {name.casefold(): value for name, value in headers}
            if names.get("content-length", "0") not in {"", "0"} or "transfer-encoding" in names:
                return "request with a body", host, port, path
            if "upgrade" in names:
                return "protocol upgrade", host, port, path
        if is_forbidden_application_url(f"https://{host}/"):
            return "LinkedIn/Indeed host", host, port, path
        return "", host, port, path

    async def _resolve(self, host: str, port: int) -> str | None:
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
            addresses = [host]
        except ValueError:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError:
                return None
            addresses = [str(info[4][0]) for info in infos]
        if not addresses:
            return None
        if not self.allow_private_hosts and not all(_is_public(address) for address in addresses):
            return None  # every answer must be public, or rebinding could pick the private one
        return addresses[0]

    # -------------------------------------------------------------- transport
    def _log_refusal(self, method: str, host: str, port: int, path: str, reason: str) -> None:
        if len(self.refused) < MAX_LOG:
            where = f"{host}:{port}{path.split('?', 1)[0]}" if host else "?"
            self.refused.append(f"proxy {method} {where} ({reason})"[:200])

    async def _refuse(self, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(_REFUSAL)
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    async def _pipe(self, source: asyncio.StreamReader, destination: asyncio.StreamWriter) -> None:
        try:
            while not self.frozen:
                data = await source.read(65536)
                if not data or self.frozen:
                    break
                destination.write(data)
                await destination.drain()
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            if self.frozen:
                destination.transport.abort()
            else:
                destination.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._open.add(writer)
        upstream: asyncio.StreamWriter | None = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _IO_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError, OSError):
                return
            request = _parse_head(head)
            if request is None:
                self._log_refusal("?", "", 0, "", "malformed request")
                await self._refuse(writer)
                return
            method, target, headers = request
            reason, host, port, path = self._refuse_reason(method, target, headers)
            address = None if reason else await self._resolve(host, port)
            if not reason and address is None:
                reason = "private, local or unresolvable destination"
            if not reason and self.frozen:  # re-checked after every await
                reason = "network frozen"
            if reason:
                self._log_refusal(method, host, port, path, reason)
                await self._refuse(writer)
                return
            upstream_reader, upstream = await asyncio.wait_for(asyncio.open_connection(address, port), _IO_TIMEOUT)
            self._open.add(upstream)
            if self.frozen:
                self._log_refusal(method, host, port, path, "network frozen")
                return
            if len(self.forwarded) < MAX_LOG:
                self.forwarded.append(f"{method} {host}:{port}{path.split('?', 1)[0]}"[:200])
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(self._pipe(reader, upstream), self._pipe(upstream_reader, writer))
                return
            kept = [(name, value) for name, value in headers if name.casefold() not in _HOP_BY_HOP]
            lines = [f"{method} {path} HTTP/1.1", *(f"{name}: {value}" for name, value in kept), "Connection: close"]
            upstream.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await upstream.drain()
            # One request per connection: the client side is never read again, so nothing the
            # browser sends next on this connection can reach the server unchecked.
            await self._pipe(upstream_reader, writer)
        except (ConnectionError, OSError, TimeoutError, UnicodeEncodeError):
            pass
        finally:
            for stream in (writer, upstream):
                if stream is not None:
                    self._open.discard(stream)
                    if self.frozen:
                        stream.transport.abort()
                    else:
                        stream.close()


class LockedBrowser:
    """One page in a locked-down Chromium context behind an :class:`EgressProxy`.

    Usage: ``await open()``, ``await load(url)``, ``await freeze()`` (before anything is typed),
    then work with :attr:`page` offline; ``await close()``. Also an async context manager.
    """

    def __init__(self, *, headless: bool, allow_private_hosts: bool = False):
        self.headless = headless
        #: Every request that was refused, by the browser router or the proxy, in order.
        self.blocked: list[str] = []
        self.proxy = EgressProxy(allow_private_hosts=allow_private_hosts, log=self.blocked)
        self.frozen = False
        self.loaded = False
        self.page: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None

    async def __aenter__(self) -> LockedBrowser:
        return await self.open()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def open(self) -> LockedBrowser:
        from playwright.async_api import async_playwright

        await self.proxy.start()
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless, proxy={"server": self.proxy.url}, args=list(CHROMIUM_ARGS)
            )
            self._context = await self._browser.new_context(service_workers="block", accept_downloads=False)
            await self._context.add_init_script(INIT_SCRIPT)
            await self._context.route("**/*", self._route)
            await self._context.route_web_socket("**/*", self._web_socket)
            self.page = await self._context.new_page()
            self._context.on("page", self._popup)
        except BaseException:
            await self.close()
            raise
        return self

    def _log(self, entry: str) -> None:
        if len(self.blocked) < MAX_LOG:
            self.blocked.append(entry)

    def _permitted(self, request: Any, method: str) -> bool:
        if self.frozen or method not in READ_METHODS:
            return False
        if not request.is_navigation_request():
            return True
        try:
            frame = request.frame
        except Exception:  # noqa: BLE001 - e.g. a worker's request; refuse what cannot be placed
            return False
        if frame.page is not self.page:
            return False  # a pop-up
        if frame.parent_frame is not None:
            return True  # an iframe of the page, before the freeze
        return not self.loaded  # the main page navigates only for its initial load

    async def _route(self, route: Any, request: Any) -> None:
        method = request.method.upper()
        if self._permitted(request, method):
            await route.continue_()
            return
        self._log(describe(method, request.url))
        try:
            if request.is_navigation_request():
                await route.fulfill(status=204, body="")  # answered here: the page stays as it is
            else:
                await route.abort("blockedbyclient")
        except Exception:  # noqa: BLE001 - the page or frame went away; nothing was sent
            pass

    async def _web_socket(self, web_socket: Any) -> None:
        self._log(describe("WEBSOCKET", web_socket.url))
        try:
            await web_socket.close()
        except Exception:  # noqa: BLE001
            pass

    async def _popup(self, page: Any) -> None:
        if page is self.page:
            return
        self._log("POPUP closed")
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass

    async def load(self, url: str, *, settle_ms: int = SETTLE_BEFORE_FREEZE_MS) -> None:
        """Load the page (GET only) and let it settle briefly; the network is still read-only."""
        await self.page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
        self.loaded = True
        if settle_ms > 0:
            try:
                await self.page.wait_for_load_state("networkidle", timeout=settle_ms)
            except Exception:  # noqa: BLE001 - a page that never idles is frozen as it is
                pass

    async def freeze(self) -> None:
        """Cut the network for good. Call before inspecting, typing, selecting or uploading."""
        self.frozen = True
        self.proxy.freeze()
        if self._context is not None:
            await self._context.set_offline(True)

    async def close(self) -> None:
        self.frozen = True
        self.proxy.freeze()
        for closer in (
            getattr(self._context, "close", None),
            getattr(self._browser, "close", None),
            getattr(self._playwright, "stop", None),
        ):
            if closer is None:
                continue
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass
        self._context = self._browser = self._playwright = None
        await self.proxy.close()
