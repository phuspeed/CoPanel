"""Cron Manager: the runner, next-run maths, crontab rewriting and the API.

The job runner is exercised with real subprocesses and real SQLite. ``crontab``
is a stand-in script on PATH, so no test touches the machine's crontab.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import install_exception_handlers
from modules.cron_manager import logic, runner
from modules.cron_manager.next_run import next_run
from modules.cron_manager.router import router
from modules.cron_manager.schedule_validate import validate_cron_schedule

pytestmark = pytest.mark.skipif(os.name == "nt", reason="cron is Linux only")

EVERY_MINUTE = {"minute": "*", "hour": "*", "day": "*", "month": "*", "weekday": "*"}

FAKE_CRONTAB = """#!/bin/sh
dir="$(dirname "$0")"
if [ "$1" = "-l" ]; then
    [ -f "$dir/fail-read" ] && { echo "crontab: cannot open: Permission denied" >&2; exit 1; }
    [ -f "$dir/table" ] || { echo "no crontab for tester" >&2; exit 1; }
    cat "$dir/table"
else
    [ -f "$dir/fail-write" ] && { echo "bad minute" >&2; exit 1; }
    cat > "$dir/table"
fi
"""


class FakeCrontab:
    def __init__(self, directory: Path):
        self.directory = directory

    def set(self, content: str) -> None:
        (self.directory / "table").write_bytes(content.encode("utf-8", "surrogateescape"))

    def get(self) -> str:
        table = self.directory / "table"
        return table.read_bytes().decode("utf-8", "surrogateescape") if table.exists() else ""

    def fail(self, what: str) -> None:
        (self.directory / f"fail-{what}").touch()


@pytest.fixture
def cron(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "crontab"
    script.write_text(FAKE_CRONTAB)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(logic, "DB_PATH", tmp_path / "config" / runner.DB_NAME)
    monkeypatch.setattr(logic, "ensure_cron_service", lambda: True)
    logic._init_db()
    return FakeCrontab(bin_dir)


@pytest.fixture
def client(cron):
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(router, prefix="/api/cron_manager")
    return TestClient(app)


def insert_job(job_id: str, command: str, **schedule) -> dict:
    """A job row as older versions stored it, without going through the crontab."""
    job = {"id": job_id, **EVERY_MINUTE, **schedule, "command": command}
    logic._put_row({**job, "is_active": 1, "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"})
    return job


def runs_of(job_id: str) -> list:
    return logic.list_runs(job_id)


def wait_for_run(job_id: str, timeout: float = 15) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = runs_of(job_id)
        if runs and runs[0]["status"] != "running":
            return runs[0]
        time.sleep(0.05)
    raise AssertionError(f"run never finished: {runs_of(job_id)}")


def start_scheduled(job_id: str, **env) -> subprocess.CompletedProcess:
    """Invoke the installed runner the way the crontab line does."""
    logic._install_runner()
    base = {"HOME": os.environ.get("HOME", "/"), "PATH": "/usr/bin:/bin", "SHELL": "/bin/sh"}
    return subprocess.run(logic._runner_argv(job_id), env={**base, **env}, capture_output=True, timeout=30)


# -- runner -------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,command,stdin",
    [
        ("echo hi", "echo hi", None),
        (r"date +\%F", "date +%F", None),
        ("cat%a%b", "cat", b"a\nb\n"),
        (r"cat%100\% sure", "cat", b"100% sure\n"),
        (r"echo a\\b", r"echo a\b", None),
        (r"echo \\", "echo \\", None),
        (r"cat%a\\b", "cat", b"a\\\\b\n"),
        (r"cat%x\ny", "cat", b"x\\ny\n"),
        ("cat%", "cat", b""),
    ],
)
def test_split_cron_command(text, command, stdin):
    assert runner.split_cron_command(text) == (command, stdin)


def test_scheduled_run_records_exit_code_and_forwards_output(cron):
    insert_job("j1", "echo out; echo err >&2; exit 7")
    proc = start_scheduled("j1")
    assert proc.returncode == 7
    assert proc.stdout == b"out\nerr\n"
    run = runs_of("j1")[0]
    assert (run["trigger"], run["status"], run["exit_code"]) == ("schedule", "failed", 7)
    assert run["output"] == "out\nerr\n"
    assert run["duration_ms"] >= 0 and not run["truncated"]


def test_percent_stdin_matches_the_legacy_crontab_line(cron):
    insert_job("j1", "cat%first%second")
    proc = start_scheduled("j1")
    # cron fed the trailing marker to stdin for such jobs, and still does.
    assert proc.stdout == b"first\nsecond # copanel-id=j1\n"


def test_trailing_backslash_keeps_legacy_meaning(cron):
    insert_job("j1", "printf '[%s]' end \\".replace("%", r"\%"))
    legacy = subprocess.run(["/bin/sh", "-c", "printf '[%s]' end \\ # copanel-id=j1"], capture_output=True)
    assert start_scheduled("j1").stdout == legacy.stdout


def test_shell_from_the_crontab_environment_is_used(cron):
    if not shutil.which("bash"):
        pytest.skip("bash not installed")
    insert_job("j1", 'echo "${BASH_VERSION:+bash}"')
    assert start_scheduled("j1", SHELL="/bin/bash").stdout == b"bash\n"


def test_job_environment_is_not_altered_by_python(cron):
    insert_job("j1", "env")
    names = {line.split(b"=", 1)[0] for line in start_scheduled("j1").stdout.splitlines()}
    assert b"LC_CTYPE" not in names


def test_output_is_capped_to_the_tail(cron):
    insert_job("j1", "head -c 100000 /dev/zero | tr '\\0' a; echo END")
    proc = start_scheduled("j1")
    assert len(proc.stdout) == 100004
    run = runs_of("j1")[0]
    assert run["truncated"]
    assert len(run["output"]) == runner.OUTPUT_LIMIT
    assert run["output"].endswith("aaaEND\n")


def test_history_is_bounded_per_job(cron):
    insert_job("j1", "true")
    insert_job("j2", "true")
    for job_id in ["j2"] + ["j1"] * (runner.HISTORY_LIMIT + 3):
        start_scheduled(job_id)
    ids = [r["id"] for r in runs_of("j1")]
    assert len(ids) == runner.HISTORY_LIMIT and ids == sorted(ids, reverse=True)
    assert len(runs_of("j2")) == 1


def test_background_child_keeps_running_and_does_not_delay_the_record(cron, tmp_path):
    marker = tmp_path / "late"
    insert_job("j1", f"(sleep 2; echo late; touch {marker}) & echo started")
    logic._install_runner()
    proc = subprocess.Popen(logic._runner_argv("j1"), stdout=subprocess.PIPE, env={"PATH": "/usr/bin:/bin"})
    out, _ = proc.communicate(timeout=1.5)
    assert proc.returncode == 0 and out == b"started\n"
    run = wait_for_run("j1")
    assert not marker.exists(), "the runner must exit as soon as the shell exits"
    assert run["status"] == "success" and run["duration_ms"] < 1500
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert marker.exists(), "the background child must not be killed by a closed pipe"


def test_history_failure_never_blocks_the_job(cron, tmp_path, monkeypatch, capfd):
    target = tmp_path / "ran"
    insert_job("j1", f"touch {target}")

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner, "insert_run", broken)
    monkeypatch.setattr(runner, "initial_environment", lambda: {b"PATH": b"/usr/bin:/bin"})
    assert runner.main(["j1"], db_path=str(logic.DB_PATH)) == 0
    assert target.exists()
    assert capfd.readouterr().err == "", "noise here would be mailed by cron on every run"


def test_missing_job_reports_and_fails(cron):
    proc = start_scheduled("gone")
    assert proc.returncode == 127 and b"no longer exists" in proc.stderr


def test_dead_runner_is_reported_as_interrupted(cron):
    insert_job("j1", "true")
    dead = subprocess.Popen(["true"])
    dead.wait()
    with logic._db() as conn:
        runner.insert_run(conn, "j1", "schedule", dead.pid)
    assert runs_of("j1")[0]["status"] == "interrupted"


# -- next run -------------------------------------------------------------------

NOW = datetime(2026, 12, 29, 8, 39, 30)  # a Tuesday


@pytest.mark.parametrize(
    "fields,expected",
    [
        ("* * * * *", datetime(2026, 12, 29, 8, 40)),
        ("*/15 * * * *", datetime(2026, 12, 29, 8, 45)),
        ("39 8 * * *", datetime(2026, 12, 30, 8, 39)),
        ("0 2 * * 1-5", datetime(2026, 12, 30, 2, 0)),
        ("0 2 * * 0,6", datetime(2027, 1, 2, 2, 0)),
        ("0 2 * * 7", datetime(2027, 1, 3, 2, 0)),
        ("30 4 1 * *", datetime(2027, 1, 1, 4, 30)),
        ("0 0 29 2 *", datetime(2028, 2, 29, 0, 0)),
        ("0 0 13 * 5", datetime(2027, 1, 1, 0, 0)),  # restricted day OR weekday
        ("0 0 */2 * 1", datetime(2027, 1, 11, 0, 0)),  # "*" day means AND
        ("0 9 * jan mon-fri", datetime(2027, 1, 1, 9, 0)),
        ("0 0 30 2 *", None),
        ("@daily x y z w", None),
        ("*/0 * * * *", None),
        ("99 * * * *", None),
    ],
)
def test_next_run(fields, expected):
    schedule = dict(zip(("minute", "hour", "day", "month", "weekday"), fields.split()))
    assert next_run(schedule, NOW) == expected


def test_schedule_fields_must_not_contain_spaces():
    with pytest.raises(ValueError):
        validate_cron_schedule({**EVERY_MINUTE, "minute": "1, 2"})


# -- crontab rewriting ------------------------------------------------------------

FOREIGN_BEFORE = "# my notes  \nPATH=/opt/bin:/usr/bin\n5 4 * * * /usr/local/bin/mine --flag   \n\n"
FOREIGN_AFTER = "# BEGIN COPANEL BACKUP\n0 1 * * * backup\n# END COPANEL BACKUP\nMAILTO=a@b.c\n1 1 * * * form\x0cfeed\t\n"


def test_render_replaces_only_copanel_lines_in_place():
    block = "# BEGIN COPANEL CRON\n* * * * * old # copanel-id=a\n# a note\n7 7 * * * hand added\n# END COPANEL CRON\n"
    out = logic._render_crontab(FOREIGN_BEFORE + block + FOREIGN_AFTER, ["* * * * * new # copanel-id=a"])
    assert out == FOREIGN_BEFORE + block.replace("old # copanel-id=a", "new # copanel-id=a") + FOREIGN_AFTER


def test_render_appends_and_removes_the_block():
    added = logic._render_crontab(FOREIGN_BEFORE, ["line # copanel-id=a"])
    assert added == FOREIGN_BEFORE + "# BEGIN COPANEL CRON\nline # copanel-id=a\n# END COPANEL CRON\n"
    assert logic._render_crontab(added, []) == FOREIGN_BEFORE


def test_render_keeps_lines_after_an_unterminated_marker():
    content = "# BEGIN COPANEL CRON\n3 3 * * * precious\n"
    out = logic._render_crontab(content, ["line # copanel-id=a"])
    assert out.startswith(content)
    assert "precious" in logic._render_crontab(out, [])


def test_sync_refuses_to_overwrite_an_unreadable_crontab(cron):
    cron.set(FOREIGN_BEFORE)
    cron.fail("read")
    with pytest.raises(RuntimeError, match="Permission denied"):
        logic.add_job(EVERY_MINUTE, "echo hi")
    assert cron.get() == FOREIGN_BEFORE
    assert logic.list_jobs() == [], "the failed add must not leave a job behind"


def test_non_utf8_lines_survive_byte_for_byte(cron):
    original = "1 1 * * * echo caf\udce9\n"
    cron.set(original)
    logic.add_job(EVERY_MINUTE, "echo hi")
    assert cron.get().startswith(original)


# -- upgrading jobs made by earlier versions ---------------------------------------


def test_listing_upgrades_exact_legacy_lines_only(cron):
    plain = insert_job("aaa", "echo hi")
    edited = insert_job("bbb", "echo from-db")
    outside = "0 0 * * * echo hi # copanel-id=aaa\n"
    hand_edited = "9 9 * * * echo changed-by-hand # copanel-id=bbb"
    cron.set(
        f"{outside}# BEGIN COPANEL CRON\n{logic._legacy_line(plain)}\n{hand_edited}\n# END COPANEL CRON\n"
    )
    jobs = logic.list_jobs()
    assert {j["id"] for j in jobs if j["managed"]} == {"aaa", "bbb"}
    assert cron.get() == (
        f"{outside}# BEGIN COPANEL CRON\n{logic._cron_line(plain)}\n{hand_edited}\n# END COPANEL CRON\n"
    )
    assert logic._cron_line(edited) not in cron.get()
    after = cron.get()
    logic.list_jobs()
    assert cron.get() == after


def test_upgraded_line_runs_the_original_command(cron):
    job = insert_job("aaa", "echo original")
    cron.set(f"# BEGIN COPANEL CRON\n{logic._legacy_line(job)}\n# END COPANEL CRON\n")
    logic.list_jobs()
    line = cron.get().splitlines()[1]
    assert line.startswith("* * * * * ") and line.endswith("# copanel-id=aaa")
    command = line.split(maxsplit=5)[5]
    out = subprocess.run(["/bin/sh", "-c", command], capture_output=True, env={"SHELL": "/bin/sh"})
    assert out.stdout == b"original\n"


# -- API ----------------------------------------------------------------------


def test_api_add_edit_pause_and_delete(client, cron):
    cron.set(FOREIGN_BEFORE)
    created = client.post("/api/cron_manager/jobs", json={"command": "echo one"}).json()["data"]
    job_id = created["id"]
    assert runner.MARKER + job_id in cron.get()
    assert "echo one" not in cron.get()
    assert (logic.DB_PATH.parent / logic.RUNNER_NAME).is_file()

    start_scheduled(job_id)
    res = client.put(f"/api/cron_manager/jobs/{job_id}", json={"minute": "15", "command": "echo two"})
    assert res.status_code == 200
    assert f"15 * * * * " in cron.get()
    listed = client.get("/api/cron_manager/jobs").json()["data"]
    job = next(j for j in listed if j["id"] == job_id)
    assert (job["command"], job["minute"]) == ("echo two", "15")
    assert datetime.fromisoformat(job["next_run"]).minute == 15
    assert job["last_run"]["status"] == "success", "editing keeps history"

    client.post(f"/api/cron_manager/jobs/{job_id}/state", json={"active": False})
    assert job_id not in cron.get()
    client.put(f"/api/cron_manager/jobs/{job_id}", json={"command": "echo three"})
    assert job_id not in cron.get(), "editing a paused job must not resume it"
    paused = next(j for j in client.get("/api/cron_manager/jobs").json()["data"] if j["id"] == job_id)
    assert paused["next_run"] is None and paused["is_active"] is False

    assert client.delete(f"/api/cron_manager/jobs/{job_id}").status_code == 200
    with logic._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cron_runs").fetchone()[0] == 0
    assert cron.get() == FOREIGN_BEFORE


def test_api_rejects_bad_edits_and_unknown_jobs(client, cron):
    job_id = client.post("/api/cron_manager/jobs", json={"command": "echo one"}).json()["data"]["id"]
    before = cron.get()
    bad = client.put(f"/api/cron_manager/jobs/{job_id}", json={"minute": "99", "command": "x"})
    assert bad.status_code == 400
    cron.fail("write")
    failed = client.put(f"/api/cron_manager/jobs/{job_id}", json={"minute": "5", "command": "x"})
    assert failed.status_code == 500
    assert cron.get() == before
    assert logic._get_row(job_id)["command"] == "echo one", "failed sync rolls the edit back"
    assert client.put("/api/cron_manager/jobs/nope", json={"command": "x"}).status_code == 404
    assert client.post("/api/cron_manager/jobs/nope/run").status_code == 404
    assert client.get("/api/cron_manager/jobs/nope/runs").status_code == 404


def test_api_run_now_in_background(client, cron, tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "panel-secret")
    cron.set('GREETING="xin chao"\n')
    gate = tmp_path / "go"
    job_id = client.post(
        "/api/cron_manager/jobs",
        json={"command": f'while [ ! -e {gate} ]; do sleep 0.05; done; echo "$GREETING|$ADMIN_PASSWORD|$PWD"'},
    ).json()["data"]["id"]

    started = client.post(f"/api/cron_manager/jobs/{job_id}/run")
    assert started.status_code == 200
    assert client.get(f"/api/cron_manager/jobs/{job_id}/runs").json()["data"][0]["status"] == "running"
    again = client.post(f"/api/cron_manager/jobs/{job_id}/run")
    assert again.status_code == 409 and again.json()["error"]["code"] == "ALREADY_RUNNING"

    gate.touch()
    run = wait_for_run(job_id)
    assert (run["trigger"], run["status"]) == ("manual", "success")
    import pwd

    assert run["output"] == f"xin chao||{pwd.getpwuid(os.getuid()).pw_dir}\n"
    assert len(runs_of(job_id)) == 1
    assert client.post(f"/api/cron_manager/jobs/{job_id}/run").status_code == 200
    wait_for_run(job_id)


def test_api_next_run_preview(client):
    data = client.get("/api/cron_manager/next-run", params={"minute": "30", "hour": "4"}).json()["data"]
    upcoming = datetime.fromisoformat(data["next_run"])
    assert (upcoming.hour, upcoming.minute) == (4, 30) and upcoming.tzinfo
    empty = client.get("/api/cron_manager/next-run", params={"day": "30", "month": "2"}).json()["data"]
    assert empty["next_run"] is None
