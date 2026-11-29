---
name: Archify diagram
description: >-
  Use when the user wants an Archify system/feature diagram (interactive HTML +
  PNG), or says "archify", "vẽ sơ đồ hệ thống", "sơ đồ tính năng". Not for quick
  Mermaid in a PR or dashboards.
---
# Archify — system / feature diagrams

Use [Archify](https://github.com/tt-a1i/archify) (Node CLI, offline, MIT) to ship a **self-contained HTML** (dark/light, route trace) plus optional PNG. Complements Mermaid in docs; use for onboard, walkthroughs, or explaining a flow.

Reply to the user in their language (usually Vietnamese).

## Box setup (once)

```bash
test -d /workspace/archify-src/archify || git clone --depth 1 https://github.com/tt-a1i/archify.git /workspace/archify-src
node /workspace/archify-src/archify/bin/archify.mjs doctor
```

Set `ARCHIFY_BIN=/workspace/archify-src/archify/bin/archify.mjs` (Node ≥18). No API key.

For full upstream schema, examples, and authoring rules, read `/workspace/archify-src/archify/SKILL.md` plus that repo's `references/`, `schemas/`, and `examples/`. This skill only records the box path and delivery flow.

## When the user asks

1. Pick diagram **type**: `architecture` | `workflow` | `sequence` | `dataflow` | `lifecycle` | `erd` | `class` | `tree` | `timeline` | `waterfall`. If unclear:
   `node "$ARCHIFY_BIN" guide "<short scenario>" --json`
2. Gather scope from the user's ask and/or by reading the repo (read-only unless they ask for a commit/PR). Draw only what they asked for (one feature / one flow), not the whole system by default.
3. New work folder:
   `/workspace/archify-out/<type>-<slug>-<YYYYMMDD-HHMMSS>/`
   (local time). Write `candidate.json` there.
4. Author candidate JSON from `/workspace/archify-src/archify/schemas/<type>.schema.json` and one matching example. Pitfalls that fail validate:
   - `id` is letters/digits/`_` only, **must not** start with a digit.
   - Prefer automatic routes; avoid hand-written `via` / `fromSide` unless repairing layout.
   - Nodes inside a boundary must be listed in that boundary's `wraps`.
   - `meta.locale`: use `en` for chrome UI (`vi` catalog missing); node labels may be Vietnamese.
   - `meta.quality_profile`: `showcase` unless they want dense `standard`.
   - `meta.output`: HTML filename relative to the work folder.
5. Finalize (do not edit the candidate while it runs):

```bash
cd /workspace/archify-out/<folder>
ARCHIFY_UPDATE_CHECK_DISABLED=1 \
  node "$ARCHIFY_BIN" finalize <type> candidate.json <slug>.html \
  --quality showcase --json
```

Non-zero exit → read `*.finalize-summary.json` / stdout, fix the related neighborhood, rerun `finalize` (use `--out-dir review-<n>` after browser-check). Never claim done on a failed finalize.

For repo-backed diagrams, add `--repo-root <repo-path>`.

6. Optional PNG via headless Chrome:

```bash
google-chrome --headless=new --no-sandbox --window-size=1400,900 \
  --screenshot="$PWD/<slug>-dark.png" \
  "file://$PWD/<slug>.html?theme=dark&present=1"
google-chrome --headless=new --no-sandbox --window-size=1600,1100 \
  --screenshot="$PWD/<slug>-light.png" \
  "file://$PWD/<slug>.html?theme=light&present=1"
```

7. Deliver: 1–2 sentences on diagram scope + PNG(s) if any + attach the HTML (and source JSON if they want to edit). Do not push to git unless they ask.

## Do not

- Do not replace Mermaid in docs with Archify unless they say so.
- Do not install/update Archify on your own when a receipt reports a newer version; mention once.
- Do not invent components/APIs that are not in the ask or in code you read.
