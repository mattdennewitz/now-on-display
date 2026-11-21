# Offline crawl probe: real-cohort gate

**No policy decision yet.** Direct collection finished for the frozen 24-source cohort. The private local archive at `.probe-captures/pilot/manifest.json` holds 928 response records, including redirects, access responses and one TLS failure. All 877 retained body records (873 distinct bodies) passed SHA-256 verification. The manifest SHA-256 is `00d639faead143de811927cc1c3d2c2a5779fee03e9972b90ca99082edcea1bd`.

| Split | Kind | Frozen sources | Sources with captured pages for review |
| --- | --- | ---: | ---: |
| Development | Museum | 4 | 3 |
| Development | Gallery | 4 | 4 |
| Holdout | Museum | 8 | 8 |
| Holdout | Gallery | 8 | 7 |

- **John Natsoulas Gallery (holdout):** the frozen entry returned `301` to `https://natsoulas.com/`; that is a different origin and the capture policy did not follow it.
- **The Fralin Museum of Art (development):** `robots.txt` returned `403`; collection did not fetch the entry.

The gitignored `.probe-captures/pilot/review-index.json` lists archived pages and these gaps without arm membership. Two independent reviewers still need to traverse the archive and freeze the adjudicated `reference.json` against the manifest. The held-out gap can affect adoption; do not claim a policy winner without resolving it. Verified the offline CLI reports an inconclusive gate without classifying holdout pages or running either replay arm. No paid services were used.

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
