"""Build a linked, immutable fixture archive without any target network access."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

CAPTURED = "2026-11-15T12:00:00+00:00"


def digest(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


class Corpus:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        (path / "bodies").mkdir()
        self.sources = []
        self.responses = []
        self.references = []
        self.gaps = []

    def source(self, origin, name="Example Museum", other_names=(), entry="/"):
        entry_url = origin + entry
        source_id = digest(entry_url)
        institutions = [{"id": digest(name), "kind": "museum", "name": name, "split": "holdout"}
                        for name in (name, *other_names)]
        self.sources.append({"source_id": source_id, "entry_url": entry_url, "institutions": institutions})
        pages = []
        self.references.append({"source_id": source_id, "status": "reviewed", "pages": pages})
        return source_id, institutions[0]["id"], pages

    def response(self, url, status, body=None, *, content_type="text/html", headers=None, error=None, elapsed_ms=0):
        if isinstance(body, str):
            body = body.encode()
        hash_ = digest(body) if body is not None else None
        relative = f"bodies/{hash_}" if hash_ is not None else None
        if relative:
            (self.path / relative).write_bytes(body)
        self.responses.append({
            "url": url, "status": status, "error": error, "captured_at": CAPTURED, "elapsed_ms": elapsed_ms,
            "headers": {"content-type": content_type, **(headers or {})}, "sha256": hash_, "body_path": relative,
            "bytes": len(body) if body is not None else 0, "provenance": "synthetic linked fixture",
        })

    def freeze(self, *, adequate=True):
        manifest = json.dumps({"schema_version": 1, "sources": self.sources, "responses": self.responses,
                               "study": {"adequate": adequate, "gaps": self.gaps}}, indent=2) + "\n"
        (self.path / "manifest.json").write_text(manifest, encoding="utf-8")
        if adequate:
            (self.path / "reference.json").write_text(json.dumps({
                "schema_version": 1, "manifest_sha256": digest(manifest), "frozen_at": CAPTURED,
                "reviewers": [{"id": "fixture-a", "budget_minutes": 30}, {"id": "fixture-b", "budget_minutes": 30}],
                "sources": self.references,
            }), encoding="utf-8")


def site_map(*urls):
    return '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + ''.join(
        f"<url><loc>{url}</loc></url>" for url in urls
    ) + '</urlset>'


def item_page(artwork, institution, status):
    return json.dumps({
        "@context": "https://schema.org", "@type": "VisualArtwork", "name": artwork,
        "publisher": {"@type": "Organization", "name": institution}, "displayStatus": status,
        "identifier": "object-510",
    })


def iiif_page(url):
    return json.dumps({
        "@context": "http://iiif.io/api/presentation/3/context.json", "type": "Collection",
        "id": url, "label": {"en": ["Digital collection"]}, "items": [
            {"id": f"https://{urlsplit(url).hostname}/art/4", "type": "Manifest", "label": {"en": ["Study 4"]}},
        ],
    })
