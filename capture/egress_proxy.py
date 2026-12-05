"""
A tiny local HTTP proxy that every crawling browser is forced through.

WHY: the navigation guard checks a URL by resolving its host in Python, then
lets Chromium continue -- and Chromium resolves the host AGAIN, on its own.
A hostile DNS server with a zero TTL can answer the first lookup with a
public address and the second with 169.254.169.254 or 127.0.0.1 (DNS
rebinding). Checking the name is not enough; the check has to happen on the
address actually connected to.

This proxy is that place. Chromium sends every request to it (HTTP as
absolute-form requests, HTTPS and WebSockets as CONNECT tunnels). For each
one the proxy resolves the host ONCE, refuses if any address is private,
loopback, link-local, carrier-grade NAT, NAT64, ... (the same rules as
app/ssrf_guard.py), and then connects to that exact validated address. There
is no second lookup to rebind. With all traffic proxied, Chromium's
"disable_non_proxied_udp" WebRTC policy also leaves WebRTC no route out.

Scope: it listens on 127.0.0.1 only, on a random port, for this process's
own browsers. Chromium always connects to loopback names (localhost,
127.0.0.1, [::1]) directly; those are still checked by the navigation guard,
and in production loopback is refused there.

Off switch: EGRESS_PROXY=off (for diagnosing a site that will not load).
"""
import asyncio
import re
import ipaddress
import logging
import socket
import threading
from collections import deque
from typing import Callable, List, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_MAX_HEAD = 64 * 1024
_IDLE_SECONDS = 120
# When the browser closes its side of an HTTPS tunnel, the server side gets
# this long to finish, then both are torn down. Waiting for the server's own
# FIN instead kept every tunnel (and its upstream socket) open for up to
# _IDLE_SECONDS after each audit, because CDNs hold idle TLS open that long.
_TUNNEL_DRAIN_SECONDS = 2


def _default_resolver(host: str, port: int) -> List[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def _default_ip_allowed(ip: str) -> bool:
    from app.ssrf_guard import _is_private_or_reserved
    return not _is_private_or_reserved(ip)


def _default_trusted() -> set:
    """host:port of this server's own public address (PUBLIC_BASE_URL). The
    hosted practice storefront lives there; in development that is
    127.0.0.1:8000, which the address rules would otherwise refuse. Set by
    server configuration only."""
    from urllib.parse import urlsplit as _split
    from app import config
    u = _split(config.PUBLIC_BASE_URL)
    if not u.hostname:
        return set()
    port = u.port or (443 if u.scheme == "https" else 80)
    return {f"{u.hostname.lower()}:{port}"}


class EgressProxy:
    def __init__(self, resolver: Optional[Callable[[str, int], List[str]]] = None,
                 ip_allowed: Optional[Callable[[str], bool]] = None,
                 trusted_hostports: Optional[set] = None,
                 listen_host: str = "127.0.0.1", listen_port: int = 0):
        # listen_host other than loopback: the standalone egress service
        # (python -m capture.egress_proxy), reachable only on the private
        # network shared with the workers. Clients from public addresses
        # are refused there too -- it must never act as an open proxy.
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.resolver = resolver or _default_resolver
        self.ip_allowed = ip_allowed or _default_ip_allowed
        self.trusted = trusted_hostports if trusted_hostports is not None else (
            _default_trusted() if ip_allowed is None else set())
        self.port: Optional[int] = None
        # Bounded: the shared proxy lives as long as the process.
        self.refused: deque = deque(maxlen=500)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None

    # ---------------------------------------------------------------- life
    def start(self) -> int:
        t = threading.Thread(target=self._run, name="egress-proxy", daemon=True)
        t.start()
        if not self._ready.wait(10) or self._error or not self.port:
            raise RuntimeError(f"egress proxy did not start: {self._error!r}")
        return self.port

    def _run(self) -> None:
        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            server = self._loop.run_until_complete(
                asyncio.start_server(self._handle, host=self.listen_host, port=self.listen_port))
            self.port = server.sockets[0].getsockname()[1]
        except BaseException as exc:      # noqa: BLE001 -- reported to start()
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    # ---------------------------------------------------------------- policy
    async def _pick_addresses(self, host: str, port: int) -> Optional[List[str]]:
        host = host.strip("[]")
        trusted = f"{host.lower()}:{port}" in self.trusted
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
            candidates = [host]
        except ValueError:
            try:
                candidates = await asyncio.get_running_loop().run_in_executor(
                    None, self.resolver, host, port)
            except Exception:
                return None
        if not candidates:
            return None
        # Every address must be allowed, not just the first: a name that
        # resolves to one public and one internal address is refused.
        if not trusted and not all(self.ip_allowed(ip) for ip in candidates):
            return None
        # Every address passed, so any of them may be used. IPv4 first: many
        # containers and Indian ISPs have no IPv6 route, and an AAAA answer
        # listed first used to fail the whole request after a 15 s timeout.
        return sorted(candidates, key=lambda ip: ":" in ip)

    # ---------------------------------------------------------------- traffic
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        try:
            peer = (writer.get_extra_info("peername") or ("", 0))[0]
            if not _private_client(peer):
                writer.close()
                return
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
            if len(head) > _MAX_HEAD:
                return await self._reply(writer, 431, "Request header too large")
            lines = head.decode("latin-1").split("\r\n")
            # A bare CR or LF inside a line is not HTTP: a request line or
            # header smuggling a second line past this parser is refused.
            if any("\r" in ln or "\n" in ln for ln in lines):
                return await self._reply(writer, 400, "Bad request line")
            method, target, version = (lines[0].split(" ", 2) + ["", ""])[:3]
            if not version.startswith("HTTP/") or " " in version:
                return await self._reply(writer, 400, "Bad request line")
            if method.upper() == "CONNECT":
                # host:port, or [v6]:port. No colon, or a port that is not a
                # number, is a 400 -- it used to raise and drop the socket.
                m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\]:(\d{1,5})|([^\s:\[\]]+):(\d{1,5})", target or "")
                if not m:
                    return await self._reply(writer, 400, "Bad CONNECT target")
                host = m.group(1) or m.group(3)
                port = int(m.group(2) or m.group(4))
                if not host or not 1 <= port <= 65535:
                    return await self._reply(writer, 400, "Bad CONNECT target")
                rest = b""
            else:
                url = urlsplit(target)
                if url.scheme not in ("http",) or not url.hostname:
                    return await self._reply(writer, 400, "Absolute http URL required")
                # Same rule as app/ssrf_guard.py: no user:pass@ in a URL.
                if url.username is not None or url.password is not None or "@" in url.netloc:
                    return await self._reply(writer, 400, "Credentials in URL refused")
                try:
                    port = url.port if url.port is not None else 80
                except ValueError:
                    return await self._reply(writer, 400, "Bad port")
                host = url.hostname
                if not 1 <= port <= 65535:
                    return await self._reply(writer, 400, "Bad port")
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                kept = [ln for ln in lines[1:] if ln and not ln.lower().startswith(
                    ("proxy-connection:", "proxy-authorization:", "connection:", "keep-alive:"))]
                # One request per upstream connection: a reused proxy
                # connection could otherwise carry a request for a different
                # host down this already-validated tunnel.
                rest = ("\r\n".join([f"{method} {path} {version}"] + kept + ["Connection: close", "", ""])
                        ).encode("latin-1")

            addresses = await self._pick_addresses(host, port)
            if not addresses:
                note = f"{host}:{port}"
                if note not in self.refused:
                    self.refused.append(note)
                return await self._reply(writer, 403, "Blocked by audit network policy")

            up_reader = None
            for address in addresses:          # only addresses that were checked
                try:
                    up_reader, upstream_writer = await asyncio.wait_for(
                        asyncio.open_connection(address, port), timeout=8)
                    break
                except (OSError, asyncio.TimeoutError):
                    continue
            if up_reader is None:
                return await self._reply(writer, 502, "Could not connect")
            if method.upper() == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                upstream_writer.write(rest)
                await upstream_writer.drain()
            await self._relay(reader, upstream_writer, up_reader, writer,
                              tunnel=method.upper() == "CONNECT")
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                ConnectionError, OSError, ValueError):
            pass
        finally:
            for w in (upstream_writer, writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    async def _relay(self, reader, upstream_writer, up_reader, writer, tunnel: bool) -> None:
        """Run both directions until the exchange is over, then stop both.

        Over when the SERVER side finishes. If the CLIENT side finishes first:
          * plain HTTP -- a half-close after the request is legal and the
            reply must still arrive, so the download keeps its full idle time;
          * CONNECT tunnel -- the browser has closed the tab or the socket;
            the server gets _TUNNEL_DRAIN_SECONDS and is then cut off.
        Both tasks are always cancelled AND awaited, so none is left pending.
        """
        upload = asyncio.ensure_future(self._pipe(reader, upstream_writer))
        download = asyncio.ensure_future(self._pipe(up_reader, writer))
        try:
            done, _ = await asyncio.wait({upload, download}, return_when=asyncio.FIRST_COMPLETED)
            if download not in done:
                grace = _TUNNEL_DRAIN_SECONDS if tunnel else _IDLE_SECONDS
                await asyncio.wait({download}, timeout=grace)
        finally:
            for task in (upload, download):
                task.cancel()
            await asyncio.gather(upload, download, return_exceptions=True)

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        """Copy until EOF, then pass the EOF on (a half-close), without
        closing the connection the other direction still needs."""
        try:
            while True:
                data = await asyncio.wait_for(src.read(65536), timeout=_IDLE_SECONDS)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
            if dst.can_write_eof():
                dst.write_eof()
        except Exception:
            pass

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int, text: str) -> None:
        body = text.encode()
        writer.write(f"HTTP/1.1 {code} {text}\r\nContent-Type: text/plain\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        except Exception:
            pass


_shared: dict = {}
_shared_lock = threading.Lock()


def _private_client(ip: str) -> bool:
    """Loopback or a private-network peer (a worker on the internal compose
    network). Anything else is refused before a byte is read."""
    try:
        addr = ipaddress.ip_address((ip or "").split("%")[0])
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_private


def shared_proxy(trust_own_server: bool = False) -> EgressProxy:
    """One proxy per process and kind, started on first use.

    Only the hosted practice-store audits get the proxy that trusts this
    server's own PUBLIC_BASE_URL. Every other audit gets one that trusts
    nothing: if PUBLIC_BASE_URL resolved to a private address inside a
    network (split-horizon DNS), a customer audit must not be able to reach
    it through the exemption."""
    with _shared_lock:
        proxy = _shared.get(trust_own_server)
        if proxy is None:
            proxy = EgressProxy(trusted_hostports=None if trust_own_server else set())
            proxy.start()
            _shared[trust_own_server] = proxy
        return proxy


def main(argv=None) -> None:
    """The standalone egress service (docker-compose.yml "egress").

    Two listeners: one that trusts nothing (customer audits) and one that
    also allows this deployment's own PUBLIC_BASE_URL (the hosted practice
    store). The worker container sits on an internal network with no route
    out; these listeners are its only way to the internet, and every
    connection they make is checked at connect time."""
    import argparse
    import signal
    import logging
    from app.logging_setup import configure_logging
    configure_logging()
    ap = argparse.ArgumentParser(description="Ulterior egress proxy")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8899, help="untrusted listener (customer audits)")
    ap.add_argument("--trusted-port", type=int, default=8898, help="listener that also allows PUBLIC_BASE_URL")
    args = ap.parse_args(argv)
    plain = EgressProxy(trusted_hostports=set(), listen_host=args.host, listen_port=args.port)
    own = EgressProxy(trusted_hostports=None, listen_host=args.host, listen_port=args.trusted_port)
    plain.start()
    own.start()
    logging.getLogger("ulterior.egress").info(
        "egress proxy listening", extra={"event": "egress_started", "port": plain.port, "trusted_port": own.port})
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()


if __name__ == "__main__":
    main()
