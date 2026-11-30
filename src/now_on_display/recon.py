"""Abstract, zero-request passive reconnaissance of captured HTTP responses."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from email.message import Message
from urllib.parse import parse_qsl, urljoin, urlsplit

from parsel import Selector

from .html_parse import parse_html_selector
from .template_align import dom_skeleton
from .urls import canonical_url, origin

_MAX_ENDPOINTS = 25
_MAX_WALK_NODES = 1500
_MAX_WALK_DEPTH = 7

_SCRIPT_ONLY_WAF = frozenset({"cloudflare_challenge_platform", "datadome_challenge"})

_WAF_MARKERS = (
    ("cf-browser-verification", "cloudflare_browser_verification"),
    ("challenge-platform", "cloudflare_challenge_platform"),
    ("just a moment...", "cloudflare_just_a_moment"),
    ("attention required! | cloudflare", "cloudflare_attention_required"),
    ("_incapsula_resource", "imperva_incapsula"),
    ("datadome", "datadome_challenge"),
    ("verify you are human", "human_verification_challenge"),
    ("enable javascript and cookies to continue", "js_cookie_challenge"),
    ("access denied | ", "waf_access_denied"),
    ("request blocked", "waf_request_blocked"),
)

_SPA_CONTAINERS = (
    '#root', '#app', '#__next', '#__nuxt', '#___gatsby', '#svelte', 'app-root',
    '[data-reactroot]', '[data-v-app]', '[ng-version]',
)

_JS_REQUIRED_TEXT = re.compile(
    r"\b(?:enable javascript|javascript is required|requires javascript|turn on javascript|without javascript enabled)\b",
    re.I,
)
_LOGIN_WALL_TEXT = re.compile(
    r"\b(?:sign in to continue|log in to view|member login|password required|accept cookies to continue)\b",
    re.I,
)
_SOFT_404_TITLE = re.compile(
    r"(?:^|\b)(?:404\b|page not found|not found|seite nicht gefunden|page introuvable|pagina niet gevonden|página no encontrada)",
    re.I,
)
_PLACEHOLDER_TEXT = re.compile(
    r"(?:lorem ipsum|coming soon|under construction|page under maintenance|check back soon)",
    re.I,
)

_SIGNAL_GROUPS = {
    "pagination": re.compile(r"^(?:next|next_page|nextPage|cursor|nextCursor|offset|page|pages|total|totalPages|total_pages|totalItems|hasNextPage|@odata\.nextLink)$", re.I),
    "temporal": re.compile(r"(?:start.?date|end.?date|valid.?from|valid.?to|opening|closing|dates|schedule|begin|until)", re.I),
    "location": re.compile(r"(?:venue|room|gallery|floor|wing|location|place|building|space|address)", re.I),
    "status": re.compile(r"(?:on.?view|on.?display|display.?status|is.?displayed|current|status|attendance)", re.I),
    "identity": re.compile(r"^(?:id|@id|uuid|object.?id|accession|accession.?number|inventory.?number|slug|url|permalink|wikidata)$", re.I),
}

_FORM_SIGNAL_PARAMS = re.compile(
    r"(?:on_?view|on_?display|display|gallery|room|venue|exhibition|artwork|object|artist|collection|q|query|search|page|offset|limit|filter|status)",
    re.I,
)
_FACET_ALWAYS = re.compile(
    r"^(?:is_)?(?:on_?view|on_?display|currently_?on_?view|display_?status|in_?gallery|gallery_?location)$",
    re.I,
)
_FACET_CONTEXTUAL = re.compile(r"^(?:room|floor|wing)$", re.I)
_FACET_PATH_HINTS = re.compile(
    r"(?:collection|object|artwork|artworks|work|works|search|archive|catalog|exhibition)",
    re.I,
)
INVERTED_FACET_PARAMS = _FACET_ALWAYS
_INVERTED_FACET_PARAMS = _FACET_ALWAYS


def is_inverted_facet_param(name: str, url: str) -> bool:
    """Match explicit on-view params anywhere, or architectural facets on collection/exhibition paths."""
    if _FACET_ALWAYS.match(name):
        return True
    if _FACET_CONTEXTUAL.match(name):
        return bool(_FACET_PATH_HINTS.search(urlsplit(url).path))
    return False

_LINK_HEADER_ITEM = re.compile(r"<([^>]+)>\s*((?:;\s*[^,]+)*)")
_LINK_PARAM = re.compile(r";\s*([a-zA-Z0-9_-]+)\s*=\s*(?:\"([^\"]*)\"|([^;\s,]+))")
_INLINE_API_PATH = re.compile(
    r"""["']((?:https?://[^"'\s<>]+)?/(?:api|graphql|wp-json|jsonapi|iiif|oai|feeds?|opendata)(?:/[^"'\s<>]*)?)["']""",
    re.I,
)
_HYDRATION_MARKERS = (
    ("window.__INITIAL_STATE__", "window.__INITIAL_STATE__"),
    ("window.__APOLLO_STATE__", "window.__APOLLO_STATE__"),
    ("__NUXT__", "nuxt_hydration"),
    ("self.__next_f.push", "nextjs_rsc_stream"),
    ("drupalSettings", "drupal_settings"),
)
_FEED_MIMES = {
    "application/rss+xml", "application/atom+xml", "application/feed+json", "application/rdf+xml",
}
_DATA_ATTR_NAMES = ("data-api", "data-endpoint", "data-url", "data-manifest", "data-iiif", "hx-get")


def _clean_text(text: str) -> str:
    return " ".join(text.split())


def _mime_and_charset(content_type: str) -> tuple[str, str]:
    msg = Message()
    msg["Content-Type"] = content_type or "application/octet-stream"
    return msg.get_content_type(), msg.get_content_charset() or "utf-8-sig"


def _decode_body(body: bytes, charset: str) -> str:
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8-sig", errors="replace")


def _resolve_candidate(raw: str, base_url: str) -> str | None:
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    try:
        resolved = urljoin(base_url, raw.strip())
        return canonical_url(resolved)
    except ValueError:
        return None


def _profile_json(value: object, source_kind: str, raw_bytes: int) -> dict:
    """Walk an arbitrary JSON document structurally without assuming any schema."""
    top_keys: list[str] = []
    if isinstance(value, dict):
        top_keys = [str(k) for k in list(value.keys())[:20]]
    elif isinstance(value, list):
        top_keys = [f"[list:{len(value)}]"]

    record_array_paths: list[str] = []
    max_array_len = 0
    json_ld_types: set[str] = set()
    signal_keys: dict[str, set[str]] = {group: set() for group in _SIGNAL_GROUPS}
    visited = 0

    def walk(node: object, path: str, depth: int) -> None:
        nonlocal visited, max_array_len
        if depth > _MAX_WALK_DEPTH or visited >= _MAX_WALK_NODES:
            return
        visited += 1
        if isinstance(node, dict):
            node_type = node.get("@type")
            if isinstance(node_type, str):
                json_ld_types.add(node_type)
            elif isinstance(node_type, list):
                json_ld_types.update(str(t) for t in node_type if isinstance(t, str))
            for key, child in node.items():
                key_str = str(key)
                for group, pattern in _SIGNAL_GROUPS.items():
                    if pattern.search(key_str) and len(signal_keys[group]) < 8:
                        signal_keys[group].add(key_str)
                child_path = f"{path}/{key_str}" if path else f"/{key_str}"
                walk(child, child_path, depth + 1)
        elif isinstance(node, list):
            max_array_len = max(max_array_len, len(node))
            if len(node) >= 2 and all(isinstance(item, dict) for item in node[:5]):
                keys_first = set(node[0].keys())
                keys_second = set(node[1].keys())
                if keys_first and len(keys_first & keys_second) >= 1 and len(record_array_paths) < 8:
                    record_array_paths.append(path or "/")
            for item in node[:10]:
                walk(item, f"{path}[]", depth + 1)

    walk(value, "", 0)
    return {
        "source_kind": source_kind,
        "bytes": raw_bytes,
        "top_keys": top_keys,
        "record_array_paths": record_array_paths,
        "max_array_len": max_array_len,
        "json_ld_types": sorted(json_ld_types)[:12],
        "signal_keys": {k: sorted(v) for k, v in signal_keys.items() if v},
    }


def _parse_link_header(header_value: str, base_url: str, add_endpoint) -> list[str]:
    signals: list[str] = []
    for match in _LINK_HEADER_ITEM.finditer(header_value):
        raw_url, raw_params = match.group(1), match.group(2)
        params = {}
        for p in _LINK_PARAM.finditer(raw_params or ""):
            params[p.group(1).lower()] = p.group(2) if p.group(2) is not None else (p.group(3) or "")
        rels = {r.lower() for r in (params.get("rel") or "").split()}
        mime = (params.get("type") or "").split(";", 1)[0].strip().lower()
        hreflang = params.get("hreflang")
        target = _resolve_candidate(raw_url, base_url)
        if not target:
            continue
        if "https://api.w.org/" in rels:
            add_endpoint(target, "wp_json", "http_link_header")
        elif "next" in rels:
            add_endpoint(target, "pagination", "http_link_header")
            signals.append("http_link_next")
        elif mime in _FEED_MIMES or ("alternate" in rels and "json" in mime):
            add_endpoint(target, "feed", "http_link_header")
            signals.append("feed")
        elif "iiif" in " ".join(rels) or "/iiif/" in target.lower():
            add_endpoint(target, "iiif", "http_link_header")
        elif "alternate" in rels and hreflang:
            add_endpoint(target, "hreflang", "http_link_header", hreflang=hreflang)
        elif "canonical" in rels:
            add_endpoint(target, "canonical", "http_link_header")
    return signals


def _classify_endpoint_url(url: str) -> str:
    lower = urlsplit(url).path.lower()
    if "graphql" in lower:
        return "graphql"
    if "/wp-json" in lower:
        return "wp_json"
    if "/iiif" in lower or lower.endswith("manifest.json"):
        return "iiif"
    if any(tok in lower for tok in ("/feed", "/rss", "/atom", ".rss", ".atom")):
        return "feed"
    return "api"


def analyze(
    url: str, status: int | None, headers: Mapping[str, str], body: bytes | None, *, selector: Selector | None = None,
) -> dict:
    """Inspect a captured response passively and return structural reconnaissance."""
    lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
    mime, charset = _mime_and_charset(lower_headers.get("content-type", ""))
    endpoints: list[dict] = []
    seen_endpoints: set[tuple[str, str]] = set()
    enumeration_signals: list[str] = []
    stack_hints: list[str] = []
    embedded_data: list[dict] = []
    barrier_signals: list[str] = []

    def add_endpoint(ep_url: str, kind: str, source: str, **extra) -> None:
        if len(endpoints) >= _MAX_ENDPOINTS:
            return
        key = (ep_url, kind)
        if key in seen_endpoints:
            return
        seen_endpoints.add(key)
        entry = {"url": ep_url, "kind": kind, "source": source}
        entry.update({k: v for k, v in extra.items() if v is not None})
        endpoints.append(entry)

    def add_signal(sig: str) -> None:
        if sig not in enumeration_signals:
            enumeration_signals.append(sig)

    def add_stack(hint: str) -> None:
        if hint not in stack_hints and len(stack_hints) < 12:
            stack_hints.append(hint)

    for hdr in ("x-generator", "x-powered-by", "server"):
        if val := lower_headers.get(hdr):
            if hdr in {"x-generator", "x-powered-by"} or any(
                tok in val.lower() for tok in ("cloudflare", "akamai", "varnish", "envoy", "openresty", "nginx", "apache")
            ):
                add_stack(f"{hdr}: {val[:80]}")

    if link_header := lower_headers.get("link"):
        for sig in _parse_link_header(link_header, url, add_endpoint):
            add_signal(sig)

    if body is None or status is None or status >= 400:
        access_state = "waf_or_bot_challenge" if status in {403, 429, 503} else "error"
        if status in {403, 429, 503} and body:
            sample_lower = _decode_body(body[:16384], charset).lower()
            for needle, label in _WAF_MARKERS:
                if needle in sample_lower:
                    barrier_signals.append(label)
        return {
            "access_state": access_state,
            "render_mode": "blocked_or_challenged" if access_state == "waf_or_bot_challenge" else "unknown",
            "barrier_signals": barrier_signals,
            "visible_text_chars": 0,
            "embedded_data": embedded_data,
            "discovered_endpoints": endpoints,
            "enumeration_signals": enumeration_signals,
            "stack_hints": stack_hints,
            "dom_fingerprint": None,
            "dom_shingles": [],
            "dom_geometry": {},
            "structural_archetype": None,
        }

    # Structured JSON or XML responses directly.
    if mime.endswith(("/json", "+json")):
        text = _decode_body(body, charset)
        try:
            parsed = json.loads(text)
            profile = _profile_json(parsed, "direct_json", len(body))
            embedded_data.append(profile)
            if profile["signal_keys"].get("pagination"):
                add_signal("json_next")
            if "Collection" in profile["json_ld_types"] or "sc:Collection" in profile["json_ld_types"]:
                add_signal("iiif_collection")
        except (ValueError, RecursionError):
            pass
        return {
            "access_state": "non_html_structured",
            "render_mode": "direct_structured_api",
            "barrier_signals": [],
            "visible_text_chars": 0,
            "embedded_data": embedded_data,
            "discovered_endpoints": endpoints,
            "enumeration_signals": enumeration_signals,
            "stack_hints": stack_hints,
            "dom_fingerprint": None,
            "dom_shingles": [],
            "dom_geometry": {},
            "structural_archetype": None,
        }

    if mime in _FEED_MIMES or mime in {"application/xml", "text/xml"}:
        if mime in _FEED_MIMES:
            add_signal("feed")
        elif b"<urlset" in body[:2048] or b"<sitemapindex" in body[:2048]:
            add_signal("sitemap")
        return {
            "access_state": "non_html_structured",
            "render_mode": "direct_structured_api",
            "barrier_signals": [],
            "visible_text_chars": 0,
            "embedded_data": embedded_data,
            "discovered_endpoints": endpoints,
            "enumeration_signals": enumeration_signals,
            "stack_hints": stack_hints,
            "dom_fingerprint": None,
            "dom_shingles": [],
            "dom_geometry": {},
            "structural_archetype": None,
        }

    if mime not in {"text/html", "application/xhtml+xml", ""}:
        return {
            "access_state": "ok",
            "render_mode": "unknown",
            "barrier_signals": [],
            "visible_text_chars": 0,
            "embedded_data": embedded_data,
            "discovered_endpoints": endpoints,
            "enumeration_signals": enumeration_signals,
            "stack_hints": stack_hints,
            "dom_fingerprint": None,
            "dom_shingles": [],
            "dom_geometry": {},
            "structural_archetype": None,
        }

    text = _decode_body(body, charset).replace("\x00", "\ufffd")
    sel = selector if selector is not None else parse_html_selector(text, mime or "text/html")

    # Visible text calculation (excluding non-rendered tags).
    visible_nodes = sel.xpath(
        "//body//text()[not(ancestor::script or ancestor::style or ancestor::noscript or ancestor::template)]"
    ).getall()
    visible_text = _clean_text(" ".join(visible_nodes))
    visible_chars = len(visible_text)
    lower_text = text[:65536].lower()
    lower_visible = visible_text[:4096].lower()

    # Meta generator & structural stack hints.
    for gen in sel.xpath("//meta[translate(@name,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')='generator']/@content").getall():
        if gen.strip():
            add_stack(f"meta: {gen.strip()[:80]}")
    if "wp-content/" in lower_text or "wp-json" in lower_text:
        add_stack("wordpress_markers")
    if "/sites/default/" in lower_text or "drupalsettings" in lower_text:
        add_stack("drupal_markers")
    if "__next_data__" in lower_text or "/_next/" in lower_text:
        add_stack("nextjs_markers")
    if "__nuxt" in lower_text or "/_nuxt/" in lower_text:
        add_stack("nuxt_markers")
    if "squarespace" in lower_text:
        add_stack("squarespace_markers")
    if "artlogic" in lower_text:
        add_stack("artlogic_markers")

    # Embedded JSON scripts.
    for script in sel.xpath("//script"):
        stype = (script.attrib.get("type") or "").split(";", 1)[0].strip().lower()
        sid = script.attrib.get("id") or ""
        raw_script = "".join(script.xpath("./text()").getall()).strip()
        if not raw_script:
            continue
        if stype == "application/ld+json":
            try:
                parsed = json.loads(raw_script)
                embedded_data.append(_profile_json(parsed, "json_ld", len(raw_script.encode("utf-8", "ignore"))))
            except (ValueError, RecursionError):
                pass
        elif sid == "__NEXT_DATA__" or sid == "__NUXT_DATA__" or stype == "application/json":
            source_kind = sid if sid in {"__NEXT_DATA__", "__NUXT_DATA__"} else "inline_json"
            try:
                parsed = json.loads(raw_script)
                profile = _profile_json(parsed, source_kind, len(raw_script.encode("utf-8", "ignore")))
                embedded_data.append(profile)
                if profile["signal_keys"].get("pagination"):
                    add_signal("json_next")
            except (ValueError, RecursionError):
                pass
        else:
            for marker, label in _HYDRATION_MARKERS:
                if marker in raw_script:
                    add_stack(label)
            for match in _INLINE_API_PATH.finditer(raw_script[:50000]):
                cand = _resolve_candidate(match.group(1), url)
                if cand and origin(cand) == origin(url):
                    add_endpoint(cand, _classify_endpoint_url(cand), "inline_script_hint")

    # HTML <link> tags.
    for link in sel.xpath("//link[@href]"):
        href = link.attrib.get("href", "")
        rels = {r.lower() for r in (link.attrib.get("rel") or "").split()}
        ltype = (link.attrib.get("type") or "").split(";", 1)[0].strip().lower()
        hreflang = link.attrib.get("hreflang")
        target = _resolve_candidate(href, url)
        if not target:
            continue
        if "https://api.w.org/" in rels:
            add_endpoint(target, "wp_json", "html_link_tag")
        elif "next" in rels:
            add_endpoint(target, "pagination", "html_link_tag")
            add_signal("html_next")
        elif ltype in _FEED_MIMES or ("alternate" in rels and ltype == "application/json"):
            add_endpoint(target, "feed", "html_link_tag")
            add_signal("feed")
        elif "iiif" in " ".join(rels) or "/iiif/" in target.lower():
            add_endpoint(target, "iiif", "html_link_tag")
        elif "alternate" in rels and hreflang:
            add_endpoint(target, "hreflang", "html_link_tag", hreflang=hreflang)
        elif "canonical" in rels:
            add_endpoint(target, "canonical", "html_link_tag")

    # Data attributes hinting APIs / IIIF.
    for attr in _DATA_ATTR_NAMES:
        for val in sel.xpath(f"//*[@{attr}]/@{attr}").getall():
            target = _resolve_candidate(val, url)
            if target and origin(target) == origin(url):
                add_endpoint(target, _classify_endpoint_url(target), "html_data_attr")

    # Search / filter forms & inverted on-view facets.
    for form in sel.xpath("//form"):
        action = form.attrib.get("action") or url
        target = _resolve_candidate(action, url)
        if not target or origin(target) != origin(url):
            continue
        method = (form.attrib.get("method") or "get").strip().lower()
        if method != "get":
            continue
        params = [
            name.strip() for name in form.xpath(".//input[@name]/@name | .//select[@name]/@name").getall()
            if name.strip()
        ]
        if any(is_inverted_facet_param(p, target) for p in params):
            add_endpoint(target, "inverted_facet", "form_action", params=params[:12])
            add_signal("inverted_facet")
        if any(_FORM_SIGNAL_PARAMS.search(p) for p in params):
            add_endpoint(target, "search_form", "form_action", params=params[:12])
            add_signal("search_form")

    # Same-origin <a href> links exposing an inverted on-view/gallery query facet.
    for href in sel.xpath("//a[@href]/@href").getall():
        if "?" not in href:
            continue
        target = _resolve_candidate(href, url)
        if not target or origin(target) != origin(url):
            continue
        q_names = [k for k, _ in parse_qsl(urlsplit(target).query, keep_blank_values=True)]
        if any(is_inverted_facet_param(k, target) for k in q_names):
            add_endpoint(target, "inverted_facet", "html_query_facet", params=q_names[:12])
            add_signal("inverted_facet")

    # Access & render barrier detection.
    title_text = _clean_text(" ".join(sel.xpath("//title/text()").getall()))
    h1_texts = [_clean_text(h) for h in sel.xpath("//h1//text()").getall() if _clean_text(h)]
    noscript_text = _clean_text(" ".join(sel.xpath("//noscript//text()").getall()))
    has_spa_root = any(sel.css(css) for css in _SPA_CONTAINERS)
    has_module_scripts = bool(sel.xpath("//script[@type='module' or @src]"))

    for needle, label in _WAF_MARKERS:
        if needle in lower_visible or (
            needle in lower_text and (label not in _SCRIPT_ONLY_WAF or visible_chars < 400)
        ):
            barrier_signals.append(label)

    access_state = "ok"
    if barrier_signals and visible_chars < 1500:
        access_state = "waf_or_bot_challenge"
    elif visible_chars < 250 and (
        has_spa_root or _JS_REQUIRED_TEXT.search(noscript_text) or (has_module_scripts and visible_chars < 80)
    ):
        access_state = "js_app_shell"
        if has_spa_root:
            barrier_signals.append("spa_mount_container")
        if _JS_REQUIRED_TEXT.search(noscript_text):
            barrier_signals.append("noscript_js_required")
    elif visible_chars < 600 and _LOGIN_WALL_TEXT.search(lower_visible):
        access_state = "login_or_consent_wall"
        barrier_signals.append("login_or_consent_prompt")
    elif visible_chars < 1200 and (
        _SOFT_404_TITLE.search(title_text) or (len(h1_texts) == 1 and _SOFT_404_TITLE.search(h1_texts[0]))
    ):
        access_state = "soft_404"
        barrier_signals.append("soft_404_heading_or_title")
    elif visible_chars < 500 and _PLACEHOLDER_TEXT.search(lower_visible):
        access_state = "placeholder_content"
        barrier_signals.append("placeholder_copy")

    # Derive render mode.
    has_rich_hydrated = any(
        item["source_kind"] in {"__NEXT_DATA__", "__NUXT_DATA__", "inline_json"}
        and (item["record_array_paths"] or item["bytes"] >= 512)
        for item in embedded_data
    )
    if access_state in {"waf_or_bot_challenge", "login_or_consent_wall"}:
        render_mode = "blocked_or_challenged"
    elif access_state == "js_app_shell" and not has_rich_hydrated:
        render_mode = "js_shell_requires_browser"
    elif has_rich_hydrated:
        render_mode = "hydrated_json_in_html"
    elif access_state in {"ok", "soft_404", "placeholder_content"}:
        render_mode = "direct_ssr_html"
    else:
        render_mode = "unknown"

    skel = dom_skeleton(body, lower_headers.get("content-type", "text/html"), selector=sel)

    return {
        "access_state": access_state,
        "render_mode": render_mode,
        "barrier_signals": barrier_signals,
        "visible_text_chars": visible_chars,
        "embedded_data": embedded_data,
        "discovered_endpoints": endpoints,
        "enumeration_signals": enumeration_signals,
        "stack_hints": stack_hints,
        "dom_fingerprint": skel.get("dom_fingerprint"),
        "dom_shingles": skel.get("dom_shingles", []),
        "dom_geometry": skel.get("dom_geometry", {}),
        "structural_archetype": skel.get("structural_archetype"),
    }
