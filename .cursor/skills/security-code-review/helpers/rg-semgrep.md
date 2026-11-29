# rg and Semgrep cheat sheet

Run everything from the skill's `helpers/` directory, or pass absolute paths. Default to **local, offline** tools. Do not use Semgrep registry packs (`p/default`, `p/owasp-top-ten`, …) unless the user explicitly asks.

## One-shot scan

```bash
helpers/scan-sinks.sh /path/to/repo          # writes ./scan-out/<timestamp>/
helpers/scan-sinks.sh /path/to/repo /tmp/out  # explicit output dir
```

The script:

1. Runs ripgrep recipes per vulnerability class, skipping `.git`, `node_modules`, vendor, virtualenvs, and common build dirs.
2. If `semgrep` is on `PATH`, runs `helpers/semgrep-rules.yaml` with `--metrics=off --oss-only --disable-version-check`.
3. Writes `SUMMARY.txt` plus one hits file per class.

It does not prove exploitability. Treat hits as the candidate list for the checklists.

## Manual rg (when you need a narrower pass)

```bash
rg -n --hidden -g '!.git/**' -g '!node_modules/**' -g '!**/dist/**' \
   -g '!**/.venv/**' -g '!**/vendor/**' \
   -e 'os\\.system|subprocess\\.|shell=True|child_process|shell_exec|passthru' \
   /path/to/repo
```

Add `-g '*.py'` (or `.ts`, `.js`, `.php`, `.sh`) when the first pass is noisy. Search install and unit files explicitly:

```bash
rg -n -g '*.service' -g 'sudoers*' -g 'install*.sh' -g 'postinst' \
   -e 'NOPASSWD|docker\\.sock|chmod\\s+.*[us]\\+s|curl .+\\|\\s*(ba)?sh' \
   /path/to/repo
```

## Semgrep (local rules only)

```bash
semgrep scan \
  --config /path/to/helpers/semgrep-rules.yaml \
  --metrics=off --oss-only --disable-version-check \
  --json --output semgrep.json \
  --quiet --jobs 4 --timeout 20 \
  /path/to/repo
```

`SEMGREP_SEND_METRICS=off` is a good extra belt. This command talks to the registry only if you change `--config` to a `p/...` pack — don't.

## After the scan

- Open `SUMMARY.txt`, then the class files with the most hits.
- For each hit, Read the file around the match and trace callers. Do not load the whole repo.
- Record coverage even when a class comes back clean.
