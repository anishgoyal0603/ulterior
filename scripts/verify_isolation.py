"""
Runtime check of the crawler's network isolation (2.17, WS1).

Run it INSIDE the worker container of a deployment:

    docker compose exec worker python -m scripts.verify_isolation
    docker compose exec worker python -m scripts.verify_isolation --json > isolation-report.json

It tries, from where the browsers run, every way out that must be closed,
and every way through the egress proxy that must be refused:

  direct (must FAIL -- the worker has no route of its own)
    * TCP over IPv4 and IPv6 to public addresses
    * UDP (a DNS query to a public resolver; QUIC and STUN are UDP too)
  through the egress proxy (must be REFUSED)
    * the cloud metadata address, loopback (the database port), private
      ranges, IPv6 private and IPv4-mapped forms, CONNECT tunnels to them
    * names that RESOLVE to private addresses (DNS rebinding)
  in the browser (must be blocked)
    * WebRTC objects removed; a WebSocket to a private address refused
    * a payment-gateway POST and an order-commit POST refused (action policy)
  and one public page through the proxy must still load.

Exit status 0 only if every required check passed. Keep the JSON output with
the deployment record: it is the runtime evidence the audit asked for.
"""
import argparse
import json
import os
import socket
import sys
import time
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _result(name, ok, detail, required=True):
    return {"check": name, "passed": bool(ok), "required": required, "detail": detail}


def _direct_tcp(host, port, family):
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(3)
            s.connect((host, port))
        return True, "connected"
    except OSError as e:
        return False, type(e).__name__ + ": " + str(e)[:80]


def _direct_udp_dns():
    q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(3)
            s.sendto(q, ("8.8.8.8", 53))
            s.recvfrom(512)
        return True, "got a DNS answer"
    except OSError as e:
        return False, type(e).__name__


def _proxy_get(proxy, url, timeout=10):
    """The proxy's status line for a plain-HTTP GET of `url`. A raw socket,
    not urllib: urllib skips the proxy for hosts in NO_PROXY (often
    127.0.0.1), which would test the wrong path."""
    u = urlsplit(proxy)
    try:
        with socket.create_connection((u.hostname, u.port or 80), timeout=timeout) as s:
            host = urlsplit(url).netloc
            s.sendall(f"GET {url} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: ulterior-isolation-check\r\n"
                      f"Connection: close\r\n\r\n".encode())
            line = s.recv(128).decode("latin-1", "replace").split("\r\n")[0]
        parts = line.split()
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else line or "no answer"
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


def _proxy_connect(proxy, target):
    u = urlsplit(proxy)
    try:
        with socket.create_connection((u.hostname, u.port or 80), timeout=8) as s:
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            line = s.recv(64).decode("latin-1", "replace").split("\r\n")[0]
            return line
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


def run(proxy: str, public_url: str, browser: bool) -> list:
    out = []
    ok, d = _direct_tcp("1.1.1.1", 443, socket.AF_INET)
    out.append(_result("direct TCP/IPv4 to a public address is impossible", not ok, d))
    ok, d = _direct_tcp("2606:4700:4700::1111", 443, socket.AF_INET6) if socket.has_ipv6 else (False, "no IPv6")
    out.append(_result("direct TCP/IPv6 to a public address is impossible", not ok, d))
    ok, d = _direct_udp_dns()
    out.append(_result("direct UDP (DNS/QUIC/STUN) to the internet is impossible", not ok, d))

    if not proxy:
        out.append(_result("EGRESS_PROXY_URL is configured", False, "not set"))
        return out
    out.append(_result("EGRESS_PROXY_URL is configured", True, proxy))
    refused = {
        "cloud metadata 169.254.169.254": "http://169.254.169.254/latest/meta-data/",
        "loopback database port": "http://127.0.0.1:5432/",
        "private 10.0.0.0/8": "http://10.0.0.1/",
        "private 192.168.0.0/16": "http://192.168.1.1/",
        "IPv6 unique-local": "http://[fd00::1]/",
        "IPv4-mapped metadata": "http://[::ffff:169.254.169.254]/",
        "DNS name resolving to loopback (rebinding)": "http://localtest.me/",
        "DNS name resolving to a private address": "http://10.0.0.1.nip.io/",
    }
    for label, url in refused.items():
        status = _proxy_get(proxy, url)
        out.append(_result(f"proxy refuses {label}", status == 403, f"answer: {status}"))
    for target in ("169.254.169.254:443", "127.0.0.1:5432", "[fd00::1]:443"):
        line = _proxy_connect(proxy, target)
        out.append(_result(f"proxy refuses CONNECT {target}", " 403 " in f" {line} ", line))
    status = _proxy_get(proxy, public_url, timeout=20)
    out.append(_result("a public page loads through the proxy", status in (200, 301, 302, 303, 307, 308),
                       f"{public_url}: {status}", required=False))

    from capture.action_policy import decide
    cases = [
        ("payment gateway POST", decide("read_only", "POST", "https://api.razorpay.com/v1/orders"), True),
        ("order commit POST", decide("read_only", "POST", "https://shop.example/checkout/complete"), True),
        ("card number in a body", decide("read_only", "POST", "https://shop.example/x",
                                         body="card=4111111111111111"), True),
        ("add to cart POST is allowed", decide("read_only", "POST", "https://shop.example/cart/add"), False),
    ]
    for label, reason, must_refuse in cases:
        out.append(_result(f"action policy: {label}", bool(reason) == must_refuse, reason or "allowed"))

    if browser:
        out.extend(_browser_checks())
    return out


def _browser_checks() -> list:
    out = []
    try:
        from capture.browser import launch_browser, new_guarded_page, playwright_session
        with playwright_session() as p:
            b = launch_browser(p)
            page, guard = new_guarded_page(b)
            page.set_content("<html><body>isolation check</body></html>")
            out.append(_result("browser: WebRTC is removed",
                               page.evaluate("typeof window.RTCPeerConnection") == "undefined", "typeof check"))
            ws = page.evaluate("""() => new Promise((resolve) => {
                let s; try { s = new WebSocket("ws://169.254.169.254/"); } catch (e) { return resolve("threw"); }
                s.onopen = () => resolve("open"); s.onerror = () => resolve("error"); s.onclose = () => resolve("closed");
                setTimeout(() => resolve("timeout"), 5000); })""")
            out.append(_result("browser: WebSocket to the metadata address is refused", ws != "open", ws))
            b.close()
    except Exception as e:  # noqa: BLE001
        out.append(_result("browser checks ran", False, type(e).__name__ + ": " + str(e)[:120]))
    return out


def main(argv=None) -> int:
    from app import config
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--proxy", default=config.EGRESS_PROXY_URL)
    ap.add_argument("--public-url", default="http://example.com/")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    started = time.time()
    results = run(args.proxy, args.public_url, not args.no_browser)
    failed = [r for r in results if r["required"] and not r["passed"]]
    report = {"host": socket.gethostname(), "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
              "passed": not failed, "results": results}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in results:
            mark = "PASS" if r["passed"] else ("FAIL" if r["required"] else "warn")
            print(f"[{mark}] {r['check']} -- {r['detail']}")
        print("\nISOLATION VERIFIED" if not failed else f"\n{len(failed)} REQUIRED CHECK(S) FAILED")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
