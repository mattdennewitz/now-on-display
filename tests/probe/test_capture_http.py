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
        f"User-Agent: {AGENT}".encode(), b"Accept: */*", b"Accept-Encoding: identity",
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
