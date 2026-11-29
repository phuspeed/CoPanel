# Attribution

This skill rewrites, in our own words, selected ideas from **X-Templates**
(https://github.com/www-donghanhcungban-org/X-Templates).

- License: MIT License
- Copyright: Copyright (c) 2026 www-donghanhcungban-org
- Full license text: the `LICENSE` file in that repository

This directory is an independent, shortened rewrite for general agent use. It is
not a verbatim copy of X-Templates skills, templates, or checklists, and it is
not affiliated with www-donghanhcungban-org.

The MIT License permits use, modification, and distribution, provided the
copyright notice and permission notice above are included in copies or
substantial portions of the Software. This work is provided "AS IS", without
warranty of any kind.

## Ideas adopted (rewritten)

- Scale the checklist to current reality (S / M / L), not to a future ambition.
- MUST vs SHOULD vs N/A-with-reason; "looks fine" is not evidence (from the
  GO/NO-GO and `release-check` posture).
- Backup counts only after a restore has been tried; rollback is part of the
  release, not a promise; a replica is not a backup.
- Versioned, expand/contract migrations with a tested rollback path, and a
  fresh backup before touching production data (`migrate-db`, `DB-MIG` / `DB-BACKUP`).
- Secrets stay out of the repo, logs, and argv; config is validated at startup
  with safe defaults (`BASE-CFG`, `BASE-SEC`).
- Structured enough logging to debug incidents; health checks and a tried
  alert path at larger scale (`BASE-ERR`, `OPS-OBS`).
- A short quality gate before push/release, without skipping tests (`gate`).
- Immutable release tags, a changelog for humans, artefact checksums, and
  post-deploy smoke with a rollback trigger (`WF-REL`).
- Dependency bumps use only stable releases, with a rollback path for majors (`upgrade`).
- After a production failure: contain first (rollback / disable a flag), then
  investigate; blameless follow-up that prefers a machine gate (`incident`).
- Desktop release hygiene: no secrets in the bundle, checksums, optional code
  signing and safe auto-update, allowlisted privileged helpers (`desktop-app`).


- A production unpack must not overwrite `.env`, `data/`, `uploads/`, or compose unless the owner asks (from project deploy practice; also common in X-Templates-style release gates).
## Intentionally not adopted

- Installing X-Templates, `xt.py`, `xt.yaml`, BLUEPRINT.md composition, or
  `release-check` / GO-NO-GO signing machinery into target projects.
- Multi-agent adversarial audit loops, autopilot, PLAN-harden, review-debt
  batches, and promotion/subject-hash ceremony.
- The full requirement library (hundreds to thousands of MUST items at M/L).
- Forced SemVer bots, SBOM/provenance, SLO/error-budget, or DPIA gates as
  default blockers for small or mid-size apps.
