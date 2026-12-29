"""Run one CoPanel cron job the way cron would, and record the result.

The panel copies this file next to ``cron_manager.db`` and points crontab lines
at the copy, so jobs keep running if the module folder is replaced or removed.
It must stay standard-library only and Python 3.6 compatible.

    cron_runner.py <job_id>                 scheduled run, started by cron
    cron_runner.py <job_id> --run-id <n>    manual run, row created by the panel
    cron_runner.py --restore-crontab [--db <path>]
                                            restore plain cron lines on uninstall
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

DB_NAME = "cron_manager.db"
MARKER = "# copanel-id="
BLOCK_START = "# BEGIN COPANEL CRON"
BLOCK_END = "# END COPANEL CRON"
RUNNER_NAME = "cron_runner.py"
HISTORY_LIMIT = 10
OUTPUT_LIMIT = 4096
# How long output is still collected after the job's shell has exited, when a
# background child keeps the pipe open.
DRAIN_SECONDS = 0.5


def connect(db_path):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_history_schema(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cron_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            trigger TEXT NOT NULL,
            started_at REAL NOT NULL,
            duration_ms INTEGER,
            exit_code INTEGER,
            output TEXT NOT NULL DEFAULT '',
            truncated INTEGER NOT NULL DEFAULT 0,
            pid INTEGER
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cron_runs_job ON cron_runs(job_id, id)")


def prune_finished_runs(conn, job_id):
    """Keep the newest HISTORY_LIMIT finished runs; never delete still-running rows."""
    conn.execute(
        """
        DELETE FROM cron_runs
        WHERE job_id = ? AND exit_code IS NOT NULL AND id NOT IN (
            SELECT id FROM cron_runs
            WHERE job_id = ? AND exit_code IS NOT NULL
            ORDER BY id DESC LIMIT ?
        )
        """,
        (job_id, job_id, HISTORY_LIMIT),
    )


def insert_run(conn, job_id, trigger, pid=None):
    cur = conn.execute(
        "INSERT INTO cron_runs (job_id, trigger, started_at, pid) VALUES (?, ?, ?, ?)",
        (job_id, trigger, time.time(), pid),
    )
    prune_finished_runs(conn, job_id)
    return cur.lastrowid


def split_cron_command(text):
    """Split a crontab command field into (shell command, stdin bytes or None).

    Mirrors Vixie/Debian cron: the first unescaped ``%`` ends the command and
    the rest is fed to stdin, where further unescaped ``%`` become newlines and
    ``\\%`` is a literal percent sign.
    """
    # Debian Vixie cron (do_command.c): in the command part before the first
    # unescaped %, both \% and \\ are unescaped; any other \x keeps \.
    command = []
    rest = None
    escaped = False
    for index, char in enumerate(text):
        if char == "\\" and not escaped:
            escaped = True
            continue
        if char == "%" and not escaped:
            rest = text[index + 1 :]
            break
        if escaped and char not in ("%", "\\"):
            command.append("\\")
        escaped = False
        command.append(char)
    if escaped:
        command.append("\\")
    if rest is None:
        return "".join(command), None

    data = []
    escaped = False
    for char in rest:
        if escaped:
            if char != "%":
                data.append("\\")
        elif char == "%":
            char = "\n"
        escaped = char == "\\"
        if not escaped:
            data.append(char)
    if escaped:
        data.append("\\")
    if data and data[-1] != "\n":
        data.append("\n")
    return "".join(command), os.fsencode("".join(data))


def initial_environment():
    """The environment exactly as received.

    Python may add LC_CTYPE to its own environment under the C locale, which
    the job must not inherit; /proc keeps the original block.
    """
    try:
        with open("/proc/self/environ", "rb") as handle:
            block = handle.read()
    except OSError:
        return dict(os.environb)
    return dict(item.split(b"=", 1) for item in block.split(b"\0") if b"=" in item)


def _forward(chunk):
    """Pass output through so cron can still mail it to the user."""
    view = memoryview(chunk)
    while view:
        try:
            view = view[os.write(1, view) :]
        except OSError:
            return


def _feed(pipe, data):
    try:
        pipe.write(data)
        pipe.close()
    except OSError:
        pass


def execute(command_text, env, on_finish):
    """Run the job, calling on_finish(exit_code, output_bytes, truncated) once.

    Uses an unlinked temporary file (like Debian cron) so background children
    inheriting stdout/stderr neither keep the runner alive nor get SIGPIPE.
    """
    command, stdin_data = split_cron_command(command_text)
    shell = env.get(b"SHELL") or b"/bin/sh"
    out_file = tempfile.TemporaryFile()
    try:
        try:
            proc = subprocess.Popen(
                [shell, b"-c", os.fsencode(command)],
                stdin=None if stdin_data is None else subprocess.PIPE,
                stdout=out_file,
                stderr=out_file,
                env=env,
            )
        except OSError as exc:
            message = "cannot start {}: {}\n".format(os.fsdecode(shell), exc).encode()
            _forward(message)
            on_finish(127, message, False)
            return 127
        if stdin_data is not None:
            threading.Thread(target=_feed, args=(proc.stdin, stdin_data), daemon=True).start()
        proc.wait()
        code = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
        out_file.seek(0)
        tail = bytearray()
        total = 0
        while True:
            chunk = out_file.read(65536)
            if not chunk:
                break
            _forward(chunk)
            total += len(chunk)
            tail.extend(chunk)
            del tail[:-OUTPUT_LIMIT]
        on_finish(code, bytes(tail), total > OUTPUT_LIMIT)
        return code
    finally:
        out_file.close()


def _record(db_path, action):
    """History is best effort: a locked or read-only database never blocks a job."""
    try:
        conn = connect(db_path)
        try:
            with conn:
                ensure_history_schema(conn)
                return action(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def restore_crontab_text(content, jobs):
    """Rewrite converted runner lines inside CoPanel blocks back to plain cron lines."""
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    in_block = False
    restored = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == BLOCK_START:
            in_block = True
            continue
        if stripped == BLOCK_END:
            in_block = False
            continue
        if not in_block or stripped.startswith("#"):
            continue
        marker_pos = line.rfind(MARKER)
        if marker_pos < 0 or RUNNER_NAME not in line[:marker_pos]:
            continue
        job_id = line[marker_pos + len(MARKER) :].strip()
        job = jobs.get(job_id)
        if not job:
            continue
        schedule = " ".join(str(job[k]) for k in ("minute", "hour", "day", "month", "weekday"))
        lines[idx] = "{} {} {}{}".format(schedule, job["command"], MARKER, job_id)
        restored += 1
    return "".join(l + "\n" for l in lines), restored


def restore_crontab(db_path):
    """Restore converted CoPanel cron lines in the current crontab to plain lines."""
    res = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip()
        if "no crontab" in err.lower():
            return 0
        sys.stderr.write("CoPanel cron: failed to read crontab: {}\n".format(err or res.returncode))
        return 1
    try:
        conn = connect(db_path)
        try:
            rows = conn.execute(
                "SELECT id, minute, hour, day, month, weekday, command FROM cron_jobs"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        sys.stderr.write("CoPanel cron: cannot read {}: {}\n".format(db_path, exc))
        return 1
    jobs = {r["id"]: dict(r) for r in rows}
    if not jobs:
        return 0
    content = res.stdout.decode("utf-8", "surrogateescape")
    updated, restored = restore_crontab_text(content, jobs)
    if restored == 0:
        return 0
    proc = subprocess.run(
        ["crontab", "-"],
        input=updated.encode("utf-8", "surrogateescape"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        sys.stderr.write("CoPanel cron: failed to write crontab: {}\n".format(err or proc.returncode))
        return 1
    return 0


def main(argv, db_path=None):
    if argv and argv[0] == "--restore-crontab":
        if len(argv) == 3 and argv[1] == "--db":
            db_path = argv[2]
        elif len(argv) != 1:
            sys.stderr.write("usage: cron_runner.py --restore-crontab [--db <path>]\n")
            return 2
        db_path = db_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), DB_NAME)
        return restore_crontab(db_path)
    if len(argv) not in (1, 3) or (len(argv) == 3 and argv[1] != "--run-id"):
        sys.stderr.write("usage: cron_runner.py <job_id> [--run-id <n>]\n")
        return 2
    job_id = argv[0]
    db_path = db_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), DB_NAME)
    env = initial_environment()
    try:
        conn = connect(db_path)
        try:
            row = conn.execute("SELECT command FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        sys.stderr.write("CoPanel cron: cannot read {}: {}\n".format(db_path, exc))
        return 127
    if row is None:
        sys.stderr.write("CoPanel cron: job {} no longer exists\n".format(job_id))
        return 127

    started = time.monotonic()
    if len(argv) == 3:
        run_id = int(argv[2])
        _record(db_path, lambda c: c.execute("UPDATE cron_runs SET pid = ? WHERE id = ?", (os.getpid(), run_id)))
    else:
        run_id = _record(db_path, lambda c: insert_run(c, job_id, "schedule", os.getpid()))

    def on_finish(exit_code, output, truncated):
        duration_ms = int((time.monotonic() - started) * 1000)

        def _finish(conn):
            conn.execute(
                "UPDATE cron_runs SET duration_ms = ?, exit_code = ?, output = ?, truncated = ? WHERE id = ?",
                (duration_ms, exit_code, output.decode("utf-8", "replace"), int(truncated), run_id),
            )
            prune_finished_runs(conn, job_id)

        _record(db_path, _finish)

    # The trailing marker is part of what cron has always executed (it matters
    # for commands using % or ending in a backslash), so it is kept verbatim.
    return execute("{} {}{}".format(row["command"], MARKER, job_id), env, on_finish)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
