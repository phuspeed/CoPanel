# Supply chain and install scripts

In-scope when installing, updating, or loading a plugin/theme/dependency can execute untrusted code on the host, especially as root, or can overwrite system or application files. A CVE in an unused transitive dependency, with no reachable symbol, is usually out of scope unless it is clearly exploitable from this app.

## Sinks to grep

**Shell / packaging:** `curl ... | sh`, `wget ... | bash`, `curl | sudo`, `install.sh`, `setup.sh`, `uninstall.sh`, `postinst`, `preinst`, `rpm`/`deb` maintainer scripts, `make install` as root, `chmod 777`, `chown -R` of system dirs, unsigned `tar`/`zip` extract into `/usr` or the app prefix.

**Node/TS:** `preinstall` / `postinstall` / `prepare` in `package.json`, `npx` / `npm exec` / `bunx` of unpinned packages, `postinstall` scripts that download further binaries, dependency names that look typo-squatted or collide with a private prefix.

**Python:** `setup.py` / hatch/poetry hooks that run code at install, `pip install` of a VCS or HTTP URL without a hash, `pickle` in wheels, `download_url` in plugins.

**PHP:** Composer `post-install-cmd`, `eval` of plugin bootstraps, `file_get_contents` of a remote plugin zip then `include`.

Also: auto-update endpoints (URL and signature check), plugin marketplaces, "install from URL", template or workflow imports, container images `FROM` plus `ADD` of remote archives, GitHub Actions `run` of unpinned third-party actions (when reviewing CI that produces releases).

## What makes it exploitable

- The installer or updater fetches a script or archive over HTTP, or over HTTPS without pinning a hash or signature, then executes it or extracts it as root.
- Plugin upload / "install from URL" writes into a directory the server will later import or execute, without a signature or review step (combine with file-upload and path-traversal checklists).
- `postinstall` or `setup.py` runs unexpected commands; an unsuspecting `npm install` or `pip install` as root would give the package root.
- Internal package names are not reserved on the public registry (dependency confusion) and the install path prefers a higher public version.
- Auto-update URL is attacker-influencable (SSRF + supply chain) or still points at a host the project no longer controls.
- World-writable `bin/`, plugin, or venv directories let a low-privilege user plant code that root or the service user later runs.

## Safe localhost verification

- Read the install, update, and plugin-load paths end to end. Note user, URL, signature/hash checks, and destination modes.
- Check ownership and modes of prefix, plugin, and bin directories in the lab install.
- For a packaging hook, inspect the script; do not publish typo packages or run arbitrary downloaded installers from the public internet "to see what happens."
- If auto-update is present, point a lab instance at a local HTTPS server you control and show whether unsigned bytes would be executed. Use a harmless canary archive, not malware.

## Fix pattern

- Pin artifacts by hash or signature (checksums in the repo, Sigstore/GPG for releases, lockfiles committed and verified in CI).
- Never `curl | sh`. Fetch, verify, then run a root-owned script from disk.
- Do not install dependencies as root. Ignore or audit lifecycle scripts (`npm install --ignore-scripts` in CI unless a script is explicitly needed).
- Plugin install: allowlist sources, verify signatures, extract with path containment into a non-executable staging dir, then promote. Directories the service user writes must not be executed as root.
- Reserve internal package names, use a private registry with an explicit scope, and pin versions.
