# ADR-008: Internal Document Search with an In-Query Confidentiality Filter

> **Status**: Accepted
> **Date**: 2026-10-05
> **Amended**: 2026-12-25 (the Documents page searches inside documents, and
> each collection keeps a share of the results; see the two amendments below)
> **Relates to**: [ADR-003](adr-003-backend-data-aggregation.md) (search is the
> carve-out ADR-006 announced; see "Relation to earlier decisions"),
> [ADR-006](adr-006-document-indexer.md)

## TL;DR

Search is a Python function inside the portal, `SearchService.search`, used
by the chat code. It embeds the query, runs one dense query per collection
(`family-docs` and `tax-law`) at `k=8` with no reranker, and returns plain
data with citations. For viewers, `is_confidential = false` is a Qdrant
payload filter inside the query, so a point that is confidential, or has no
flag at all, is never returned. There is no HTTP route.

## Context

The indexers (ADR-006) fill two collections. `family-docs` holds the
family's document chunks, some confidential and some tied to an entity.
`tax-law` holds public summaries of tax law, one point per subtopic. Chat
needs the most relevant passages from both, quickly, with enough citation
data to point the user at the source.

Constraints:

- Viewers must never see confidential text, including in the passages sent
  to the model. Filtering after Qdrant returns its top results would also
  starve viewers of results when confidential points score higher.
- Chunks written before the flag existed, or by a faulty writer, may lack
  `is_confidential`. They must be treated as confidential.
- The embedding service is CPU-only and shared with indexing; a hung
  dependency must not hold a chat request for the indexer's 60-second
  timeout.
- Chat is written against a fixed request and response shape so search can
  move behind an HTTP API later without changing the caller.

## Relation to earlier decisions

- **ADR-003** says request handlers read only from SQLite and never call a
  remote service. Search does the opposite by design: during a request it
  embeds the query (HTTP to the embedding service) and queries Qdrant. This is
  the carve-out ADR-006 announced, limited to this function. It is not a
  cache read, and it does not widen the rule for anything else: a route that
  needs a different remote call needs its own ADR. Page renders that do not
  search still read SQLite only.
- **ADR-007** is another bounded exception to ADR-003 (the live file proxy).
  The project rule files list each exception by its ADR.
- **ADR-006** defines the collections and payload this ADR reads, and says
  search must show "not connected" rather than an error when a service is
  down. Here that is `build_search_service()` returning None when the
  services are unset or misconfigured (including an unparseable value), and
  `SearchError` when a call fails or no requested collection has been
  indexed; the caller turns either into "not connected".

## Decision

### Shape

`SearchRequest(query, include_confidential=False, entity_ids=None,
collections=("family-docs", "tax-law"), top_k=8)` in, `SearchResponse(results,
embedding_model)` out. Each `SearchResult` has `text`, `score`, `collection`
and a citation: `DocumentCitation` (document, chunk, title, entity, date,
page start and end, section) or `TaxLawCitation` (subtopic `id`, `title`,
`topic`). `as_dict()` gives the same as plain JSON-ready data, with the
tax-law citation keyed `id`. Requests outside the shape (blank query, more
than 4000 characters, `top_k` outside 1 to 8, an empty `entity_ids`, an
unknown collection) raise `ValueError`.

`include_confidential` comes from the signed-in user's role
(`app.routes._context.include_confidential`), never from user input. It must
be a real `bool`: any other type raises `ValueError`, and the filter and the
second-line check lift confidentiality only for exactly `True`, so a truthy
string or number fails closed.

### Filters

- `family-docs`, viewer: `must: is_confidential == false`. A missing field,
  null, string or number does not match.
- `family-docs`, `entity_ids` given: `must: entity_id in entity_ids`.
- `tax-law`: no filter. It has no entities and nothing confidential.

As a second line, every `family-docs` point returned to a viewer is checked
again; one that is not exactly `false` is dropped and an error is logged.
That check never replaces the filter: tests prove a viewer still gets `k`
results when more than `k` confidential points score higher.

### Ranking, timing and failures

Each collection returns up to `top_k`; results are merged by cosine score and
cut to `top_k`, with a share kept for each collection (see "Amendment
2026-12-25: each collection keeps a share of the results"). A collection that does not exist yet is skipped with a
warning and listed in `SearchResponse.missing_collections`, so "nothing
relevant" can be told apart from "not indexed yet". If every requested
collection is missing, search raises `SearchError` instead of returning an
empty answer.

The query embedding and each Qdrant call use a 10-second request timeout, and
the query embedding makes one attempt only: the indexer's retry and backoff
(up to 30 seconds per `Retry-After`) would defeat a timeout meant to report a
down service quickly. The timeout is per call, not a deadline for the whole
search. The worst case is one embedding call plus, for each of the two
collections, an existence check and a query: five calls, so about 50 seconds if
every one stalls to its timeout (`httpx` applies the timeout to each phase of a
request, so it is a loose bound). The usual case is far shorter, and a
fast-failing dependency is reported at once. The latency budget is 2 seconds:
a slower search still returns and logs `search_over_budget`; it is a signal,
not a limit. Embedding or Qdrant failures (including a Qdrant rate-limit
response) raise `SearchError`, whose message names the failure type only. Logs carry counts, collections, the
admin flag and elapsed time, never the query or result text.

`search` is blocking; `search_async` runs it in a worker thread for async
route code. `build_search_service()` returns None when the embedding service
or Qdrant is unset or misconfigured, and the caller shows "not connected".

## Consequences

- A viewer's results can never contain confidential text unless both the
  Qdrant filter and the second check fail.
- No reranker: ranking quality depends on the embedding model alone. Hybrid
  dense and sparse search can be added later because every collection already
  has a `sparse` slot.
- Fakes prove the rules. They do not prove latency against the real
  embedding service and Qdrant.
- A stalled dependency can hold a chat request for tens of seconds in the
  worst case (see above). A single overall deadline is a possible follow-up
  if the live measurement shows stalls.

Open assumption: #ASSUME a warm query embedding plus two Qdrant queries
finish well under 2 seconds on the deployed services. #VERIFY run a search
from the portal container against the live services, including while a bulk
indexing run is embedding, and read `elapsed_ms` from the `search_finished`
log.

## Amendment 2026-12-25: the Documents page searches inside documents

> **Status**: Accepted
> **Amends**: the original text above, which is left intact for the record.

### What changed

The release scope says a document can be found by what it says, but search had
one caller, the question panel, so the only way was to ask a model, which may
be switched off for that person or be down. `GET /documents/inside` is now a
second request-time caller of `SearchService`, and the second page route that
reaches the embedding service and Qdrant. "There is no HTTP route" above still
holds for an API: this route returns a portal page, not search data.

### Decision

- A plain GET form on the Documents page, shown only when document search is
  connected. It works without JavaScript and runs only when it is sent, never
  while someone types, because embedding a query is CPU work on a shared
  service. Enter in the box stays a name search.
- Only `family-docs` is searched, with `include_confidential` from the signed-in
  role. `tax-law` is not a family document.
- The portal's cache has the last word, as in the question panel: a hit is
  shown only when `cache.get_document` returns that document to this role, and
  its name, date and owner come from the cache. This also applies to Admins, so
  a deleted document that the index still holds is not listed. The index
  supplies the page number and a short excerpt, escaped by the template.
- The excerpt replaces numbers shaped like a social security, taxpayer,
  employer or account number (including any run of eight or more digits) with
  "[number hidden]", because a list of results is read at a glance. The
  document itself is unchanged. A number grouped some other way is still shown.
- One entry per document, from its best passage, at most eight passages
  searched. There is no score threshold, so the page says these are the closest
  documents and may not use the same words.
- Each person has their own limit, ten searches a minute and a hundred an hour,
  and one search at a time. It is a separate instance of the question limiter
  (`app.chat.limits`), so searches and questions never use up each other's
  quota. A refused search gets 429 with `Retry-After`. Asking again for the
  search already running, as a second press of the button does, waits for that
  search and counts once.
- A search that takes longer than 15 seconds is answered with a sentence. The
  worker thread cannot be stopped, so it runs on until its own request
  timeouts, and the person's one turn is held until then.
- A failed search is one plain sentence on the page, not an error page. Logs
  carry counts and timings only, never the query, a name or passage text. The
  query is in the page address, like the name search, so the request log and
  any proxy log must not keep query strings.

### Consequences

- Finding by content no longer depends on the model being up or enabled.
- A stalled embedding service or Qdrant now affects one page button as well as
  the question panel. Name search and the folders still read only SQLite.
- The limits and the deadline are fixed values in `app/document_search.py`,
  not settings. #VERIFY them against the live services during the test
  session.

## Amendment 2026-12-25: each collection keeps a share of the results

Merging by score alone let one collection take every place. A question about
the family's own document on a tax topic could return eight tax-law subtopics
and no family passage, and the answer would then read as if the family's
document said nothing.

The ranking rule is now:

1. Each searched collection keeps its best `top_k // n` results, where `n` is
   the number of collections searched (4 of 8 when both are).
2. The remaining places go to the highest scores left, from either side.
3. The results are returned best first, as before.

A share a collection cannot fill goes to the others, so no place is left
empty. With `top_k` below the number of collections there is no share and the
ranking is by score alone. The request and response shape, `top_k` and the
in-query confidentiality filter are unchanged; a Viewer's share is filled only
by points the filter admits.

This costs some score order: a weaker passage can displace a stronger one from
the other collection. The share was checked against the test fakes only, so
one assumption is open: #ASSUME an even split suits the deployed embedding
model. #VERIFY by reading the sources of a few real questions against the live
services and adjusting the share if either side is crowded with irrelevant
passages.
