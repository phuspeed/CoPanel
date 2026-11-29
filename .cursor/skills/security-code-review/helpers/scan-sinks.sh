#!/usr/bin/env bash
# Targeted sink triage for the security-code-review skill.
# Usage: scan-sinks.sh <repo-root> [output-dir]
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <repo-root> [output-dir]" >&2
  exit 2
fi

REPO=$(cd "$1" && pwd)
STAMP=$(date +%Y%m%d-%H%M%S)
OUT=${2:-$(pwd)/scan-out/$STAMP}
mkdir -p "$OUT"

HERE=$(cd "$(dirname "$0")" && pwd)
RULES="$HERE/semgrep-rules.yaml"

# Common generated / third-party trees — do not spend tokens or scan time here.
GLOBS=(
  --hidden
  --glob '!.git/**'
  --glob '!**/node_modules/**'
  --glob '!**/.venv/**'
  --glob '!**/venv/**'
  --glob '!**/vendor/**'
  --glob '!**/dist/**'
  --glob '!**/build/**'
  --glob '!**/coverage/**'
  --glob '!**/.next/**'
  --glob '!**/__pycache__/**'
  --glob '!**/*.min.js'
  --glob '!**/package-lock.json'
  --glob '!**/yarn.lock'
  --glob '!**/pnpm-lock.yaml'
  --glob '!**/poetry.lock'
)

rg_class() {
  local name=$1
  shift
  local dest="$OUT/${name}.rg.txt"
  # rg exits 1 when there are no matches, 2 on real errors.
  set +e
  rg -n -S --no-heading "${GLOBS[@]}" "$@" "$REPO" > "$dest" 2>"$OUT/${name}.rg.err"
  local rc=$?
  set -e
  if [[ $rc -eq 0 ]]; then
    local n
    n=$(wc -l < "$dest" | tr -d ' ')
    echo "$name  $n hits  $dest"
  elif [[ $rc -eq 1 ]]; then
    rm -f "$dest"
    echo "$name  0 hits"
  else
    echo "$name  rg error (exit $rc) — see $OUT/${name}.rg.err" >&2
    return "$rc"
  fi
}

echo "Repo: $REPO"
echo "Out:  $OUT"
echo

rg_class command-injection-rce \
  -e 'os\.system' -e 'os\.popen' -e 'os\.exec' -e 'os\.spawn' \
  -e 'subprocess\.' -e 'shell\s*=\s*True' \
  -e 'asyncio\.create_subprocess_shell' -e 'pty\.spawn' \
  -e 'child_process' -e 'execSync' -e 'execFile' \
  -e '\beval\s*\(' -e '\bexec\s*\(' -e 'new Function' \
  -e 'vm\.runIn' -e 'compile\s*\(' \
  -e '\bsystem\s*\(' -e 'passthru' -e 'shell_exec' -e 'proc_open' \
  -e 'popen\s*\(' -e 'create_function' -e 'preg_replace\s*\(.*/e' \
  -e '\bsudo\b' -e 'pkexec' -e 'Runtime\.getRuntime\(\)\.exec'

rg_class path-traversal-file-ops \
  -e 'os\.path\.join' -e 'path\.join' -e 'path\.resolve' \
  -e 'send_file' -e 'FileResponse' -e 'sendFile' \
  -e 'zipfile' -e 'tarfile' -e 'ZipArchive' -e 'adm-zip' \
  -e 'extractall' -e 'extract\(' \
  -e '\binclude\b' -e 'include_once' -e 'require_once' \
  -e 'file_get_contents' -e 'createReadStream' \
  -e 'shutil\.(copy|move|unpack)'

rg_class file-upload \
  -e 'UploadFile' -e 'request\.files' -e 'secure_filename' \
  -e '\bmulter\b' -e 'busboy' -e 'formidable' -e 'express-fileupload' \
  -e '\$_FILES' -e 'move_uploaded_file' \
  -e 'fastify-multipart' -e 'multipart' \
  -e 'plugin.?upload' -e 'theme.?upload'

rg_class ssti-deserialization \
  -e 'render_template_string' -e 'from_string' -e 'jinja2\.Template' \
  -e 'Template\s*\(' -e 'ejs\.render' -e 'handlebars\.compile' \
  -e 'pug\.render' -e 'nunjucks\.renderString' \
  -e 'pickle\.loads?' -e 'yaml\.load' -e 'yaml\.unsafe_load' \
  -e 'marshal\.loads' -e 'jsonpickle' -e '\bdill\b' \
  -e 'unserialize\s*\(' -e 'ObjectInputStream' -e 'BinaryFormatter' \
  -e 'Marshal\.load' -e 'node-serialize' -e 'js-yaml'

rg_class sqli-nosqli \
  -e 'cursor\.execute' -e 'executemany' -e 'text\s*\(' \
  -e 'whereRaw' -e 'orderByRaw' -e '\$queryRaw' -e 'RawSQL' \
  -e '\.extra\s*\(' -e '\.raw\s*\(' -e 'knex\.raw' \
  -e 'Sequelize\.literal' -e 'mysqli_query' -e 'PDO::query' \
  -e 'wpdb->query' -e '\$where' -e '\$queryRawUnsafe' \
  -e 'find\(\s*req\.(body|query)'

rg_class auth-jwt-session \
  -e 'jwt\.decode' -e 'jwt\.verify' -e 'verify_signature' \
  -e 'algorithms\s*=' -e 'OAuth2PasswordBearer' \
  -e 'is_admin' -e 'isAdmin' -e 'password_reset' \
  -e 'login_required' -e 'PermissionRequired' \
  -e '\bkid\b' -e '\bjku\b' -e 'jwks' \
  -e 'SessionMiddleware' -e 'jsonwebtoken'

rg_class privilege-escalation \
  -e 'NOPASSWD' -e 'sudoers' -e '/var/run/docker\.sock' \
  -e 'docker\.from_env' -e 'privileged\s*[:=]\s*true' \
  -e 'hostNetwork' -e 'hostPID' -e 'cap_add' \
  -e 'chmod\s+.*[+]s' -e 'chmod\s+47' -e 'os\.setu?id' \
  -e 'seteuid' -e 'systemctl' -e 'pkexec' \
  -e 'ExecStart' -e 'crontab' -e 'cron\.d'

rg_class ssrf \
  -e 'requests\.(get|post|request|put|head)' \
  -e 'urllib\.request' -e 'urlopen' -e 'httpx\.(get|post|request)' \
  -e 'aiohttp' -e 'wp_remote_get' -e 'curl_exec' \
  -e '\bfetch\s*\(' -e '\baxios\.' -e '\bgot\(' \
  -e 'webhook' -e 'downloadFrom' -e 'remotePatterns' \
  -e '169\.254\.169\.254'

rg_class xss-admin-takeover \
  -e '\|safe' -e 'mark_safe' -e 'Markup\s*\(' \
  -e 'dangerouslySetInnerHTML' -e 'innerHTML' -e 'insertAdjacentHTML' \
  -e 'document\.write' -e 'v-html' -e '\{!!' \
  -e '<%-' -e '\{\{\{'

rg_class supply-chain-install \
  -e 'curl .+\|\s*(sudo\s+)?(ba)?sh' \
  -e 'wget .+\|\s*(sudo\s+)?(ba)?sh' \
  -e 'postinstall' -e 'preinstall' -e 'post-install-cmd' \
  -e 'postinst' -e 'preinst' \
  -e 'pip install' -e 'npm exec' -e '\bnpx\b' \
  -e 'chmod\s+777' -e 'install\.sh' -e 'setup\.sh'

echo
if command -v semgrep >/dev/null 2>&1; then
  if [[ -f "$RULES" ]]; then
    echo "Running local Semgrep rules (offline flags, no registry)..."
    SEMGREP_SEND_METRICS=off semgrep scan \
      --config "$RULES" \
      --metrics=off --oss-only --disable-version-check \
      --json --output "$OUT/semgrep.json" \
      --quiet --jobs 4 --timeout 20 \
      "$REPO" || true
    python3 - << PY
import json, os
from collections import Counter
p = os.environ.get("SEMGREP_JSON") or "$OUT/semgrep.json"
try:
    data = json.loads(open(p, encoding="utf-8").read())
except Exception as e:
    print(f"Semgrep JSON not readable: {e}")
    raise SystemExit(0)
results = data.get("results") or []
print(f"Semgrep  {len(results)} findings  {p}")
c = Counter(r.get("check_id") for r in results)
for k, n in c.most_common():
    print(f"  {n:4d}  {k}")
PY
  else
    echo "Semgrep rules file missing: $RULES" >&2
  fi
else
  echo "semgrep not on PATH; skipped. Install with: uv tool install semgrep"
fi

{
  echo "security-code-review sink scan"
  echo "repo: $REPO"
  echo "out:  $OUT"
  echo
  echo "=== ripgrep ==="
  for f in "$OUT"/*.rg.txt; do
    [[ -e $f ]] || continue
    printf "%5s  %s\n" "$(wc -l < "$f" | tr -d ' ')" "$(basename "$f")"
  done
  if [[ -f $OUT/semgrep.json ]]; then
    echo
    echo "=== semgrep ==="
    echo "json: $OUT/semgrep.json"
  fi
  echo
  echo "These are candidates, not confirmed findings. Continue with the checklists."
} > "$OUT/SUMMARY.txt"

echo
echo "Wrote $OUT/SUMMARY.txt"
