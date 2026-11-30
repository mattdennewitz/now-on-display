import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from replay_fixture import Corpus, iiif_page, item_page, site_map

CLI = Path(sys.executable).with_name("nod-probe")
MUSEUM_HEADER = "Museum Name,City,State / Region,Country,Country Code,Official Website URL,Operating Status\n"
GALLERY_HEADER = "Gallery Name,Size Tier,City & State,Official Website URL\n"


@pytest.fixture
def invoke(tmp_path):
    guards = tmp_path / "guards"
    guards.mkdir()
    (guards / "sitecustomize.py").write_text('''import os
import sys

def block_outbound(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"):
        os._exit(97)

sys.addaudithook(block_outbound)
if os.environ.get("TEST_EXIT_ON_CLASSIFY"):
    from now_on_display import classify
    def exit_on_classify(*args, **kwargs):
        os._exit(86)
    classify.classify = exit_on_classify
''')

    def run(*args, code=0, crash=False):
        env = {**os.environ, "PYTHONPATH": str(guards)}
        if crash:
            env["TEST_EXIT_ON_CLASSIFY"] = "1"
        result = subprocess.run([str(CLI), *map(str, args)], text=True, capture_output=True, env=env, timeout=40)
        assert result.returncode == code, (result.returncode, result.stdout, result.stderr)
        return result

    return run


def config(tmp_path, *, filename="config.toml", request_limit=None):
    path = tmp_path / filename
    text = 'user_agent = "FixtureProbe/1.0 (+https://fixture.example/probe)"\ncampaign_request_limit = 200\n'
    if request_limit is not None:
        text += f"source_request_limit = {request_limit}\n"
    path.write_text(text)
    return path


def test_seed_import_is_atomic_and_keeps_named_institutions(tmp_path, invoke):
    museums = tmp_path / "museums.csv"
    galleries = tmp_path / "galleries.csv"
    museums.write_text(MUSEUM_HEADER + "Museum A,City,NY,United States,US,https://MUSEUM.example:443/a#map,Active\n"
                       "Museum B,City,NY,United States,US,https://museum.example/b,Active\n")
    galleries.write_text(GALLERY_HEADER + "Gallery C,Small,City,https://museum.example/a\n")
    state = tmp_path / "state"
    args = ("--state", state, "import-seeds", "--museums", museums, "--galleries", galleries)
    assert json.loads(invoke(*args).stdout)["imported"] == 3
    assert json.loads(invoke(*args).stdout)["unchanged"] == 3
    before = invoke("--state", state, "sources").stdout
    sources = json.loads(before)
    assert {row["entry_url"]: {item["name"] for item in row["institutions"]} for row in sources} == {
        "https://museum.example/a": {"Museum A", "Gallery C"}, "https://museum.example/b": {"Museum B"},
    }
    museums.write_text(MUSEUM_HEADER + "Museum D,City,NY,United States,US,https://other.example/,Active\n")
    galleries.write_text(GALLERY_HEADER + "Gallery broken,Small,City,ftp://invalid.example\n")
    failed = invoke(*args, code=2)
    assert str(galleries) in failed.stderr and "2" in failed.stderr
    assert invoke("--state", state, "sources").stdout == before


def test_cli_paired_replay_has_stable_evidence_and_no_archive_fallback(tmp_path, invoke):
    corpus = Corpus(tmp_path / "linked")
    origin = "https://museum.example"
    _, _, labels = corpus.source(origin, other_names=("Second Museum",), entry="/visit/")
    collection = origin + "/collection"
    sitemap_only = origin + "/digital-collection"
    denied = origin + "/exhibitions/denied"
    missing = origin + "/exhibitions/missing"
    corpus.response(origin + "/robots.txt", 200, f"User-agent: *\nDisallow: /exhibitions/denied\nSitemap: {origin}/sitemap.xml\n",
                    content_type="text/plain")
    corpus.response(origin + "/visit/", 200, "<h1>Museum</h1>"
                    f'<a href="{collection}">Collection</a><a href="{denied}">Exhibition</a>'
                    f'<a href="{missing}">Exhibition</a><a href="https://unrelated.example/">Jobs</a>')
    corpus.response(origin + "/sitemap.xml", 200, site_map(collection, sitemap_only, denied), content_type="application/xml")
    corpus.response(collection, 200, iiif_page(collection), content_type="application/ld+json")
    corpus.response(sitemap_only, 200, iiif_page(sitemap_only), content_type="application/ld+json")
    corpus.response(origin + "/art/4", 404)
    labels.append({"url": collection, "fields": ["pagination_or_object_links"], "claims": []})
    labels.append({"url": sitemap_only, "fields": ["pagination_or_object_links"], "claims": []})
    corpus.freeze()
    cfg = config(tmp_path)
    outputs = []
    for name in ("one", "two"):
        state = tmp_path / name
        result = invoke("--state", state, "replay", "--corpus", corpus.path, "--config", cfg, code=3)
        outputs.append(result.stdout)
        assert invoke("--state", state, "report", "--campaign", "replay").stdout == result.stdout
        md = invoke("--state", state, "report", "--campaign", "replay", "--format", "markdown").stdout
        assert "Decision: **inconclusive**" in md and "Matched arms" in md
    assert outputs[0] == outputs[1]
    report = json.loads(outputs[0])
    assert report["matched_caps"] == {"decoded_bytes": 20 * 1024**2, "requests": 40}
    assert report["cohort"][2]["institutions"] == 2 and report["cohort"][2]["sources"] == 1
    runs = {policy: arm["strategies"][0] for policy, arm in report["arms"].items()}
    assert any(row["url"] == missing and row["error"] == "archive_miss" for row in runs["link-first"]["attempts"])
    for run in runs.values():
        assert not {denied, "https://unrelated.example/"} & {row["url"] for row in run["attempts"]}
        assert run["claims"] == []
        assert run["observed_cost"]["requests"] == len(run["attempts"])
    assert report["arms"]["link-first"]["by_split"]["holdout"]["first_missed_stages"]["discovery"] == 1
    assert runs["sitemap-families"]["pages"][sitemap_only]["fetched"]


def test_denied_entry_cannot_hide_allowed_sitemap(tmp_path, invoke):
    corpus = Corpus(tmp_path / "denied-entry")
    origin = "https://separate.example"
    corpus.source(origin, entry="/denied/")
    collection = origin + "/collection"
    corpus.response(origin + "/robots.txt", 200,
                    f"User-agent: *\nDisallow: /denied/\nSitemap: {origin}/sitemap.xml\n", content_type="text/plain")
    corpus.response(origin + "/sitemap.xml", 200, site_map(collection), content_type="text/xml")
    corpus.response(collection, 200, "<article><h1>About the collection</h1></article>")
    corpus.freeze()
    report = json.loads(invoke("--state", tmp_path / "state", "replay", "--corpus", corpus.path,
                               "--config", config(tmp_path), code=3).stdout)
    baseline = report["arms"]["link-first"]["strategies"][0]
    enhanced = report["arms"]["sitemap-families"]["strategies"][0]
    assert baseline["status"] == "blocked"
    assert enhanced["pages"][collection]["fetched"]
    assert all(row["url"] != origin + "/denied/" for run in [baseline, enhanced] for row in run["attempts"])


def test_resume_keeps_committed_snapshot_without_another_attempt(tmp_path, invoke):
    corpus = Corpus(tmp_path / "resume")
    origin = "https://museum.example"
    corpus.source(origin)
    corpus.response(origin + "/robots.txt", 404)
    corpus.response(origin + "/", 200, "<main><h1>Welcome</h1></main>")
    corpus.response(origin + "/sitemap.xml", 404)
    corpus.freeze()
    cfg = config(tmp_path)
    state = tmp_path / "state"
    args = ("--state", state, "replay", "--corpus", corpus.path, "--config", cfg)
    invoke(*args, code=86, crash=True)
    arm_state = state / "replays" / "replay" / "link-first"
    db = arm_state / "probe.sqlite3"
    with sqlite3.connect(db) as connection:
        count = connection.execute("SELECT count(*) FROM attempts WHERE url=?", (origin + "/",)).fetchone()[0]
        assert count == 1
        assert connection.execute("SELECT count(*) FROM snapshots").fetchone()[0] >= 1
    recovered = json.loads(invoke(*args).stdout)
    assert recovered["decision"]["outcome"] == "link-first"
    entry_attempts = recovered["arms"]["link-first"]["strategies"][0]["attempts"]
    assert sum(row["url"] == origin + "/" for row in entry_attempts) == 1
    original = (state / "replays" / "replay" / "report.json").read_bytes()
    changed = config(tmp_path, filename="changed.toml", request_limit=39)
    invoke(*args[:-1], changed, code=2)
    invoke(*args, "--campaign", "new-observation")
    assert (state / "replays" / "replay" / "report.json").read_bytes() == original


def test_inadequate_archive_reports_gaps_without_running_arms(tmp_path, invoke):
    corpus = Corpus(tmp_path / "unreviewable")
    origin = "https://museum.example"
    source_id, _, _ = corpus.source(origin)
    corpus.gaps.append({"url": origin + "/robots.txt", "source_id": source_id, "reason": "missing robots capture"})
    corpus.freeze(adequate=False)
    state = tmp_path / "state"
    args = ("--state", state, "replay", "--corpus", corpus.path, "--config", config(tmp_path))
    result = json.loads(invoke(*args, code=3).stdout)
    assert result["manifest_sha256"] == hashlib.sha256((corpus.path / "manifest.json").read_bytes()).hexdigest()
    assert result["arms"] == {} and result["decision"]["outcome"] == "inconclusive"
    assert result["cohort"][2]["unreviewable_institutions"] == 1
    assert not list(state.rglob("*.sqlite*"))
    assert "missing robots capture" in invoke(*args, "--format", "markdown", code=3).stdout


def test_holdout_rule_and_blind_adjudication_use_only_bound_artworks(tmp_path, invoke):
    corpus = Corpus(tmp_path / "claims")
    institution_ids = []
    for index in (1, 2):
        origin = f"https://museum{index}.example"
        institution = f"Fixture Museum {index}"
        _, institution_id, labels = corpus.source(origin, institution, other_names=(f"Annex {index}",))
        institution_ids.append(institution_id)
        url = origin + "/objects/30"
        status = "On view in Gallery 4"
        artwork = f"Blue Study {index}"
        corpus.response(origin + "/robots.txt", 404)
        corpus.response(origin + "/", 200, "<h1>Welcome</h1>")
        corpus.response(origin + "/sitemap.xml", 200, site_map(url), content_type="application/xml")
        corpus.response(url, 200, item_page(artwork, institution, status), content_type="application/ld+json")
        # One positive is outside the frozen inventory and must go to blind review.
        claims = [] if index == 1 else [{
            "subject": artwork, "institution_id": institution_id, "assertion_type": "on_view", "venue": "Gallery 4",
            "quote": status, "location": "/displayStatus", "physical": True,
        }]
        labels.append({"url": url, "fields": ["identified_artworks"], "claims": claims})
    corpus.freeze()
    state = tmp_path / "state"
    args = ("--state", state, "replay", "--corpus", corpus.path, "--config", config(tmp_path))
    pending = json.loads(invoke(*args, code=3).stdout)
    assert pending["decision"]["outcome"] == "inconclusive"
    [candidate] = pending["blind_review_queue"]
    assert candidate["institution_id"] == institution_ids[0] and "policy" not in candidate
    reference_path = corpus.path / "reference.json"
    reference = json.loads(reference_path.read_bytes())
    reference["adjudications"] = [{
        "candidate_id": candidate["candidate_id"], "supported": True,
        "evidence": "The captured record binds the physical gallery and institution to this identified artwork.",
    }]
    reference_path.write_text(json.dumps(reference))
    report = json.loads(invoke(*args).stdout)
    assert report["decision"]["outcome"] == "sitemap-families"
    assert report["decision"]["heldout_gains"] == sorted(institution_ids)
    assert report["decision"]["heldout_losses"] == []
    enhanced = report["arms"]["sitemap-families"]["by_split"]["holdout"]
    assert enhanced["supported_positive_assertions"] == 2
    assert enhanced["credited_institutions"] == sorted(institution_ids)
    assert enhanced["first_supported_claim_request"] is not None
    reference["adjudications"][0]["supported"] = False
    reference["adjudications"][0]["evidence"] = "Fixture verdict: unsupported; exercise the adoption veto."
    reference_path.write_text(json.dumps(reference))
    rejected = json.loads(invoke(*args).stdout)
    assert rejected["decision"]["outcome"] == "link-first"
    assert not rejected["decision"]["eligible_on_adjudicated_assertions"]["sitemap-families"]


def test_linked_reference_counts_first_missed_stage(tmp_path, invoke):
    corpus = Corpus(tmp_path / "stage-losses")
    origin = "https://stage.example"
    _, _, labels = corpus.source(origin, entry="/site/")
    hidden = origin + "/objects/9"
    unselected, oversized, unresolved = (origin + f"/objects/{index}" for index in (1, 2, 3))
    corpus.response(origin + "/robots.txt", 404)
    corpus.response(origin + "/site/", 200, '<h1>Welcome</h1><a href="/outside">More</a>')
    corpus.response(origin + "/outside", 200, f'<a href="{hidden}">Artwork</a>')
    corpus.response(origin + "/sitemap.xml", 200, site_map(unselected, oversized, unresolved), content_type="application/xml")
    corpus.response(hidden, 200, item_page("Hidden object", "Example Museum", "Not on view"), content_type="application/json")
    corpus.response(unselected, 200, item_page("Unsampled object", "Example Museum", "On view in Gallery 4"),
                    content_type="application/json")
    corpus.response(oversized, 200, "<main><p>Inventory reference: 20</p>" + "x" * 5000 + "</main>")
    corpus.response(unresolved, 200, "<main><h1>Blue study</h1><p>Inventory reference: 88</p></main>")
    for url in (hidden, unselected, oversized, unresolved):
        labels.append({"url": url, "fields": ["stable_object_identifiers"], "claims": []})
    corpus.freeze()
    cfg = config(tmp_path)
    with cfg.open("a") as file:
        file.write("samples_per_family = 2\nresponse_byte_limit = 4096\n")
    replay = json.loads(invoke("--state", tmp_path / "state", "replay", "--corpus", corpus.path,
                               "--config", cfg).stdout)
    enhanced = replay["arms"]["sitemap-families"]["by_split"]["holdout"]
    assert enhanced["first_missed_stages"] == {"discovery": 1, "selection": 1, "fetching": 1, "interpretation": 1}
    assert {row["url"]: row["first_missed_stage"] for row in enhanced["sources"][0]["reviewed_useful_pages"]} == {
        hidden: "discovery", unselected: "selection", oversized: "fetching", unresolved: "interpretation",
    }


def test_tampered_archive_body_cannot_clear_decision_gate(tmp_path, invoke):
    corpus = Corpus(tmp_path / "tampered")
    origin = "https://museum.example"
    corpus.source(origin)
    corpus.response(origin + "/robots.txt", 404)
    corpus.response(origin + "/sitemap.xml", 404)
    body = b"<article><h1>Welcome</h1></article>"
    corpus.response(origin + "/", 200, body)
    corpus.freeze()
    path = corpus.path / "bodies" / hashlib.sha256(body).hexdigest()
    path.write_bytes(b"X" * len(body))
    replay = json.loads(invoke("--state", tmp_path / "state", "replay", "--corpus", corpus.path,
                               "--config", config(tmp_path), code=3).stdout)
    assert replay["decision"]["outcome"] == "inconclusive"
    for arm in replay["arms"].values():
        assert arm["by_split"]["holdout"]["invalid_archive_bodies"] == 1
        assert not arm["strategies"][0]["pages"][origin + "/"]["fetched"]


def test_cli_three_arm_replay_emits_decoupled_recon_metrics_and_markdown(tmp_path, invoke):
    corpus = Corpus(tmp_path / "three-arm")
    origin = "https://museum.example"
    _, institution_id, labels = corpus.source(origin, "Fixture Museum")
    obj_a = origin + "/exhibitions/show-a"
    obj_b = origin + "/exhibitions/show-b"
    obj_c = origin + "/exhibitions/show-c"
    corpus.response(origin + "/robots.txt", 404)
    corpus.response(origin + "/", 200, '<nav><a href="/about">About</a></nav>')
    corpus.response(origin + "/about", 200, "<main><h1>About</h1></main>")
    corpus.response(origin + "/sitemap.xml", 200, site_map(obj_a, obj_b, obj_c), content_type="application/xml")
    corpus.response(obj_a, 200, item_page("Work A", "Fixture Museum", "On view in Gallery 2"), content_type="application/ld+json")
    corpus.response(obj_b, 200, "<main><h1>Show B</h1></main>")
    corpus.response(obj_c, 200, "<main><h1>Show C</h1></main>")
    labels.append({
        "url": obj_a, "fields": ["identified_artworks"],
        "claims": [{
            "subject": "Work A", "institution_id": institution_id, "assertion_type": "on_view",
            "venue": "Gallery 2", "quote": "On view in Gallery 2", "location": "/displayStatus", "physical": True,
        }],
    })
    corpus.freeze()

    state = tmp_path / "state"
    cfg = config(tmp_path)
    report = json.loads(invoke(
        "--state", state, "replay", "--corpus", corpus.path, "--config", cfg, "--policies", "all",
    ).stdout)
    assert set(report["arms"]) == {"link-first", "sitemap-families", "adaptive-recon"}
    recon_arm = report["arms"]["adaptive-recon"]["by_split"]["holdout"]
    assert recon_arm["useful_pages_discovered_rate"] == 1.0
    assert recon_arm["useful_pages_fetched_rate"] == 1.0
    assert recon_arm["recon_summary"]["readiness_counts"]
    md = invoke("--state", state, "report", "--campaign", "replay", "--format", "markdown").stdout
    assert "adaptive-recon" in md
    assert "### Reconnaissance & Crawl Readiness" in md
    assert "Useful pages discovered rate" in md


def test_single_challenger_replay_is_inconclusive_without_link_first_baseline(tmp_path, invoke):
    corpus = Corpus(tmp_path / "single-challenger")
    origin = "https://museum.example"
    _, institution_id, labels = corpus.source(origin, "Fixture Museum")
    obj_a = origin + "/exhibitions/show-a"
    corpus.response(origin + "/robots.txt", 404)
    corpus.response(origin + "/", 200, f'<main><a href="{obj_a}">Show</a></main>')
    corpus.response(origin + "/sitemap.xml", 404)
    corpus.response(obj_a, 200, item_page("Work A", "Fixture Museum", "On view in Gallery 2"), content_type="application/ld+json")
    labels.append({
        "url": obj_a, "fields": ["identified_artworks"],
        "claims": [{
            "subject": "Work A", "institution_id": institution_id, "assertion_type": "on_view",
            "venue": "Gallery 2", "quote": "On view in Gallery 2", "location": "/displayStatus", "physical": True,
        }],
    })
    corpus.freeze()
    report = json.loads(invoke(
        "--state", tmp_path / "state", "replay", "--corpus", corpus.path, "--config", config(tmp_path),
        "--policies", "adaptive-recon", code=3,
    ).stdout)
    assert report["decision"]["outcome"] == "inconclusive"
    assert "baseline arm 'link-first' was not run in this comparison" in report["decision"]["reasons"]
