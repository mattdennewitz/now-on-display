"""Verify abstract passive reconnaissance: barriers, embedded JSON, endpoints, and signals."""

import json

from now_on_display.recon import analyze


def test_detects_http_200_waf_challenge_and_js_shells():
    waf_html = (
        b"<html><head><title>Just a moment...</title></head>"
        b"<body><div id='cf-browser-verification'>Enable JavaScript and cookies to continue</div></body></html>"
    )
    waf = analyze("https://museum.example/", 200, {"content-type": "text/html"}, waf_html)
    assert waf["access_state"] == "waf_or_bot_challenge"
    assert waf["render_mode"] == "blocked_or_challenged"
    assert "cloudflare_just_a_moment" in waf["barrier_signals"]

    for shell_html in (
        b'<html><body><div id="__nuxt"></div><script type="module" src="/_nuxt/entry.js"></script></body></html>',
        b'<html><body><app-root></app-root><noscript>JavaScript is required to view this site.</noscript></body></html>',
    ):
        spa = analyze("https://gallery.example/", 200, {"content-type": "text/html"}, shell_html)
        assert spa["access_state"] == "js_app_shell"
        assert spa["render_mode"] == "js_shell_requires_browser"


def test_detects_multilingual_soft_404_and_placeholder_pages():
    soft = analyze(
        "https://museum.example/missing",
        200,
        {"content-type": "text/html"},
        b"<html><head><title>Seite nicht gefunden - 404</title></head><body><h1>404</h1><p>Leider nichts.</p></body></html>",
    )
    assert soft["access_state"] == "soft_404"

    placeholder = analyze(
        "https://gallery.example/soon",
        200,
        {"content-type": "text/html"},
        b"<html><body><h1>Exhibitions</h1><p>Coming soon. Check back soon.</p></body></html>",
    )
    assert placeholder["access_state"] == "placeholder_content"


def test_profiles_embedded_hydration_json_and_generic_record_arrays():
    next_payload = {
        "props": {
            "pageProps": {
                "exhibitions": [
                    {"id": "1", "title": "Light", "startDate": "2026-10-01", "venue": "Room 2", "onView": True},
                    {"id": "2", "title": "Shadow", "startDate": "2026-11-01", "venue": "Room 3", "onView": False},
                ],
                "nextCursor": "abc",
            }
        }
    }
    html = (
        f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
        '<div id="__next"><div>Curated display content</div></div></body></html>'
    ).encode()
    res = analyze("https://museum.example/exhibitions", 200, {"content-type": "text/html"}, html)
    assert res["render_mode"] == "hydrated_json_in_html"
    assert "json_next" in res["enumeration_signals"]
    emb = res["embedded_data"][0]
    assert emb["source_kind"] == "__NEXT_DATA__"
    assert "/props/pageProps/exhibitions" in emb["record_array_paths"]
    assert "temporal" in emb["signal_keys"] and "location" in emb["signal_keys"] and "status" in emb["signal_keys"]


def test_discovers_endpoints_from_link_headers_html_tags_forms_and_scripts():
    headers = {
        "content-type": "text/html",
        "link": '<https://museum.example/wp-json/>; rel="https://api.w.org/", '
                '<https://museum.example/exhibitions?page=2>; rel="next"',
        "x-generator": "Drupal 10",
    }
    html = b"""
    <html>
      <head>
        <link rel="alternate" type="application/rss+xml" href="/exhibitions/feed.xml">
        <link rel="alternate" hreflang="en" href="/en/exhibitions">
        <link rel="iiif" href="/iiif/collection.json">
      </head>
      <body>
        <h1>Ausstellungen</h1>
        <p>Aktuelle Ausstellungen im Museum mit vielen Details und Informationen fuer Besucherinnen.</p>
        <form action="/collection/search" method="get">
          <input name="on_view" value="1">
          <select name="gallery"></select>
        </form>
        <div data-api="/api/v1/artworks"></div>
        <script>fetch("/graphql");</script>
      </body>
    </html>
    """
    res = analyze("https://museum.example/de/ausstellungen", 200, headers, html)
    assert res["render_mode"] == "direct_ssr_html"
    assert "x-generator: Drupal 10" in res["stack_hints"]
    found = {(ep["url"], ep["kind"], ep["source"]) for ep in res["discovered_endpoints"]}
    assert ("https://museum.example/wp-json/", "wp_json", "http_link_header") in found
    assert ("https://museum.example/exhibitions?page=2", "pagination", "http_link_header") in found
    assert ("https://museum.example/exhibitions/feed.xml", "feed", "html_link_tag") in found
    assert ("https://museum.example/en/exhibitions", "hreflang", "html_link_tag") in found
    assert ("https://museum.example/iiif/collection.json", "iiif", "html_link_tag") in found
    assert ("https://museum.example/collection/search", "search_form", "form_action") in found
    assert ("https://museum.example/collection/search", "inverted_facet", "form_action") in found
    assert ("https://museum.example/api/v1/artworks", "api", "html_data_attr") in found
    assert ("https://museum.example/graphql", "graphql", "inline_script_hint") in found
    assert {"http_link_next", "feed", "search_form", "inverted_facet"} <= set(res["enumeration_signals"])


def test_detects_inverted_on_view_query_facet_links():
    html = b"""
    <html><body>
      <nav><a href="/collection?on_display=true">Currently on display</a></nav>
      <main><h1>Collection</h1><p>Explore artworks across our galleries.</p></main>
    </body></html>
    """
    res = analyze("https://museum.example/collection", 200, {"content-type": "text/html"}, html)
    assert "inverted_facet" in res["enumeration_signals"]
    assert any(
        ep["url"] == "https://museum.example/collection?on_display=true"
        and ep["kind"] == "inverted_facet"
        and ep["source"] == "html_query_facet"
        for ep in res["discovered_endpoints"]
    )
    assert res["dom_fingerprint"]
    assert len(res["dom_shingles"]) == 32


def test_unquoted_link_header_parameters_do_not_crash():
    headers = {
        "content-type": "text/html",
        "link": (
            "</wp-content/uploads/>; rel=preconnect, "
            "<https://crystalbridges.example/wp-json/>; rel=https://api.w.org/, "
            "<https://crystalbridges.example/feed/>; rel=alternate; type=application/rss+xml"
        ),
    }
    res = analyze("https://crystalbridges.example/", 200, headers, b"<html><body><main><p>ok</p></main></body></html>")
    eps = {(ep["url"], ep["kind"]) for ep in res["discovered_endpoints"]}
    assert ("https://crystalbridges.example/wp-json/", "wp_json") in eps
    assert ("https://crystalbridges.example/feed/", "feed") in eps


def test_recon_gating_for_contextual_facets_script_waf_and_soft_404():
    visit_html = (
        b"<html><head><title>404 Art Collection Page? No, Visit Guide</title></head><body><main>"
        + b"<p>Museum visitor map and cafe guide. </p>" * 45
        + b"<a href='/visit/map?floor=2'>Floor 2 Map</a>"
        + b"<a href='/collection/search?room=204'>Room 204</a>"
        + b"<script>var analytics = 'datadome challenge-platform';</script>"
        + b"</main></body></html>"
    )
    res = analyze("https://museum.example/visit/map", 200, {"content-type": "text/html"}, visit_html)
    facet_urls = {ep["url"] for ep in res["discovered_endpoints"] if ep["kind"] == "inverted_facet"}
    assert "https://museum.example/visit/map?floor=2" not in facet_urls
    assert "https://museum.example/collection/search?room=204" in facet_urls
    assert res["access_state"] == "ok"
    assert res["barrier_signals"] == []
