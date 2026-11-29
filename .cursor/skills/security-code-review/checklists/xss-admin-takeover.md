# XSS leading to admin takeover

In-scope only when script execution can run in a privileged browser context — typically stored XSS in a field an administrator views, or a reasonably deliverable reflected/DOM XSS against the admin origin — and that origin holds a session that can change users, plugins, or server config. Self-XSS, "victim must paste this", or XSS on a cookie-less marketing page is out of scope unless you show a realistic admin delivery path.

## Sinks to grep

**Python:** Jinja `{{ value|safe }}`, `Markup(`, Django `|safe` / `mark_safe`, Flask `render_template_string` with user HTML, FastAPI/Starlette HTML responses built with f-strings, email or PDF HTML templates.

**Node/TS:** `dangerouslySetInnerHTML`, `innerHTML`, `outerHTML`, `document.write`, `insertAdjacentHTML`, jQuery `.html(`, React/Vue `v-html`, unescaped EJS `<%-`, Handlebars triple-stash `{{{`, markdown/rich-text renderers (`markdown-it`, `remark`, `sanitize-html` with a loose config).

**PHP:** `echo $_GET/$_POST` in templates, unescaped Blade `{!! !!}`, `innerHTML` in shipped admin JS.

Also: SVG/HTML uploads, CSV/export previews, error pages that echo input, `postMessage` handlers that assign `innerHTML`, admin notification centers, audit-log viewers, support-ticket UIs.

## What makes it exploitable

- User-controlled strings are interpolated into HTML, attributes, JS, or URL contexts without the matching encoder.
- A sanitizer is missing, is configured to allow `script`/`on*`/`javascript:`/`style`, or is applied in the wrong context (HTML escaper inside a `<script>` block).
- Stored content is later shown in the admin UI (usernames, site titles, plugin descriptions, logs, webhooks, uploaded SVG).
- Cookies are not `HttpOnly`, or a CSRF-protected admin API is callable from JS on the same origin (cookie session is enough; you may not need to steal the cookie).
- CSP is absent, has `unsafe-inline`, or is bypassed by a script gadget already on the page.

## Safe localhost verification

- In the lab, store a unique, harmless canary (for example an element id or `document.title` change) in the suspected field. Log in as the lab admin and open the view. Screenshot or DOM evidence is enough.
- Do not exfiltrate real cookies or tokens off the machine, and do not hook the admin UI with a persistent payload. Remove the canary after the test.
- If you cannot stand up two roles, show from source that the admin template renders the field unescaped and that admins actually visit it; mark confidence accordingly.

## Fix pattern

- Encode for the exact context (HTML text, attribute, JS string, URL). Prefer framework default escaping and never mark user data `|safe`.
- Sanitize markdown/rich HTML with a strict allowlist; treat SVG as untrusted. Serve user uploads as attachments, not inline HTML.
- `HttpOnly`, `Secure`, `SameSite` session cookies; CSRF tokens on state-changing admin routes; a tight CSP (`default-src 'self'`, no `unsafe-inline` if you can).
- Re-check authorization on every admin API the XSS could call — XSS should not be the only control, but reducing cookie reach still matters.
