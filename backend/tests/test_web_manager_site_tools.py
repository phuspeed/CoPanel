"""Site backup, permission repair, quick PHP limits and their shared helpers.

mysqldump, php-fpm, nginx and systemctl are faked here; file system work is real
and confined to ``tmp_path``.
"""
from __future__ import annotations

import asyncio
import gzip
import io
import json
import os
import stat
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException, UploadFile

from modules.web_manager import logic, nginx_conf, ownership, php_limits, site_backup, site_ops, site_routes

ADMIN = {"id": 1, "username": "admin", "role": "superadmin", "permitted_modules": '["all"]'}
SOCK = "/run/php/php8.3-fpm.sock"


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _user(folders=(), modules=("web_manager",), name="bob"):
    return {
        "id": 2,
        "username": name,
        "role": "user",
        "permitted_modules": json.dumps(list(modules)),
        "permitted_folders": json.dumps([str(f) for f in folders]),
    }


@pytest.fixture
def web(tmp_path, monkeypatch):
    """A Debian-style nginx layout and web root that live inside ``tmp_path``."""
    available = tmp_path / "nginx" / "sites-available"
    enabled = tmp_path / "nginx" / "sites-enabled"
    www = tmp_path / "www"
    for folder in (available, enabled, www):
        folder.mkdir(parents=True)
    paths = logic.NginxPaths(str(available), str(enabled), "debian")
    monkeypatch.setattr(logic, "get_nginx_paths", lambda: paths)
    monkeypatch.setattr(logic, "detect_apache_layout", lambda: None)
    monkeypatch.setenv("COPANEL_ALLOWED_WEB_ROOTS", str(www))
    monkeypatch.setattr(site_backup, "config_dir", lambda: tmp_path / "config")

    def add(name, root, body=None):
        body = body or f"""server {{
    listen 80;
    server_name {name};
    root {root};
    location ~ \\.php$ {{ fastcgi_pass unix:{SOCK}; }}
}}
"""
        (available / f"{name}.conf").write_text(body)
        return f"{name}.conf"

    return SimpleNamespace(www=www, add=add, available=available, tmp=tmp_path)


def _make_site(web, name="blog.test", docroot=None):
    root = web.www / name
    doc = root / docroot if docroot else root
    doc.mkdir(parents=True)
    (doc / "index.php").write_text("<?php echo 1;")
    web.add(name, doc)
    return root


# ---- nginx parsing -------------------------------------------------------------

def test_nginx_parser_handles_comments_quotes_and_nesting():
    tree = nginx_conf.parse(
        'server {\n  # root /commented;\n  root "/var/www/a b";\n'
        "  location / { add_header X '};{'; }\n}\n"
    )
    server = nginx_conf.server_blocks(tree)[0]
    assert server.children("root")[0].args == ["/var/www/a b"]
    assert server.children("location")[0].args == ["/"]


@pytest.mark.parametrize("value,expected", [("1m", 1 << 20), ("2G", 2 << 30), ("0", 0), ("x", None)])
def test_nginx_sizes(value, expected):
    assert nginx_conf.parse_size(value) == expected


# ---- which folders may be touched ----------------------------------------------

@pytest.mark.parametrize(
    "path",
    ["/", "/etc", "/etc/nginx", "/home", "/home/alice", "/opt", "/opt/copanel", "/opt/copanel/config",
     "/var", "/var/www", "/var/lib/mysql", "/usr/share/nginx", "/root", "/tmp"],
)
def test_protected_roots_are_refused(path):
    assert site_ops.protected_reason(path)


def test_folders_below_a_web_root_are_allowed():
    for path in ("/var/www/example.com", "/home/alice/public_html", "/srv/sites/a"):
        assert site_ops.protected_reason(path) is None


def test_site_folder_must_be_inside_the_allowed_roots_after_symlinks(web):
    outside = web.tmp / "outside"
    outside.mkdir()
    (web.www / "link").symlink_to(outside)
    with pytest.raises(site_ops.SiteError, match="outside the allowed web roots"):
        site_ops.check_site_folder(str(web.www / "link"))


def test_symlinked_docroot_to_etc_is_refused(web):
    (web.www / "evil").symlink_to("/etc")
    web.add("evil.test", web.www / "evil")
    with pytest.raises(site_ops.SiteError, match="Refused"):
        site_ops.resolve_site("evil.test.conf", "nginx", ADMIN)


@pytest.mark.parametrize("root", ["$host", "relative/dir"])
def test_non_literal_document_root_is_refused(web, root):
    web.add("var.test", root)
    with pytest.raises(site_ops.SiteError):
        site_ops.resolve_site("var.test.conf", "nginx", ADMIN)


def test_two_document_roots_are_ambiguous(web):
    web.add("two.test", "", body="server { root /a; }\nserver { root /b; }\n")
    with pytest.raises(site_ops.SiteError, match="more than one"):
        site_ops.resolve_site("two.test.conf", "nginx", ADMIN)


@pytest.mark.parametrize("filename", ["missing.conf", "../../etc/passwd"])
def test_only_listed_vhosts_resolve(web, filename):
    with pytest.raises(site_ops.SiteError) as exc:
        site_ops.resolve_site(filename, "nginx", ADMIN)
    assert exc.value.http_status == 404


def test_laravel_public_resolves_to_the_project(web):
    root = _make_site(web, "lara.test", docroot="public")
    (root / "artisan").write_text("#!/usr/bin/env php")
    site = site_ops.resolve_site("lara.test.conf", "nginx", ADMIN)
    assert (site.document_root, site.root) == (str(root / "public"), str(root))


def test_restricted_user_needs_the_folder(web):
    root = _make_site(web)
    assert site_ops.resolve_site("blog.test.conf", "nginx", _user([root])).root == str(root)
    with pytest.raises(site_ops.SiteError) as exc:
        site_ops.resolve_site("blog.test.conf", "nginx", _user([web.www / "other"]))
    assert exc.value.http_status == 403


def test_web_identity_prefers_the_pool_that_serves_the_vhost(web, monkeypatch):
    pools = web.tmp / "php" / "8.3" / "fpm" / "pool.d"
    pools.mkdir(parents=True)
    (pools / "shop.conf").write_text(
        "[shop]\nuser = shopuser\ngroup = shopgroup\nlisten = /run/php/shop.sock\n"
        "php_admin_value[memory_limit] = 64M\n"
    )
    monkeypatch.setattr(site_ops, "FPM_POOL_GLOBS", (str(web.tmp / "php/*/fpm/pool.d/*.conf"),))
    content = "server { location ~ \\.php$ { fastcgi_pass unix:/run/php/shop.sock; } }"
    site = site_ops.Site("s.conf", "nginx", content, "s", "/x", "/x")
    assert site_ops.web_identity(site) == ("shopuser", "shopgroup")
    assert site_ops.fpm_pools()[0]["overrides"] == {"memory_limit": "64M"}


# ---- permissions ---------------------------------------------------------------

def test_apply_tree_sets_modes_and_leaves_links_alone(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("secret", "linked"):
        (outside / name).write_text("x")
        os.chmod(outside / name, 0o600)
    site = tmp_path / "site"
    (site / "sub").mkdir(parents=True)
    modes = {"index.php": 0o777, "sub/a.css": 0o600, "wp-config.php": 0o644, ".env": 0o666,
             ".env.local": 0o400, "wp-config.php.bak": 0o777}
    for name, mode in modes.items():
        (site / name).write_text("x")
        os.chmod(site / name, mode)
    os.chmod(site / "sub", 0o777)
    (site / "file_link").symlink_to(outside / "secret")
    (site / "dir_link").symlink_to(outside)
    os.link(outside / "linked", site / "hard")
    os.mkfifo(site / "pipe")

    summary = ownership.apply_tree(str(site), os.getuid(), os.getgid())

    assert not summary.errors
    assert _mode(site) == _mode(site / "sub") == 0o755
    assert _mode(site / "index.php") == _mode(site / "sub/a.css") == 0o644
    assert _mode(site / "wp-config.php") == 0o640
    assert _mode(site / ".env") == 0o640
    assert _mode(site / "wp-config.php.bak") == 0o640
    assert _mode(site / ".env.local") == 0o400
    assert _mode(outside / "secret") == 0o600
    assert _mode(outside / "linked") == 0o600
    assert summary.skipped_symlinks == 2
    assert summary.skipped_special == 1
    assert any("hard-linked" in line for line in summary.skipped)


def test_site_files_are_never_given_to_root():
    with pytest.raises(RuntimeError, match="root"):
        ownership.lookup_ids("root", "root")
    with pytest.raises(RuntimeError, match="does not exist"):
        ownership.lookup_ids("no-such-user-zz", "no-such-group-zz")


@pytest.fixture
def fake_owners(monkeypatch):
    """Tests are not root, so ownership is simulated: uid per path, chown recorded."""
    owners, changed = {}, []

    def lstat(path):
        return SimpleNamespace(st_uid=owners.get(path, 0), st_gid=owners.get(path, 0))

    monkeypatch.setattr(ownership.safe_fs, "lstat", lstat)
    monkeypatch.setattr(ownership.safe_fs, "chown_tree", lambda path, owner: changed.append((path, owner)))
    return owners, changed


def test_uploads_inherit_the_closest_site_owner(web, fake_owners):
    owners, changed = fake_owners
    root = _make_site(web)
    (root / "rootmade").mkdir()
    owners[str(root)] = 33
    ownership.inherit_site_owner([str(root / "rootmade" / "a.txt")])
    assert changed == [(str(root / "rootmade" / "a.txt"), (33, 33))]


def test_uploads_outside_websites_keep_their_owner(web, fake_owners):
    owners, changed = fake_owners
    root = _make_site(web)
    owners[str(root)] = 33
    owners[str(web.www)] = 33
    ownership.inherit_site_owner([str(web.www / "a.txt"), str(web.tmp / "b.txt")])
    assert changed == []


def test_owner_problems_never_fail_an_upload(monkeypatch):
    monkeypatch.setattr(site_ops, "site_roots", MagicMock(side_effect=ValueError("boom")))
    ownership.inherit_site_owner(["/var/www/x/a"])


def test_file_manager_upload_and_extract_call_the_owner_hook(tmp_path, monkeypatch):
    from modules.file_manager import router as files

    hook = MagicMock()
    monkeypatch.setattr(ownership, "inherit_site_owner", hook)
    monkeypatch.setattr(files, "chown_new", lambda paths, user: None)

    upload = UploadFile(filename="a.txt", file=io.BytesIO(b"hi"))
    asyncio.run(files.upload_file(path=str(tmp_path), file=upload, relative_path="d/a.txt", user=ADMIN))
    assert hook.call_args.args[0] == [str(tmp_path / "d"), str(tmp_path / "d" / "a.txt")]

    archive = tmp_path / "z.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("inner.txt", "hi")
    request = files.ExtractRequest(archive_path=str(archive), target_dir=str(tmp_path / "out"))
    asyncio.run(files.extract_item(request, user=ADMIN))
    assert str(tmp_path / "out" / "inner.txt") in hook.call_args.args[0]


# ---- backup ----------------------------------------------------------------------

class FakeJob:
    def __init__(self):
        self.lines = []

    def update(self, **_kw):
        pass

    def log(self, line, level="info"):
        self.lines.append(line)

    def cancel_requested(self):
        return False


class FakeDB:
    names = ["shopdb", "wpdb"]
    fail = False

    @staticmethod
    def get_databases():
        return [{"name": n} for n in FakeDB.names]

    @staticmethod
    def validate_mysql_db_name(name):
        return bool(name)

    @staticmethod
    def dump_database_gzip_file(name):
        if FakeDB.fail:
            raise RuntimeError("mysqldump: Got error: 1356")
        path = Path(FakeDB.tmp) / "dump.sql.gz"
        path.write_bytes(gzip.compress(b"-- dump"))
        return str(path)


@pytest.fixture
def fake_db(tmp_path, monkeypatch):
    FakeDB.tmp, FakeDB.fail = str(tmp_path), False
    monkeypatch.setattr(site_backup, "_db_manager", lambda: FakeDB)
    return FakeDB


@pytest.mark.parametrize(
    "files,expected",
    [
        ({"wp-config.php": "<?php\ndefine('DB_NAME', 'wpdb');\ndefine('DB_USER','u');\ndefine('DB_PASSWORD','p');\n"},
         {"name": "wpdb", "source": "wp-config.php"}),
        ({".env": 'DB_CONNECTION=mysql\nexport DB_DATABASE="shopdb" # main\nDB_PASSWORD=p\n'},
         {"name": "shopdb", "source": ".env"}),
        ({".env": "DB_CONNECTION=sqlite\nDB_DATABASE=/tmp/db.sqlite\n"}, None),
        ({}, None),
    ],
)
def test_database_detection_returns_only_the_name(web, files, expected):
    root = _make_site(web)
    for name, text in files.items():
        (root / name).write_text(text)
    assert site_backup.detect_database(site_ops.resolve_site("blog.test.conf", "nginx", ADMIN)) == expected


def test_detection_does_not_follow_a_config_symlink_out(web):
    root = _make_site(web)
    (web.tmp / "other.env").write_text("DB_DATABASE=theirs\n")
    (root / ".env").symlink_to(web.tmp / "other.env")
    assert site_backup.detect_database(site_ops.resolve_site("blog.test.conf", "nginx", ADMIN)) is None


def test_archive_holds_files_dump_and_vhost_and_nothing_from_outside(web, fake_db):
    root = _make_site(web)
    (web.tmp / "private.txt").write_text("OUTSIDE-SECRET")
    (root / "out_link").symlink_to(web.tmp / "private.txt")
    (root / "out_dir").symlink_to(web.tmp)
    (root / "in_link").symlink_to("index.php")
    os.link(web.tmp / "private.txt", root / "hard")
    os.mkfifo(root / "pipe")

    site = site_ops.resolve_site("blog.test.conf", "nginx", ADMIN)
    result = site_backup.build_archive(FakeJob(), site, "shopdb", "admin")

    archive, meta = site_backup.get_backup(result["backup_id"])
    assert _mode(archive) == 0o600 and _mode(archive.parent) == 0o700
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        link = tar.getmember("files/in_link")
        contents = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
    assert {"database/shopdb.sql.gz", "vhost/nginx/blog.test.conf", "files/index.php", "manifest.json"} <= set(names)
    assert link.issym() and link.linkname == "index.php"
    assert not {"files/out_link", "files/out_dir", "files/hard", "files/pipe"} & set(names)
    assert b"OUTSIDE-SECRET" not in contents
    assert result["skipped"] == 4
    assert meta["download_name"].startswith("blog.test-")
    assert not (web.tmp / "dump.sql.gz").exists()


def test_failed_dump_fails_the_job_and_leaves_nothing(web, fake_db):
    _make_site(web)
    fake_db.fail = True
    site = site_ops.resolve_site("blog.test.conf", "nginx", ADMIN)
    with pytest.raises(RuntimeError, match="Database dump of 'shopdb' failed: mysqldump"):
        site_backup.build_archive(FakeJob(), site, "shopdb", "admin")
    assert list(site_backup.backup_dir().iterdir()) == []


def test_cleanup_drops_expired_surplus_and_stale_partial_files(web):
    base = site_backup.backup_dir()
    now = time.time()

    def put(index, age):
        backup_id = f"{index:032x}"
        (base / f"{backup_id}.tar.gz").write_bytes(b"x")
        (base / f"{backup_id}.json").write_text(json.dumps({"created_at": now - age}))
        return backup_id

    expired = put(1, site_backup.TTL_SECONDS + 5)
    fresh = [put(10 + i, i) for i in range(site_backup.MAX_ARCHIVES + 2)]
    stale = base / "aaaa.tar.gz.part"
    stale.write_bytes(b"x")
    os.utime(stale, (now - site_backup.STALE_PARTIAL_SECONDS - 5,) * 2)
    building = base / "bbbb.tar.gz.part"
    building.write_bytes(b"x")

    site_backup.cleanup(now)

    left = {p.name.split(".")[0] for p in base.glob("*.tar.gz")}
    assert left == set(fresh[: site_backup.MAX_ARCHIVES])
    assert expired not in left and not stale.exists() and building.exists()


@pytest.mark.parametrize("backup_id", ["", "../../etc/passwd", "a" * 31, "g" * 32])
def test_bad_backup_ids_are_not_looked_up(web, backup_id):
    assert site_backup.get_backup(backup_id) is None


# ---- routes -----------------------------------------------------------------------

@pytest.fixture
def jobs_stub(monkeypatch):
    stub = MagicMock()
    stub.find_active.return_value = None
    stub.submit.return_value = SimpleNamespace(id="job1")
    monkeypatch.setattr(site_routes, "jobs", stub)
    monkeypatch.setattr(site_routes, "record_audit", lambda *a, **k: None)
    return stub


def test_download_ticket_only_covers_the_download_route(monkeypatch):
    from core import auth

    monkeypatch.setattr(auth, "_AUTH_DISABLED", False)
    assert auth.query_token_allowed(site_routes.BACKUP_DOWNLOAD_PATH + "/abc")
    assert not auth.query_token_allowed("/api/web_manager/sites/backup/options")

    def request(method, path):
        return SimpleNamespace(method=method, url=SimpleNamespace(path=path), state=SimpleNamespace(stream_user=ADMIN))

    good = request("GET", site_routes.BACKUP_DOWNLOAD_PATH + "/abc")
    assert site_routes.web_manager_access(good, None) == ADMIN
    for bad in (request("POST", site_routes.BACKUP_DOWNLOAD_PATH + "/abc"), request("GET", "/api/web_manager/list")):
        with pytest.raises(Exception) as exc:
            site_routes.web_manager_access(bad, None)
        assert getattr(exc.value, "status_code", None) == 401


def test_backup_options_hide_databases_without_that_module(web, fake_db):
    root = _make_site(web)
    (root / ".env").write_text("DB_DATABASE=shopdb\nDB_PASSWORD=hunter2\n")
    full = site_routes.backup_options("blog.test.conf", "nginx", ADMIN)
    assert full["detected"]["name"] == "shopdb" and full["databases"] == ["shopdb", "wpdb"]
    limited = site_routes.backup_options("blog.test.conf", "nginx", _user([root]))
    assert limited["detected"] is None and limited["databases"] == []
    assert "hunter2" not in json.dumps([full, limited])


def test_start_backup_checks_database_access_and_name(web, fake_db, jobs_stub):
    root = _make_site(web)

    def start(database, user):
        body = site_routes.BackupRequest(filename="blog.test.conf", database=database)
        return asyncio.run(site_routes.start_backup(body, user))

    for database, user, status in (("shopdb", _user([root]), 403), ("mysql", ADMIN, 400)):
        with pytest.raises(HTTPException) as exc:
            start(database, user)
        assert exc.value.status_code == status
    jobs_stub.submit.assert_not_called()

    assert start(None, _user([root]))["job_id"] == "job1"
    jobs_stub.find_active.return_value = "job1"
    with pytest.raises(HTTPException) as exc:
        start(None, ADMIN)
    assert exc.value.status_code == 409


def test_download_is_limited_to_the_owner_or_a_superadmin(web, fake_db, monkeypatch):
    monkeypatch.setattr(site_routes, "record_audit", lambda *a, **k: None)
    root = _make_site(web)
    site = site_ops.resolve_site("blog.test.conf", "nginx", ADMIN)
    backup_id = site_backup.build_archive(FakeJob(), site, None, "bob")["backup_id"]

    for user in (ADMIN, _user([root])):
        response = site_routes.download_backup(backup_id, user)
        assert response.headers["cache-control"] == "no-store"
        assert "attachment" in response.headers["content-disposition"]
    for user, status in ((_user([root], name="eve"), 404), (_user([web.www / "other"]), 403)):
        with pytest.raises(HTTPException) as exc:
            site_routes.download_backup(backup_id, user)
        assert exc.value.status_code == status


def test_fix_permissions_requires_the_confirmed_folder(web, jobs_stub, monkeypatch):
    root = _make_site(web)
    monkeypatch.setattr(site_ops, "web_identity", lambda site: ("web", "web"))
    monkeypatch.setattr(ownership, "lookup_ids", lambda u, g: (os.getuid(), os.getgid()))

    def fix(folder):
        body = site_routes.FixPermissionsRequest(filename="blog.test.conf", expected_folder=folder)
        return asyncio.run(site_routes.fix_permissions(body, ADMIN))

    with pytest.raises(HTTPException) as exc:
        fix("/etc")
    assert exc.value.status_code == 409
    assert fix(str(root))["job_id"] == "job1"
    os.chmod(root / "index.php", 0o777)
    result = asyncio.run(jobs_stub.submit.call_args.kwargs["handler"](FakeJob()))
    assert result["files"] == 1 and _mode(root / "index.php") == 0o644


# ---- PHP limits --------------------------------------------------------------------

def test_ini_edit_changes_only_global_active_lines():
    text = (
        "[PHP]\n;memory_limit = 1M\nmemory_limit = 128M\nupload_max_filesize=2M\n"
        "[PATH=/var/www/a]\nmemory_limit = 999M\n"
    )
    wanted = {"memory_limit": "256M", "upload_max_filesize": "64M", "post_max_size": "72M"}
    updated = php_limits.set_ini_values(text, wanted)
    assert ";memory_limit = 1M\n" in updated
    assert "memory_limit = 999M\n" in updated
    assert updated.startswith("[PHP]\npost_max_size = 72M\n")
    assert php_limits.read_ini_values(updated)["memory_limit"] == "256M"


def _plan(text, body_mb=72, **kw):
    return php_limits.plan_nginx_edit(text, {site_ops.normalize_endpoint("unix:" + SOCK)}, {}, body_mb, 60, **kw)


def test_nginx_limit_is_added_raised_and_never_lowered():
    base = "server {\n    %s\n    location ~ \\.php$ { fastcgi_pass unix:" + SOCK + "; }\n}\n"
    added, matched, _ = _plan(base % "")
    assert matched and "client_max_body_size 72M;" in added
    raised, _, _ = _plan(base % "client_max_body_size 1m;")
    assert "client_max_body_size 72M;" in raised and "1m" not in raised
    for big in ("client_max_body_size 500M;", "client_max_body_size 0;"):
        assert _plan(base % big)[0] is None
    assert _plan(base % "", http_body="1g")[0] is None


def test_nginx_leaves_other_php_versions_alone_and_reports_short_timeouts():
    other = "server { location / { fastcgi_pass unix:/run/php/php7.4-fpm.sock; } }"
    assert _plan(other) == (None, False, None)
    mine = "server { location / { fastcgi_pass unix:" + SOCK + "; } }"
    assert php_limits.plan_nginx_edit(mine, {"unix:" + SOCK}, {}, 1, 300)[2] == 60


@pytest.mark.parametrize(
    "values", [(0, 256, 60), (64, 16, 60), (64, 256, 5), (64, 256, 999999), ("64", 256, 60), (True, 256, 60)]
)
def test_out_of_range_limits_are_rejected(values):
    with pytest.raises(ValueError, match="whole number"):
        php_limits.apply_limits("8.3", *values)


@pytest.fixture
def php(web, monkeypatch):
    ini = web.tmp / "php.ini"
    ini.write_text("[PHP]\nupload_max_filesize = 2M\npost_max_size = 8M\nmemory_limit = 128M\nmax_execution_time = 30\n")
    calls, failing = [], set()

    def run(cmd, timeout, **kw):
        calls.append(list(cmd))
        code = 1 if failing.intersection(cmd) else 0
        return subprocess.CompletedProcess(cmd, code, "", "bad config" if code else "")

    monkeypatch.setattr(logic, "php_fpm_ini_path", lambda v: ini)
    monkeypatch.setattr(logic, "php_fpm_unit", lambda v: f"php{v}-fpm")
    monkeypatch.setattr(logic, "detect_php_fpm_socket", lambda v: SOCK)
    monkeypatch.setattr(logic, "nginx_reload_test", MagicMock())
    monkeypatch.setattr(php_limits, "_fpm_binary", lambda v: "php-fpm8.3")
    monkeypatch.setattr(php_limits, "effective_values", lambda v: {})
    monkeypatch.setattr(php_limits.sysexec, "run", run)
    monkeypatch.setattr(php_limits.shutil, "which", lambda name: f"/usr/sbin/{name}")
    monkeypatch.setattr(php_limits, "NGINX_ROOT", str(web.tmp / "nginx"))
    monkeypatch.setattr(site_ops, "FPM_POOL_GLOBS", ())
    monkeypatch.setattr(site_ops, "shared_nginx_upstreams", lambda: {})
    return SimpleNamespace(ini=ini, calls=calls, failing=failing)


def test_apply_limits_writes_reloads_and_raises_nginx(web, php):
    _make_site(web)
    result = php_limits.apply_limits("8.3", 64, 256, 45)
    assert result["values"] == {"upload_mb": 64, "post_mb": 72, "memory_mb": 256, "max_execution_time": 45}
    assert "upload_max_filesize = 64M" in php.ini.read_text()
    assert ["systemctl", "reload-or-restart", "php8.3-fpm"] in php.calls
    assert result["nginx_updated"] == ["blog.test.conf"]
    assert "client_max_body_size 72M;" in (web.available / "blog.test.conf").read_text()


@pytest.mark.parametrize("step", ["-t", "reload-or-restart"])
def test_php_ini_is_restored_when_php_fpm_rejects_it(web, php, step):
    before = php.ini.read_text()
    php.failing.add(step)
    with pytest.raises(RuntimeError, match="bad config"):
        php_limits.apply_limits("8.3", 64, 256, 45)
    assert php.ini.read_text() == before


def test_vhost_is_restored_when_nginx_rejects_the_change(web, php):
    _make_site(web)
    before = (web.available / "blog.test.conf").read_text()
    logic.nginx_reload_test.side_effect = subprocess.CalledProcessError(1, "nginx", stderr="emerg: broken")
    result = php_limits.apply_limits("8.3", 64, 256, 45)
    assert (web.available / "blog.test.conf").read_text() == before
    assert result["nginx_updated"] == []
    assert result["warnings"][0] == {"code": "nginx_failed", "detail": "emerg: broken"}


def test_limits_reject_unsupported_versions():
    with pytest.raises(HTTPException) as exc:
        site_routes.get_php_limits("8.3; rm -rf /")
    assert exc.value.status_code == 400


# ---- Site Wizard ------------------------------------------------------------------

def test_site_wizard_ownership_refuses_protected_folders(monkeypatch):
    from modules.site_wizard import logic as wizard

    apply_tree = MagicMock()
    monkeypatch.setattr(ownership, "apply_tree", apply_tree)
    for path in ("/etc", "/var/www", "/home/alice", "/opt/copanel"):
        with pytest.raises(RuntimeError, match="Refusing"):
            wizard._apply_site_ownership(path, "8.3")
    apply_tree.assert_not_called()


def test_site_wizard_passes_a_real_user_to_create_site(tmp_path, monkeypatch):
    """Calling the route function without ``user`` handed it the ``Depends`` object."""
    from modules.site_wizard import logic as wizard

    root = str(tmp_path / "site")
    create_site = MagicMock(return_value={"status": "success"})
    monkeypatch.setattr(wizard, "_validate_doc_root", lambda *a, **k: root)
    monkeypatch.setattr(wizard, "_ensure_stack", lambda *a, **k: "")
    monkeypatch.setattr(wizard, "_apply_site_ownership", lambda *a, **k: "www-data")
    monkeypatch.setattr(wizard, "_http_verify", lambda *a, **k: {"reachable": True, "status_line": "200"})
    monkeypatch.setattr(wizard, "_deploy_template_app", lambda *a, **k: {"status": "success"})
    monkeypatch.setattr("modules.ssl_manager.logic.SSLManager.find_nginx_vhost_path", lambda *a: None)
    monkeypatch.setattr("modules.web_manager.router.create_site", create_site)

    request = wizard.WizardRequest(
        domain="example.com", document_root=root, template_id="static", requested_by=ADMIN
    )
    wizard._run_wizard_sync(FakeJob(), request)

    assert create_site.call_args.kwargs["user"] == ADMIN
