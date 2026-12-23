# Claude guidance

Follow existing repository documentation and the user's authorised scope.

## Project facts

- What it is: a weekly email digest and a daily static web page of evening
  and weekend film listings for Clapham Picturehouse and the Ritzy. See
  `README.md`; behaviour rules are in `EXPECTATIONS.md`; open items and
  anything needing Robert are in `HANDOVER.md`.
- Test: `pytest tests/ -q` (offline; browser tests need
  `python -m playwright install chromium`, or set
  `PLAYWRIGHT_CHROMIUM_EXECUTABLE`). Dry run: `python -m cinema_digest.main --dry-run`.
- Live site check: `python -m cinema_digest.site_check`.
- Digest output check: `python -m cinema_digest.main --dry-run --report DIR`
  then `python -m cinema_digest.run_check DIR/listings_check.json`. Every
  GitHub digest run uploads this report as an artefact.
- Deploys: the website is deployed only by `.github/workflows/deploy_site.yml`
  (never by a manual upload). The digest runs from `cinema_digest.yml`.

## Rules learned from this repo's history

See `docs/reviews/playbook-review-2026-11-15.md` for the evidence.

- Done means the real output was checked (the live page, the sent digest or
  a dry-run artefact), not that a run exited 0 or tests passed.
- A missing secret or a fallback to an incomplete source must turn the run
  red or flag the email subject, never just log a warning.
- Work on a branch and open a PR; never push to `main` directly.
- Every code fix gets a test that fails before it and passes after.
- Test fixtures come from saved real pages, not hand-written HTML.
- Update `README.md`, `EXPECTATIONS.md`, `HANDOVER.md` and this file in the
  same commit as the behaviour they describe.
- UK English, no em dashes in docs or user-facing copy.

<!-- project-coordination:reporting-v2:start -->
## Project coordination: retired

Retired by Robert on 23 December 2026. Do not run `.coordination/report.py`, make
claims, check queued requests or file reports. The files in `.coordination/` are
old records only.
<!-- project-coordination:reporting-v2:end -->
