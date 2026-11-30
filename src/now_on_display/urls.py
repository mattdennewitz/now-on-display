"""URL identity and syntactic target admission, without DNS or network access."""

import re
from urllib.parse import urlsplit

_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_NUMERIC_HOST = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)(?:\.(?:[0-9]+|0x[0-9a-f]+))*\Z")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_DEFAULT_PORT = {"http": 80, "https": 443}


def canonical_url(url: str) -> str:
    """Normalize the authority without rewriting meaningful path or query bytes."""
    if not isinstance(url, str) or not url or any(
        char.isspace() or ord(char) < 32 or 127 <= ord(char) <= 159
        or 0xD800 <= ord(char) <= 0xDFFF or char == "\\"
        for char in url
    ):
        raise ValueError("invalid URL characters")
    parts = urlsplit(url)
    hostname = parts.hostname
    if parts.scheme not in _DEFAULT_PORT or not hostname:
        raise ValueError("expected an absolute HTTP(S) URL")
    if "@" in parts.netloc:
        raise ValueError("URL credentials are not allowed")
    if "[" in parts.netloc or "]" in parts.netloc:
        raise ValueError("bracketed/IP literal targets are not allowed")
    port = parts.port
    if parts.netloc.endswith(":") or port not in (None, 80, 443):
        raise ValueError("URL port must be 80 or 443")

    host = hostname if hostname.isascii() else hostname.encode("idna").decode("ascii").lower()
    labels = host.removesuffix(".")
    if (
        len(labels) > 253
        or any(not _HOST_LABEL.fullmatch(label) for label in labels.split("."))
        or _NUMERIC_HOST.fullmatch(labels)
        or labels == "localhost"
        or labels.endswith(".localhost")
    ):
        raise ValueError("invalid or local URL hostname")
    if _BAD_ESCAPE.search(parts.path) or _BAD_ESCAPE.search(parts.query):
        raise ValueError("malformed URL percent escape")

    authority = f"{parts.scheme}://{host}"
    if port not in (None, _DEFAULT_PORT[parts.scheme]):
        authority += f":{port}"
    path = parts.path or "/"
    fragment = url.find("#")
    if url.find("?", 0, len(url) if fragment == -1 else fragment) != -1:
        return f"{authority}{path}?{parts.query}"
    return authority + path


def origin(url: str) -> str:
    parts = urlsplit(canonical_url(url))
    return f"{parts.scheme}://{parts.netloc}"


_TWO_LABEL_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk",
    "com.au", "org.au", "net.au", "edu.au", "gov.au",
    "co.nz", "org.nz", "com.br", "co.jp", "or.jp", "co.kr", "com.cn",
    "co.za", "co.in", "co.il", "com.mx", "com.tr", "com.sg", "com.hk", "com.tw",
})


def canonical_host_equivalent(url_a: str, url_b: str) -> bool:
    """Return True for http<->https or www.<->apex on the same registrable host."""
    try:
        host_a = urlsplit(canonical_url(url_a)).hostname or ""
        host_b = urlsplit(canonical_url(url_b)).hostname or ""
    except ValueError:
        return False
    host_a = host_a.removesuffix(".")
    host_b = host_b.removesuffix(".")
    if not host_a or not host_b:
        return False
    if host_a == host_b:
        return True
    if host_a.startswith("www.") and host_b == host_a[4:]:
        bare = host_b
    elif host_b.startswith("www.") and host_a == host_b[4:]:
        bare = host_a
    else:
        return False
    labels = bare.split(".")
    if bare.startswith("www."):
        return False
    if len(labels) == 2:
        return bare not in _TWO_LABEL_PUBLIC_SUFFIXES
    if len(labels) == 3:
        return f"{labels[1]}.{labels[2]}" in _TWO_LABEL_PUBLIC_SUFFIXES
    return False
