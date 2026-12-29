"""Regression tests for 1.1.26 integration fixes."""
from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[2]
UNINSTALL_SH = REPO / "scripts" / "uninstall.sh"


def _make_stub_crontab(stub_dir: Path, backing_file: Path) -> Path:
    stub_dir.mkdir(parents=True, exist_ok=True)
    script = stub_dir / "crontab"
    script.write_text(
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
store = Path({str(backing_file)!r})
if sys.argv[1:] == ["-l"]:
    if not store.exists():
        sys.stderr.write("no crontab for root" + chr(10))
        sys.exit(1)
    sys.stdout.write(store.read_text(encoding="utf-8"))
elif sys.argv[1:] == ["-"]:
    store.write_text(sys.stdin.read(), encoding="utf-8")
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_cron_runner_restore_crontab_and_uninstall(tmp_path):
    from modules.cron_manager import runner

    home = tmp_path / "opt" / "copanel"
    cfg = home / "config"
    cfg.mkdir(parents=True)
    db_path = cfg / "cron_manager.db"
    runner_copy = cfg / "cron_runner.py"
    runner_copy.write_bytes(Path(runner.__file__).read_bytes())

    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE cron_jobs (
            id TEXT PRIMARY KEY,
            minute TEXT NOT NULL,
            hour TEXT NOT NULL,
            day TEXT NOT NULL,
            month TEXT NOT NULL,
            weekday TEXT NOT NULL,
            command TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO cron_jobs VALUES (?, ?, ?, ?, ?, ?, ?, 1, '2026-01-01', '2026-01-01')",
        ("job-1", "*/5", "*", "*", "*", "*", "echo hi % stdin-line"),
    )
    conn.commit()
    conn.close()

    backing = tmp_path / "crontab.txt"
    backing.write_text(
        "SHELL=/bin/bash\n"
        "0 2 * * * /usr/local/bin/custom-job\n"
        "# BEGIN COPANEL CRON\n"
        "# hand note inside block\n"
        f"*/5 * * * * /usr/bin/python3 -I -S {runner_copy} job-1 # copanel-id=job-1\n"
        "# END COPANEL CRON\n"
        "# BEGIN COPANEL SSL\n"
        "30 3 * * * /usr/bin/python3 /opt/copanel/ssl.py\n"
        "# END COPANEL SSL\n",
        encoding="utf-8",
    )
    stub_bin = tmp_path / "bin"
    _make_stub_crontab(stub_bin, backing)

    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
        "COPANEL_UNINSTALL_ROOT": str(tmp_path),
        "COPANEL_UNINSTALL_MODE": "1",
    }
    res = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not home.exists(), "uninstall should remove CoPanel home"

    restored = backing.read_text(encoding="utf-8")
    assert "cron_runner.py" not in restored, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "*/5 * * * * echo hi % stdin-line # copanel-id=job-1" in restored
    assert "SHELL=/bin/bash" in restored
    assert "0 2 * * * /usr/local/bin/custom-job" in restored
    assert "# hand note inside block" in restored
    assert "# BEGIN COPANEL SSL" in restored


def test_cron_parse_manual_lines_skips_ssl_block():
    from modules.cron_manager import logic as cron_logic

    raw = (
        "0 1 * * * /usr/bin/manual-task\n"
        "# BEGIN COPANEL SSL\n"
        "30 3 * * * /usr/bin/python3 /opt/copanel/backend/modules/ssl_manager/run_renew.py\n"
        "# END COPANEL SSL\n"
        "# BEGIN COPANEL BACKUP\n"
        "0 4 * * * /usr/bin/python3 /opt/copanel/backend/modules/backup_manager/run_sync.py 1\n"
        "# END COPANEL BACKUP\n"
    )
    manual = cron_logic._parse_manual_lines(raw)
    assert len(manual) == 1
    assert manual[0]["command"] == "/usr/bin/manual-task"


def test_backup_and_ssl_crontab_writers_abort_on_read_failure(tmp_path, monkeypatch):
    monkeypatch.setenv('COPANEL_TEST_CONFIG_DIR', str(tmp_path))
    from modules.backup_manager import logic as bm_logic
    from modules.backup_manager.logic import ProfileManager
    from modules.ssl_manager import auto_renew as ssl_ar
    from modules.ssl_manager.auto_renew import AutoRenewManager
    monkeypatch.setattr(bm_logic, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(ssl_ar, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(ssl_ar, "CONFIG_DIR", tmp_path / "cfg")

    failed = subprocess.CompletedProcess(["crontab", "-l"], 1, stdout=b"", stderr=b"cron spool unreadable")

    with patch("core.cron_system.subprocess.run", return_value=failed) as m_run, \
         patch.object(ProfileManager, "get_profiles", return_value=[]), \
         patch.object(ProfileManager, "get_rclone_config_path", return_value=tmp_path / "rclone.conf"):
        with pytest.raises(RuntimeError, match="cron spool unreadable"):
            ProfileManager.sync_crontab()
        assert m_run.call_count == 1  # never called crontab -

    with patch("core.cron_system.subprocess.run", return_value=failed) as m_run:
        with pytest.raises(RuntimeError, match="cron spool unreadable"):
            AutoRenewManager.remove_crontab()
        assert m_run.call_count == 1

    with patch("core.cron_system.subprocess.run", return_value=failed) as m_run, \
         patch.object(AutoRenewManager, "get_settings", return_value={"enabled": True, "minute": 15, "hour": 3}):
        with pytest.raises(RuntimeError, match="cron spool unreadable"):
            AutoRenewManager.sync_crontab()
        assert m_run.call_count == 1


def test_recycle_bin_protected_from_direct_and_legacy_delete(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from modules.file_manager import recycle, router as fm_router

    bin_root = tmp_path / "recycle_bin"
    monkeypatch.setenv(recycle.BIN_DIR_ENV, str(bin_root))
    sample = tmp_path / "hello.txt"
    sample.write_text("keep", encoding="utf-8")

    trashed = recycle.trash(str(sample), str(sample), {"id": 1, "username": "admin"})
    item_dir = bin_root / "items" / trashed["id"]
    assert item_dir.is_dir()

    with pytest.raises(recycle.RecycleError) as exc_info:
        recycle.delete_permanently(str(item_dir))
    assert exc_info.value.status == 400
    assert item_dir.is_dir()

    admin = {"id": 1, "username": "admin", "role": "superadmin"}
    for protected in (str(item_dir), str(bin_root), str(tmp_path)):
        with pytest.raises(HTTPException) as http_exc:
            fm_router._delete_path(protected, admin)
        assert http_exc.value.status_code == 400
    assert item_dir.is_dir()


def test_legacy_mysql_create_user_refuses_existing_and_redacts_password():
    from modules.database_manager.logic import DBManager

    with patch("modules.database_manager.logic.shutil.which", return_value="/usr/bin/mysql"), \
         patch.object(DBManager, "_account_on_server", return_value=True), \
         patch("modules.database_manager.logic._mysql_stdin") as m_stdin:
        res = DBManager.create_user("existing_u", "localhost", "NewSecret99!", "app_db")
    assert res["status"] == "error"
    assert "already exists" in res["message"].lower()
    m_stdin.assert_not_called()

    # On SQL error, password must be redacted from the returned error message.
    err_proc = subprocess.CompletedProcess(["mysql"], 1, stdout="", stderr="ERROR: syntax near 'SuperSecret99!'")
    with patch("modules.database_manager.logic.shutil.which", return_value="/usr/bin/mysql"), \
         patch.object(DBManager, "_account_on_server", return_value=False), \
         patch("modules.database_manager.logic._mysql_stdin", return_value=err_proc):
        res = DBManager.create_user("fresh_u", "localhost", "SuperSecret99!", "app_db")
    assert res["status"] == "error"
    assert "SuperSecret99!" not in res["message"]
    assert "***" in res["message"]


def test_legacy_postgres_create_user_hides_password_and_grants_public_schema(monkeypatch):
    from modules.database_manager import postgres

    calls = []

    def fake_psql(sql: str):
        calls.append(sql)
        return subprocess.CompletedProcess(["psql"], 0, stdout="", stderr="")

    monkeypatch.setattr(postgres, "_has_psql", lambda: True)
    monkeypatch.setattr(postgres, "_psql", fake_psql)
    res = postgres.PostgresManager.create_user("pg_u", "PgSecret42!", "pg_db")
    assert res["status"] == "success", res
    assert len(calls) == 3
    assert "SET log_min_error_statement TO PANIC;" in calls[0]
    assert 'CREATE USER "pg_u"' in calls[0]
    assert 'GRANT ALL PRIVILEGES ON DATABASE "pg_db" TO "pg_u";' in calls[1]
    assert '\\connect "pg_db"' in calls[2]
    assert 'GRANT USAGE, CREATE ON SCHEMA public TO "pg_u";' in calls[2]

    # Failed CREATE USER redacts password
    def failing_psql(sql: str):
        return subprocess.CompletedProcess(["psql"], 1, stdout="", stderr='ERROR near "PgSecret42!"')

    monkeypatch.setattr(postgres, "_psql", failing_psql)
    err = postgres.PostgresManager.create_user("pg_u", "PgSecret42!", "pg_db")
    assert err["status"] == "error"
    assert "PgSecret42!" not in err["message"]
    assert "***" in err["message"]


def test_fix_permissions_preserves_shebang_exec_bits_only(tmp_path):
    from modules.web_manager import ownership

    site = tmp_path / "laravel-site"
    site.mkdir()
    artisan = site / "artisan"
    artisan.write_text("#!/usr/bin/env php\n<?php echo 1;\n", encoding="utf-8")
    artisan.chmod(0o755)

    non_exec_script = site / "helper.sh"
    non_exec_script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    non_exec_script.chmod(0o644)

    php_777 = site / "index.php"
    php_777.write_text("<?php echo 'hello';\n", encoding="utf-8")
    php_777.chmod(0o777)

    secret_exec = site / ".env"
    secret_exec.write_text("#!/bin/sh\nDB_PASS=123\n", encoding="utf-8")
    secret_exec.chmod(0o755)

    uid, gid = os.getuid(), os.getgid()
    summary = ownership.apply_tree(str(site), uid, gid)
    assert summary.errors == []
    assert stat.S_IMODE(artisan.stat().st_mode) == 0o755
    assert stat.S_IMODE(non_exec_script.stat().st_mode) == 0o644
    assert stat.S_IMODE(php_777.stat().st_mode) == 0o644
    assert stat.S_IMODE(secret_exec.stat().st_mode) == 0o640


def test_site_wizard_version_bumped():
    ver = (REPO / "backend" / "modules" / "site_wizard" / "version.txt").read_text(encoding="utf-8").strip()
    assert ver == "1.0.3"


def test_cron_review_finding1_debian_backslash_collapse():
    from modules.cron_manager import runner

    assert runner.split_cron_command(r"echo 'a\\b'") == (r"echo 'a\b'", None)
    assert runner.split_cron_command(r"echo \\") == ("echo \\", None)
    assert runner.split_cron_command(r"echo a\tb") == (r"echo a\tb", None)
    assert runner.split_cron_command(r"cat%a\\b%c\%d") == ("cat", b"a\\\\b\nc%d\n")


def test_cron_review_finding4_unterminated_block_no_duplication():
    from modules.cron_manager import logic as cron_logic

    broken = (
        "0 1 * * * /usr/bin/custom\n"
        "# BEGIN COPANEL CRON\n"
        "*/5 * * * * /usr/bin/python3 -I -S /opt/copanel/config/cron_runner.py j1 # copanel-id=j1\n"
        "# BEGIN COPANEL SSL\n"
        "30 3 * * * /usr/bin/python3 /opt/copanel/ssl.py\n"
        "# END COPANEL SSL\n"
    )
    new_line = "*/10 * * * * /usr/bin/python3 -I -S /opt/copanel/config/cron_runner.py j1 # copanel-id=j1"
    rendered = cron_logic._render_crontab(broken, [new_line])
    assert rendered.count("# copanel-id=j1") == 1
    assert rendered.count("# BEGIN COPANEL CRON") == 1
    assert rendered.count("# END COPANEL CRON") == 1
    assert "# BEGIN COPANEL SSL" in rendered


def test_cron_review_finding5_prune_keeps_running_rows(tmp_path):
    from modules.cron_manager import runner

    db = tmp_path / "cron.db"
    conn = runner.connect(str(db))
    runner.ensure_history_schema(conn)
    with conn:
        running_id = runner.insert_run(conn, "j1", "schedule", pid=99999)
        for i in range(runner.HISTORY_LIMIT + 4):
            rid = runner.insert_run(conn, "j1", "schedule", pid=1000 + i)
            conn.execute("UPDATE cron_runs SET exit_code = 0, duration_ms = 5 WHERE id = ?", (rid,))
            runner.prune_finished_runs(conn, "j1")
    rows = conn.execute("SELECT id, exit_code FROM cron_runs WHERE job_id = ? ORDER BY id", ("j1",)).fetchall()
    conn.close()
    ids = [r['id'] for r in rows]
    finished = [r for r in rows if r['exit_code'] is not None]
    assert running_id in ids, 'still-running row must never be pruned'
    assert len(finished) == runner.HISTORY_LIMIT


def test_cron_review_finding3_poll_does_not_rewrite_crontab(tmp_path, monkeypatch):
    from modules.cron_manager import logic as cron_logic

    monkeypatch.setattr(cron_logic, "DB_PATH", tmp_path / "cron_manager.db")
    monkeypatch.setattr(cron_logic, "_UPGRADED_FOR_DB", None)
    monkeypatch.setattr(cron_logic, "_has_crontab", lambda: True)
    reads = []
    writes = []
    monkeypatch.setattr(cron_logic, "_load_crontab", lambda: (reads.append(1) or ""))
    monkeypatch.setattr(cron_logic, "_write_crontab", lambda c: writes.append(c))
    cron_logic.list_jobs()
    cron_logic.list_jobs()
    cron_logic.list_jobs()
    assert len(writes) == 0
    # Only 1 upgrade read + 3 display reads (no extra upgrade reads on poll)
    assert len(reads) == 4


def test_cron_review_finding7_lock_released_before_ensure_cron_service(tmp_path, monkeypatch):
    from modules.cron_manager import logic as cron_logic

    monkeypatch.setattr(cron_logic, "DB_PATH", tmp_path / "cron_manager.db")
    monkeypatch.setattr(cron_logic, "_has_crontab", lambda: True)
    monkeypatch.setattr(cron_logic, "_load_crontab", lambda: "")
    monkeypatch.setattr(cron_logic, "_write_crontab", lambda c: None)
    lock_held_in_service = []

    def fake_ensure():
        # Another thread trying to acquire _LOCK non-blocking must succeed.
        import threading
        got = []
        def probe():
            ok = cron_logic._LOCK.acquire(blocking=False)
            if ok:
                cron_logic._LOCK.release()
            got.append(ok)
        t = threading.Thread(target=probe)
        t.start(); t.join()
        lock_held_in_service.append(not got[0])
        return True

    monkeypatch.setattr(cron_logic, "ensure_cron_service", fake_ensure)
    cron_logic.add_job({"minute": "0", "hour": "1", "day": "*", "month": "*", "weekday": "*"}, "echo ok")
    assert lock_held_in_service == [False]


def test_cron_review_finding8_backup_and_ssl_preserve_non_utf8_and_lf_only(tmp_path, monkeypatch):
    from core import cron_system
    from modules.backup_manager import logic as bm_logic
    from modules.ssl_manager import auto_renew as ssl_ar

    monkeypatch.setenv("COPANEL_TEST_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(bm_logic, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(ssl_ar, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(ssl_ar, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(bm_logic, "ensure_cron_service", lambda: True)
    monkeypatch.setattr(ssl_ar, "ensure_cron_service", lambda: True)

    # Form-feed (\x0c) and non-UTF-8 byte (\xff) in an unmanaged line must survive byte-exact.
    store = [b"0 2 * * * echo \x0c \xff\n"]

    def fake_run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=store[0], stderr=b'')
        if cmd == ["crontab", "-"]:
            store[0] = kw["input"]
            return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'')
        raise AssertionError(f'unexpected cmd: {cmd}')

    with patch.object(cron_system.subprocess, "run", side_effect=fake_run), \
         patch.object(bm_logic.ProfileManager, "get_profiles", return_value=[]), \
         patch.object(bm_logic.ProfileManager, "get_rclone_config_path", return_value=tmp_path / "rclone.conf"):
        bm_logic.ProfileManager.sync_crontab()
    assert b"0 2 * * * echo \x0c \xff\n" in store[0]

    with patch.object(cron_system.subprocess, "run", side_effect=fake_run), \
         patch.object(ssl_ar.AutoRenewManager, "get_settings", return_value={"enabled": True, "minute": 10, "hour": 3}):
        ssl_ar.AutoRenewManager.sync_crontab()
    assert b"0 2 * * * echo \x0c \xff\n" in store[0]
    assert b"# BEGIN COPANEL SSL" in store[0]
