"""Explicit, single-request transport for public archive collection."""

from dataclasses import dataclass
from datetime import UTC, datetime
import http.client
import io
import ipaddress
import math
from queue import Empty, Queue
import socket
import ssl
from threading import Thread
import time
from types import MappingProxyType
from typing import Mapping
from urllib.parse import quote, urlsplit
import zlib

from .archive import SAFE_HEADERS
from .urls import canonical_url


@dataclass(frozen=True, slots=True)
class Result:
    status: int | None
    error: str | None
    headers: Mapping[str, str]
    captured_at: str
    elapsed_ms: int
    body: bytes | None
    decoded_bytes_read: int | None = None
    sent_monotonic: float | None = None


class _CaptureError(Exception):
    pass


_DEFAULT_PORT = {"http": 80, "https": 443}
_CHUNK = 16 * 1024
_V4_SPECIAL = tuple(map(ipaddress.IPv4Network, ("192.0.0.0/24", "192.88.99.0/24")))
_V6_UNICAST = ipaddress.IPv6Network("2000::/3")
_V6_SPECIAL = tuple(map(ipaddress.IPv6Network, ("2001::/23", "2002::/16", "3fff::/20")))
_GZIP_MIME = {"application/gzip", "application/x-gzip"}
_TEXT_MIME = {
    "application/xml", "application/json", "application/xhtml+xml", "text/html", "text/plain", "text/xml",
}


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _resolve(host, port, deadline):
    # libc resolution is blocking and has no per-call timeout. The resolver
    # thread can finish independently after expiry, but never opens a socket.
    results = Queue(maxsize=1)

    def resolve():
        try:
            results.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except OSError:
            results.put(None)

    Thread(target=resolve, daemon=True).start()
    try:
        answers = results.get(timeout=_remaining(deadline))
    except Empty:
        raise TimeoutError from None
    if not answers:
        raise _CaptureError("dns_failure")
    endpoints = []
    for family, _, _, _, sockaddr in answers:
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            raise _CaptureError("destination_denied") from None
        if (
            not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified
        ):
            raise _CaptureError("destination_denied")
        if family == socket.AF_INET and address.version == 4:
            if any(address in block for block in _V4_SPECIAL):
                raise _CaptureError("destination_denied")
            endpoints.append((family, (str(address), port)))
        elif family == socket.AF_INET6 and address.version == 6:
            if (
                sockaddr[3] or address.scope_id or address not in _V6_UNICAST
                or any(address in block for block in _V6_SPECIAL)
            ):
                raise _CaptureError("destination_denied")
            endpoints.append((family, (str(address), port, 0, 0)))
        else:
            raise _CaptureError("destination_denied")
    # One connect, with no fallback to another address after failure.
    return endpoints[0]


def _connect(family, sockaddr, host, tls, deadline):
    sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        sock.settimeout(_remaining(deadline))
        sock.connect(sockaddr)
        if tls:
            # Unlike create_default_context(), this does not honor SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            sock.settimeout(_remaining(deadline))
            sock = context.wrap_socket(sock, server_hostname=host)
        return sock
    except BaseException:
        sock.close()
        raise


class _DeadlineReader(io.RawIOBase):
    """Refresh the absolute deadline on every receive, including header reads."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, data):
        self.sock.settimeout(_remaining(self.deadline))
        return self.sock.recv_into(data)

    def makefile(self, mode):
        return _ResponseReader(self)


class _ResponseReader(io.BufferedReader):
    reading_head = True

    def readline(self, size=-1):
        line = super().readline(size)
        if self.reading_head and not line.endswith(b"\n"):
            raise http.client.IncompleteRead(b"")
        return line


class _HTTPResponse(http.client.HTTPResponse):
    """Treat malformed or prematurely terminated chunk framing as incomplete."""

    def _get_chunk_left(self):
        if self.chunk_left == 0:
            if self.fp.read(2) != b"\r\n":
                raise _CaptureError("incomplete_response")
            self.chunk_left = None
        return super()._get_chunk_left()

    def _read_next_chunk_size(self):
        line = self.fp.readline(8193)
        size = line[:-2].split(b";", 1)[0]
        if (
            len(line) > 8192 or not line.endswith(b"\r\n") or not size or len(size) > 16
            or any(char not in b"0123456789abcdefABCDEF" for char in size)
        ):
            raise _CaptureError("incomplete_response")
        return int(size, 16)

    def _read_and_discard_trailer(self):
        for _ in range(100):
            line = self.fp.readline(8193)
            if line == b"\r\n":
                return
            if len(line) > 8192 or not line.endswith(b"\r\n"):
                break
        raise _CaptureError("incomplete_response")


def _headers(message):
    headers = {}
    invalid = bool(message.defects)
    for name in SAFE_HEADERS:
        values = message.get_all(name, ())
        if not values:
            continue
        if len(set(values)) != 1 or any(c in values[0] for c in "\r\n\0"):
            invalid = True
        else:
            headers[name] = values[0]
    return headers, invalid


def _body(response, headers, max_bytes, sitemap, deadline, meter):
    mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    sitemap_gzip = sitemap and mime in _GZIP_MIME
    if mime and not (
        mime in _TEXT_MIME or (mime.startswith("application/") and mime.endswith(("+xml", "+json")))
        or sitemap and (mime == "application/octet-stream" or sitemap_gzip)
    ):
        raise _CaptureError("asset")
    encoding = headers.get("content-encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip", "x-gzip"}:
        raise _CaptureError("unsupported_content_encoding")
    lengths = response.headers.get_all("content-length", ())
    transfer = response.headers.get_all("transfer-encoding", ())
    if (
        lengths and (len(set(lengths)) != 1 or not lengths[0].strip().isascii()
                     or not lengths[0].strip().isdigit() or response.length is None)
        or transfer and (len(transfer) != 1 or not response.chunked or lengths)
    ):
        raise _CaptureError("invalid_response_headers")

    # Bound compressed wire bytes independently from decoded bytes, leaving
    # room for gzip framing even when the decoded-byte budget is small.
    wire_limit = max_bytes + (64 * 1024 if encoding != "identity" or sitemap else 0)
    if response.length is not None and response.length > wire_limit:
        raise _CaptureError("response_byte_limit")
    body = bytearray()
    wire_bytes = 0
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding != "identity" else None
    sniff_gzip = sitemap and decoder is None
    prefix = bytearray()
    while True:
        _remaining(deadline)
        wanted = min(_CHUNK, wire_limit - wire_bytes + 1)
        if decoder is None:
            wanted = min(wanted, max(2 if sniff_gzip else 1, max_bytes - len(body) - len(prefix) + 1))
        chunk = response.read1(wanted)
        if not chunk:
            if response.length or (decoder is not None and not decoder.eof):
                raise _CaptureError("incomplete_response")
            if sniff_gzip:
                body.extend(prefix)
                meter[0] = min(len(body), max_bytes)
            break
        wire_bytes += len(chunk)
        if decoder is None and not sniff_gzip:
            meter[0] = min(max_bytes, len(body) + len(chunk))
        if wire_bytes > wire_limit:
            raise _CaptureError("response_byte_limit")
        if sniff_gzip:
            prefix.extend(chunk)
            if len(prefix) < 2:
                continue
            chunk = prefix
            sniff_gzip = False
            if chunk.startswith(b"\x1f\x8b"):
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk, max_bytes - len(body) + 1)
            except zlib.error:
                raise _CaptureError("invalid_gzip") from None
        body.extend(chunk)
        meter[0] = min(len(body), max_bytes)
        if len(body) > max_bytes:
            raise _CaptureError("response_byte_limit")
        if decoder is not None and decoder.unused_data:
            raise _CaptureError("invalid_gzip")
        if len(body) >= 8 and _binary(body):
            raise _CaptureError("asset")
    if len(body) > max_bytes:
        raise _CaptureError("response_byte_limit")
    if sitemap_gzip and decoder is None:
        raise _CaptureError("invalid_gzip")
    if _binary(body):
        raise _CaptureError("asset")
    return bytes(body)


def _binary(body):
    if body.startswith((b"%PDF-", b"GIF87a", b"GIF89a", b"PK\x03\x04")):
        return True
    # UTF-16/32 documents with a BOM can legitimately contain NULs.
    return not body.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")) and any(
        octet < 32 and octet not in (9, 10, 12, 13) for octet in body[:512]
    )


def fetch(url: str, *, user_agent: str, max_bytes: int, timeout: float, sitemap: bool) -> Result:
    """Fetch exactly one canonical target; never follow redirects or retry."""
    if not math.isfinite(timeout) or timeout <= 0 or max_bytes < 0:
        raise ValueError("expected a positive finite timeout and a nonnegative byte cap")
    started = time.monotonic()
    deadline = started + min(timeout, 20)
    captured_at = datetime.now(UTC).isoformat()
    status, error, headers, body = None, None, {}, None
    meter = [0]
    sent_monotonic = None
    try:
        try:
            url = canonical_url(url)
        except ValueError:
            raise _CaptureError("destination_denied") from None
        if not user_agent or any(ord(char) < 32 or ord(char) == 127 for char in user_agent):
            raise ValueError("invalid capture user agent")
        parts = urlsplit(url)
        # Preserve existing percent escapes and an explicitly empty query.
        target = quote(url[len(parts.scheme) + len(parts.netloc) + 3:], safe="/%?&=;:+,~!$'()*@[]")
        request = (
            f"GET {target} HTTP/1.1\r\nHost: {parts.netloc}\r\nUser-Agent: {user_agent}\r\n"
            "Accept: */*\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("latin-1")
        family, sockaddr = _resolve(parts.hostname, parts.port or _DEFAULT_PORT[parts.scheme], deadline)
        with _connect(family, sockaddr, parts.hostname, parts.scheme == "https", deadline) as sock:
            sock.settimeout(_remaining(deadline))
            try:
                sock.sendall(request)
            finally:
                sent_monotonic = time.monotonic()
            with _HTTPResponse(_DeadlineReader(sock, deadline), method="GET") as response:
                try:
                    response.begin()
                finally:
                    if response.fp is not None:
                        response.fp.reading_head = False
                    if isinstance(response.status, int) and 100 <= response.status <= 599:
                        status = response.status
                        captured_at = datetime.now(UTC).isoformat()
                headers, invalid = _headers(response.headers)
                if invalid:
                    raise _CaptureError("invalid_response_headers")
                if status is None or status < 200:
                    raise _CaptureError("invalid_http_status")
                if status == 206:
                    raise _CaptureError("incomplete_response")
                if 200 <= status < 300 and status != 204:
                    body = _body(response, headers, max_bytes, sitemap, deadline, meter)
    except _CaptureError as exc:
        error = str(exc)
    except TimeoutError:
        error = "transport_timeout"
    except (http.client.IncompleteRead, http.client.RemoteDisconnected, ConnectionResetError):
        error = "incomplete_response" if status is not None else "transport_failure"
    except ssl.SSLError:
        error = "tls_failure"
    except http.client.HTTPException:
        error = "invalid_http_response"
    except OSError:
        error = "transport_failure"
    return Result(status, error, MappingProxyType(headers), captured_at, int((time.monotonic() - started) * 1000),
                  body, meter[0], sent_monotonic)
