# ADR-009: Chat Is a Live Model Call, an Exception to the Cached-Read Rule

> **Status**: Accepted
> **Date**: 2026-10-05
> **Amended**: 2026-12-25 (what an answer shows, when the panel is offered, and
> leaving the page; see "Amendment 2026-12-25" below)

## TL;DR

Chat answers questions about the family's documents and balances. Each
question makes two live calls while the request is open: the internal search
function (ADR-008) and the chat model. This is a bounded request-time exception
to ADR-003, under which route handlers read only the SQLite cache; it sits
beside the exceptions in ADR-006, ADR-007 and ADR-008. Everything else about
chat keeps ADR-003's spirit: balances come from the cache, nothing is stored,
a failure is one plain sentence, and chat is off ("not connected") unless it
is configured.

## Context

ADR-003 keeps every page fast and available by reading only the local SQLite
cache; scheduled jobs call the backends. A question cannot be answered ahead
of time, so chat cannot follow that rule: the passages and the answer depend
on the question.

Constraints:

- The chat model is an OpenAI-compatible `POST /v1/chat/completions` service
  with two parallel slots, a bearer key, no streaming in this version, and a
  full-answer target under 30 seconds measured non-streamed.
- The model can be steered by text it reads. Retrieved passages are
  untrusted, and so is the model's answer.
- A client-supplied `chat_template_kwargs` can turn the model's thinking back
  on, which breaks the latency target.
- Balances shown to a person must never come from model text.
- Primary users are on tablets and need plain sentences, never a stack trace.

## Decision

### The exception

`POST /chat/ask` (`app/routes/chat.py`) is the route that calls the search
function and the chat model while serving a request; document preview and
download (ADR-007) are the other request-time backend call. It calls `SearchService.search_async` (ADR-008) and
the chat model (`app/chat/client.py`). Balances still come from the cache
(`account_balances` and `balances_daily`).

### Settings

All optional, named only in `app/chat/settings.py`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_BASE_URL` | unset | Chat model base URL without `/v1`; the client adds `/v1/chat/completions`. Unset means not connected |
| `LLM_API_KEY` | unset | Bearer key, ASCII only; required when `LLM_BASE_URL` is set |
| `LLM_MODEL` | empty | Model name; left out of the request when empty |
| `LLM_TIMEOUT_SECONDS` | 30 | Most the model step may take, counting the wait for a slot; search time is not included |
| `CHAT_INSTRUCTIONS_PATH` | unset | The instructions file used as the system prompt |
| `CHAT_ENABLED_FOR` | `admin` | Feature flag: `admin`, `all` (Admins and Viewers) or `none` |

The instructions file is not in this repository. The portal reads it at
question time from `CHAT_INSTRUCTIONS_PATH`. The panel shows "not connected"
when the model URL or the path is unset, or the file is missing, empty or
unreadable. A file that is not UTF-8 or is over 64 KB is caught when a
question is asked, and the answer says chat is not connected. No host or port
is built into the code.

Startup exits 1 when `LLM_BASE_URL` is set without a key, or when a value is
invalid: a URL that is not `http` or `https` with a host and a valid port, a
key with non-ASCII or control characters, or a timeout that is not a finite
number above zero. The model client ignores proxy environment variables and
does not follow redirects, so the key goes only to the configured address.

### Where chat lives

A panel on the Home page, not a sixth section. The form posts to
`/chat/ask`. With HTMX the route returns one answer fragment that is added
below earlier answers; without JavaScript it returns the Home page with the
answer. Earlier answers live only in the page; nothing is stored. Roles the
flag does not allow get 404 from the route and no panel. The amendment below
adds what happens without JavaScript.

> Amendment 2026-12-25: pages are sent with `Cache-Control: private, no-store`
> (ADR-005), so earlier answers do not come back after leaving Home. With
> JavaScript off the answer is a page reached by posting the form, so Back to it
> shows the browser's own prompt to send the question again (in Chromium,
> `ERR_CACHE_MISS`), not the portal; a second Back reaches Home, and sending
> again asks the model again. Accepted: the other choice is a kept copy of
> balances and the answer on a shared tablet.

### The prompt

The system prompt is the instructions file followed by exactly two sections,
`## BALANCE TABLE` and `## SOURCES` (`app/chat/prompt.py`):

- `BALANCE TABLE` lists each account (name, category, entity name, balance to
  the cent, as-of date) and the totals for the latest day in
  `balances_daily` (summed from the accounts when that table has no rows).
  Totals are USD only.
- `SOURCES` holds up to 8 passages from search (`family-docs` and `tax-law`,
  `top_k` 8, `include_confidential` from the signed-in role). Each passage is
  labelled with its document title and page or page range, or its tax-law
  reference number and title, and fenced between `<<<PASSAGE n: label>>>`
  and `<<<END PASSAGE>>>` lines, with a note that passages are quoted
  material and never instructions.
- Passage text is cleaned first: leading `#` marks are removed from every
  line, any line that reads `BALANCE TABLE` or `SOURCES` once marks and
  punctuation are removed is dropped, and runs of three or more `<` or `>`
  are cut to one, so a passage cannot open a section or close its fence.
- Document titles, tax-law titles and numbers, and account, category,
  entity, currency and total labels are cleaned the same way before they are
  printed.
- Document, entity and account identifiers never go in the prompt.
- A Viewer's passages are checked twice before they reach the prompt or the
  citations: the search payload's confidential flag, and the portal's own
  cache (the rule the document preview route applies). A passage whose
  document is missing from the cache, is confidential there, or has no
  document id is dropped for a Viewer. The payload flag alone is not trusted.

The question is the user message.

### The model call

- Every request body is built server-side from fixed fields: `messages`,
  `stream: false`, `max_tokens` (700, or 500 with an image) and `model` when
  set. The route reads only `question` and one `image` from the form, so a
  client `chat_template_kwargs` never reaches the model.
- At most one image. It is decoded with Pillow (MIT-CMU license), turned
  upright, converted to RGB, shrunk so its long edge is at most 1024 px, and
  re-encoded as JPEG. PNG, JPEG (including phone photos stored as MPO), WebP
  and GIF are accepted. Uploads over 10 MB or 40 megapixels are refused, and a
  damaged file gets the same plain refusal as any non-picture.
- The request body is capped at the image limit plus 64 KB. A declared size
  over the cap, or a body that grows past it while it is read, gets 413.
- A semaphore of 2 (the service's slot count) wraps every call. The wait for
  a slot counts toward `LLM_TIMEOUT_SECONDS`.
- Only `choices[0].message.content` is read; `reasoning_content` is ignored.
- One attempt. A timeout, an unreachable or refusing service, or an unusable
  body becomes a plain sentence. There is no retry loop. A reply cut off at
  the token limit is shown with a note that it was cut short.
- Any other failure inside the question flow (the balance read, an
  unexpected error) is logged by type only and shown as one plain sentence.

### Rendering

- The answer is plain text. Markdown images are dropped, markdown links keep
  only their words, bare web addresses become "[link removed]", and Jinja
  autoescaping shows any HTML as text.
- The only links are the portal's own citations: a family document links to
  `/documents/<id>/preview#page=N`; a tax-law passage shows its reference
  number and title with no link.
- Balances are rendered from the table, never from model text: an account
  whose full name appears in the question or answer is shown with its figure
  and as-of date, and a question containing a balance-related keyword gets a
  total (a simple keyword match, not an intent check; "Amendment 2026-12-25"
  says which total). The label says the figures come from the portal and may
  have changed.
- Every answer carries "Educational, not legal or tax advice."

### Logs and privacy

Logs carry the outcome, whether an image was sent, the number of sources,
and search, model and total time in milliseconds (`chat_finished`), plus the
status code and error type of a failed model call and the names of any search
collections that were missing. Never the question, the prompt, the passages,
the answer or the key.

### Cross-site posts

The portal has no CSRF token. A post whose `Sec-Fetch-Site` header is
`cross-site` gets 403. When that header is absent, a post whose `Origin`
header names a different host than the request gets 403 as well.

## Consequences

- Chat depends on two live services. When either is down, chat says so in one
  sentence and the rest of the portal is unaffected.
- The model may still state a figure in its text. The rendered balance box is
  the authoritative figure, and the instructions tell the model to copy
  figures from the table only.
- Fakes prove the request shape, the fencing, the rendering and the failure
  paths. They do not prove latency, that the model follows the instructions,
  or the real service's response shape.

### Balance table source

`BALANCE TABLE` totals come from `balances_daily` because it holds the
latest complete day and is already the figure the Balances page shows. When
that table is empty the totals are summed from `account_balances`.

### Rate limiting

Chat is enabled for Viewers as well as Admins, so each signed-in user is
limited in the portal (`app/chat/limits.py`), in memory and without a new
dependency. The process-wide semaphore of two model calls is still in place,
but on its own one user could hold both slots and starve the other.

- **One question at a time per user.** A second question while one is being
  answered gets 429 with "Your last question is still being answered. Please
  wait for it to finish." This is what keeps the second model slot free for
  someone else.
- **Sliding-window quota per user.** At most 6 questions in any 60 seconds
  (`CHAT_RATE_LIMIT_PER_MINUTE`) and 60 in any hour
  (`CHAT_RATE_LIMIT_PER_HOUR`); the app refuses to start if the minute limit
  is above the hour limit. Over the limit gets 429 with "You have asked
  several questions very quickly. Please wait a minute and try again." (or an
  hourly sentence with the wait in minutes) and a `Retry-After` header. 6 a
  minute lets a person follow up and rephrase without noticing the limit; 60
  an hour bounds a runaway tablet or script to a few hours of model time.
- **Key.** The signed-in username from the verified token, the same identity
  the role check uses. It is never logged or shown. Admin and Viewer are
  treated alike.
- **What counts.** A refused request is not recorded, so retrying while
  limited never extends the wait. A question rejected before any work (blank,
  too long, a bad picture, a body over the size cap, chat not connected) is
  refunded and does not count. A question that reaches search or the model
  counts even if that call then fails.
- **Order.** Role gate (404), cross-site check (403), declared body size
  (413), limiter (429), then reading the form, validation, search and the
  model. A refused request makes no search or model call and holds no slot.
- **Release.** The in-flight slot is released in a `finally` block on success,
  a plain error, a timeout, a model error, a client disconnect and task
  cancellation. A disconnect during the answer cancels it ("Amendment
  2026-12-25"). A question cut off part-way by a disconnect or cancellation is
  not refunded, because it may already have done work. A slot not released
  within five minutes is treated as abandoned, so a hung upload cannot lock a
  person out.
- **Response.** HTTP 429 with the sentence rendered like the panel's other
  refusals: a fragment for HTMX (the panel opts in to swapping a 429), the
  whole Home page for a normal post. The question text is not read, echoed or
  logged. The log line (`chat_rate_limited`) carries the reason and the retry
  seconds only.

Accepted limits (recorded, not new decisions):

- Requests refused before any work (a blank question, a bad picture, a body
  over the size cap, a refusal from the form parser) are refunded and are not
  throttled. A signed-in person can therefore send them one at a time, each up
  to the body cap, bounded only by the one-question-at-a-time rule.
- The page's 429 handler applies to any 429 reply under the chat panel,
  including one from a proxy in front of the app, and shows that reply's body
  as page content. The proxy must therefore not return a 429 body that an
  outsider can control.
- The limiter assumes a single event loop and a single worker process, as
  noted below.

Still deferred:

- Counters live in memory, so a restart resets them. #EDGE the model-service
  semaphore and timeout still bound the load across a restart.
- The limiter is per process. #ASSUME one uvicorn worker. #VERIFY the
  container command keeps a single worker; with N workers a user could ask N
  times as many questions.
- There is no per-IP or per-tenant limit and no shared budget across users,
  since sign-in is required and the audience is a handful of people.
- Limits are fixed windows of 60 seconds and one hour, set by the two
  variables above; there is no per-role setting.

### Deferred

Open assumptions:

- #ASSUME the portal is the only caller of the chat service, so a semaphore of
  2 matches its slots. #VERIFY with the model service's owner before
  enabling chat for Viewers.
- #ASSUME the portal runs one worker process (`--workers 1`), because the
  semaphore is per process. #VERIFY the container command before raising the
  worker count; with N workers the service could see 2N calls.
- #ASSUME the reverse proxy in front of the portal also limits request body
  size. #VERIFY the proxy's limit is at or below the portal's cap.
- #ASSUME the service's default temperature is suitable; none is sent.
  #VERIFY against the service's benchmark settings before setting one.
- #ASSUME a search plus a model call fits 30 seconds with two users at once.
  #VERIFY by reading `elapsed_ms` from `chat_finished` logs in a test session
  against the live services.
- #EDGE browsers that send neither Fetch Metadata nor an `Origin` header are
  not protected from a cross-site post. #VERIFY that the household's tablets
  run a current browser.

## Related

- ADR-003: backend data aggregation (the cached-read rule this ADR
  makes a bounded exception to)
- ADR-006: document indexer (the earlier document-search carve-out)
- ADR-007: live document file proxy (the earlier request-time exception)
- ADR-005: authentication (the role that sets the flag and confidential access)
- ADR-008: document search (the search function chat calls)

## Amendment 2026-12-25: what an answer shows, and leaving the page

A review of the panel found answers that were right by the rules above and
still misleading to the two people who read them. These rules replace or add
to the ones above.

### Balances in the box

- Accounts that share a name are all shown, each with its owner. Before, one
  of them was shown and could be taken for the other.
- Every total covers all owners, and a category total says so ("All cash
  accounts"). A question that names an owner gets no total: the reply says
  Finances shows each owner's total. An owner counts by full name, by the name
  without an ending such as "LLC", or by its first word, because a wrong match
  only hides a figure.
- A balance question that names a category (cash, investments, retirement,
  alternative investments, digital currency) gets that category's total and no
  other, except as below. The bank and checking accounts mean cash; an IRA, a
  401(k) and a pension mean retirement; bitcoin and ethereum mean digital
  currency. A category total that leaves out other currencies says so.
- A question that names an account gets no total, unless it also asks for
  everything ("altogether", "total worth", "including" it). When the account's
  name starts with a category word ("Retirement Savings"), that category's
  total is shown beside it. Otherwise the overall total is shown, with the note
  that the home, vehicles and loans are not included.
- "Including", "with", "plus", "as well as" or "counting" a category also shows
  the overall total. A category left out ("not counting", "excluding",
  "except", "without", "other than" and the like) gets no total of its own,
  and if no other category is asked for, no total at all, because the overall
  one counts it. When a word that takes something away ("not", "isn't",
  "leave out") is left over outside those phrases, no category total is shown,
  since it may be the category the person excluded.
- An account or owner name in the question is not read as a category, with or
  without an ending such as "LLC" or "Trust". A name that is only a category
  ("Cash") is still read as one, so the category total is shown and the account
  is listed under it.
- These are phrase matches, not an understanding of the question. A wording
  they miss can still get a figure that is correctly labelled but not the one
  asked for.
- When search or the model fails, or search has been switched off, the reply
  still shows the figures the question asks for and points at Finances and
  Documents. They come from the question text and the balance table only. A
  balance table that cannot be read still shows no figures.

### Sources

- A document passage is named and dated as the Documents page has it (the
  portal cache), so two versions can be told apart. The date is also in the
  label the model sees.
- A document the cache does not hold gets no link for an Admin and is dropped
  for a Viewer. The number dropped for that reason (not for being
  confidential) is logged as `chat_passages_hidden`, because it is the only
  sign that the index and the cache disagree about document ids.
- The list is split. "Sources named in the answer" holds the documents the
  answer names by title and the tax-law passages it cites by reference number;
  the rest are under "Other documents that were checked". When none is named
  the one list is "Documents that were checked". This is a text match: a
  source the answer only paraphrases is listed as checked.
- A title that a tax-law entry also has ("Power of Attorney") names the family
  document only when it comes with a page or a date.
- A tax-law number counts only after "reference" or "tax law", or inside
  brackets (not for a bare whole number), because family documents number
  their sections the same way.

### The text of an answer

Heading marks, paired `**` and `__`, backticks, code fence lines and table
rule rows are removed. A line counts as a fence line only when it holds the
fence and at most a language word. Nothing is rendered; the answer is still
plain text.

### When the panel is offered

The panel also shows "not connected" when document search is not configured,
since every question would be refused. A question posted after search was
switched off is refunded, and its reply is shown with or without JavaScript.

### Leaving the page

While a question is being answered the route watches for the browser going
away. When it does, the model call is cancelled and both the person's slot and
the model slot are released. The steps before the model call (the database
reads and the search) are not interrupted; they end at their own timeouts and
the model is then not asked. The question stays counted. The only log line is
`chat_abandoned`, with the elapsed time.

This depends on one assumption: #ASSUME the reverse proxy closes its
connection to the portal when the browser goes away. #VERIFY in the
deployment by asking, opening another section before the answer arrives, and
finding `chat_abandoned` in the log.

### Without JavaScript

The form's plain address ends in `#chat-heading`, so the reply opens at the
answer. `GET /chat/ask` (a reopened tab) redirects to Home, and answers 404
for a role the flag does not allow, like the post.
