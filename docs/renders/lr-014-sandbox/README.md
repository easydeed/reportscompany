# Actual isolated Stripe acceptance evidence

Run: 2026-12-08, sandbox `trendyreports-acceptance`.

- `results.json`: generated, sanitized scenario observations, provider counts,
  candidate commit, test-only configuration IDs and cleanup verification.
- `manifest.json`: screenshot provenance and viewport sizes.
- `billing-390.png` and `billing-1440.png`: visually checked production-build
  frontend, real local login and actual sandbox-backed API plan response.

These are synthetic local accounts, not production screenshots or fake plan
response fixtures. The historical seed display name Pro maps to pro / Growth
Plus. No production catalog names, prices or environments were changed.

No credentials, cookies, hosted-session URLs, raw provider bodies or real card
details are included. The generated results file exceeds the normal source-file
line guideline to preserve the structured execution evidence; it is not code.

Full methods and limitations:
`docs/plans/launch-readiness-2026-11-06/LR-014_SANDBOX_RESULTS.md`.
