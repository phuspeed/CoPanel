# Attribution

This skill rewrites, in our own words, methodology and vulnerability-class structure from **Strix 1.7.0** (`strix-agent` on PyPI; source at https://github.com/usestrix/strix).

- License: Apache License 2.0
- Copyright: Copyright 2025 OmniSecure Inc.
- Full license text: the `LICENSE` file in that repository, or the copy shipped with the installed package at `strix_agent-1.7.0.dist-info/licenses/LICENSE`

This directory is an independent rewrite. It is not a verbatim copy of Strix prompts, Jinja templates, or skill files, and it is not affiliated with OmniSecure Inc.

Unless required by applicable law or agreed to in writing, this work is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the Apache License 2.0 for the specific language governing permissions and limitations.

## Ideas adopted (rewritten)

- Phased white-box flow: map the surface first, test by class, require validation, then report with a fix.
- A coverage ledger that records clean surfaces and unfinished proof, not only confirmed bugs.
- A short threat model written before deep testing, so severity and scope stay consistent.
- Instance discipline: do not collapse multiple reachable call sites into one note; a safe sibling is not a control for its neighbor.
- Closure states: confirmed, ruled out (named control on the attacker path), or open proof gap — never a silent drop.
- Calibrate severity after reachability; downgrade constrained findings instead of deleting them.
- Treat scanner and grep hits as hypotheses until a source → control → sink → impact trace exists.
- Prioritize high-impact classes first (narrowed here to takeover, code injection, and privilege escalation).

## Intentionally not adopted

- Strix's multi-agent orchestration loop, huge system prompt, and "persist for thousands of steps" guidance.
- Payload catalogs, outbound OAST/interactsh, post-exploitation, and payload spraying.
- Default use of Semgrep registry packs or other tools that require network to run.
