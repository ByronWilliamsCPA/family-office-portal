# Known Vulnerabilities

This file documents CVEs and dependency vulnerabilities that cannot be immediately
resolved. Each entry must be reviewed quarterly. No entry may age past 60 days
without reassessment. The OpenSSF release gate blocks releases for any vulnerability
older than 60 days regardless of reassessment status.

## Template

| Field | Value |
| --- | --- |
| CVE | CVE-YYYY-NNNNN |
| Package | package-name@version |
| Severity | CRITICAL / HIGH / MEDIUM / LOW |
| CVSS | 0.0 |
| Affected versions | \<constraint\> |
| Fixed in | version or "no fix available" |
| First detected | YYYY-MM-DD |
| Reassessment due | YYYY-MM-DD (60 days from first detected) |
| Mitigation | Description of compensating control or reason deferral is safe |
| Tracking | Link to upstream issue or PR |

## Active Entries

Each accepted vulnerability has an entry here and the same id in three places:
the `--ignore-vuln` flags in `.github/workflows/security.yml` and
`.github/workflows/security-analysis.yml`, and `[tool.pip-audit]` in
`pyproject.toml` (which the org reusable CI workflow reads; pip-audit itself does
not). `tests/unit/test_accepted_vulnerabilities.py` fails when they differ. When
an entry is resolved, remove the id from all three and move the entry below.

| Field | Value |
| --- | --- |
| CVE | CVE-2026-137940 (alias GHSA-rr9w-vmjp-9cg9) |
| Package | pillow@13.0.0 (and 12.3.0 on Python 3.10) |
| Severity | MEDIUM |
| CVSS | Vector only: CVSS:4.0/AV:L/AC:H/AT:P/PR:N/UI:P/VC:N/VI:N/VA:H/SC:N/SI:N/SA:N (availability only) |
| Affected versions | every release up to and including 13.0.0 |
| Fixed in | no fixed release available; the fix is merged upstream (Pillow pull request 10641) but not released as of 2026-12-25 |
| First detected | 2026-12-24 |
| Reassessment due | 2027-02-22 (60 days from first detected) |
| Mitigation | Not reachable in the portal. The flaw is a crash in `PIL.ImageMath` integer divide and modulo on a crafted mode `I` image. The portal never calls `ImageMath`. `app/chat/images.py`, the only code that uses Pillow, opens only the JPEG, PNG, WebP, GIF and BMP decoders, so the TIFF route described in the advisory is refused, and it writes only JPEG. (Pillow 12.3.0 uses `ImageMath` in its animated GIF writer, which the portal never runs; Pillow 13.0.0, the version in the Python 3.12 image, does not use it at all.) Tests check that preparing each accepted format never evaluates `ImageMath` and that the crafted TIFF is refused. |
| Action when fixed | Upgrade pillow in `uv.lock` to the first fixed release, then resolve this entry. |
| Tracking | [python-pillow/Pillow#10641](https://github.com/python-pillow/Pillow/pull/10641) |

## Resolved Entries

| Field | Value |
| --- | --- |
| CVE | PYSEC-2022-42969 (aliases CVE-2022-42969, GHSA-w596-4wvx-j9j6) |
| Package | py@1.11.0 |
| Severity | MEDIUM |
| CVSS | 7.5 |
| Affected versions | py <= 1.11.0 |
| Fixed in | Not applicable: advisory withdrawn, no fix was released |
| First detected | 2026-05-07 |
| Reassessment due | 2026-07-06 (missed; closed at the 2026-11-03 reassessment) |
| Resolved | 2026-11-03 |
| Resolution | The upstream advisory (OSV record PYSEC-2022-42969) was withdrawn on 2026-06-09. A `pip-audit` run on 2026-11-03 against an export of `uv.lock` (all extras, no ignore flag, run outside the repository so no project configuration applied) reported no vulnerabilities, including for `py` 1.11.0. The OSV query for `py` 1.11.0 also returns none. The `ignore-vuln` entry in `pyproject.toml` and the `--ignore-vuln` flags in the two security workflows were removed. |
| Mitigation (historical) | `py` is a transitive dependency of `interrogate` (dev extra only; `uv tree --invert --package py` shows no other dependent, and pytest does not depend on it). It is not part of the production install. |
| Tracking | [pytest-dev/py#287](https://github.com/pytest-dev/py/issues/287) |

`py` 1.11.0 stays in `uv.lock` because the latest `interrogate` release (1.7.0) still
requires it. If a future advisory is filed against `py`, add a new Active entry.
