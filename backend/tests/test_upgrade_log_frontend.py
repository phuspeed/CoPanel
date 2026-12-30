import json
import shutil
import subprocess
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
ESBUILD = FRONTEND / "node_modules" / ".bin" / "esbuild"


@pytest.mark.skipif(not shutil.which("node") or not ESBUILD.exists(), reason="frontend dependencies not installed")
def test_upgrade_log_and_file_manager_response_handling(tmp_path):
    entry = tmp_path / "entry.ts"
    modules = [FRONTEND / "src/lib/stripAnsi", FRONTEND / "src/modules/file_manager/requests"]
    entry.write_text(" ".join("export * from " + json.dumps(str(x)) + ";" for x in modules), encoding="utf-8")
    out = tmp_path / "bundle.cjs"
    subprocess.run(
        [str(ESBUILD), str(entry), "--bundle", "--platform=node", "--format=cjs", "--outfile=" + str(out)],
        check=True, capture_output=True, text=True,
    )
    script = r"""
const assert = require('assert');
global.localStorage = { value: 'vi', getItem() { return this.value; } };
const m = require(process.argv[1]);
(async () => {
  const E = String.fromCharCode(27), N = String.fromCharCode(10), B = String.fromCharCode(92);
  const clean = ' [ok] Installing system dependencies' + N + '  Cài đặt xong [1] [abc]' + N;
  const raw = ' ' + E + '[1;35m●' + E + '[0m ' + E + '[1mInstalling system dependencies.' + E + '[0m' + String.fromCharCode(13) + N;
  assert.equal(m.stripAnsi(raw), ' ● Installing system dependencies.' + N);
  assert.equal(m.stripAnsi(E + '[1;34m➜' + E + '[0m start' + E + '[K'), '➜ start');
  assert.equal(m.stripAnsi('[1;34mstart[0m'), 'start');
  assert.equal(m.stripAnsi(B + '033[1;34mstart' + B + '033[0m'), 'start');
  assert.equal(m.stripAnsi(B + 'x1b[0mstart'), 'start');
  assert.equal(m.stripAnsi(E + ']0;title' + String.fromCharCode(7) + 'hello' + String.fromCharCode(155) + '31m!' + String.fromCharCode(155) + '0m'), 'hello!');
  assert.equal(m.stripAnsi('done' + E + '[1;3'), 'done');
  assert.equal(m.stripAnsi(clean), clean);

  const php = '<?php echo "xin chào 😀"; ?>';
  assert.equal(Buffer.from(m.encodeFileContent(php), 'base64').toString('utf8'), php);

  const html = () => new Response('<!DOCTYPE html><html>blocked</html>', {status: 403, headers: {'content-type': 'text/html'}});
  await assert.rejects(m.readFileJson(html()), e => e.message.includes('HTTP 403') && e.message.includes('Máy chủ') && !e.message.includes('DOCTYPE'));
  localStorage.value = 'en';
  await assert.rejects(m.readFileJson(html()), /HTTP 403.*firewall/);
  await assert.rejects(m.checkDownload(html()), /HTTP 403/);
  await assert.rejects(m.checkDownload(new Response('<!DOCTYPE html>', {headers: {'content-type': 'text/html'}})), /HTTP 200/);
  await m.checkDownload(new Response('data', {headers: {'content-type': 'application/octet-stream', 'content-disposition': 'attachment'}}));
  assert.deepEqual(await m.readFileJson(new Response('{"status":"success"}')), {status: 'success'});

  let seen;
  global.fetch = async (url, init) => { seen = {url, init}; return new Response('{}'); };
  for (const action of ['read', 'download', 'list', 'search']) {
    await m.fileRequest(action, {path: '/var/www/site/wp-config.php'});
    assert.equal(seen.url, '/api/file_manager/' + action);
    assert.equal(seen.init.method, 'POST');
    assert.equal(JSON.parse(seen.init.body).path, '/var/www/site/wp-config.php');
  }
})().catch(e => { console.error(e); process.exit(1); });
"""
    res = subprocess.run(["node", "-e", script, str(out)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr or res.stdout
