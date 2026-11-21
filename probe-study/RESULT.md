# Offline crawl probe: real-cohort gate

**Inconclusive. The matched holdout was not run, and neither policy was adopted.** The retained archive has zero verified replay responses for the frozen cohort. There is no linked inventory for two independent reviewers to adjudicate. Missing material is not evidence that a site disclosed nothing or blocked access.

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

To reopen the experiment, supply a permitted archive for these same sources with observed timestamps, target statuses, relevant headers, and hashed decoded bodies covering robots, entry/redirect, and linked evidence routes. Freeze the independently adjudicated holdout against that manifest before comparing arms. Until then, the [rubric](CLAIM_RUBRIC.md) and linked synthetic fixtures validate mechanics only. This run made no public target or paid requests.
