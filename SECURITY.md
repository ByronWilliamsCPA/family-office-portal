# Security Policy

## Scope

This repository contains the Family Office Estate Portal, a private read-only
web application that aggregates financial, entity and document data from
internal backend services. It handles non-public financial information and operates behind
Authentik forward-auth access controls.

## Supported Versions

Only the current `main` branch is actively supported.

| Version | Supported |
| --- | --- |
| `main` | Yes |
| All others | No |

## Reporting a Vulnerability

Do not open a public GitHub issue for security vulnerabilities.

**Use GitHub Private Vulnerability Reporting (PVR):**
[https://github.com/ByronWilliamsCPA/family-office-portal/security/advisories/new](https://github.com/ByronWilliamsCPA/family-office-portal/security/advisories/new)

Include in your report:

- A description of the vulnerability
- Steps to reproduce or a proof-of-concept
- The potential impact (confidentiality, integrity, availability)
- Any suggested mitigations

You will receive an acknowledgment within 72 hours and a resolution update
within 14 days.

### Acknowledgement Policy

Reporters who follow this private disclosure process will be credited in the
published security advisory unless they explicitly request anonymity. We do
not currently operate a paid bug bounty program.

## Security Surface

This section names the attack vectors specific to this portal and what the code
does about each one, as of 2026-12-25. It describes controls only. The
deployment (reverse proxy, identity provider, networks) belongs to a separate
infrastructure repository; what the portal relies on it for is marked
`#ASSUME`.

### Sign-in and roles

- **Forged or foreign identity token.** Authentik forward auth authenticates
  users and forwards a signed `X-authentik-jwt` header (ADR-005).
  `app/middleware/authentik.py` takes identity only from that header, verifies
  an HS256 signature (the only accepted algorithm), and requires `exp`, `iss`
  and `aud`, so an expired token, a token for another application, an unsigned
  token or one signed with another key gets 403. The plain identity headers are
  never read. The refusal is the same page for every reason. `#CRITICAL`: the
  middleware must stay the only source of identity. `#VERIFY`:
  `tests/unit/test_middleware.py` covers these cases and must stay at or above
  95% coverage.
- **Reaching the portal around the proxy.** A request that skips the proxy
  still needs a valid token. `#ASSUME`: the deployment publishes no port for
  the portal and lets only the reverse proxy reach it (ADR-005). `#VERIFY`: on
  the running system.
- **Forged balance delivery.** `POST /api/v1/balances` is the one route that
  checks a shared key instead of a sign-in (see "Secret Management"). The key
  is compared in constant time before the body is read, the body is size and
  row limited, and errors never echo a submitted value. The deployment is
  expected to put it behind a separate internal route that requires a client
  certificate (ADR-005, amendment 2026-11-04).

### What a signed-in person can see

- **A Viewer reaching a confidential document.** Only an explicit "not
  confidential" from the source makes a document visible to Viewers. Lists,
  name search, the search inside documents and the question panel all check the
  portal's cache; search also filters inside the vector store query. Preview
  and download check the cache first and make no upstream request for a
  document the person may not see (ADR-007, ADR-008, ADR-009).
- **A hostile or malformed file.** Files are streamed per request with size and
  time limits. Only PDF and common picture types are shown in the browser;
  everything else downloads, with `nosniff`.
- **The next person at a shared tablet.** Pages are `Cache-Control: private,
  no-store`, and HTMX keeps no page history. `#ASSUME`: the tablet's browser
  honours `no-store` when Back is pressed, so no figure or name shows after
  sign-out. `#VERIFY`: on the tablet, sign out and press Back (not done yet).
  Downloaded files are not covered (see "Known Limitations").

### Input, output and other services

- **Cross-site requests.** The portal sets no cookie of its own, but the
  browser sends the sign-in cookie with any request. The two routes a
  signed-in person can act with (asking a question and triggering a refresh)
  refuse a cross-site post. All other routes people use only read.
- **Script injection.** Templates escape every value. The Content-Security-Policy
  allows only the portal's own script files, forbids framing and plugins, and
  limits where forms may post. Model output is shown as plain text.
- **SQL injection.** There is no ORM; SQL is written by hand and values are
  always bound parameters.
- **Untrusted identifiers.** Document and entity ids from the address are used
  only as lookup keys. `tests/fuzz/test_route_input_fuzz.py` fuzzes them.
- **Server-side request forgery.** The addresses of backend, search and model
  services come only from configuration, checked at start-up or before use. No
  request supplies an address that the portal then fetches.
- **Hostile or broken backend answers.** Refreshes limit response size, time
  and page count, keep the old cache when an answer is partial, and store only
  the fields they need.
- **Prompt injection through document text (question panel).** Retrieved text
  is treated as untrusted: it is cleaned and fenced in the prompt, the request
  to the model is built from fixed fields, and the balance box shown with an answer
  is filled from the portal's own tables, never from model text. Questions and
  answers are not stored (ADR-009).
- **Overloading the model or search.** Each person has limits per minute and
  per hour and one request at a time. A question may carry one picture, which
  is size limited and re-encoded without its metadata.

### Privacy of logs and data

- Logs never carry balances, account names, document text, search or question
  text, tokens or keys. Personal names and email addresses are left out too,
  with one exception: when a signed-in person who is not an Admin is refused an
  admin page, their sign-in username is written at INFO level, and an Authentik
  username can be a name or an email address.
- Query strings are cut from the portal's request log, because searches are in
  the address.
- The database and its backup copies hold balances, account and entity names
  and document titles, not document contents. The search index holds document
  text, so access to it is access to the documents (ADR-006).
- **Dependency vulnerabilities.** Any dependency can introduce a known CVE; see
  "Dependency Scanning" below.

## Security Architecture

Authentik forward auth behind a reverse proxy handles sign-in and sessions and
forwards a signed `X-authentik-jwt` header (ADR-005). The in-app
`AuthentikAuthMiddleware` validates that token on every request except
`/health`, `/static/` and `POST /api/v1/balances` (exact method and path; the
balance intake route checks its own key instead). It maps the `groups` claim
to `Viewer` or `Admin`, requires `Admin` for `/admin/*`, and returns 403 on any
failure (fail closed). Viewers cannot see documents marked confidential. No
password-based auth, OAuth flows, or session cookies are implemented in the
portal, and none are planned.

The application never writes to or directly contacts upstream commercial
systems. The web process stores data only in its own SQLite database (and in
the copy it makes of it before a schema upgrade): scheduled refresh jobs store
backend data there, and the balance intake stores delivered account balances.
Pages read that database. Commands run from the same image write elsewhere:
the indexer and tax-law commands put document and knowledge-base text, with its
vectors, into the search index (Qdrant), and the backup command writes copies
of the database. The exceptions that call another service while a person waits
are document preview and download (ADR-007), search inside documents (ADR-008)
and the question panel (ADR-009).

## Known Limitations

- The portal sends no `Strict-Transport-Security` header; TLS and HSTS are the
  reverse proxy's job.
- The Content-Security-Policy allows `eval`, which HTMX needs, so escaping
  remains the main defence against injected markup.
- Text planted in a document can still make the model's wording wrong. The
  panel says its answers are educational, not advice, and shows balance figures
  separately from the model's words.
- Hiding identifying numbers in search excerpts works by their shape and is not
  a guarantee.
- A change to a document's confidential flag at the source takes effect at the
  next successful documents refresh. While refreshes fail, the old flag stays in
  force, so a newly confidential document stays visible to Viewers.
- A downloaded document is saved on the tablet and stays there after sign-out;
  the portal cannot remove it.
- Request limits are held in memory, so a restart resets them.
- The portal does not encrypt its database or backups; disk encryption is the
  host's job.
- The `pp-security-master` backend is alpha-status; its API contract is
  unstable. Stale data from it is shown with a timestamp rather than as an
  error.

## Dependency Scanning

Dependencies are scanned with `uv run pip-audit` before each release.
Known unfixed CVEs are documented in `docs/known-vulnerabilities.md` and
reviewed quarterly. No vulnerability older than 60 days may be left without
reassessment.

## Secret Management and Rotation

This repository holds no application secrets in source control. CI tokens
such as `CODECOV_TOKEN` and `SONAR_TOKEN` are stored exclusively in GitHub
Actions repository secrets. The keys the portal uses to call other services
(`BACKEND_*_API_KEY`, `LLM_API_KEY`, `EMBED_API_KEY`, `QDRANT_API_KEY`) are
injected into its environment by the deployment, never committed and never
logged. Two credentials let a caller into the portal. The first is
`AUTHENTIK_JWT_SECRET`, the client secret of the portal's Authentik proxy
provider. It is injected into the portal's environment by the deployment
stack (homelab-infra), never committed, and it both signs and verifies the
`X-authentik-jwt` header, so anyone who holds it can mint a token the portal
accepts. Startup refuses a missing value, the stack's placeholder, a value
shorter than 32 characters, or one with leading or trailing whitespace, and
the error never echoes the value. `#CRITICAL`: the proxy provider must stay
single-application and its secret must never be shared with another
application or provider (ADR-005 amendment 2026-09-29). `#VERIFY`: in
Authentik, confirm no other application is bound to the portal's provider.
The `AUTHENTIK_ISSUER` and `AUTHENTIK_AUDIENCE` values are not secret.

The second is `BALANCE_INTAKE_API_KEY`, the shared key a collector sends in
the `X-API-Key` header to `POST /api/v1/balances`, the one route exempt from
the sign-in token check. It is optional: unset or blank disables the route,
which then answers 404. It is injected by the deployment stack, never
committed, and held only by the portal and the collector. Startup refuses a
key shorter than 32 characters, one that is not printable ASCII, or one equal
to `AUTHENTIK_JWT_SECRET`, and the error names the variable, never the value.
The route compares the key in constant time before it reads the body, answers
401 to a missing or wrong key, and never logs the key, submitted values,
account identifiers or balances. `#CRITICAL`: it is the only check the portal
itself makes on this route, and the portal does not terminate TLS. `#VERIFY`:
on the running system, confirm that no public route forwards
`/api/v1/balances` and that only the reverse proxy can reach the portal
(ADR-005, amendment 2026-11-04).

Rotation cadence:

- CI/CD tokens (Codecov, SonarCloud) and backend, model and search keys: reviewed
  and rotated quarterly, aligned with the same quarterly cadence used for
  unfixed-CVE reassessment above.
- Authentik proxy provider client secret (`AUTHENTIK_JWT_SECRET`): rotated
  in Authentik by homelab-infra, or immediately upon suspected compromise.
  There is no key-set pickup and no hot reload: the portal verifies with the
  value it read at startup, so rotation is two-phase. First the secret is
  changed in Authentik, which signs with the new value at once; then the
  portal is restarted with the new secret in its environment. Between those
  two steps every request gets 403 (fail closed), so do both in one
  maintenance window. Recreating the provider also issues a new client ID,
  so `AUTHENTIK_AUDIENCE` must be updated at the same time.
- Balance intake key (`BALANCE_INTAKE_API_KEY`): rotated quarterly, or
  immediately upon suspected compromise. The portal accepts one key at a
  time, so rotation is two-phase: set the new key in the portal's environment
  and restart it, then give the collector the same key. Between those two
  steps the collector's deliveries get 401 and change nothing, and the
  previously stored balances stay in place. Do both
  steps in one maintenance window, then confirm one delivery succeeds.
- Any secret is rotated immediately, outside the regular cadence, if exposure
  is suspected (e.g., accidental commit, leaked CI log, compromised
  contributor account).
