# Command injection and RCE

In-scope when attacker-controlled data can make the server run OS commands, evaluate code, or otherwise take over the process. Also cover argument injection (option smuggling into a trusted CLI) when it yields file write, unexpected execution, or privilege change.

## Sinks to grep

**Python:** `os.system`, `os.popen`, `os.exec`, `os.spawn`, `subprocess` (`shell=True`, or `Popen` with a string), `commands.getoutput`, `pty.spawn`, `asyncio.create_subprocess_shell`, `eval(`, `exec(`, `compile(`, `ctypes`.

**Node/TS:** `child_process.exec`, `execSync`, `execFile` with a shell, `spawn(..., {shell:true})`, `eval(`, `new Function(`, `vm.runIn`, `require(` of a user path.

**Shell:** unquoted expansions (`$VAR`, `$@`, `` `cmd` ``), `eval`, `xargs` without `-0`, `find -exec` of user paths, `systemctl`/`service` wrappers called from the app.

**PHP:** `exec`, `system`, `passthru`, `shell_exec`, backticks, `popen`, `proc_open`, `eval`, `assert`, `preg_replace` with `/e`, `create_function`.

Also search for wrappers: `ansible`, `git`, `tar`, `rsync`, `ffmpeg`, `convert`, `exiftool`, `wkhtml`, `latex`, `npm`, `docker`, `kubectl` invoked with user-supplied arguments.

## What makes it exploitable

- User or plugin input is concatenated into a shell string, or a list-form exec still lets the operand start with `-` / `--` and pick a dangerous option (argument injection).
- A denylist of metacharacters is the only control (easy to bypass; not a fix).
- An end-of-options marker (`--`) is missing, comes after the operand, or a later parser re-tokenizes the line.
- Config, response-file, or `--flag=file` options let the attacker point a trusted binary at attacker-controlled content.
- Frontend validation is the only check; the API or job queue still accepts the payload.

Not exploitable when the process API takes a fixed argv array, operands are allowlisted and cannot start with an option prefix, and `--` is placed correctly in every parser that will see the line.

## Safe localhost verification

- Prefer reading the final argv or shell string from logs or a thin wrapper before running anything.
- If you must execute in the lab, use a unique canary such as writing `/tmp/rev-canary-<id>` or echoing a token into a lab-only file. Do not open a reverse shell or call out to an external callback service.
- Confirm the process user (`id`) only as far as needed to judge later privilege-escalation work.
- For argument injection, show that a crafted operand selected a real option (for example a config path) compared with a literal-operand control.
- Clean up canary files.

## Fix pattern

- Use list-form process APIs (`subprocess.run([cmd, arg], shell=False)` / `execFile` / `posix_spawn`) with a fixed binary path.
- Put `--` before untrusted operands when every downstream parser honors it.
- Allowlist operands against the target CLI's grammar; never rely on a generic metacharacter denylist.
- Keep config and output paths in trusted code, not in request parameters.
- Re-check authorization at the privileged operation the CLI performs.
