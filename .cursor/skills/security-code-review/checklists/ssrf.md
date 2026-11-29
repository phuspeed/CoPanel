# SSRF

In-scope when the server can be made to request an internal admin interface, cloud/instance metadata, a Redis/FastCGI/Docker service, or any other primitive that leads to takeover or credential theft. A fetch that only hits allowlisted public HTTPS URLs, with redirects blocked, is usually out of scope.

## Sinks to grep

**Python:** `requests.get/post`, `httpx`, `urllib.request`, `urlopen`, `aiohttp.ClientSession`, `http.client`, `ftp`/`smtplib` with a user URL, Redis/HTTP clients in webhooks, previewers, importers, PDF/image renderers (`wkhtml`, Playwright, headless Chrome).

**Node/TS:** `fetch(`, `axios`, `got`, `request(`, `http.get`, `superagent`, Next.js `next/image` loader / `images.remotePatterns`, webhook and oEmbed handlers.

**PHP:** `curl_exec`, `file_get_contents` of a URL, `fopen('http://...')`, Guzzle, `wp_remote_get`.

**Shell:** `curl`/`wget` in panel scripts with a user-supplied URL (updates, license checks, plugin install).

Also: `webhook`, `callback`, `avatar`, `og:image`, `redirect_uri`, `proxy`, `downloadFrom`, `import_url`.

## What makes it exploitable

- Scheme, host, or redirect target comes from the user. Common misses: `http://127.0.0.1`, `http://[::1]`, `http://0.0.0.0`, decimal/IPv6 forms, DNS that later resolves to loopback (rebind), `file://`, `gopher://`, `dict://`.
- Allowlists check the URL before redirects, or check hostname before DNS, without pinning the resolved address.
- Metadata endpoints (`169.254.169.254`, cloud instance metadata) or internal panel ports are reachable from the app's network namespace.
- The response body is returned to the attacker, or even a timing/error oracle distinguishes open vs closed internal ports (useful, but only raise severity when you also reach something valuable).
- Headless browsers and PDF renderers follow redirects and can read `file:` or internal HTTP.

## Safe localhost verification

- Start a listener on the lab loopback (`python3 -m http.server` on an unused port, or a tiny script that logs the request). Aim the SSRF parameter at that listener and show the *server* (not your browser) made the request.
- Do not target third-party hosts or real cloud metadata from a shared or production network. If the lab is a VM without metadata, say so; proving a request to a second local port is enough.
- Record whether redirects are followed and whether the response is reflected.
- A callback that originates from your own machine, not the app, is a false positive.

## Fix pattern

- Deny all by default. Allowlist schemes (`https`) and exact hosts. Resolve DNS, then reject private, loopback, link-local, and metadata ranges, and pin the IP for the actual connect. Do not follow redirects unless they pass the same check.
- Do not return raw response bodies of outbound fetches to the client unless necessary and already allowlisted.
- Disable unused URL schemes in the HTTP client. For image/PDF renderers, disable `file:` and untrusted redirects.
