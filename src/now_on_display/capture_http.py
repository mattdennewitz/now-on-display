"""Explicit, single-request transport (sync HTTP/1.1 + async HTTP/2) for public capture."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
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
from urllib.parse import quote, urlsplit
import zlib

import anyio
import httpcore
import httpx

try:
    import brotli
except ImportError:  # pragma: no cover
    brotli = None

try:
    import h2  # noqa: F401
    _HAS_H2 = True
except ImportError:  # pragma: no cover
    _HAS_H2 = False

from .archive import MULTI_VALUE_HEADERS, SAFE_HEADERS, SINGLE_VALUE_HEADERS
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
    truncated: bool = False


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
_ACCEPT_ENCODING = "gzip, deflate, br" if brotli is not None else "gzip, deflate"
_SUPPORTED_ENCODINGS = {"identity", "gzip", "x-gzip", "deflate"} | ({"br"} if brotli is not None else set())

_REAL_SSL_CONTEXT = ssl.SSLContext
_CACHED_TLS_CONTEXT: ssl.SSLContext | None = None


def _get_tls_context(*, alpn_h2: bool = False, dedicated: bool = False) -> ssl.SSLContext:
    """Return a pooled TLS client context, respecting test monkeypatches of ssl.SSLContext."""
    global _CACHED_TLS_CONTEXT
    if ssl.SSLContext is not _REAL_SSL_CONTEXT:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        return context
    if dedicated or alpn_h2:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        if alpn_h2 and _HAS_H2:
            context.set_alpn_protocols(["h2", "http/1.1"])
        return context
    if _CACHED_TLS_CONTEXT is None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        _CACHED_TLS_CONTEXT = context
    return _CACHED_TLS_CONTEXT


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _validate_dns_answers(answers, port: int) -> list[tuple[int, tuple]]:
    """Validate every DNS answer against public-only policy; order with dual-stack fallback."""
    if not answers:
        raise _CaptureError("dns_failure")
    endpoints: list[tuple[int, tuple]] = []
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
    # Preserve primary record first, placing the first alternate address family
    # second so IPv6->IPv4 (or IPv4->IPv6) fallback happens within one retry.
    first_family = endpoints[0][0]
    alt_idx = next((idx for idx, ep in enumerate(endpoints) if ep[0] != first_family), None)
    if alt_idx is not None and alt_idx > 1:
        alt = endpoints.pop(alt_idx)
        endpoints.insert(1, alt)
    return endpoints


def _resolve(host, port, deadline) -> list[tuple[int, tuple]]:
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
    return _validate_dns_answers(answers, port)


def _connect(family, sockaddr, host, tls, deadline):
    sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        sock.settimeout(_remaining(deadline))
        sock.connect(sockaddr)
        if tls:
            # Unlike create_default_context(), _get_tls_context does not honor SSLKEYLOGFILE.
            context = _get_tls_context()
            sock.settimeout(_remaining(deadline))
            sock = context.wrap_socket(sock, server_hostname=host)
        return sock
    except BaseException:
        sock.close()
        raise


def _connect_any(endpoints: list[tuple[int, tuple]], host: str, tls: bool, deadline: float):
    """Connect to the primary validated address, falling back once on connect failure."""
    last_exc: BaseException | None = None
    has_fallback = len(endpoints) >= 2
    for idx, (family, sockaddr) in enumerate(endpoints[:2]):
        rem = _remaining(deadline)
        ep_deadline = min(deadline, time.monotonic() + min(rem / 2.0, 5.0)) if (idx == 0 and has_fallback) else deadline
        try:
            return _connect(family, sockaddr, host, tls, ep_deadline)
        except (OSError, TimeoutError) as exc:
            last_exc = exc
            if time.monotonic() >= deadline:
                raise
    assert last_exc is not None
    raise last_exc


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


def _headers_from_pairs(pairs: Iterable[tuple[str, str]], *, invalid: bool = False) -> tuple[dict[str, str], bool]:
    grouped: dict[str, list[str]] = {}
    for raw_name, raw_val in pairs:
        name = raw_name.lower()
        if name in SAFE_HEADERS:
            grouped.setdefault(name, []).append(raw_val)
    headers: dict[str, str] = {}
    for name in SAFE_HEADERS:
        values = grouped.get(name)
        if not values:
            continue
        if name in SINGLE_VALUE_HEADERS:
            if len(set(values)) != 1 or any(c in values[0] for c in "\r\n\0"):
                invalid = True
            else:
                headers[name] = values[0]
        elif name in MULTI_VALUE_HEADERS:
            if any(any(c in value for c in "\r\n\0") for value in values):
                invalid = True
            else:
                seen = list(dict.fromkeys(value.strip() for value in values if value.strip()))
                if seen:
                    headers[name] = ", ".join(seen)
    return headers, invalid


def _headers(message):
    return _headers_from_pairs(message.raw_items(), invalid=bool(message.defects))


def _trim_utf8(data: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 multibyte sequence after byte truncation."""
    if not data:
        return data
    end = len(data)
    pos = max(0, end - 4)
    for i in range(end - 1, pos - 1, -1):
        b = data[i]
        if b < 0x80:
            return data
        if b >= 0xC0:
            expected = 2 if b < 0xE0 else (3 if b < 0xF0 else 4)
            if end - i < expected:
                return data[:i]
            return data
    return data


def _binary(body: bytes | bytearray) -> bool:
    if body.startswith((b"%PDF-", b"GIF87a", b"GIF89a", b"PK\x03\x04")):
        return True
    # UTF-16/32 documents with a BOM can legitimately contain NULs.
    return not body.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")) and any(
        octet < 32 and octet not in (9, 10, 12, 13) for octet in body[:512]
    )


class _ZlibDecoder:
    def __init__(self, wbits: int, error_code: str) -> None:
        self._dec = zlib.decompressobj(wbits)
        self.error_code = error_code

    def decompress(self, data: bytes, max_length: int) -> bytes:
        try:
            return self._dec.decompress(data, max_length)
        except zlib.error:
            raise _CaptureError(self.error_code) from None

    @property
    def eof(self) -> bool:
        return self._dec.eof

    @property
    def unused_data(self) -> bytes:
        return self._dec.unused_data


class _DeflateDecoder:
    """Decode RFC 1950 zlib-wrapped deflate, falling back to raw RFC 1951 deflate."""

    error_code = "invalid_deflate"

    def __init__(self) -> None:
        self._dec = zlib.decompressobj(zlib.MAX_WBITS)
        self._tried_raw = False
        self._started = False

    def decompress(self, data: bytes, max_length: int) -> bytes:
        try:
            out = self._dec.decompress(data, max_length)
            self._started = True
            return out
        except zlib.error:
            if self._started or self._tried_raw:
                raise _CaptureError(self.error_code) from None
            self._tried_raw = True
            self._dec = zlib.decompressobj(-zlib.MAX_WBITS)
            try:
                out = self._dec.decompress(data, max_length)
            except zlib.error:
                raise _CaptureError(self.error_code) from None
            self._started = True
            return out

    @property
    def eof(self) -> bool:
        return self._dec.eof

    @property
    def unused_data(self) -> bytes:
        return self._dec.unused_data


class _BrotliDecoder:
    error_code = "invalid_brotli"

    def __init__(self) -> None:
        self._dec = brotli.Decompressor()

    def decompress(self, data: bytes, max_length: int) -> bytes:
        try:
            out = self._dec.process(bytes(data), output_buffer_limit=max(1, max_length))
        except brotli.error:
            raise _CaptureError(self.error_code) from None
        if not self._dec.can_accept_more_data() and len(out) < max_length:
            try:
                extra = self._dec.process(b"", output_buffer_limit=1)
            except brotli.error:
                raise _CaptureError(self.error_code) from None
            if extra:
                out = out + extra
        return out

    @property
    def eof(self) -> bool:
        return self._dec.is_finished()

    @property
    def unused_data(self) -> bytes:
        return b""


def _make_decoder(encoding: str):
    if encoding in {"gzip", "x-gzip"}:
        return _ZlibDecoder(16 + zlib.MAX_WBITS, "invalid_gzip")
    if encoding == "deflate":
        return _DeflateDecoder()
    if encoding == "br" and brotli is not None:
        return _BrotliDecoder()
    return None


class _BodyAccumulator:
    """Shared streaming byte-cap, decompression, and sitemap-prefix truncation state."""

    def __init__(self, headers: Mapping[str, str], max_bytes: int, sitemap: bool, truncate_sitemap: bool) -> None:
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        self.sitemap_gzip = bool(sitemap and mime in _GZIP_MIME)
        if mime and not (
            mime in _TEXT_MIME or (mime.startswith("application/") and mime.endswith(("+xml", "+json")))
            or sitemap and (mime == "application/octet-stream" or self.sitemap_gzip)
        ):
            raise _CaptureError("asset")
        encoding = headers.get("content-encoding", "identity").strip().lower() or "identity"
        if encoding not in _SUPPORTED_ENCODINGS:
            raise _CaptureError("unsupported_content_encoding")
        self.encoding = encoding
        self.max_bytes = max_bytes
        self.allow_truncate = bool(sitemap and truncate_sitemap and max_bytes > 0)
        self.wire_limit = max_bytes + (64 * 1024 if encoding != "identity" or sitemap else 0)
        self.decoder = _make_decoder(encoding)
        self.sniff_gzip = bool(sitemap and self.decoder is None)
        self.prefix = bytearray()
        self.body = bytearray()
        self.wire_bytes = 0
        self.decoded_bytes = 0
        self.truncated = False

    def next_read_size(self) -> int | None:
        wanted = min(_CHUNK, self.wire_limit - self.wire_bytes + (0 if self.allow_truncate else 1))
        if self.decoder is None:
            wanted = min(
                wanted,
                max(
                    2 if self.sniff_gzip else 1,
                    self.max_bytes - len(self.body) - len(self.prefix) + (0 if self.allow_truncate else 1),
                ),
            )
        if self.allow_truncate and wanted <= 0:
            self.truncated = True
            return None
        return wanted

    def feed(self, chunk: bytes) -> bool:
        """Process one incoming wire chunk; return True if truncation stop reached."""
        self.wire_bytes += len(chunk)
        if self.decoder is None and not self.sniff_gzip:
            self.decoded_bytes = min(self.max_bytes, len(self.body) + len(chunk))
        if self.wire_bytes > self.wire_limit:
            if self.allow_truncate:
                if self.body:
                    self.truncated = True
                    return True
                keep = max(0, self.wire_limit - (self.wire_bytes - len(chunk)))
                chunk = chunk[:keep]
                self.wire_bytes = self.wire_limit
                self.truncated = True
                if not chunk:
                    return True
            else:
                raise _CaptureError("response_byte_limit")
        if self.sniff_gzip:
            self.prefix.extend(chunk)
            if len(self.prefix) < 2:
                return False
            chunk = bytes(self.prefix)
            self.prefix.clear()
            self.sniff_gzip = False
            if chunk.startswith(b"\x1f\x8b"):
                self.decoder = _make_decoder("gzip")
        if self.decoder is not None:
            remaining_dec = self.max_bytes - len(self.body) + (0 if self.allow_truncate else 1)
            chunk = self.decoder.decompress(
                chunk, max(1, remaining_dec) if not self.allow_truncate else remaining_dec,
            )
        if self.allow_truncate and len(self.body) + len(chunk) > self.max_bytes:
            self.body.extend(chunk[: self.max_bytes - len(self.body)])
            self.decoded_bytes = len(self.body)
            self.truncated = True
            return True
        self.body.extend(chunk)
        self.decoded_bytes = min(len(self.body), self.max_bytes)
        if len(self.body) > self.max_bytes:
            raise _CaptureError("response_byte_limit")
        if self.decoder is not None and self.decoder.unused_data:
            raise _CaptureError(self.decoder.error_code)
        if len(self.body) >= 8 and _binary(self.body):
            raise _CaptureError("asset")
        if self.allow_truncate and len(self.body) >= self.max_bytes:
            self.truncated = True
            return True
        return self.truncated

    def finish(self, *, incomplete: bool = False) -> tuple[bytes, bool]:
        if not self.truncated:
            if incomplete or (self.decoder is not None and not self.decoder.eof):
                raise _CaptureError("incomplete_response")
            if self.sniff_gzip and self.prefix:
                self.body.extend(self.prefix)
                self.decoded_bytes = min(len(self.body), self.max_bytes)
        if len(self.body) > self.max_bytes:
            raise _CaptureError("response_byte_limit")
        if self.sitemap_gzip and self.decoder is None:
            raise _CaptureError("invalid_gzip")
        if _binary(self.body):
            raise _CaptureError("asset")
        raw = bytes(self.body)
        if self.truncated:
            raw = _trim_utf8(raw)
            self.decoded_bytes = len(raw)
        return raw, self.truncated


def _body(response, headers, max_bytes, sitemap, deadline, meter, *, truncate_sitemap=False):
    acc = _BodyAccumulator(headers, max_bytes, sitemap, truncate_sitemap)
    lengths = response.headers.get_all("content-length", ())
    transfer = response.headers.get_all("transfer-encoding", ())
    if (
        lengths and (len(set(lengths)) != 1 or not lengths[0].strip().isascii()
                     or not lengths[0].strip().isdigit() or response.length is None)
        or transfer and (len(transfer) != 1 or not response.chunked or lengths)
    ):
        raise _CaptureError("invalid_response_headers")
    if not acc.allow_truncate and response.length is not None and response.length > acc.wire_limit:
        raise _CaptureError("response_byte_limit")
    try:
        while True:
            _remaining(deadline)
            wanted = acc.next_read_size()
            if wanted is None:
                break
            chunk = response.read1(wanted)
            if not chunk:
                return acc.finish(incomplete=bool(response.length))
            if acc.feed(chunk):
                break
        return acc.finish(incomplete=False)
    finally:
        meter[0] = acc.decoded_bytes


def fetch(url: str, *, user_agent: str, max_bytes: int, timeout: float, sitemap: bool,
          truncate_sitemap: bool = False) -> Result:
    """Fetch exactly one canonical target; never follow redirects or retry."""
    if not math.isfinite(timeout) or timeout <= 0 or max_bytes < 0:
        raise ValueError("expected a positive finite timeout and a nonnegative byte cap")
    started = time.monotonic()
    deadline = started + min(timeout, 20)
    captured_at = datetime.now(UTC).isoformat()
    status, error, headers, body = None, None, {}, None
    meter = [0]
    sent_monotonic = None
    truncated = False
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
            f"Accept: */*\r\nAccept-Encoding: {_ACCEPT_ENCODING}\r\nConnection: close\r\n\r\n"
        ).encode("latin-1")
        endpoints = _resolve(parts.hostname, parts.port or _DEFAULT_PORT[parts.scheme], deadline)
        with _connect_any(endpoints, parts.hostname, parts.scheme == "https", deadline) as sock:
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
                    body, truncated = _body(
                        response, headers, max_bytes, sitemap, deadline, meter,
                        truncate_sitemap=truncate_sitemap,
                    )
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
                  body, meter[0], sent_monotonic, truncated)


_DNS_LIMITER = anyio.CapacityLimiter(64)


class _SafeAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Pin DNS to validated public endpoints with IPv6->IPv4 fallback before TCP connect."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        from httpcore._backends.anyio import AnyIOBackend

        self._inner = inner or AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        deadline = time.monotonic() + (float(timeout) if timeout is not None else 20.0)
        try:
            with anyio.fail_after(max(0.05, deadline - time.monotonic())):
                answers = await anyio.to_thread.run_sync(
                    lambda: socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP),
                    abandon_on_cancel=True,
                    limiter=_DNS_LIMITER,
                )
        except TimeoutError:
            raise
        except OSError:
            raise _CaptureError("dns_failure") from None
        endpoints = _validate_dns_answers(answers, port)
        last_exc: BaseException | None = None
        has_fallback = len(endpoints) >= 2
        for idx, (_family, sockaddr) in enumerate(endpoints[:2]):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError
            attempt_timeout = min(rem / 2.0, 5.0) if (idx == 0 and has_fallback) else rem
            try:
                return await self._inner.connect_tcp(
                    sockaddr[0], port, timeout=max(0.05, attempt_timeout),
                    local_address=local_address, socket_options=socket_options,
                )
            except (OSError, TimeoutError, httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        raise _CaptureError("destination_denied")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class AsyncCaptureClient:
    """Pooled HTTP/2 + HTTP/1.1 async capture client preserving single-request SSRF guarantees."""

    def __init__(
        self,
        *,
        max_connections: int = 100,
        max_keepalive_connections: int = 20,
        http2: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        use_h2 = _HAS_H2 if http2 is None else (http2 and _HAS_H2)
        self.http2_enabled = use_h2
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=15.0,
        )
        if transport is None:
            transport = httpx.AsyncHTTPTransport(
                verify=_get_tls_context(alpn_h2=use_h2, dedicated=True),
                trust_env=False,
                http1=True,
                http2=use_h2,
                limits=limits,
            )
            transport._pool._network_backend = _SafeAsyncNetworkBackend(network_backend)
        self._client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            limits=limits,
        )

    async def __aenter__(self) -> AsyncCaptureClient:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self._client.__aexit__(*exc_info)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        url: str,
        *,
        user_agent: str,
        max_bytes: int,
        timeout: float,
        sitemap: bool = False,
        truncate_sitemap: bool = False,
    ) -> Result:
        """Fetch exactly one canonical target asynchronously without redirects or retries."""
        if not math.isfinite(timeout) or timeout <= 0 or max_bytes < 0:
            raise ValueError("expected a positive finite timeout and a nonnegative byte cap")
        started = time.monotonic()
        effective_timeout = min(float(timeout), 20.0)
        captured_at = datetime.now(UTC).isoformat()
        status: int | None = None
        error: str | None = None
        headers: dict[str, str] = {}
        body: bytes | None = None
        decoded_read = 0
        sent_monotonic: float | None = None
        truncated = False
        try:
            try:
                url = canonical_url(url)
            except ValueError:
                raise _CaptureError("destination_denied") from None
            if not user_agent or any(ord(char) < 32 or ord(char) == 127 for char in user_agent):
                raise ValueError("invalid capture user agent")
            req_headers = {
                "User-Agent": user_agent,
                "Accept": "*/*",
                "Accept-Encoding": _ACCEPT_ENCODING,
            }
            sent_monotonic = time.monotonic()
            with anyio.fail_after(effective_timeout):
                async with self._client.stream("GET", url, headers=req_headers, timeout=effective_timeout) as response:
                    status = response.status_code
                    captured_at = datetime.now(UTC).isoformat()
                    pairs = [
                        (k.decode("latin-1"), v.decode("latin-1"))
                        for k, v in response.headers.raw
                    ]
                    headers, invalid = _headers_from_pairs(pairs)
                    if invalid:
                        raise _CaptureError("invalid_response_headers")
                    if status is None or status < 200:
                        raise _CaptureError("invalid_http_status")
                    if status == 206:
                        raise _CaptureError("incomplete_response")
                    if 200 <= status < 300 and status != 204:
                        acc = _BodyAccumulator(headers, max_bytes, sitemap, truncate_sitemap)
                        try:
                            cl_vals = [v for k, v in pairs if k.lower() == "content-length"]
                            te_vals = [v for k, v in pairs if k.lower() == "transfer-encoding"]
                            expected_len: int | None = None
                            if cl_vals:
                                if len(set(cl_vals)) != 1 or not cl_vals[0].strip().isascii() or not cl_vals[0].strip().isdigit():
                                    raise _CaptureError("invalid_response_headers")
                                expected_len = int(cl_vals[0].strip())
                            if te_vals and cl_vals:
                                raise _CaptureError("invalid_response_headers")
                            if not acc.allow_truncate and expected_len is not None and expected_len > acc.wire_limit:
                                raise _CaptureError("response_byte_limit")
                            if response.is_stream_consumed:
                                raw_chunk = response.content
                                if raw_chunk:
                                    acc.feed(raw_chunk)
                            else:
                                async for chunk in response.aiter_raw():
                                    if not chunk:
                                        continue
                                    if time.monotonic() - started > effective_timeout:
                                        raise TimeoutError
                                    if acc.feed(chunk):
                                        break
                            incomplete = expected_len is not None and acc.wire_bytes < expected_len
                            body, truncated = acc.finish(incomplete=incomplete)
                        finally:
                            decoded_read = acc.decoded_bytes
        except _CaptureError as exc:
            error = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            error = "transport_timeout"
        except ssl.SSLError:
            error = "tls_failure"
        except (httpx.RemoteProtocolError, httpcore.RemoteProtocolError):
            error = "incomplete_response" if status is not None else "invalid_http_response"
        except (httpx.ConnectError, httpx.NetworkError, OSError) as exc:
            cause = exc.__cause__
            while cause is not None:
                if isinstance(cause, _CaptureError):
                    error = str(cause)
                    break
                if isinstance(cause, ssl.SSLError):
                    error = "tls_failure"
                    break
                cause = cause.__cause__
            else:
                error = "incomplete_response" if status is not None else "transport_failure"
        return Result(
            status, error, MappingProxyType(headers), captured_at,
            int((time.monotonic() - started) * 1000), body, decoded_read, sent_monotonic, truncated,
        )


async def fetch_many(
    urls: Iterable[str],
    *,
    user_agent: str,
    max_bytes: int,
    timeout: float,
    concurrency: int = 32,
    per_host_delay: float = 0.0,
    on_result: Callable[[str, Result], Awaitable[None] | None] | None = None,
) -> dict[str, Result]:
    """Bounded async capture helper with optional per-host pacing for multi-site sweeps."""
    limit = max(1, concurrency)
    sem = asyncio.Semaphore(limit)
    host_locks: dict[str, asyncio.Lock] = {}
    host_last_sent: dict[str, float] = {}
    results: dict[str, Result] = {}
    queue: asyncio.Queue[str] = asyncio.Queue()
    for u in urls:
        queue.put_nowait(u)
    if queue.empty():
        return results

    async with AsyncCaptureClient(max_connections=max(100, limit)) as client:
        async def _worker() -> None:
            while True:
                try:
                    target = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                host = urlsplit(target).hostname or ""
                if per_host_delay > 0 and host:
                    lock = host_locks.setdefault(host, asyncio.Lock())
                    async with lock:
                        last = host_last_sent.get(host)
                        if last is not None:
                            wait = per_host_delay - (time.monotonic() - last)
                            if wait > 0:
                                await asyncio.sleep(wait)
                        host_last_sent[host] = time.monotonic()
                async with sem:
                    res = await client.fetch(target, user_agent=user_agent, max_bytes=max_bytes, timeout=timeout)
                results[target] = res
                if on_result is not None:
                    maybe = on_result(target, res)
                    if asyncio.iscoroutine(maybe):
                        await maybe

        worker_count = min(limit, queue.qsize())
        async with anyio.create_task_group() as tg:
            for _ in range(worker_count):
                tg.start_soon(_worker)
    return results
