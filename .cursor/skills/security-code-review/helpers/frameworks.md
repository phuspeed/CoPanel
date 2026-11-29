# Framework notes (high-impact only)

Use these as extra mapping hints after `scan-sinks.sh`. They do not expand scope past takeover, code injection, and privilege escalation.

## FastAPI / Starlette

- Inventory every router and **mounted sub-app**. Middleware and `Depends` on the parent may not apply to `mount()`ed ASGI apps, static mounts, or a second `FastAPI()` included inconsistently.
- Auth gaps: routes missing the `Depends`/`Security` used elsewhere; `Depends` where `Security` is required for scopes; `OAuth2PasswordBearer` treated as proof of identity (it only extracts a string).
- JWT: decode without verify, unpinned algorithms, missing `iss`/`aud`, `kid` used to load keys from a user-controlled place.
- BackgroundTasks and job workers must re-check ownership at execution time, not only at enqueue.
- WebSocket/SSE routes often skip the HTTP dependency stack — test them as first-class entry points.
- Templates: `Jinja2Templates` plus `render_template_string` or `|safe` (SSTI/XSS). Uploads: `UploadFile` + `FileResponse`/`StaticFiles` with a user path.
- Trust of `X-Forwarded-*` / `ProxyHeadersMiddleware` can change HTTPS, client IP, or host-based allowlists. Do not treat those headers as identity.
- `/openapi.json` and `/docs` on a lab instance are a convenient route map; they may also expose unlisted or "hidden" operations (`include_in_schema=False` is not a security control).

## Next.js (App Router and Pages Router)

- Authorization must hold in the **route handler or server action**, not only in `middleware.ts`. Middleware-only checks have been bypassable via path normalization and, on some versions, hop-by-hop headers. Confirm the installed version and whether the handler repeats the check.
- Server Actions are POST endpoints: invoke them directly, look for missing auth and IDOR in action arguments.
- `next/image` and custom loaders are SSRF surfaces if `remotePatterns` / domains are loose.
- Draft/preview mode and on-demand revalidate endpoints are privilege boundaries.
- Do not treat `__NEXT_DATA__` or RSC payloads leaking tokens or admin fields as automatically in-scope; they are in-scope when those secrets enable takeover or admin impersonation.
- `dangerouslySetInnerHTML` and markdown in server-rendered admin views follow the XSS-admin checklist.

## Django / Flask / Express / Nest (short)

- Django: `raw`/`extra`/`RawSQL`, missing `LoginRequired`/`PermissionRequired` on class-based views, mass-assignment via `ModelForm` with extra fields, `mark_safe`, `pickle` cache/sessions, `MEDIA_ROOT` served and executable.
- Flask: unauthenticated blueprints, `send_file` of user paths, `render_template_string`, `debug=True` in a deployed lab (Werkzeug console is RCE — in-scope if reachable).
- Express/Nest: middleware order, route aliases, `child_process`, `res.sendFile`, `eval` in view engines, `req.body` passed to Mongo, JWT middleware skipped on some verbs, static file serving of upload dirs.
