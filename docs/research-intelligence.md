# Research intelligence: collection and evidence

Information Desk stores and deduplicates evidence; the report writer interprets
it in the context of the reader's projects. Keep project notes and selection
feedback local. Remote source requests should contain only public categories,
public search terms and public identifiers.

## First-party arXiv discovery

To broaden discovery beyond literal topic phrases, run an explicit submission
scan:

```json
{"feeds":["arxiv"], "days":4, "arxiv_submission_categories":["cs.RO"], "limit":30}
```

Call `fetch_updates` with those arguments in the standard MCP profile, or run
`info-desk sync --feed arxiv --days 4 --arxiv-submission-category cs.RO`.
The optional categories replace the usual keyword query for that invocation.
The query returns works by original submission time (UTC), not by public
announcement time or revision date. A longer overlap helps after weekends;
use the usual keyword/update job to look for revised works. Category-only
scans are opt-in and subject to the same page and time budgets. They do not
change a default sync or a hosted report schedule.

Use the response's job status, fetched count, and covered window to interpret
the results. `limit` controls the response preview, not what gets saved.
`search_items` looks in the local index. A zero-hit keyword does not prove
there are no relevant papers. Hugging Face Daily Papers is a discovery and
cross-reference source, not the source of record for an arXiv publication.
If a later Hugging Face page fails, earlier successfully ingested pages
remain searchable; the incomplete window does not gain a coverage watermark.

## Collection roadmap and acceptance checks

| Source | What counts as first-party evidence | Acceptance check before enabling |
| --- | --- | --- |
| arXiv | Original paper, version, submission date | Overlap a hand-labeled slice of official robotics announcements; record missed IDs, indexing lag and partial windows |
| Conference / OpenReview | Official proceedings or public review record | Distinguish accepted, submitted, withdrawn and revised; join to a known DOI or arXiv ID only with supporting evidence |
| GitHub, Hugging Face and lab sites | Author release or repository, actual weights or data artifact | Follow author-linked records; check version, artifact availability and license; keep mirrors/aggregators as supporting evidence |
| Industry announcement | Lab, publisher or organization statement | Separate the event from the coverage date; count syndication as one event; label independently verified evidence separately |

Compare collection changes on the same candidate set, including relevant
items that use different phrasing and unrelated items with matching
keywords. Track first-party recall, useful items among the first ten,
source-to-index lag, duplicate rate, and partial-source frequency separately.
Use a clean database for backfills when measuring discovery recall, since
existing indexed items can obscure which query actually found them.

## Research brief contract

For an item worth surfacing, preserve its primary URL, version, evidence
location (section, table or release), the mechanism, the most relevant
comparison, and the limitations. Separate the source's result from the
report writer's inference. Compare candidates by evidence quality,
relevance to the reader's current bottleneck, reproducibility cost,
and whether an accessible control can disprove the expected benefit.

A brief should assign one next action:

- **Learn:** a method or evaluation pattern the reader can reuse now, even
  if the original implementation is unsuitable.
- **Test:** a falsifiable hypothesis with a named baseline, matched
  conditions and a cheap decision metric.
- **Watch:** promising but missing evidence, with a specific trigger such
  as a public release, a stronger control or a true hardware evaluation.
- **Skip:** duplicated, unrelated or weaker than an existing approach.

A repeated press story, multiple versions of a preprint, and many items
from a single release are not independent trend signals. A trend claim
should cite independent groups or artifacts, compare similar coverage
windows, and state counterevidence. If coverage is incomplete or only one
result exists, label it an early signal. Keep private project relevance
and assessment text out of upstream queries and public repository examples.
