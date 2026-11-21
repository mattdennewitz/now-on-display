# Offline crawl probe: real-cohort gate

## Matched offline replay

**Inconclusive; neither policy was adopted.** After two independent AI review passes and adjudication, both policies ran on the same frozen captures for all 24 sources. Thirteen of the 16 holdout sources could be reviewed, and the reference identified current-at-capture physical display evidence for ten holdout institutions. Neither automated policy reported a supported current display claim. That is a missed opportunity, not a finding that nothing was on display.

| Holdout result | Follow links | Sitemap plus samples |
| --- | ---: | ---: |
| Replay requests | 435 | 292 |
| Useful reference pages found (of 122) | 111 | 98 |
| Useful reference pages fetched | 104 | 31 |
| Useful pages fully interpreted against the reference | 8 | 3 |
| Institutions credited for current physical display | 0 | 0 |

Following links found and fetched more useful pages, but the main failure came after fetching. On Renwick's *Alice with Rose* page it extracted the artwork and the gallery room, but did not produce a display claim. Both policies fetched Matthew Marks's *101 Drawings* exhibition page but failed to connect the **Works in Exhibition** list to the named venue and dates. Sitemap sampling saved requests but left 67 known useful pages unselected. No attempted URL was missing from the archive during replay; that does not establish full site coverage.

Three holdout sources remain unreviewable for the decision: John Natsoulas Gallery's cross-origin redirect, Perrotin's missing current work detail, and MAMbo's `200` response containing a security challenge instead of museum content. Fralin, in development, was excluded after its `robots.txt` returned `403`. The holdout was unsealed only after the reference was frozen. The AI reviews are bounded and do not replace human verification.

**Next:** Improve extraction on development examples: bind object-level display status, and bind named exhibition works to a physical venue and applicable dates. Keep direct link-following as the baseline, not as an adopted winner. Resolve or explicitly bound the remaining archive gaps, then use an untouched holdout to evaluate any tuned version. Do not relax robots or challenge handling to make the comparison complete.

Private artifacts: `.probe-captures/pilot/paired-report.md`, `.probe-captures/pilot/reference.json` (SHA-256 `b75fb9ddc32e998588fe44ac9528d1e10a716a04a6c7a94f23d49e10c7d99677`), and the private review and adjudication records alongside them.

## Extraction iteration: development only

Classifier `1.1.0` can connect a marked work checklist to its exhibition header's dates and venue. An artwork record can also pair a generic **Location** field with a separate explicit **On view** flag; a location or footer address alone is not a display claim.

Both policies replayed the same eight development sources with unchanged request and page coverage. In the link-first arm, the new rule recovered six supported claims for one institution, Paula Cooper Gallery, from the *Six Themes* checklist. The sitemap arm did not select that detail page and remained at zero. Strict full-page matches stayed at two and one, respectively. The six claims were checked against their archived caption locators and the frozen development reference. The object-location rule passed fixture tests; this archive did not establish its real-site yield.

This is development evidence, not a new policy decision. No holdout pages were rerun and no new network requests were made. Keep the access gaps explicit and freeze a fresh, independently reviewed holdout before evaluating the tuned extractor. The local [development report](../.probe-captures/pilot/development-1.1.0/report.md) is private and gitignored.

## Direct capture

The private local archive at `.probe-captures/pilot/manifest.json` holds 928 response records for the frozen 24-source cohort, including redirects, access responses and one TLS failure. All 877 retained body records (873 distinct bodies) passed SHA-256 verification. The manifest SHA-256 is `00d639faead143de811927cc1c3d2c2a5779fee03e9972b90ca99082edcea1bd`.

| Split | Kind | Frozen sources | Sources with captured pages for review |
| --- | --- | ---: | ---: |
| Development | Museum | 4 | 3 |
| Development | Gallery | 4 | 4 |
| Holdout | Museum | 8 | 8 |
| Holdout | Gallery | 8 | 7 |

- **John Natsoulas Gallery (holdout):** the frozen entry returned `301` to `https://natsoulas.com/`; that is a different origin and the capture policy did not follow it.
- **The Fralin Museum of Art (development):** `robots.txt` returned `403`; collection did not fetch the entry.

The gitignored `.probe-captures/pilot/review-index.json` lists archived pages and access outcomes without arm membership. Before the independent review, the offline CLI correctly gated replay without classifying any holdout pages. No paid services were used.

## Original research archive gate

Before direct collection, the retained research archive had zero verified replay responses for the frozen cohort. There was no linked inventory for two independent reviewers to adjudicate. Missing material was not evidence that a site disclosed nothing or blocked access.

| Split | Kind | Institutions | Canonical sources | Hosts | Unreviewable institutions |
| --- | --- | ---: | ---: | ---: | ---: |
| Development | Museum | 4 | 4 | 4 | 4 |
| Development | Gallery | 4 | 4 | 4 | 4 |
| Holdout | Museum | 8 | 8 | 7 | 8 |
| Holdout | Gallery | 8 | 8 | 8 | 8 |

The cohort was frozen with seed `nod-probe-pilot-v1`, without replacing selected institutions based on capture availability. The shared museum hostname and the known shared gallery template stayed within holdout. The directory import smoke independently counted 740 museum and 758 gallery institutions, 1,495 canonical sources, and 36 hosts with more than one named institution.

The [capture audit](archive-audit.json) distinguishes research tool outcomes from HTTP responses. Four standalone HTML bodies have no verified request, status, headers, or capture time; Context results and native reader excerpts lack the original response envelope. No verified robots, entry/redirect, or linked evidence route was found. The [frozen cohort](cohort.json) records IDs and strata; the [manifest](manifest.json) lists 50 gaps across selected URLs and reviewer coverage.

Reproduce the gate (exit `3` is expected):

```sh
.venv/bin/nod-probe replay --corpus probe-study --config probe-study/config.toml --format markdown
```

The offline acceptance suite passed 45 tests. To render the per-method counts for the 15 hand-labeled classification cases, run `.venv/bin/python -m pytest tests/probe/test_classification.py -q -s -k fixture_gate`. The fixture counts are not holdout accuracy.

The [rubric](CLAIM_RUBRIC.md) and linked synthetic fixtures validate mechanics only. The original research archive audit made no public target or paid requests.
