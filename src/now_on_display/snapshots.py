"""Content-addressed decoded bodies and response header selection."""

from collections.abc import Mapping
from hashlib import sha256
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

_RESPONSE_HEADERS = frozenset({
    "content-type",
    "etag",
    "last-modified",
    "location",
    "retry-after",
})


def selected_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if headers is None:
        return {}
    selected = {}
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in _RESPONSE_HEADERS:
            selected[lowered] = value
    return selected


def write_snapshot(root: Path, body: bytes) -> tuple[str, str]:
    """Publish a complete file before a database transaction can reference it."""
    digest = sha256(body).hexdigest()
    relative = f"snapshots/{digest[:2]}/{digest}"
    target = root / relative
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(dir=target.parent, prefix=".blob-", delete=False) as stream:
                temp = Path(stream.name)
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(target)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    return digest, relative
