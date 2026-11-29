# Attribution

This skill rewrites, in our own words, selected architecture practices from
**X-Templates** (https://github.com/www-donghanhcungban-org/X-Templates)
and is inspired by two project-specific design skills (Saleco
`saleco-system-design` and Isuadien `isuadien-system-design-compass`).
Those project skills remain independent; this file is a generic compass,
not a merge of the two products.

- X-Templates license: MIT License
- Copyright: Copyright (c) 2026 www-donghanhcungban-org
- Full license text: the `LICENSE` file in that repository

This directory is an independent, shortened rewrite for general agent use.
It is not a verbatim copy of X-Templates modules or of the project skills,
and it is not affiliated with www-donghanhcungban-org.

The MIT License permits use, modification, and distribution, provided the
copyright notice and permission notice above are included in copies or
substantial portions of the Software. This work is provided "AS IS", without
warranty of any kind.

## Ideas adopted (rewritten)

- Apply architecture effort to *current* scale (S/M/L), not to a future ambition.
- Prefer a modular monolith; do not split services without CI/CD, a way to
  trace faults across parts, and someone on call — plus evidence of need.
- Explicit timeouts; retry only transient failures on idempotent work, with
  jitter, at a single layer; bound concurrency.
- Do not call HTTP, brokers, or similar I/O inside a database transaction.
- Cache entries need a TTL and an invalidation story; if the cache is down,
  fall back to the source; do not cache PII or 5xx responses.
- Record intent before an irreversible external side effect; a timeout after
  send is an unknown outcome, not a signal to retry blindly.
- Write trade-offs down; use a short ADR only when the decision is hard to
  reverse (alternatives, consequences, revisit condition).
- Do not optimize or scale out without measurements.
- Priority when trading off: correctness and no data loss, then safety,
  then less surface, then verifiability, then speed.

## Intentionally not adopted

- X-Templates' `xt.py`, BLUEPRINT composition, GO/NO-GO signing, or the
  `/optimize` measurement ceremony.
- Mandatory C4 diagrams, hexagonal import fences, or default outbox/saga/2PC.
- Circuit breakers, service mesh, or cell-based deployment as default MUST
  items for every project.
- Copying Saleco or Isuadien domain criteria (POS money/stock, GPS/FCM/PII
  ticket flows) into this generic skill.
