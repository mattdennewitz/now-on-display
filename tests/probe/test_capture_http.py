import gzip
import socket
from datetime import datetime, timedelta
from threading import Thread
from unittest.mock import Mock

import pytest

from now_on_display import capture_http


URL = "http://museum.example/exhibitions?view=on%20display"
AGENT = "Probe/1 (+https://contact.example/)"
PUBLIC = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 80))


def _fetch(url=URL, *, limit=1024, timeout=2, sitemap=False):
    return capture_http.fetch(url, user_agent=AGENT, max_bytes=limit, timeout=timeout, sitemap=sitemap)


def _response(status, headers=(), body=b""):
    return f"HTTP/1.1 {status}\r\n".encode() + b"".join(h + b"\r\n" for h in headers) + b"\r\n" + body


@pytest.fixture
def wire(monkeypatch):
    dns = Mock(return_value=[PUBLIC])
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", dns)

    def serve(response, *, eof=True):
        request = bytearray()
        client, server = socket.socketpair()
        connect = Mock(return_value=client)
        monkeypatch.setattr(capture_http, "_connect", connect)

        def write_response():
            with server:
                server.settimeout(3)
                try:
                    while not request.endswith(b"\r\n\r\n"):
                        block = server.recv(4096)
                        if not block:
                            return
                        request.extend(block)
                    server.sendall(response)
                    if not eof:
                        server.recv(1)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass

        worker = Thread(target=write_response, daemon=True)
        worker.start()
        return request, dns, connect

    return serve


def test_one_direct_get_preserves_safe_metadata(wire, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://proxy.invalid/")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid/")
    request, dns, connect = wire(_response("200 OK", (
        b"Content-Type: text/html; charset=UTF-8", b"Content-Length: 6", b'ETag: "one"',
        b"Last-Modified: Thu, 01 Jan 2026 00:00:00 GMT", b"Set-Cookie: private=value",
        b"Date: Fri, 02 Jan 2026 00:00:00 GMT", b"WWW-Authenticate: Basic realm=private",
    ), b"<p>ok!"))
    result = _fetch()
    dns.assert_called_once_with("museum.example", 80, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    assert connect.call_count == 1
    assert connect.call_args.args[:4] == (socket.AF_INET, ("93.184.216.34", 80), "museum.example", False)
    assert request.split(b"\r\n") == [
        b"GET /exhibitions?view=on%20display HTTP/1.1", b"Host: museum.example",
        f"User-Agent: {AGENT}".encode(), b"Accept: */*",
        f"Accept-Encoding: {capture_http._ACCEPT_ENCODING}".encode(),
        b"Connection: close", b"", b"",
    ]
    assert (result.status, result.error, result.body) == (200, None, b"<p>ok!")
    assert result.headers == {
        "content-type": "text/html; charset=UTF-8", "etag": '"one"',
        "last-modified": "Thu, 01 Jan 2026 00:00:00 GMT", "date": "Fri, 02 Jan 2026 00:00:00 GMT",
    }
    assert result.elapsed_ms >= 0 and datetime.fromisoformat(result.captured_at).utcoffset() == timedelta(0)
    with pytest.raises(TypeError):
        result.headers["etag"] = "different"


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.1.2", "224.0.0.1", "240.0.0.1",
    "192.0.2.17", "192.0.0.42", "::1", "::ffff:8.8.8.8", "fe80::1", "fc00::1", "ff02::1",
    "64:ff9b::a00:1", "2002:a00:1::1", "2001:db8::1",
])
def test_one_nonpublic_dns_answer_denies_entire_destination(monkeypatch, ip):
    family, address = (socket.AF_INET6, (ip, 80, 0, 0)) if ":" in ip else (socket.AF_INET, (ip, 80))
    resolve = Mock(return_value=[PUBLIC, (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)])
    connect = Mock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(capture_http, "_connect", connect)
    result = _fetch()
    assert (result.status, result.error, result.body) == (None, "destination_denied", None)
    resolve.assert_called_once()
    connect.assert_not_called()


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://a:b@museum.example/", "http://museum.example:81/"])
def test_syntactic_denials_precede_dns(monkeypatch, url):
    dns = Mock(side_effect=AssertionError("must not resolve"))
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", dns)
    assert _fetch(url).error == "destination_denied"
    dns.assert_not_called()


def test_dns_errors_have_stable_reason(monkeypatch):
    dns = Mock(side_effect=socket.gaierror("resolver details"))
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", dns)
    assert _fetch().error == "dns_failure"
    dns.assert_called_once()


@pytest.mark.parametrize(("status", "headers", "expected"), [
    ("302 Found", (b"Location: /next", b'ETag: "r"'), {"location": "/next", "etag": '"r"'}),
    ("429 Too Many Requests", (b"Retry-After: 120",), {"retry-after": "120"}),
    ("401 Unauthorized", (), {}), ("403 Forbidden", (), {}), ("503 Unavailable", (), {}),
    ("204 No Content", (), {}),
])
def test_status_only_outcomes_do_not_wait_for_body(wire, status, headers, expected):
    _, dns, connect = wire(_response(status, (*headers, b"Content-Length: 99999")), eof=False)
    result = _fetch()
    assert (result.status, result.error, result.headers, result.body) == (int(status[:3]), None, expected, None)
    dns.assert_called_once()
    connect.assert_called_once()


@pytest.mark.parametrize(("status", "headers", "unsafe"), [
    ("302 Found", (b"Location: /one", b"location: /two"), "location"),
    ("429 Too Many Requests", (b"Retry-After: 120", b"retry-after: 5"), "retry-after"),
    ("301 Moved", (b"Location: /one", b" /two"), "location"),
])
def test_conflicting_relevant_headers_fail_closed(wire, status, headers, unsafe):
    wire(_response(status, (*headers, b'ETag: "safe"')))
    result = _fetch()
    assert (result.status, result.error, result.body) == (int(status[:3]), "invalid_response_headers", None)
    assert unsafe not in result.headers and result.headers["etag"] == '"safe"'


@pytest.mark.parametrize(("headers", "body", "code"), [
    ((b"Content-Length: 20",), b"", "response_byte_limit"),
    ((b"Content-Length: 8",), b"abc", "incomplete_response"),
    ((b"Transfer-Encoding: chunked",), b"4\r\nxx", "incomplete_response"),
    ((b"Transfer-Encoding: chunked",), b"2\r\nxx\r\n0\r\n", "incomplete_response"),
    ((b"Transfer-Encoding: chunked",), b"2\r\nxx!!0\r\n\r\n", "incomplete_response"),
    ((b"Transfer-Encoding: chunked",), b"5\r\nabcde\r\n5\r\nfghij\r\n0\r\n\r\n", "response_byte_limit"),
    ((b"Content-Type: image/png", b"Content-Length: 90000"), b"", "asset"),
    ((b"Content-Type: application/pdf",), b"", "asset"),
    ((b"Content-Type: text/javascript",), b"", "asset"),
    ((b"Content-Type: text/plain",), b"abc\0def", "asset"),
    ((b"Content-Encoding: gzip",), gzip.compress(b"a" * 1000), "response_byte_limit"),
    ((b"Content-Encoding: gzip",), gzip.compress(b"abcdef")[:-2], "incomplete_response"),
    ((b"Content-Encoding: gzip",), b"invalid", "invalid_gzip"),
])
def test_bounded_body_failures_preserve_response(wire, headers, body, code):
    wire(_response("200 OK", (*headers, b'ETag: "safe"'), body))
    result = _fetch(limit=8)
    assert (result.status, result.error, result.body) == (200, code, None)
    assert result.headers["etag"] == '"safe"'


def test_redirect_with_unterminated_headers_is_incomplete(wire):
    wire(b"HTTP/1.1 302 Found\r\nLocation: /next\r\n")
    result = _fetch()
    assert (result.status, result.error, result.headers, result.body) == (302, "incomplete_response", {}, None)


@pytest.mark.parametrize(("headers", "sitemap"), [
    ((b"Content-Encoding: gzip", b"Content-Type: text/xml"), False),
    ((b"Content-Type: application/gzip",), True),
    ((b"Content-Type: application/octet-stream",), True),
])
def test_unsolicited_gzip_and_gzip_sitemap_are_decoded_at_exact_cap(wire, headers, sitemap):
    decoded = b"<urlset/>"
    compressed = gzip.compress(decoded)
    wire(_response("200 OK", (*headers, b"Transfer-Encoding: chunked"),
                   b"1\r\n" + compressed[:1] + b"\r\n" + f"{len(compressed) - 1:x}\r\n".encode()
                   + compressed[1:] + b"\r\n0\r\n\r\n"))
    result = _fetch(limit=len(decoded), sitemap=sitemap)
    assert (result.status, result.error, result.body) == (200, None, decoded)


def test_short_deadline_preserves_response_on_stalled_body(wire):
    wire(_response("200 OK", (b"Content-Length: 10",), b"abc"), eof=False)
    result = _fetch(timeout=0.25)
    assert (result.status, result.error, result.body) == (200, "transport_timeout", None)


def test_connect_uses_numeric_address_and_verified_tls_for_original_host(monkeypatch):
    numeric = ("93.184.216.34", 443)
    sock = Mock()
    tls = Mock()
    factory = Mock(return_value=tls)
    sock_factory = Mock(return_value=sock)
    monkeypatch.setattr(capture_http.socket, "socket", sock_factory)
    monkeypatch.setattr(capture_http.ssl, "SSLContext", factory)
    deadline = capture_http.time.monotonic() + 2
    assert capture_http._connect(socket.AF_INET, numeric, "museum.example", True, deadline) is tls.wrap_socket.return_value
    sock_factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    sock.connect.assert_called_once_with(numeric)
    factory.assert_called_once_with(capture_http.ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs.assert_called_once_with()
    tls.wrap_socket.assert_called_once_with(sock, server_hostname="museum.example")


def test_multi_value_recon_headers_join_while_cookies_stay_stripped(wire):
    wire(_response(
        "200 OK",
        (
            b"Link: <https://museum.example/wp-json/>; rel=\"https://api.w.org/\"",
            b"link: <https://museum.example/feed/>; rel=\"alternate\"",
            b"Vary: Accept-Encoding",
            b"Vary: Accept-Language",
            b"Set-Cookie: session=secret",
            b"X-Generator: WordPress 6.5",
        ),
        b"<html><body>ok</body></html>",
    ))
    result = _fetch()
    assert result.error is None
    assert "set-cookie" not in result.headers
    assert result.headers["link"] == '<https://museum.example/wp-json/>; rel="https://api.w.org/", <https://museum.example/feed/>; rel="alternate"'
    assert result.headers["vary"] == "Accept-Encoding, Accept-Language"
    assert result.headers["x-generator"] == "WordPress 6.5"


def test_streaming_sitemap_truncation_recovers_utf8_prefix(wire):
    payload = b"<urlset>" + b"<url><loc>https://museum.example/a</loc></url>" + (b"x" * 64) + b"</urlset>"
    wire(_response("200 OK", (b"Content-Type: application/xml", f"Content-Length: {len(payload)}".encode()), payload))
    truncated = capture_http.fetch(
        "https://museum.example/sitemap.xml", user_agent=AGENT, max_bytes=60, timeout=2, sitemap=True,
        truncate_sitemap=True,
    )
    assert (truncated.status, truncated.error, truncated.truncated) == (200, None, True)
    assert truncated.body == payload[:60]

    gzipped = gzip.compress(payload)
    wire(_response("200 OK", (b"Content-Encoding: gzip", b"Content-Type: text/xml"), gzipped))
    gz_truncated = capture_http.fetch(
        "https://museum.example/sitemap.xml", user_agent=AGENT, max_bytes=60, timeout=2, sitemap=True,
        truncate_sitemap=True,
    )
    assert (gz_truncated.status, gz_truncated.error, gz_truncated.truncated) == (200, None, True)
    assert gz_truncated.body == payload[:60]


def test_brotli_and_deflate_decoding_and_truncation(wire):
    import brotli
    import zlib

    # Brotli decode
    html = b"<html><body><main>Brotli Exhibition</main></body></html>"
    wire(_response("200 OK", (b"Content-Encoding: br", b"Content-Type: text/html"), brotli.compress(html)))
    res = _fetch(limit=1024)
    assert (res.status, res.error, res.body) == (200, None, html)

    # Brotli sitemap truncation
    sm = b"<urlset><url><loc>https://museum.example/x</loc></url>" + b"y" * 200 + b"</urlset>"
    wire(_response("200 OK", (b"Content-Encoding: br", b"Content-Type: application/xml"), brotli.compress(sm)))
    res_trunc = capture_http.fetch(
        "https://museum.example/sitemap.xml", user_agent=AGENT, max_bytes=55, timeout=2, sitemap=True, truncate_sitemap=True,
    )
    assert (res_trunc.status, res_trunc.error, res_trunc.truncated) == (200, None, True)
    assert res_trunc.body == sm[:55]

    # Deflate raw (wbits=-15) and zlib-wrapped decode
    co = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = co.compress(html) + co.flush()
    wire(_response("200 OK", (b"Content-Encoding: deflate", b"Content-Type: text/html"), raw_deflate))
    res_def = _fetch(limit=1024)
    assert (res_def.status, res_def.error, res_def.body) == (200, None, html)


def test_ipv6_fallback_to_ipv4_and_pooled_tls_context(monkeypatch):
    # Reset cached context first
    monkeypatch.setattr(capture_http, "_CACHED_TLS_CONTEXT", None)
    ctx1 = capture_http._get_tls_context()
    ctx2 = capture_http._get_tls_context()
    assert ctx1 is ctx2

    v6 = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:4860:4860::8888", 80, 0, 0))
    dns = Mock(return_value=[v6, PUBLIC])
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", dns)

    client, server = socket.socketpair()
    attempts = []

    def fake_connect(family, sockaddr, host, tls, deadline):
        attempts.append((family, sockaddr))
        if family == socket.AF_INET6:
            raise OSError("network unreachable")
        return client

    monkeypatch.setattr(capture_http, "_connect", fake_connect)

    def serve():
        with server:
            server.settimeout(3)
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += server.recv(4096)
            server.sendall(_response("200 OK", (b"Content-Type: text/html", b"Content-Length: 2"), b"ok"))

    t = Thread(target=serve, daemon=True)
    t.start()
    res = _fetch(limit=1024)
    assert (res.status, res.error, res.body) == (200, None, b"ok")
    assert [a[0] for a in attempts] == [socket.AF_INET6, socket.AF_INET]


def test_async_capture_client_handles_compression_ssrf_and_headers():
    import asyncio
    import brotli
    import httpx

    body_text = b"<html><body>Async Brotli</body></html>"
    compressed = brotli.compress(body_text)

    class _RawAsyncStream(httpx.AsyncByteStream):
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        async def __aiter__(self):
            yield self._payload

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/dup":
            return httpx.Response(
                302,
                headers=[("location", "/a"), ("location", "/b")],
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html; charset=utf-8",
                "content-encoding": "br",
                "set-cookie": "secret=1",
                "link": '<https://museum.example/feed>; rel="alternate"',
            },
            stream=_RawAsyncStream(compressed),
        )

    async def run():
        transport = httpx.MockTransport(handler)
        async with capture_http.AsyncCaptureClient(transport=transport) as client:
            assert client.http2_enabled is True
            ok = await client.fetch(URL, user_agent=AGENT, max_bytes=1024, timeout=2.0)
            dup = await client.fetch("http://museum.example/dup", user_agent=AGENT, max_bytes=1024, timeout=2.0)
            denied = await client.fetch("http://127.0.0.1/", user_agent=AGENT, max_bytes=1024, timeout=2.0)
            return ok, dup, denied

    ok, dup, denied = asyncio.run(run())
    assert (ok.status, ok.error, ok.body) == (200, None, body_text)
    assert "set-cookie" not in ok.headers and "link" in ok.headers
    assert (dup.status, dup.error, dup.body) == (302, "invalid_response_headers", None)
    assert (denied.status, denied.error, denied.body) == (None, "destination_denied", None)


def test_safe_async_network_backend_fallback_and_ssrf(monkeypatch):
    import asyncio
    import httpcore

    calls = []

    class FakeInnerBackend:
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            calls.append((host, port))
            if ":" in host:
                raise httpcore.ConnectError("v6 down")
            return "v4-stream"

        async def connect_unix_socket(self, *a, **kw):
            raise AssertionError("unused")

        async def sleep(self, s):
            return None

    v6 = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:4860:4860::8888", 443, 0, 0))
    v4 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", Mock(return_value=[v6, v4]))
    backend = capture_http._SafeAsyncNetworkBackend(FakeInnerBackend())
    stream = asyncio.run(backend.connect_tcp("museum.example", 443, timeout=2.0))
    assert stream == "v4-stream"
    assert calls == [("2001:4860:4860::8888", 443), ("93.184.216.34", 443)]

    loopback = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 80))
    monkeypatch.setattr(capture_http.socket, "getaddrinfo", Mock(return_value=[v4, loopback]))
    with pytest.raises(capture_http._CaptureError, match="destination_denied"):
        asyncio.run(backend.connect_tcp("museum.example", 80, timeout=2.0))


def test_body_accumulator_truncates_when_first_chunk_exceeds_wire_limit():
    acc = capture_http._BodyAccumulator({"content-type": "application/xml"}, max_bytes=32, sitemap=True, truncate_sitemap=True)
    # First chunk alone exceeds wire_limit (= 32 + 64 KiB)
    huge_chunk = b"<urlset><url><loc>https://m.example/1</loc></url>" + (b"x" * 70000)
    stopped = acc.feed(huge_chunk)
    assert stopped is True
    raw, truncated = acc.finish(incomplete=True)
    assert truncated is True
    assert raw == huge_chunk[:32]


def test_decode_html_sanitizes_control_chars_and_snapshots_retain_multi_value_headers():
    from now_on_display.archive import Capture
    from now_on_display.html_parse import decode_html, parse_html_selector
    from now_on_display.snapshots import selected_headers

    mime, text = decode_html(b"<html><body><p>A\x00B\x07C\x0bD\nE</p></body></html>", "text/html")
    assert mime == "text/html"
    assert "\x00" not in text and "\x07" not in text and "\x0b" not in text
    assert "\n" in text
    sel = parse_html_selector(text)
    assert "A" in " ".join(sel.xpath("//p/text()").getall())

    kept = selected_headers({
        "Content-Type": "text/html",
        "Link": '</wp-json/>; rel="https://api.w.org/"',
        "Cache-Control": "public, max-age=60",
        "X-Generator": "WordPress 6.5",
        "Set-Cookie": "secret=1",
    })
    assert "link" in kept and "cache-control" in kept and "x-generator" in kept
    assert "set-cookie" not in kept

    cap = Capture(
        url="https://m.example/",
        captured_at="2026-11-29T00:00:00+00:00",
        status=200,
        headers=kept,
        sha256="a" * 64,
        body_path="bodies/" + "a" * 64,
        bytes=10,
        provenance="direct_public_capture",
        truncated=True,
    )
    assert cap.model_dump()["truncated"] is True
    cap_untrunc = Capture(
        url="https://m.example/",
        captured_at="2026-11-29T00:00:00+00:00",
        status=200,
        headers=kept,
        sha256="a" * 64,
        body_path="bodies/" + "a" * 64,
        bytes=10,
        provenance="direct_public_capture",
    )
    assert "truncated" not in cap_untrunc.model_dump()


def test_async_network_backend_fallback_client_cause_chain_and_fetch_many(monkeypatch):
    import asyncio
    import socket
    import ssl
    import time
    import httpcore
    import httpx
    from now_on_display import capture_http

    class _FakeStream(httpcore.AsyncNetworkStream):
        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return b""

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return None

        async def aclose(self) -> None:
            return None

    class _FallbackBackend(httpcore.AsyncNetworkBackend):
        def __init__(self):
            self.calls = []

        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            self.calls.append((host, timeout))
            if ":" in host:
                raise TimeoutError("blackholed ipv6")
            return _FakeStream()

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    monkeypatch.setattr(
        capture_http.socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:4860:4860::8888", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port)),
        ],
    )
    inner = _FallbackBackend()
    backend = capture_http._SafeAsyncNetworkBackend(inner)
    stream = asyncio.run(backend.connect_tcp("example.org", 443, timeout=16.0))
    assert isinstance(stream, _FakeStream)
    assert len(inner.calls) == 2
    assert inner.calls[0][0] == "2001:4860:4860::8888" and inner.calls[0][1] <= 5.0
    assert inner.calls[1][0] == "93.184.216.34"

    # Private DNS answer denied.
    monkeypatch.setattr(
        capture_http.socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))],
    )
    with __import__("pytest").raises(capture_http._CaptureError, match="destination_denied"):
        asyncio.run(backend.connect_tcp("localhost.example", 80, timeout=2.0))

    # Multi-hop __cause__ chain unwinding for ssl.SSLError and overall anyio timeout.
    class _CauseTransport(httpx.AsyncBaseTransport):
        def __init__(self, mode: str):
            self.mode = mode

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if self.mode == "ssl":
                outer = httpx.ConnectError("connect failed")
                mid = OSError("wrapped")
                mid.__cause__ = ssl.SSLError("bad cert")
                outer.__cause__ = mid
                raise outer
            await asyncio.sleep(0.3)
            return httpx.Response(200, content=b"late")

    async def _run_errors():
        async with capture_http.AsyncCaptureClient(transport=_CauseTransport("ssl")) as c1:
            r1 = await c1.fetch("https://a.example/", user_agent="Test/1.0", max_bytes=1024, timeout=2.0)
        async with capture_http.AsyncCaptureClient(transport=_CauseTransport("slow")) as c2:
            r2 = await c2.fetch("https://b.example/", user_agent="Test/1.0", max_bytes=1024, timeout=0.05)
        return r1, r2

    err_ssl, err_to = asyncio.run(_run_errors())
    assert err_ssl.error == "tls_failure"
    assert err_to.error == "transport_timeout"

    # fetch_many concurrency bound & per-host pacing outside semaphore.
    active = {"cur": 0, "max": 0}
    seen_urls: list[str] = []

    class _CountingClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def fetch(self, url, **kwargs):
            active["cur"] += 1
            active["max"] = max(active["max"], active["cur"])
            seen_urls.append(url)
            await asyncio.sleep(0.02)
            active["cur"] -= 1
            return capture_http.Result(200, None, {"content-type": "text/plain"}, "2026-11-29T00:00:00+00:00", 1, b"ok")

    monkeypatch.setattr(capture_http, "AsyncCaptureClient", _CountingClient)
    urls = [f"https://h{i}.example/" for i in range(6)]
    t0 = time.monotonic()
    many = asyncio.run(capture_http.fetch_many(urls, user_agent="Test/1.0", max_bytes=1024, timeout=2.0, concurrency=2, per_host_delay=0.1))
    assert len(many) == 6
    assert active["max"] <= 2
    # Different hosts should NOT wait for each other's per_host_delay.
    assert (time.monotonic() - t0) < 0.25
