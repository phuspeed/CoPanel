# Privilege escalation (app admin and host root)

In-scope in two layers:

1. **Application:** a normal user can perform admin actions or become admin (also covered by `auth-jwt-session.md` and broken function-level authorization).
2. **Host:** the panel or app user can become root, or a web request can cause a root-run helper to execute attacker-controlled commands or overwrite root-owned files. This is the usual Linux control-panel path.

## Sinks to grep

**Python / Node / PHP / app code:** `sudo`, `pkexec`, `gksudo`, `doas`, `os.seteuid`, `os.setuid`, `geteuid`, Docker SDK (`docker.from_env`, `unix://var/run/docker.sock`), `privileged=True`, bind mounts of `/`, `/etc`, `/var/run/docker.sock`, helpers that call `systemctl`, `iptables`, `mount`, `useradd`, `chmod`, `chown`, `passwd`.

**Shell / packaging:** `sudoers`, `NOPASSWD`, `install.sh`, `postinst`, `*.service`, `ExecStart`, `crontab`, `cron.d`, `chmod 4777` / `u+s`, setuid binaries shipped in the package, `chown` of application dirs to a less-privileged user after dropping a root script there.

**Ops artifacts:** `docker-compose.yml` / Kubernetes manifests (`privileged`, `hostNetwork`, `hostPID`, `volume: /var/run/docker.sock`), polkit rules, `Capabilities=`, passwordless SSH keys installed by the panel.

Search the packaged filesystem, not only app source: `usr/lib/systemd`, `etc/sudoers.d`, `etc/cron*`, `etc/polkit-1`.

## What makes it exploitable

- A web or API handler runs `sudo` (or a setuid helper) with user-influenced arguments, environment, or a script path.
- Sudoers uses wildcards (`systemctl *`, `python /opt/panel/scripts/*`) or points at a file in a directory writable by the panel user (or world-writable).
- A systemd unit or cron job runs as root but `ExecStart` / the script / a config it `source`s is writable by the app user. PATH or `IFS` hijack in a root shell script that calls bare command names.
- The app user can talk to Docker (group membership or a writable socket) and can therefore start a privileged container or mount the host.
- Setuid helpers do not sanitize argv/env, or they pass through to a shell.
- Install or backup scripts copy attacker-controlled archives over `/etc` or `/usr` as root.
- An unprivileged route triggers a root background job (certificate issue, firewall edit, plugin install) without a later authorization check.

A finding that already requires an interactive root shell adds little and is usually out of scope.

## Safe localhost verification

- Inventory first (read-only): `find` for setuid/setgid; list `sudoers` and `sudoers.d`; inspect unit files and the ownership/mode of every path they execute; `ls -l /var/run/docker.sock`; check group membership of the lab service user.
- `sudo -l` as the lab panel user if that account exists. Do not guess passwords for other users.
- To prove a writable root-run path, show the mode/owner and a dry-run of what the unit would execute. If you need a live canary on a disposable lab, change only a lab-owned canary script that the unit already points at — never install a persistent backdoor or new sudoers rule.
- Stop once you have shown "this user can cause root to run this command or overwrite this root file." Do not proceed to host persistence.

## Fix pattern

- Run the web UI as an unprivileged user. Put privileged operations in a small, root-owned daemon or Polkit helper with a fixed argv schema and no shell.
- Sudoers: exact binary paths, no wildcards, no writable intermediates; `Defaults env_reset`. Scripts and unit `ExecStart` paths must be root-owned, not group-writable.
- Do not expose the Docker socket to the app user. Avoid `privileged` and host mounts. Drop capabilities.
- Prefer capabilities or a dedicated group over setuid. Audit installers so they never leave world-writable roots or copy user archives into system dirs as root.
