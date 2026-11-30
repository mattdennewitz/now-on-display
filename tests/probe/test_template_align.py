"""Verify DOM structural fingerprinting, tree alignment, boilerplate subtraction, and geometry."""

from now_on_display.template_align import (
    align_cluster,
    cluster_by_dom,
    dom_similarity,
    dom_skeleton,
    extract_feature_rows,
    slim_for_model,
)


def _object_html(title: str, acc: str, status: str, css_hash: str) -> bytes:
    return (
        f"<html><head><title>{title} | Museum</title></head><body>"
        "<nav><a href='/collection'>Collection</a><a href='/visit'>Visit</a></nav>"
        f"<main class='{css_hash}'><article>"
        f"<h1>{title}</h1>"
        f"<dl><dt>Object number</dt><dd>{acc}</dd>"
        "<dt>Medium</dt><dd>Oil on canvas, 100 x 80 cm</dd></dl>"
        f"<button role='status'>{status}</button>"
        "</article></main>"
        "<footer>100 Museum Way, Capital City</footer>"
        "</body></html>"
    ).encode()


def _essay_html(title: str, para_a: str, para_b: str) -> bytes:
    return (
        f"<html><head><title>{title}</title></head><body>"
        "<nav><a href='/journal'>Journal</a></nav>"
        f"<main><article><h1>{title}</h1><p>{para_a}</p><p>{para_b}</p></article></main>"
        "<footer>100 Museum Way, Capital City</footer>"
        "</body></html>"
    ).encode()


def test_dom_fingerprint_and_minhash_cluster_isomorphic_templates_across_domains():
    p1 = dom_skeleton(_object_html("Cabinet", "BK-1", "On display in 2.23", "css-111aaa"))
    p2 = dom_skeleton(_object_html("The Milkmaid", "SK-A-2344", "On display in 2.2", "css-999zzz"))
    essay_body = _essay_html(
        "On Light and Color",
        " ".join(["sentence"] * 45),
        " ".join(["reflection"] * 50),
    )
    p3 = dom_skeleton(essay_body)

    assert p1["dom_fingerprint"] == p2["dom_fingerprint"]
    assert dom_similarity(p1["dom_shingles"], p2["dom_shingles"]) >= 0.9
    assert dom_similarity(p1["dom_shingles"], p3["dom_shingles"]) < 0.7

    clusters = cluster_by_dom({
        "https://museum-a.example/objects/1": (p1["dom_fingerprint"], p1["dom_shingles"]),
        "https://museum-b.example/works/99": (p2["dom_fingerprint"], p2["dom_shingles"]),
        "https://museum-a.example/journal/light": (p3["dom_fingerprint"], p3["dom_shingles"]),
    })
    assert len(clusters) == 2
    assert clusters[0]["size"] == 2
    assert set(clusters[0]["urls"]) == {
        "https://museum-a.example/objects/1",
        "https://museum-b.example/works/99",
    }


def test_dom_geometry_separates_essays_from_object_records_and_checklists():
    essay = dom_skeleton(_essay_html(
        "Zur Geschichte der Moderne",
        " ".join(["kunstgeschichte"] * 45),
        " ".join(["ausstellung"] * 50),
    ))
    assert essay["structural_archetype"] == "essay_or_editorial_candidate"
    assert essay["dom_geometry"]["prose_ratio"] >= 0.55

    record = dom_skeleton(_object_html("Cabinet", "BK-1975-81", "On display in 2.23", "c1"))
    assert record["structural_archetype"] == "catalog_record_candidate"
    assert record["dom_geometry"]["kv_pair_count"] >= 2

    cards = "".join(
        f"<li><a href='/w/{i}'><img src='/img/{i}.jpg'><h3>Work {i}</h3></a></li>"
        for i in range(6)
    )
    checklist = dom_skeleton(f"<html><body><main><h1>Works</h1><ul>{cards}</ul></main></body></html>".encode())
    assert checklist["structural_archetype"] == "listing_or_checklist_candidate"
    assert checklist["dom_geometry"]["card_grid_count"] >= 6


def test_align_cluster_subtracts_footer_boilerplate_and_discovers_variable_slots():
    pages = [
        ("https://m.example/obj/1", _object_html("Cabinet", "BK-1", "On display in 2.23", "c1"), "text/html"),
        ("https://m.example/obj/2", _object_html("Night Watch", "SK-C-5", "On display in 2.2", "c2"), "text/html"),
        ("https://m.example/obj/3", _object_html("Landscape", "SK-A-9", "Not on view", "c3"), "text/html"),
    ]
    aligned = align_cluster(pages)
    assert aligned["pages_aligned"] == 3
    assert aligned["dom_similarity_avg"] >= 0.9
    assert aligned["boilerplate_ratio"] > 0
    assert aligned["template_regularity"] == "templated_slots"

    slot_samples = [v for slot in aligned["variable_slots"] for v in slot["samples"]]
    assert any("Cabinet" in s for s in slot_samples)
    assert any("BK-1" in s for s in slot_samples)
    assert any("On display in 2.23" in s for s in slot_samples)
    assert not any("100 Museum Way" in s for s in slot_samples)


def test_align_cluster_identifies_freeform_prose_essays():
    pages = [
        ("https://m.example/blog/1", _essay_html("Essay One", " ".join(["alpha"] * 70), " ".join(["beta"] * 70)), "text/html"),
        ("https://m.example/blog/2", _essay_html("Essay Two", " ".join(["gamma"] * 70), " ".join(["delta"] * 70)), "text/html"),
        ("https://m.example/blog/3", _essay_html("Essay Three", " ".join(["epsilon"] * 70), " ".join(["zeta"] * 70)), "text/html"),
    ]
    aligned = align_cluster(pages)
    assert aligned["template_regularity"] == "freeform_prose"
    assert aligned["prose_slot_count"] >= 1


def test_slim_for_model_preserves_negative_context_card_boundaries_and_stable_shingle_hash():
    html_a = (
        b"<html><head><title>Summer Archive | Museum</title></head><body>"
        b"<nav><a href='/'>Home</a></nav>"
        b"<main><h1>Past Exhibition: Light (2024)</h1>"
        b"<p>This past exhibition is now in the exhibition archive.</p>"
        b"<ul><li><a href='/w/1'>Blue Study</a> - Gallery 4</li></ul>"
        b"</main><footer>100 Museum Way</footer>"
        b"<script>window.__NONCE='111';</script></body></html>"
    )
    html_b = html_a.replace(b"window.__NONCE='111'", b"window.__NONCE='999'")
    slim_a = slim_for_model(
        "https://m.example/past", html_a,
        boilerplate_xpaths=["/body/footer"],
    )
    slim_b = slim_for_model(
        "https://m.example/past", html_b,
        boilerplate_xpaths=["/body/footer"],
    )
    assert slim_a["content_shingle_hash"] == slim_b["content_shingle_hash"]
    assert "past exhibition" in slim_a["context_envelope"]["negative_control_cues"]
    assert "2024" in slim_a["context_envelope"]["detected_dates"]
    assert not any("100 Museum Way" in b["text"] for b in slim_a["blocks"])
    assert any(b["role"] == "card" and "Blue Study" in b["text"] for b in slim_a["blocks"])


def test_extract_feature_rows_flattens_geometry_and_alignment():
    skel = dom_skeleton(_object_html("Cabinet", "BK-1", "On display in 2.23", "c1"))
    rows = extract_feature_rows({
        "source_id": "src-1",
        "family_meta": {"https://m.example/obj/{number}": {"template_alignment": {
            "template_regularity": "templated_slots",
            "boilerplate_ratio": 0.4,
            "atomic_slot_count": 3,
            "prose_slot_count": 0,
        }}},
        "pages": {
            "https://m.example/obj/1": {
                "fetched": True,
                "http_status": 200,
                "family_key": "https://m.example/obj/{number}",
                "classification": {"page_type": "object_detail"},
                "recon": {
                    "access_state": "ok",
                    "render_mode": "direct_ssr_html",
                    "visible_text_chars": 120,
                    "embedded_data": [],
                    "discovered_endpoints": [],
                    **skel,
                },
            }
        },
    })
    assert len(rows) == 1
    assert rows[0]["structural_archetype"] == "catalog_record_candidate"
    assert rows[0]["family_regularity"] == "templated_slots"
    assert rows[0]["kv_pair_count"] >= 2


def test_align_cluster_preserves_sparse_on_view_badges_and_uniform_status_widgets():
    def _obj_maybe_badge(title: str, acc: str, on_view: bool, button_status: str = "Check status") -> bytes:
        badge = "<span class='badge'>On view</span>" if on_view else ""
        return (
            f"<html><body><nav><a href='/'>Home</a></nav>"
            f"<main><article><h1>{title}</h1>{badge}"
            f"<dl><dt>Object number</dt><dd>{acc}</dd></dl>"
            f"<button role='status'>{button_status}</button>"
            f"</article></main><footer>100 Museum Way</footer></body></html>"
        ).encode()

    pages = [
        ("https://m.example/obj/1", _obj_maybe_badge("Work A", "A-1", True, "On view in Gallery 2"), "text/html"),
        ("https://m.example/obj/2", _obj_maybe_badge("Work B", "A-2", False, "On view in Gallery 2"), "text/html"),
        ("https://m.example/obj/3", _obj_maybe_badge("Work C", "A-3", True, "On view in Gallery 2"), "text/html"),
        ("https://m.example/obj/4", _obj_maybe_badge("Work D", "A-4", False, "On view in Gallery 2"), "text/html"),
        ("https://m.example/obj/5", _obj_maybe_badge("Work E", "A-5", True, "On view in Gallery 2"), "text/html"),
    ]
    aligned = align_cluster(pages)
    assert aligned["pages_aligned"] == 5
    # Footer is chrome boilerplate, NOT the sparse On view badge or the role='status' button.
    assert any("/footer" in xp for xp in aligned["boilerplate_xpaths"])
    assert not any("badge" in xp or "/span" in xp or "/button" in xp for xp in aligned["boilerplate_xpaths"])

    slots = aligned["variable_slots"]
    assert any(s["slot_kind"] == "presence_indicator" and "On view" in s["samples"] for s in slots)
    assert any(s["slot_kind"] == "status_widget" and "On view in Gallery 2" in s["samples"] for s in slots)


def test_dom_skeleton_and_slim_repair_malformed_nav_swallowing_main():
    # Unclosed <div> inside <nav> before </nav> causes libxml2 to nest <main> inside <nav>,
    # which html5lib repair in html_parse.py cleanly rescues back outside chrome.
    malformed = (
        b"<html><head><title>Show | Gallery</title></head><body>"
        b"<nav><div><a href='/'>Home</a><div></nav>"
        b"<main><h1>Solstice Exhibition</h1><p>On view in Room 3 through December 2026.</p></main>"
        b"</div></body></html>"
    )
    skel = dom_skeleton(malformed)
    assert skel["dom_geometry"]["heading_count"] >= 1
    assert skel["dom_geometry"]["est_tokens"] > 0

    slim = slim_for_model("https://g.example/show", malformed)
    assert any("Solstice Exhibition" in b["text"] for b in slim["blocks"])
    assert any("Room 3" in b["text"] for b in slim["blocks"])


def test_word_boundary_negative_cues_and_cookie_banner_skipping():
    html = (
        b"<html><head><title>Summer Show</title></head><body>"
        b"<div id='cookie-law-info-bar'><p>viewed_cookie_policy strictly necessary cookies</p></div>"
        b"<main><h1>Chambres d'Amis</h1>"
        b"<p>The exhibition was extended through December 2026.</p>"
        b"<p>Walking tour tickets: SOLD OUT.</p></main>"
        b"</body></html>"
    )
    slim = slim_for_model("https://m.example/show", html)
    # Cookie banner text excluded; 'extended' and 'SOLD OUT' must not false-trigger negative cues.
    assert not any("viewed_cookie_policy" in b["text"] for b in slim["blocks"])
    assert slim["context_envelope"]["negative_control_cues"] == []


def test_parse_html_selector_repairs_nav_swallowing_main_with_zero_non_nav_words():
    # Even when a modal <main aria-hidden="true"> is filtered by NON_CONTENT, nav swallowing
    # the primary article leaves <15 non-nav words and triggers html5lib repair cleanly.
    nav_words = " ".join(f"<a href='/p{i}'>Link{i}</a>" for i in range(25))
    filler_modal = "<main aria-hidden='true' class='modal__content'><p>Modal text</p></main>"
    raw = (
        f"<html><body><nav><div>{nav_words}<div></nav>"
        f"{filler_modal}<article role='main'><h1>Transition</h1>"
        f"<p>On View Nov 6, 2026 - Jan 16, 2027 at 508 West 25th Street, "
        + ("installation art sculptural work gallery exhibition " * 3)
        + "</p></article></div></body></html>"
    ).encode()
    slim = slim_for_model("https://g.example/transition", raw)
    assert any("Transition" in b["text"] for b in slim["blocks"])
    assert any("508 West 25th Street" in b["text"] for b in slim["blocks"])


def test_template_align_content_header_sibling_dl_and_atomic_slim():
    from now_on_display.llm_probe import run_compiled_wrapper

    p1 = (
        b"<html><body><nav><a href='/'>Home</a></nav>"
        b"<main><article><header><h1>Work Alpha</h1></header>"
        b"<p>Exhibition text with <span class='hi'>highlighted</span> phrase (ISBN-13).</p>"
        b"<dl><dt>Dates</dt><dd>Jan 10 - Mar 15</dd><dt>Room</dt><dd>Gallery 3</dd></dl>"
        b"<aside><p>Note: <span>Status: On View</span></p></aside>"
        b"</article></main><nav><button>Menu</button></nav></body></html>"
    )
    p2 = (
        b"<html><body><nav><a href='/'>Home</a></nav>"
        b"<main><article><header><h1>Work Beta</h1></header>"
        b"<p>Another text without accession ids (COVID-19 notice).</p>"
        b"<dl><dt>Dates</dt><dd>Apr 1 - Jun 30</dd><dt>Room</dt><dd>Gallery 7</dd></dl>"
        b"<aside><p>Note: <span>Status: In Storage</span></p></aside>"
        b"</article></main><nav><button>Menu</button></nav></body></html>"
    )
    skel = dom_skeleton(p1)
    assert skel["dom_geometry"]["catalog_metadata_signals"] == 0
    assert skel["dom_geometry"]["kv_pair_count"] == 3

    aligned = align_cluster([("https://m.example/w1", p1, "text/html"), ("https://m.example/w2", p2, "text/html")])
    slot_xpaths = {s["label"]: s["xpath"] for s in aligned["variable_slots"]}
    assert "dt[normalize-space()='Dates']/following-sibling::dd[1]" in slot_xpaths["Dates"]
    assert "dt[normalize-space()='Room']/following-sibling::dd[1]" in slot_xpaths["Room"]
    assert not any(s["slot_kind"] == "status_widget" and s["samples"] == ["Menu"] for s in aligned["variable_slots"])

    res = run_compiled_wrapper({"dates": slot_xpaths["Dates"], "room": slot_xpaths["Room"]}, p2)
    assert res["fields"]["dates"] == "Apr 1 - Jun 30"
    assert res["fields"]["room"] == "Gallery 7"

    slim = slim_for_model("https://m.example/w1", p1, boilerplate_xpaths=aligned["boilerplate_xpaths"])
    texts = [b["text"] for b in slim["blocks"]]
    assert "Work Alpha" in texts
    assert "highlighted" not in texts
    assert all("section_heading" in b for b in slim["blocks"])
    date_block = next(b for b in slim["blocks"] if "Jan 10 - Mar 15" in b["text"])
    assert date_block["section_heading"] == "Work Alpha"
