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

- A single short handover file that the next session can read first, instead of
  the whole transcript (`handover`, `PROGRESS.md` template).
- Fixed sections: current state, next step, decisions with dates and reasons,
  and how to resume (`handover` / `complete` "leave the next session a place
  to stand").
- Keep the file small; move long history to the changelog or git log.
- Stop at a safe point (green tests or explicit WIP), then write the file
  before leaving.
- Decisions are append-only: a change of mind is a new dated line, not an edit
  of the old one (light form of the ADR / `DECISIONS.md` ledger).
- Each open item names a way to verify it (the "evidence" habit, without a
  separate ledger).
- Start a session by reading the file, checking branch/SHA, and doing the
  recorded next step.
- Do not put secrets in the handover file (`PM-HANDOVER` secret-handling
  principle, applied to session notes).

## Intentionally not adopted

- `xt.py progress-check`, hardcoded 8 KB machine gates, or requiring the SHA
  to already be on the default branch.
- Autopilot stop hooks, `feedback collect`, and pasting `pr stats` tables.
- A full stakeholder/runbook handover package (`PM-HANDOVER-*`) — that is
  project transfer, not session transfer.
- Separate task / evidence / decision ledgers or multi-agent sign-off loops.
