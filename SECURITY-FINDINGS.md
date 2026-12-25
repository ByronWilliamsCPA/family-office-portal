# Security Findings: OWASP Top 10 (2021) Review

> **Scope**: Pre-Phase-1 (Phase 0 Foundation) audit of the family-office-portal
> repository: configuration, GitHub Actions workflows, project docs, and the
> single application package init.
> **Reviewer**: Automated OWASP Top 10 (2021) review
> **Date**: 2026-05-15
> **Branch**: `claude/owasp-security-hardening-TAfUX`
> **Updated**: 2026-10-02, `dependency-review` removed from CI (see the F-03
> status note). 2026-09-29, F-06 resolved by the Authentik forward-auth middleware
> (ADR-005 supersedes ADR-002). The original findings text is kept as the audit
> record; status notes mark what changed.

## Executive Summary

The repository is in Phase 0 (Foundation). No route handlers, middleware,
database queries, HTTP clients, or template rendering code exist yet --
`app/` contains only an `__init__.py` docstring module. As a result, the
runtime application surface has nothing to attack today: there are no
endpoints to bypass authorization on, no query construction to inject into,
no session cookies to misconfigure, and no shell calls to sanitize.

The substantive review surface in Phase 0 is the **supply-chain / CI** layer
and the **configuration that governs Phase 1 code**. Both are in unusually
good shape:

- All GitHub Actions `uses:` references are pinned to 40-character commit
  SHAs (verified across all ten workflows).
- `step-security/harden-runner` (with `egress-policy: audit`) gates the
  large workflows (`ci.yml`, `coverage.yml`, `docs.yml`, `security-analysis.yml`,
  `sonarcloud.yml`).
- A multi-tool security scan (Bandit, pip-audit, OSV-Scanner,
  OWASP Dependency-Check, dependency-review, OpenSSF Scorecard, SonarCloud,
  REUSE) already runs on every PR or on a schedule. (Status 2026-10-02:
  dependency-review was removed from CI; see the F-03 status note.)
- A pre-commit pipeline runs Bandit, detect-secrets, and TruffleHog locally.

This PR closes three small but real gaps and surfaces three forward-looking
Phase-1 commitments that future code must honor.

## Findings

### F-01 Bandit B101 skip allows `assert` in production code | **Medium**

- **File**: `pyproject.toml:113-115` (before fix)
- **Category**: A04 Insecure Design / A05 Security Misconfiguration
- **Issue**: `[tool.bandit].skips = ["B101"]` disabled the
  assert-in-production check. The accompanying comment claimed that
  "production code blocks via ruff S101", but the `S` (flake8-bandit) rule
  family is not in `[tool.ruff.lint].select`. The result: a future
  `app/` module could ship `assert user_role == "admin"` as a security
  check, and that assertion would be silently stripped under
  `python -O`. Bandit already excludes `tests/` via `exclude_dirs`, so
  reverting the skip costs nothing in tests.
- **Fix applied**: Removed `B101` from `[tool.bandit].skips`. Updated the
  comment to document why the check stays on for `app/`.

### F-02 CI workflow granted unused `pull-requests: write` and `checks: write` | **Low**

- **File**: `.github/workflows/ci.yml:15-18` (before fix)
- **Category**: A05 Security Misconfiguration / GitHub Actions least privilege
- **Issue**: The workflow-level `permissions:` block granted
  `pull-requests: write` and `checks: write` to every job. No step in any
  of the four jobs (`setup-optimized`, `test`, `quality-checks`,
  `ci-gate`) actually posts PR comments or writes check runs -- the
  declared permissions exceeded what was used. Excess `GITHUB_TOKEN`
  scope is a standard supply-chain hardening target (per OpenSSF
  Scorecard).
- **Fix applied**: Tightened workflow-level permissions to
  `contents: read` only. If a future step needs to write to PRs or
  checks, it should grant the specific permission at the job level.

### F-03 `dependency-review.yml` ran without `step-security/harden-runner` | **Low**

- **File**: `.github/workflows/dependency-review.yml:22-24` (before fix)
- **Category**: A05 Security Misconfiguration / Supply chain
- **Issue**: Every other major workflow in `.github/workflows/` starts
  with a `step-security/harden-runner` step in `egress-policy: audit`
  mode. The dependency-review workflow alone omitted it, creating an
  inconsistent egress-monitoring posture: outbound calls from this job
  would not be recorded.
- **Fix applied**: Added the standard pinned `harden-runner` step (same
  SHA used elsewhere in the repo) before the checkout.
- **Status (2026-10-02)**: Moot. GitHub now bills Advanced Security, so
  `dependency-review.yml` and the `dependency-security` job were deleted
  from CI. The fix above no longer applies because the workflow no longer
  exists.

### F-04 Tech spec example backend URL uses `http://` | **Low (informational)**

- **File**: `docs/planning/tech-spec.md:222`
- **Category**: A02 Cryptographic Failures (transport)
- **Issue**: The environment-variable table shows
  `BACKEND_LLC_MANAGER_URL` with the example `http://llc-manager:8000`.
  This is documentation of an internal service URL on a private Docker
  network (service name `llc-manager`, not externally resolvable). The
  Security section of the same spec (line 254) states "internal backend
  service calls over HTTPS or trusted private network", which permits
  plaintext on a trusted segment. **No production code path is affected
  yet** -- no HTTP client exists. Treat as a `#VERIFY` item for Phase 1
  deployment: confirm the actual production deployment either uses
  HTTPS end-to-end or runs all four backends on a network segment that
  rejects external traffic.
- **Recommended fix**: At Phase 1, either change the example to
  `https://...` or add an inline note that plaintext is acceptable only
  on a confirmed-isolated subnet. No code change required now.

### F-05 No application security headers will be set by default | **Medium (forward-looking)**

- **File**: `SECURITY.md:59-60` (acknowledged); will land in Phase 1 `app/main.py`
- **Category**: A05 Security Misconfiguration
- **Issue**: The project's own `SECURITY.md` already notes: "Content
  Security Policy headers beyond FastAPI defaults are not yet
  implemented. Header hardening is planned before production
  deployment." FastAPI/Starlette do **not** set `Content-Security-Policy`,
  `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, or
  `Strict-Transport-Security` by default. Because the portal renders
  sensitive financial HTML, missing headers leave the app exposed to
  clickjacking, MIME-sniffing, and -- if Cloudflare ever stops adding
  HSTS at the edge -- downgrade attacks. (Status 2026-09-29: the edge is
  now Traefik with Authentik forward auth per ADR-005, so HSTS depends on
  the Traefik configuration in homelab-infra; this finding stays open.)
- **Recommended fix**: Phase 1 must add a Starlette middleware (or
  `starlette.middleware.trustedhost.TrustedHostMiddleware` plus a
  custom response-header middleware) that sets at minimum:
  `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'`
  (HTMX is vendored so no inline-script allowance is needed),
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: strict-origin-when-cross-origin`,
  `Strict-Transport-Security: max-age=31536000; includeSubDomains`. No
  code change is possible in Phase 0 -- there is no `app/main.py` yet --
  but this finding must be addressed in the Phase 1 acceptance criteria.
- **Status (2026-12-25)**: done in the portal except HSTS.
  `app/middleware/security_headers.py` sends `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`,
  `Cache-Control` and a Content-Security-Policy (`frame-ancestors`, `object-src`,
  `base-uri`, `script-src 'self' 'unsafe-eval'`, `form-action`). Document file
  responses set their own policy, which lets only the portal frame them. The
  recommended `default-src`, `img-src` and `style-src` are not set.
  `Strict-Transport-Security` belongs to Traefik in homelab-infra and is not
  verified here.

### F-06 CF JWT `aud` claim validation is unimplemented | **Critical (forward-looking)**

- **File**: To be created at `app/middleware/` in Phase 1
- **Category**: A01 Broken Access Control / A07 Identification and
  Authentication Failures
- **Issue**: `CLAUDE.md` and `docs/architecture/adr/adr-002-...md` both
  flag this as a `#CRITICAL` requirement: when the CF JWT middleware
  is written, it MUST validate the `aud` claim against
  `CF_ACCESS_APP_ID`. Without it, tokens issued to any other
  application in the same Cloudflare tenant would be accepted. There
  is currently no code to fix, so this is a forward-looking gate.
- **Recommended fix**: When implementing
  `app/middleware/cf_jwt.py` in Phase 1, the validation order must be:
  (1) header present; (2) signature verifies against keys fetched from
  `https://<CF_TEAM_DOMAIN>/cdn-cgi/access/certs` and cached with TTL;
  (3) `aud` claim equals `CF_ACCESS_APP_ID`; (4) `exp` / `nbf` checked;
  (5) `email` claim mapped to `Viewer` or `Admin`. A failure at any
  step must return 403 with no information disclosure. Unit-test
  coverage must be 95 percent per `CLAUDE.md`.
- **Status (2026-09-29)**: Resolved, with a changed identity provider.
  ADR-005 replaces Cloudflare Access with Authentik forward auth, and
  `app/middleware/authentik.py` implements the equivalent pipeline: (1)
  the signed `X-authentik-jwt` header is present (plain `X-authentik-*`
  headers are never read); (2) the header `alg` is HS256 and the
  signature verifies with the proxy provider's client secret in
  `AUTHENTIK_JWT_SECRET` (an Authentik proxy provider cannot keep a
  signing key, ADR-005 amendment 2026-09-29); (3) `aud` matches
  `AUTHENTIK_AUDIENCE` and `iss` matches `AUTHENTIK_ISSUER`; (4) `exp` is
  required and checked with 10 s leeway for clock skew, and `nbf` is honoured when
  present; (5) the `groups` claim maps to `Viewer` or `Admin`. Every
  failure returns a plain 403 and logs only a reason category. The
  `CF_TEAM_DOMAIN`, `CF_ACCESS_APP_ID`, `VIEWER_EMAILS` and
  `ADMIN_EMAILS` variables are removed. `tests/unit/test_middleware.py`
  covers the module at 100 percent, including foreign `aud`, wrong `iss`,
  expired, `alg: none`, a validly signed asymmetric token, a token
  signed with a different secret, and forged plain-header cases.

### F-07 Transitive urllib3 2.6.3 had two open CVEs | **High**

- **File**: `uv.lock` (transitive: `pip-audit -> cachecontrol -> requests -> urllib3`)
- **Category**: A06 Vulnerable and Outdated Components
- **Issue**: `pip-audit` on the Phase 0 PR surfaced `CVE-2026-44431` and
  `CVE-2026-44432` in `urllib3 2.6.3`, both fixed in `urllib3 2.7.0`.
  `urllib3` is a dev-only transitive dependency (pulled in by `pip-audit`
  via `cachecontrol -> requests`), so the runtime path is unaffected; the
  CI Multi-Tool Security Scan still failed the gate because pip-audit
  returns non-zero on any unignored vulnerability.
- **Fix applied**: `uv lock --upgrade-package urllib3` -> 2.7.0.
  Confirmed by re-running `uv run pip-audit --ignore-vuln PYSEC-2022-42969`:
  "No known vulnerabilities found, 1 ignored".

### F-08 Transitive idna 3.13 and starlette 1.0.0 had open CVEs | **High**

- **File**: `uv.lock` (transitive: `idna` via `requests` + `httpx`;
  `starlette` via `fastapi`)
- **Category**: A06 Vulnerable and Outdated Components
- **Issue**: After F-07 landed, the next CI run surfaced two further
  vulnerabilities newly added to the database:
  - `idna 3.13` -- `CVE-2026-45409`, fixed in `3.15`. `idna` is pulled in
    by both `requests` (dev, via `pip-audit`) and `httpx` (runtime; will
    drive APScheduler refresh calls in Phase 1).
  - `starlette 1.0.0` -- `PYSEC-2026-161`, fixed in `1.0.1`. `starlette`
    is the ASGI framework underneath `fastapi`, a runtime dependency.
  Neither has a Phase 0 attack path (no HTTP client and no app routes
  yet), but both block the Multi-Tool Security Scan gate.
- **Fix applied**: `uv lock --upgrade-package idna --upgrade-package starlette`
  -> `idna 3.16`, `starlette 1.0.1`. Confirmed by re-running
  `uv run pip-audit --ignore-vuln PYSEC-2022-42969`: "No known
  vulnerabilities found, 1 ignored". Tests still pass (3 passed,
  100% coverage on the placeholder package).

## OWASP Top 10 (2021) Coverage Summary

| OWASP Item | Phase 0 Status | Phase 1 Gate |
| --- | --- | --- |
| A01 Broken Access Control | No routes exist; nothing to bypass | F-06 (CF JWT `aud`); resolved 2026-09-29 by the Authentik middleware (ADR-005) |
| A02 Cryptographic Failures | No secrets in source. F-04 (http example) | Confirm internal TLS at deploy |
| A03 Injection | No SQL/shell code yet; CLAUDE.md mandates parameterized queries | Code review enforces |
| A04 Insecure Design | F-01 fixed (assert-in-production now blocked) | Threat model in Phase 1 |
| A05 Security Misconfiguration | F-02, F-03 fixed; F-05 forward-looking | Add security-headers middleware |
| A06 Vulnerable Components | pip-audit, OSV, OWASP-DC, dependency-review all wired; dependency-review removed 2026-10-02 (see F-03 status) | Maintain `known-vulnerabilities.md` |
| A07 AuthN Failures | No app-level auth (Cloudflare at edge per ADR-002) | F-06; resolved 2026-09-29, Authentik forward auth plus in-app JWT validation (ADR-005) |
| A08 Software/Data Integrity | All Actions pinned to SHA; harden-runner in audit mode | Maintain on every PR |
| A09 Logging Failures | structlog mandated; CLAUDE.md forbids logging financial values or emails beyond INFO auth events | Enforced via code review |
| A10 SSRF | No HTTP client yet; APScheduler refresher will use closed URL allowlist (env-configured) | Validate at Phase 1 |

## GitHub Actions Hardening Review

| Workflow | Pinned to SHA | `harden-runner` | Least-priv permissions |
| --- | --- | --- | --- |
| `ci.yml` | Yes | Yes (every job, incl. `ci-gate` added in this PR) | **Tightened in this PR** (was over-broad) |
| `coverage.yml` | Yes | Yes | Read-only |
| `dependency-review.yml` | Yes | **Added in this PR** | `contents: read, pull-requests: write` (required for PR comment) |
| `docs.yml` | Yes | Yes | `contents: read` |
| `pr-validation.yml` | Yes (reusable workflow pinned to SHA) | Delegated to `ByronWilliamsCPA/.github` (not audited here) | Job-level explicit |
| `python-compatibility.yml` | Yes (reusable workflow pinned to SHA) | Delegated to `ByronWilliamsCPA/.github` (not audited here) | `contents: read` |
| `reuse.yml` | Yes (reusable workflow pinned to SHA) | Delegated to `ByronWilliamsCPA/.github` (not audited here) | `contents: read` |
| `scorecard.yml` | Yes (reusable workflow pinned to SHA) | Delegated to `ByronWilliamsCPA/.github` (not audited here) | Job-level explicit |
| `security-analysis.yml` | Yes | Yes (every job) | `read-all` at workflow, job-level overrides |
| `sonarcloud.yml` | Yes | Yes | `contents: read, pull-requests: write` (needed by Sonar PR decoration) |

No unpinned actions were found. No mutable-tag references (`@v1`, `@main`)
remain. The four reusable workflow callers (`pr-validation`,
`python-compatibility`, `reuse`, `scorecard`) delegate execution to
workflows in `ByronWilliamsCPA/.github`; their internal hardening posture
is outside the scope of this repository audit. The OpenSSF Scorecard
workflow already monitors and re-checks the in-repo posture weekly.

## Changes Applied in This PR

| Change | File | Rationale |
| --- | --- | --- |
| Tighten CI workflow permissions to `contents: read` | `.github/workflows/ci.yml` | F-02 -- remove unused `pull-requests: write` and `checks: write` |
| Add `step-security/harden-runner` step | `.github/workflows/dependency-review.yml` | F-03 -- consistent egress-audit posture across workflows |
| Remove `B101` from Bandit `skips` | `pyproject.toml` | F-01 -- assert-in-production gap; tests still excluded via `exclude_dirs` |
| Upgrade transitive `urllib3` 2.6.3 -> 2.7.0 | `uv.lock` | F-07 -- close `CVE-2026-44431` and `CVE-2026-44432` |
| This findings document | `SECURITY-FINDINGS.md` | OWASP audit record |

## Items Deferred to Phase 1

- F-05: response-header middleware (CSP, XFO, XCTO, HSTS, Referrer-Policy).
  (Done 2026-12-25 except HSTS, which belongs to Traefik; see F-05 status.)
- F-06: CF JWT validation middleware with mandatory `aud` claim check.
  (Resolved 2026-09-29 as Authentik JWT validation; see F-06 status.)
- F-04 (verification): confirm production deployment uses HTTPS for all
  backend calls, or document the trusted-network assumption.
- Add CSRF-not-applicable note once routes exist (the portal is read-only,
  but any future POST/PUT endpoint must use Starlette's
  `SessionMiddleware` + token, or rely on Cloudflare-issued service tokens).
  (Status 2026-09-29: Cloudflare service tokens no longer apply after
  ADR-005; the CSRF note remains open for any future write endpoint.)

## Verification Steps

1. `uv run bandit -r app -c pyproject.toml` -- still passes (no `app/` code
   uses `assert`).
2. `uv run ruff check .` -- unchanged rule set; no new violations.
3. `uv run pre-commit run --all-files` -- all hooks pass.
4. CI workflow runs: jobs succeed with reduced token scope (artifact upload
   only requires `contents: read`).
5. `dependency-review.yml` job: still passes; harden-runner logs outbound
   calls in audit mode.
