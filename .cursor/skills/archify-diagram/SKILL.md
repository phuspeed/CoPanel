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

## Setup (once)

Node ≥18. No API key. If `ARCHIFY_BIN` already points at a working CLI, use it. Otherwise:

```bash
ARCHIFY_SRC="${ARCHIFY_SRC:-${XDG_CACHE_HOME:-$HOME/.cache}/archify}"
test -d "$ARCHIFY_SRC/.git" || git clone --depth 1 https://github.com/tt-a1i/archify.git "$ARCHIFY_SRC"
export ARCHIFY_BIN="${ARCHIFY_BIN:-$ARCHIFY_SRC/bin/archify.mjs}"
node "$ARCHIFY_BIN" doctor
```

For full upstream schema, examples, and authoring rules, read `"$ARCHIFY_SRC/SKILL.md"` plus that repo's `references/`, `schemas/`, and `examples/`. This skill only records setup and delivery flow.

## When the user asks

1. Pick diagram **type**: `architecture` | `workflow` | `sequence` | `dataflow` | `lifecycle` | `erd` | `class` | `tree` | `timeline` | `waterfall`. If unclear:
   `node "$ARCHIFY_BIN" guide "<short scenario>" --json`
2. Gather scope from the user's ask and/or by reading the repo (read-only unless they ask for a commit/PR). Draw only what they asked for (one feature / one flow), not the whole system by default.
3. New work folder (local time), then write `candidate.json` there:

```bash
ARCHIFY_OUT="${ARCHIFY_OUT:-$PWD/archify-out}"
mkdir -p "$ARCHIFY_OUT/<type>-<slug>-<YYYYMMDD-HHMMSS>"
```

Do not commit `archify-out/` unless the user asks.

4. Author candidate JSON from `"$ARCHIFY_SRC/schemas/<type>.schema.json"` and one matching example. Pitfalls that fail validate:
   - `id` is letters/digits/`_` only, **must not** start with a digit.
   - Prefer automatic routes; avoid hand-written `via` / `fromSide` unless repairing layout.
   - Nodes inside a boundary must be listed in that boundary's `wraps`.
   - `meta.locale`: use `en` for chrome UI (`vi` catalog missing); node labels may be Vietnamese.
   - `meta.quality_profile`: `showcase` unless they want dense `standard`.
   - `meta.output`: HTML filename relative to the work folder.
5. Finalize (do not edit the candidate while it runs):

```bash
cd "$ARCHIFY_OUT/<folder>"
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
