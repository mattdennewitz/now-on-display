# Offline crawl probe: real-cohort gate

## Precision-first candidate: no holdout gain

**Keep the candidate on the probe branch.** Classifier `1.3.0` uses an HTML5 parser only when the initial parse misplaces an explicit main landmark under navigation. It binds explicit object display and room information to a single identified work, and only uses explicit exhibition membership with dates and one physical venue. `prioritize_current_exhibitions = true` is an opt-in link-first routing experiment: one explicitly current landing and up to three same-origin detail pages ahead of ordinary browsing, within the existing caps. It does not affect sitemap sampling or turn a link label into evidence.

On the opened breadth archive, unchanged crawl ordering yielded six manually checked Rijksmuseum room badges that `1.2.0` missed. All six stayed source-only: the evidence did not support an exact institution match. No supported claim was lost on the previous opened development archive: link-first retained all nine exact claims and the sitemap arm all three. The Pace parser defect has a regression test, but Pace and Cleveland did not yield work claims under the generic evidence gates. The priority lane attempted one previously uncaptured Locust Projects listing; it did not improve IMMA coverage in this bounded replay.

We froze eight new institutions without replacing blocked entries and used one shared archive: 177 response records, 161 verified retained bodies, and no shared hosts, URLs, or body hashes with development. Two independent policy-blind AI review passes and adjudication produced a reference covering 46 useful pages at five institutions. Wisconsin's robots policy was unavailable; Karma's work lists were not captured; AS220's galleries response exceeded the byte cap and its alternate current listing contained placeholder copy.

| On the fresh archive | Follow links | Sitemap plus samples |
| --- | ---: | ---: |
| Requests (baseline, classifier only, and combined candidate) | 111 | 115 |
| Useful pages first lost at discovery, selection, fetching, interpretation | 2 / 1 / 4 / 39 | 8 / 28 / 1 / 9 |
| Supported current-display claims (all versions) | 0 | 0 |

Neither change altered the request sequence on these sites. No replay attempted a URL missing from the archive, and no positive claims were emitted, so the holdout does not establish precision. There were two supported work assertions in different layouts. At [Scarborough Art Gallery](https://scarboroughmuseumsandgalleries.org.uk/object/bombardment-map/) the *Powder Horn* is on display in its own related-work card, not the host *Bombardment Map* record. At [Art Museum RIGA BOURSE](https://lnmm.gov.lv/en/art-museum-riga-bourse/about-museum/permanent-exhibitions/ancient-egypt-chamber-9), present-tense room prose locates the *Granite sculpture of Meryra* at the chamber entrance. Link-first fetched both pages but missed the claims; the sitemap arm found both links but did not select them. Neither a new domain nor a CMS name alone establishes template independence.

**Next:** Do not add rules for those two sites or increase indexing. Find more independently structured examples of work-specific cards and room prose on development sites before changing how evidence is bound. Use a separate holdout with captured work-level evidence and enough current-list links to exercise the crawl ordering. Keep the priority lane opt-in. The [precision-first rubric](CLAIM_RUBRIC.md#precision-first-changes) records the promotion criteria.

[Frozen cohort](../.probe-captures/holdout-v3-input/manifest.json): `bdd935646031eea12c8834c2f2101cf5bb54ad45ed7ad272e49424d2baca642e`. [Archive](../.probe-captures/holdout-v3/manifest.json): `cb307f64db050ac31c4c475552b4b08e049789e78d8cdacdbef218bc62e087a9`. [Reference](../.probe-captures/holdout-v3/reference.json): `6ae0516d6e992f5883abc937296e080d2467c62db7f14b4c78276bdd0c46c6a8`. [Comparison](../.probe-captures/holdout-v3/precision-comparison.log): `d5ee72e12b90bcf2f52349323f123f922e82c50561ea559905bca9553be644d9`.

## Breadth diagnostic: eight new institutions

Classifier `1.2.0`, unchanged. On November 21, 2026 UTC, we captured four museums and four galleries on hosts not used in either prior probe, then replayed both policies offline on the same archive. Each arm had 20 requests, 20 MiB, and a 150-second simulated deadline per source, with a 2 MiB per-response cap. This was a review of selected examples, not an independently reviewed holdout or a basis for choosing a policy.

| Across eight institutions | Follow links | Sitemap plus samples |
| --- | ---: | ---: |
| Replay requests | 95 | 100 |
| Distinct pages fetched, summed by source | 79 | 63 |
| Distinct pages classified, summed by source | 79 | 50 |
| Positive physical-display claims emitted | 0 | 0 |
| Institutions blocked at entry | 2 | 2 |

| Institution | Where the probe failed or correctly stopped |
| --- | --- |
| Rijksmuseum | **Interpretation and sampling.** Link-first classified seven object records; six explicitly said “On display in” with a room code, and none produced a claim. [*Cabinet*](https://www.rijksmuseum.nl/en/collection/object/Cabinet--412dec5b7f084fa005ae8ba5d4fab593) has a title, object number, and `On display in 2.23` in a button. The sitemap arm discovered all six but selected none; six sitemap files also exceeded the response cap. *Poster for Delft Salad Oil* had no display badge; its display status remains unknown. |
| Cleveland Museum of Art | **Interpretation and sampling.** Link-first classified [*Ten Kings of Hell*](https://www.clevelandart.org/exhibitions/ten-kings-hell-afterlife-medieval-korea) as `unknown` despite the October 11, 2026–January 3, 2027 dates, `003 Special Exhibition Hall`, and text naming *Fourth King of Hell*, *Knife Sheath*, and *Kṣitigarbha Bodhisattva* as included. The sitemap arm discovered but did not select it. It did select [an ended exhibition](https://www.clevelandart.org/exhibitions/medieval-treasures-munster-cathedral) with a **Featured Art** section; those names are not evidence of current display. |
| Pace Gallery | **Page parsing and sampling.** Link-first fetched [*Transition*](https://www.pacegallery.com/exhibitions/elmgreen-dragset-transition/), whose exhibition article identifies the installation, 508 and 510 West 25th Street in New York, and November 6, 2026–January 16, 2027. The current parser nests the main article inside `nav` despite the closing `</nav>` before it in the source; the extractor excludes that subtree. The page produced no claim. The sitemap arm did not select it. The evidence places the work at the exhibition, not at a specific one of the two addresses. |
| Irish Museum of Modern Art | **Request allocation.** The [exhibition index](https://imma.ie/exhibitions/) links to three dated highlights including *A Sea for Borrowed Time*. Neither arm fetched those details. Link-first spent 15 of its 20 requests on collection items; the sitemap arm fetched the index for discovery but did not classify it. The listing confirms shows, not specific works. |
| National Gallery of Art (Vilnius) | **Insufficient work-level evidence.** The [collection overview](https://www.ndg.lt/collection.aspx) describes the permanent display, and the [object record for *The Past*](https://www.ndg.lt/collection/artworks/ferdynand-ruszczyc.aspx) describes the painting without saying it is on view. Do not join those facts into a claim. |
| Lisson Gallery and The Front (New Orleans) | **Entry access.** Both arms stopped at a cross-origin `301`: `www.lissongallery.com` → `lisson.com`, and `www.nolafront.org` → `nolafront.org`. No content pages were fetched. |
| Locust Projects | **Discovery and timing.** The [homepage](https://www.locustprojects.org/) links to a current show on the bare hostname; both arms rejected that link as an unrelated origin. Both also hit the deadline before fetching the same-origin **Current Exhibitions** index, with a 30-second crawl delay. No conclusion about individual works. |

**Next:** First, bind an explicit display badge to a single object title and identifier, and keep missing badges unknown. Then recover the scoped exhibition article and bind only explicitly named works to its dates and physical venue. Use past shows, footer addresses, and artist or sales inventory as negative controls. Separately, reserve requests for current exhibition detail before bulk collection pages, and verify and seed official canonical hosts before a new capture; keep robots, TLS, and access restrictions intact. Recheck the fixes here, then freeze an untouched holdout.

[Private archive manifest](../.probe-captures/breadth-v1/manifest.json) (157 response records, 140 verified retained bodies): `b9026a41a1a94dc8229c3a0f11424e116f8e2345966d11ee61072bb3082b65d5`. [Frozen cohort](../.probe-captures/breadth-v1-input/manifest.json): `9057335f8acf1fa4be17eeb04b94bfacc9225f4499c4c5199abaaeb06e99a74b`. [Replay details](../.probe-captures/breadth-v1/diagnostic-replay.json): `f6ec4f1da5694b0956604cf71764ab5d3b62cf63041428dbf01009a83fa93c3e`. The [replay script](../.probe-captures/breadth-replay.py) verified body hashes and blocked outbound I/O; neither replay attempted a URL missing from the archive.

## Development diagnostic: classifier 1.2.0

The extractor now connects explicit named works in exhibition prose to the same event's dated physical venue. It also reads artwork cards under an explicit “now on show” label on an institution's landing page, without treating other links, archive listings, or online exhibitions as physical display.

| On the opened archive | Follow links | Sitemap plus samples |
| --- | ---: | ---: |
| Replay requests (unchanged) | 289 | 254 |
| Supported display claims, before → after | 0 → 9 | 0 → 3 |
| Credited institutions, before → after | 0 → 2 | 0 → 1 |

Both policies recovered three named paintings at the Resnick–Passlof Foundation. Link-first also recovered six explicitly on-show records at S.M.A.K.; sitemap sampling still did not select that page for interpretation. All nine unique candidate claims were checked against archived locators and the frozen review. Full-page interpretation counts stayed at 27 and 9; the improvement is in claim extraction, not broader coverage.

These are development results: this archive was opened and used to design the rules. The original holdout report and reference were left unchanged, and replay made no new live requests. Next, test more structurally different examples and improve permitted capture coverage before freezing another independent holdout. [Private diagnostic report](../.probe-captures/holdout-v2/opened-development-1.2.0-report.md)

## Fresh holdout: classifier 1.1.0

**Inconclusive. Neither policy produced a supported current display assertion.** Both ran offline on 16 previously unused sources (eight museums and eight galleries), with the same 40-request and 20 MiB limits per source. The frozen selection excluded prior institutions, hosts, and known template groups; the new capture shares no URL or body hash with the old capture. Two policy-blind AI review passes and adjudication preceded replay. The resulting bounded reference identified current-at-capture evidence at six institutions, not verified present-day status.

| Result | Follow links | Sitemap plus samples |
| --- | ---: | ---: |
| Replay requests | 289 | 254 |
| Reviewed useful pages found (of 249) | 236 | 207 |
| Reviewed useful pages fetched | 201 | 69 |
| Useful pages fully interpreted | 27 | 9 |
| Institutions credited for current physical display | 0 | 0 |

Both arms fetched the Resnick–Passlof Foundation's *Earth, Elephant, New Bride* page without extracting a claim. The exhibition page names all three paintings and their physical display; the development fix only handles a particular checklist layout. Link-first also fetched the S.M.A.K. homepage but missed the named artworks under **Artworks collection now on show**. The sitemap arm fetched that homepage during discovery but did not select it for interpretation. Interpretation was the largest first loss for link-first (174 pages); sampling was the largest first loss for the sitemap arm (137 pages). No attempted URL missed the archive and no positive claims required post-run adjudication.

Only seven sources had enough archived evidence for a bounded review. Six had no usable entry because of robots denial or an unavailable robots policy, origin redirects, or TLS failure. Three others lacked usable current work-level coverage. The missing evidence prevents ruling out a different policy outcome; absence of an extracted claim is not evidence that nothing was on display. Keep link-first as the diagnostic baseline, not an adopted winner. Develop and verify extraction of explicit named-work prose and explicitly labeled on-view lists before collecting another holdout. Handle official canonical redirects as a separate, narrowly tested acquisition problem; do not bypass robots, TLS verification, or access restrictions.

The [private paired report](../.probe-captures/holdout-v2/paired-report.md) is backed by 445 response records and 422 verified retained bodies. Frozen cohort SHA-256: `75464e7f9f770200b93c34db3e85eea2cccafa5149d0d666ee865c6c5a024cee`; archive: `b6c8cbb9bb8c6c1c748364a62598710f0239fb39fa39c190ab63c63ff1b23af9`; adjudicated reference: `2d92dabe881a9e72514a7cb297deee0b195055e9a5ae6c394a0ee8974d688919`; replay JSON: `177a204096479d29566edf49bb25007d46a4d60031e07c71392afedc87724c6e`.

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
