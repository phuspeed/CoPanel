# Auth bypass, JWT, and session

In-scope when an unauthenticated caller becomes a user, or a normal user becomes admin, without a legitimate credential. Includes forgeable tokens, missing checks on admin routes, mass assignment of `role`/`is_admin`, and broken password-reset or SSO assertion handling.

## Sinks to grep

**Python:** `jwt.decode` with `options={"verify_signature": False}` or no `algorithms=`, `PyJWT` `verify=False`, FastAPI routes missing `Depends`/`Security`, Django views without `login_required`/`permission_required`, Flask routes without `@login_required`, SessionMiddleware weak `secret_key`, `pickle` sessions.

**Node/TS:** `jwt.verify` skipped in favor of `jwt.decode`, `algorithms` left default/`none`, `express-jwt` unless, Next.js middleware-only auth, `next-auth` callbackUrl / session callbacks, `jsonwebtoken` with a weak or hardcoded secret, cookie `signed: false`.

**PHP:** `JWT::decode` without key/alg, `unserialize` sessions, `$_SESSION` set from request input, WordPress `wp_set_auth_cookie` misuse, `password_verify` skipped.

**Shell / ops:** default passwords in unit files or `.env.example` copied to production, `htpasswd` world-readable, install scripts that print or commit admin tokens.

Also: `alg`, `kid`, `jku`, `x5u`, `jwks`, `role`, `is_admin`, `isAdmin`, `permissions`, `password_reset`, `otp`, `saml`, `oidc`.

## What makes it exploitable

- Signature not verified; `alg: none` accepted; HMAC key confused with an RSA public key; attacker-controlled `kid`/`jku` fetching a key.
- Claims not bound: missing or wildcard `iss`/`aud`, no `exp`, username taken from an unverified ID token at an API that should require an access token.
- Refresh tokens are not rotated or revoked, so a stolen token is durable (usually medium unless you also show how to obtain it — unless the same bug forges it).
- Route or verb aliases skip the middleware the UI uses (GET vs POST, `/Admin` vs `/admin`, `/api/v2` mounted without the same deps, WebSocket/SSE with no auth).
- Mass assignment or a self-service update lets the user change `role`, an account/org id, or recovery email.
- Password reset, OTP, or SSO consumes a different assertion than the one it validated (validated-vs-consumed mismatch).
- Default, empty, or documented demo credentials still work; JWT secret is the repo's example value.

## Safe localhost verification

- Create two lab users (user A, user B) and one admin when the product allows it. Prove access with A's token to B's or admin's action, or with a forged/unsigned token to any privileged route.
- Show the exact request pair: the control (valid unprivileged token rejected) and the failing case (accepted).
- Do not spray password lists against anything but the local lab, and only if lockout will not wreck the lab.
- If source shows `verify_signature: False` or a hardcoded secret, still confirm the running app's config path actually uses that code.

## Fix pattern

- Verify signatures with a pinned algorithm and a server-side key. Validate `iss`, `aud`, `exp`. Look up keys from a static JWKS, never from `jku` in the token.
- Enforce authorization in the handler (or a dependency every privileged route actually uses), not only in UI or edge middleware. Recheck identity after SSO/reset transitions.
- Bind object access to the authenticated principal (see also IDOR notes in this class: horizontal access is in-scope when it yields admin data or a role change).
- Block mass assignment of role or account-scope fields. Rotate secrets that were committed or defaulted. Invalidate sessions on logout and privilege change.
