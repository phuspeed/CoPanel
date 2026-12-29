"""Run one CoPanel cron job the way cron would, and record the result.

The panel copies this file next to ``cron_manager.db`` and points crontab lines
at the copy, so jobs keep running if the module folder is replaced or removed.
It must stay standard-library only and Python 3.6 compatible.

    cron_runner.py <job_id>                 scheduled run, started by cron
    cron_runner.py <job_id> --run-id <n>    manual run, row created by the panel
"""
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time

DB_NAME = "cron_manager.db"
MARKER = "# copanel-id="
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


def insert_run(conn, job_id, trigger, pid=None):
    cur = conn.execute(
        "INSERT INTO cron_runs (job_id, trigger, started_at, pid) VALUES (?, ?, ?, ?)",
        (job_id, trigger, time.time(), pid),
    )
    conn.execute(
        """
        DELETE FROM cron_runs WHERE job_id = ? AND id NOT IN (
            SELECT id FROM cron_runs WHERE job_id = ? ORDER BY id DESC LIMIT ?
        )
        """,
        (job_id, job_id, HISTORY_LIMIT),
    )
    return cur.lastrowid


def split_cron_command(text):
    """Split a crontab command field into (shell command, stdin bytes or None).

    Mirrors Vixie/Debian cron: the first unescaped ``%`` ends the command and
    the rest is fed to stdin, where further unescaped ``%`` become newlines and
    ``\\%`` is a literal percent sign.
    """
    command = []
    rest = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            if char == "%":
                command[-1] = char
            else:
                command.append(char)
            escaped = False
        elif char == "%":
            rest = text[index + 1 :]
            break
        else:
            command.append(char)
            escaped = char == "\\"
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
    """Run the job, calling ``on_finish(exit_code, output_bytes, truncated)`` once."""
    command, stdin_data = split_cron_command(command_text)
    shell = env.get(b"SHELL") or b"/bin/sh"
    read_fd, write_fd = os.pipe()
    try:
        proc = subprocess.Popen(
            [shell, b"-c", os.fsencode(command)],
            stdin=None if stdin_data is None else subprocess.PIPE,
            stdout=write_fd,
            stderr=write_fd,
            env=env,
        )
    except OSError as exc:
        os.close(write_fd)
        os.close(read_fd)
        message = "cannot start {}: {}\n".format(os.fsdecode(shell), exc).encode()
        _forward(message)
        on_finish(127, message, False)
        return 127
    os.close(write_fd)
    if stdin_data is not None:
        threading.Thread(target=_feed, args=(proc.stdin, stdin_data), daemon=True).start()

    tail = bytearray()
    total = 0
    exited_at = None
    finished = []

    def finish():
        code = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
        finished.append(code)
        on_finish(code, bytes(tail), total > OUTPUT_LIMIT)

    # The pipe is read until EOF even after the job is recorded: closing it
    # early would kill background children with SIGPIPE, which cron never does.
    while True:
        if select.select([read_fd], [], [], 0.2)[0]:
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            _forward(chunk)
            if not finished:
                total += len(chunk)
                tail.extend(chunk)
                del tail[:-OUTPUT_LIMIT]
        if not finished and proc.poll() is not None:
            now = time.monotonic()
            exited_at = exited_at or now
            if now - exited_at >= DRAIN_SECONDS or not select.select([read_fd], [], [], 0)[0]:
                finish()
    os.close(read_fd)
    proc.wait()
    if not finished:
        finish()
    return finished[0]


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


def main(argv, db_path=None):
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
        _record(
            db_path,
            lambda c: c.execute(
                "UPDATE cron_runs SET duration_ms = ?, exit_code = ?, output = ?, truncated = ? WHERE id = ?",
                (duration_ms, exit_code, output.decode("utf-8", "replace"), int(truncated), run_id),
            ),
        )

    # The trailing marker is part of what cron has always executed (it matters
    # for commands using % or ending in a backslash), so it is kept verbatim.
    return execute("{} {}{}".format(row["command"], MARKER, job_id), env, on_finish)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
