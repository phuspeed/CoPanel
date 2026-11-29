---
name: security-code-review
description: Use when the user wants a security review, local pentest, or hardening pass on their own repo or a localhost lab, focused on RCE/server takeover, malicious code injection, and privilege escalation, using targeted rg/semgrep and minimal local proofs instead of Strix or big LLM pentest prompts.
---

# Security code review (no Strix)

Use this skill when the user wants a security review, local pentest, or hardening pass on **their own** repo or a **localhost lab**. Do not use it on third-party production systems. Do not start Strix.

## Scope

**Priority (in-scope) findings, in order:**

1. Server takeover — remote or locally triggered code execution.
2. Malicious code injection — `eval`/templates/deserialization, or unsanitized plugins and uploads that the server later executes.
3. Privilege escalation — application user to admin, or panel/service user to root (sudo, setuid, systemd, Docker socket, writable root-run scripts).

**Usually ignore** unless they chain into the list above: missing headers, cookie flags, self-XSS, open redirect alone, verbose errors, clickjacking, rate-limit nits, theoretical issues with no reachable path.

**Hard rules:**

- Only owned code and loopback/lab bindings. Do not scan unowned hosts.
- Prove issues with a **minimal, reversible, localhost-only** canary. No reverse shells, no outbound callback services, no persistent webshells, no destructive commands.
- Static hits are hypotheses until confirmed or ruled out.
- Prefer token-cheap work: `rg` and local Semgrep, then read only the matching files and their callers. Do not slurp the whole repo.
- Do not run Strix or other LLM-driven scanners that resend huge system prompts.

Helpers beside this file: `checklists/`, `helpers/`. Attribution: `ATTRIBUTION.md`.

## Phases

### 0. Lab and threat model

Identify the repo path, how the app starts, and listen addresses (keep them on loopback unless the user already exposed the lab). Write a short threat model: assets (admin, root, secrets, plugin dirs), attacker positions (unauthenticated, normal user, local service account), and trust boundaries. With source, map first. With only a running lab, crawl local unauthenticated and authenticated routes, then model.

### 1. Attack-surface mapping

From the repo root run `helpers/scan-sinks.sh <repo>`. Then inventory:

- Entry points: HTTP/WebSocket routes, CLI, cron, install/uninstall scripts, plugin loaders, systemd units.
- Authn/authz: login, session or JWT, role checks, sudoers the package installs.
- Dangerous sinks from the scan.
- Trust boundaries: web user → app user → root, host mounts, Docker socket.

Keep a **coverage table** (surface × class × outcome). Outcomes: `confirmed`, `ruled_out` (name the control and file:line), or `open_proof_gap`. Never silently drop a plausible candidate.

**Instance discipline:** one unsafe helper with four reachable call sites is four candidates. Distinct sinks on the same route are distinct findings. A correctly guarded sibling does not prove the next call site is safe. Label each location as entrypoint, control, or sink.

### 2. Per-class testing

Work the checklists in this order. Skip a class only when the scan and route map show no relevant sinks, and record that as coverage.

1. `checklists/command-injection-rce.md`
2. `checklists/privilege-escalation.md`
3. `checklists/ssti-deserialization.md`
4. `checklists/file-upload.md` and `checklists/path-traversal-file-ops.md`
5. `checklists/auth-jwt-session.md` (bypass and vertical escalation)
6. `checklists/ssrf.md` (in-scope if it can reach internal admin, cloud metadata, or an execution primitive)
7. `checklists/sqli-nosqli.md` (in-scope if it yields RCE, auth bypass, or admin data)
8. `checklists/xss-admin-takeover.md` (in-scope only if it can take over an admin session or inject code the server later executes)
9. `checklists/supply-chain-install.md`

Stack notes: `helpers/frameworks.md`. Search recipes: `helpers/rg-semgrep.md`.

### 3. Validation

For each candidate, trace source → broken or missing control → sink → impact. Prove it on localhost with the smallest canary (a unique string from a benign command, arithmetic in a template, a file under a lab temp dir, or a request to a local listener you started). Pair with a negative control (in-root path, parameterized query, unsigned token rejected).

Close every candidate: name a control that actually runs on the attacker path, or leave `open_proof_gap`. "I could not stand it up" is a gap, not proof of safety. Internal-only or "needs admin" **downgrades severity**; it does not delete the finding.

### 4. Report

For each finding include: title; severity; **in-scope flag** (whether it meets the three priority classes); asset and attacker position; source and sink with file:line; brief proof; fix suggestion; optional PR offer.

Rate severity only after reachability:

- **Critical:** unauthenticated RCE, full auth bypass, mass cross-account data, control-plane or signing-key theft.
- **High:** authenticated RCE, user→admin or user→root, SQLi/SSRF with real data or metadata.
- **Medium:** constrained variants (admin-only, narrow preconditions) that still matter.
- Do not fill the report with lows unless they chain into an in-scope issue.

Include the coverage table (clean classes too) and any open proof gaps.

If the user wants a fix or PR: enforce the invariant at the narrowest durable control, re-run the canary to show it now fails, preserve legitimate behavior, and follow repo conventions. Offer a concrete fix even when a PR was not requested.

## Token-saving

- Run `helpers/scan-sinks.sh` first. Use Semgrep only with **local** rules (`helpers/semgrep-rules.yaml`), `--metrics=off`, `--oss-only`, and `--disable-version-check`. Do not pull Semgrep registry packs unless the user asks (they need network and are broader than this scope).
- Read only hit files and direct callers. Skip lockfiles, vendor, and generated dirs.
- Stop a class once every reachable sink is closed.
- Prefer one tight review over exhaustive fuzzing or payload catalogs.
