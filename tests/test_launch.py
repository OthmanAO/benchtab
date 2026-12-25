"""Running the benchmark. Signal and terminal cases use a real benchtab process (DRIVER),
because they depend on process groups and on how that process itself ends."""

import contextlib
import errno
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from benchtab import capture
from benchtab.capture import _Tape, join_parent, launch
from benchtab.store import Run, Store, new_run_id

PY = sys.executable
DRIVER = [PY, "-c", """if True:
    import json, os, sys
    from benchtab.capture import exit_like, join_parent, launch
    from benchtab.store import new_run_id
    report, use_pty, *command = sys.argv[1:]
    run_id = new_run_id()
    parent = join_parent(run_id)
    outcome = launch(command, run_id, use_pty=use_pty == "pty")
    fields = {k: getattr(outcome, k) for k in
              ("status", "exit_code", "signal", "wall_seconds", "stdout", "stderr", "warnings", "nested", "capture")}
    with open(report, "a") as file:
        file.write(json.dumps({"id": run_id, "parent": parent, **fields}) + "\\n")
    exit_like(outcome)
"""]  # fmt: skip


@pytest.fixture(autouse=True)
def not_nested(monkeypatch):
    for name in [n for n in os.environ if n.startswith("BENCHTAB_")]:
        monkeypatch.delenv(name)


def python(code):
    return [PY, "-c", textwrap.dedent(code)]


def run(command, **options):
    return launch(command, new_run_id(), **options)


def reports(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def wait_for(path, text="", seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError):
            if text in path.read_text():
                return
        time.sleep(0.01)
    raise AssertionError(f"{path.name} never appeared with {text!r}")


# Notes every signal it gets, and stops 0.3 s after the first so a second one would show.
COUNTER = """
    import signal, sys, time
    log = open(sys.argv[1], "a", buffering=1)
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda n, _: log.write(f"got {n}\\n"))
    log.write("ready\\n")
    deadline = time.monotonic() + 20
    while "got" not in open(sys.argv[1]).read() and time.monotonic() < deadline:
        time.sleep(0.01)
    until = time.monotonic() + 0.3
    while time.monotonic() < until:
        time.sleep(0.01)
    print("summary=1")
    sys.exit(7)
"""


# --- Output ------------------------------------------------------------------


def test_output_is_passed_on_and_kept(capfd):
    code = "import sys; print('tps=5', flush=True); print('note', file=sys.stderr); sys.stdout.buffer.write(b'\\xff')"
    outcome = run(python(code))
    assert capfd.readouterr().err == "note\n"
    assert (outcome.stdout, outcome.stderr) == ("tps=5\n\ufffd", "note\n")
    assert outcome.blobs == {"stdout": b"tps=5\n\xff", "stderr": b"note\n"}
    assert (outcome.status, outcome.exit_code, outcome.capture) == ("completed", 0, "pipe")
    assert outcome.incomplete == outcome.warnings == []


def test_output_is_shown_as_it_arrives(tmp_path):
    go = tmp_path / "go"
    code = f"import os, time\nprint('first', flush=True)\nwhile not os.path.exists({str(go)!r}): time.sleep(.01)\nprint('second')"
    driver = subprocess.Popen([*DRIVER, tmp_path / "report", "pipe", *python(code)], stdout=subprocess.PIPE)
    assert select.select([driver.stdout], [], [], 20)[0]
    assert os.read(driver.stdout.fileno(), 100) == b"first\n"  # the program is still waiting for us
    go.touch()
    assert driver.communicate(timeout=20)[0] == b"second\n"


@pytest.mark.parametrize("use_pty", [False, True])
def test_the_last_output_is_never_lost(use_pty, capfd):
    for _ in range(15):
        assert run(["/bin/echo", "tps=5"], use_pty=use_pty).blobs["stdout"] == b"tps=5\n"
    outcome = run(python("import sys; sys.stdout.write('x' * 300_000)"), use_pty=use_pty)
    assert outcome.blobs["stdout"] == b"x" * 300_000


def test_a_program_that_ends_before_we_read_loses_nothing(monkeypatch, capfd):
    """macOS drops unread pty output when the last process holding the terminal closes it."""
    follow = capture._follow
    monkeypatch.setattr(capture, "_follow", lambda *args: time.sleep(0.5) or follow(*args))
    assert run(["/bin/echo", "tps=5"], use_pty=True).stdout == "tps=5\n"


def test_input_reaches_the_program(tmp_path):
    done = subprocess.run([*DRIVER, tmp_path / "report", "pipe", "cat"], input=b"typed", capture_output=True, timeout=20)
    assert done.stdout == b"typed"


def test_long_output_keeps_its_start_and_end(monkeypatch, capfd):
    for name, size in (("STORED_HEAD", 100), ("STORED_TAIL", 200), ("READ_TAIL", 1000)):
        monkeypatch.setattr(capture, name, size)
    text = "".join(f"{i:09}\n" for i in range(80))
    outcome = run(python(f"print('{text.encode().hex()}' and bytes.fromhex('{text.encode().hex()}').decode(), end='')"))
    assert outcome.stdout == text == capfd.readouterr().out  # metrics come from all of it
    assert outcome.blobs["stdout"] == f"{text[:100]}\n[benchtab: 500 bytes left out here]\n{text[-200:]}".encode()
    assert outcome.incomplete == ["output_truncated"]
    assert outcome.warnings == []

    outcome = run(python("for i in range(1000): print(f'{i:09}')"))
    assert len(outcome.stdout) == 100 + 1 + 1000
    assert outcome.stdout.startswith("000000000\n") and outcome.stdout.endswith("000000999\n")
    assert outcome.incomplete == ["output_truncated", "metrics_truncated"]
    assert len(outcome.warnings) == 1


def test_a_long_stream_uses_bounded_memory(monkeypatch):
    monkeypatch.setattr(capture, "READ_TAIL", 10_000)
    tape = _Tape()
    for _ in range(3000):
        tape.add(b"y" * 1000)
        assert len(tape.tail) <= 13_500
    assert tape.size == 3_000_000


def test_a_reader_that_leaves_does_not_end_the_run(tmp_path):
    report, code = tmp_path / "report", "for i in range(100_000): print('line', i)"
    driver = subprocess.Popen([*DRIVER, report, "pipe", *python(code)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    driver.stdout.read(10)
    driver.stdout.close()
    assert driver.wait(timeout=20) == 0
    assert driver.stderr.read() == b""
    assert reports(report)[0]["stdout"].endswith("line 99999\n")


def test_a_paused_reader_changes_neither_time_nor_output(tmp_path):
    report = tmp_path / "report"
    # Fills our stdout pipe, then leaves a full pipe behind when it exits.
    code = "import sys; sys.stdout.write('z' * 150_000 + 'end')"
    driver = subprocess.Popen([*DRIVER, report, "pipe", *python(code)], stdout=subprocess.PIPE)
    time.sleep(4)
    assert driver.communicate(timeout=20)[0].endswith(b"zend")
    assert reports(report)[0]["wall_seconds"] < 3
    assert reports(report)[0]["warnings"] == []


# --- How it ends -------------------------------------------------------------


def test_exit_code_and_time(capfd):
    outcome = run(python("import sys, time; time.sleep(0.3); sys.exit(3)"))
    assert (outcome.status, outcome.exit_code, outcome.signal) == ("failed", 3, None)
    assert 0.3 <= outcome.wall_seconds < 3
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # put back as it was


def test_a_crash_is_reported_as_a_shell_would(tmp_path, capfd):
    crash = python("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
    outcome = run(crash)
    assert (outcome.status, outcome.exit_code, outcome.signal) == ("failed", 137, 9)
    assert subprocess.run([*DRIVER, tmp_path / "report", "pipe", *crash], timeout=20).returncode == 137


def test_programs_that_cannot_start(tmp_path, capfd):
    plain = tmp_path / "plain.txt"
    plain.write_text("x")
    orphan = tmp_path / "orphan"
    orphan.write_text("#!/no/such/interpreter\n")
    binary = tmp_path / "binary"
    binary.write_bytes(b"\x01\x00\x02\x00")
    for file in (orphan, binary):
        file.chmod(0o755)
    for command, code, words in (
        ("no-such-program", 127, "command not found"),
        (str(orphan), 127, "interpreter"),
        (str(plain), 126, "Permission denied"),
        (str(binary), 126, "Exec format error"),
    ):
        for use_pty in (False, True):
            outcome = run([command], use_pty=use_pty)
            assert (outcome.status, outcome.exit_code, outcome.wall_seconds) == ("failed", code, None)
            assert len(outcome.warnings) == 1 and words in outcome.warnings[0]


def test_a_script_without_a_first_line_runs(tmp_path, capfd, monkeypatch):
    (tmp_path / "sweep").write_text('echo "args=$# $1"\n')
    (tmp_path / "sweep").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert run(["sweep", "a b"]).stdout == "args=1 a b\n"


@pytest.mark.parametrize("use_pty", [False, True])
def test_a_leftover_background_process_does_not_block(use_pty, capfd):
    started = time.monotonic()
    outcome = run(["/bin/sh", "-c", "sleep 8 & echo done"], use_pty=use_pty)
    assert time.monotonic() - started < 5
    assert outcome.stdout == "done\n"
    assert outcome.wall_seconds < 3
    assert len(outcome.warnings) == 1 and "still running" in outcome.warnings[0]


def test_a_chatty_background_process_does_not_block(capfd, monkeypatch):
    monkeypatch.setattr(capture, "MAX_DRAIN", 0.3)
    outcome = run(["/bin/sh", "-c", "(for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do echo x; sleep 0.1; done) & echo done"])
    assert outcome.stdout.count("x") < 12 and outcome.warnings
    outcome = run(["/bin/sh", "-c", "yes & echo done"])
    assert len(outcome.stdout) < 10_000_000 and outcome.warnings


def test_a_program_may_close_its_output_early(capfd):
    outcome = run(python("import os, sys, time; print('tps=5', flush=True); os.close(1); os.close(2); time.sleep(0.4); os._exit(4)"))
    assert (outcome.stdout, outcome.exit_code) == ("tps=5\n", 4)
    assert outcome.wall_seconds >= 0.4


# --- Signals -----------------------------------------------------------------


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_from_another_process_is_passed_on(tmp_path, number):
    report, log = tmp_path / "report", tmp_path / "log"
    # start_new_session: no terminal, like a batch job
    driver = subprocess.Popen([*DRIVER, report, "pipe", *python(COUNTER), log], stdout=subprocess.PIPE, start_new_session=True)
    wait_for(log, "ready")
    driver.send_signal(number)
    assert driver.communicate(timeout=20)[0] == b"summary=1\n"
    assert driver.returncode == 7  # the program chose its own exit code
    assert log.read_text() == f"ready\ngot {int(number)}\n"
    assert reports(report)[0]["status"] == "interrupted"


def test_an_ignored_signal_stays_ignored(tmp_path):
    """`nohup benchtab run ...` must survive the terminal closing, and so must the program."""
    report, up = tmp_path / "report", tmp_path / "up"
    code = f"import time; open({str(up)!r}, 'w').close(); time.sleep(0.5); print('tps=5')"
    driver = subprocess.Popen(["nohup", *DRIVER, report, "pipe", *python(code)], stdout=subprocess.PIPE, start_new_session=True)
    wait_for(up)
    os.killpg(driver.pid, signal.SIGHUP)
    assert driver.wait(timeout=20) == 0
    assert reports(report)[0]["status"] == "completed"


class Terminal:
    """A command in its own terminal, where writing \\x03 is a real Ctrl-C."""

    def __init__(self, command):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.execvp(command[0], [str(c) for c in command])
            finally:
                os._exit(99)

    def finish(self, seconds=20):
        """What it printed, and its exit status."""
        shown, deadline = b"", time.monotonic() + seconds
        while time.monotonic() < deadline:
            if select.select([self.fd], [], [], 0.05)[0]:
                try:
                    data = os.read(self.fd, 65536)
                except OSError as exc:
                    assert exc.errno == errno.EIO
                    data = b""
                shown += data
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                os.close(self.fd)
                return shown.decode(), status
        os.killpg(self.pid, signal.SIGKILL)
        raise AssertionError(f"still running after {seconds} s: {shown!r}")


@pytest.mark.parametrize("mode", ["pipe", "pty"])
def test_closing_the_terminal_ends_the_program_and_keeps_the_run(tmp_path, mode):
    """As with `ssh -t host benchtab run ...`, where no shell is in between."""
    report, log = tmp_path / "report", tmp_path / "log"
    terminal = Terminal([*DRIVER, report, mode, *python(COUNTER), log])
    wait_for(log, "ready")
    os.close(terminal.fd)
    deadline = time.monotonic() + 10
    while not os.waitpid(terminal.pid, os.WNOHANG)[0]:
        if time.monotonic() > deadline:
            os.killpg(terminal.pid, signal.SIGKILL)
            raise AssertionError("still running")
        time.sleep(0.05)
    assert "got 1\n" in log.read_text()
    assert reports(report)[0]["status"] == "interrupted"


@pytest.mark.parametrize("mode", ["pipe", "pty"])
def test_one_ctrl_c_reaches_the_program_once(tmp_path, mode):
    report, log = tmp_path / "report", tmp_path / "log"
    terminal = Terminal([*DRIVER, report, mode, *python(COUNTER), log])
    wait_for(log, "ready")
    os.write(terminal.fd, b"\x03")
    shown, status = terminal.finish()
    assert log.read_text() == "ready\ngot 2\n"
    assert "summary=1" in shown
    assert os.waitstatus_to_exitcode(status) == 7
    result = reports(report)[0]
    assert (result["status"], result["exit_code"], result["stdout"]) == ("interrupted", 7, "summary=1\n")


def test_ctrl_c_stops_a_sweep_loop(tmp_path):
    report, up = tmp_path / "report", tmp_path / "up"
    loop = 'for i in 1 2 3; do "$@"; done'
    code = f"import time; print('tps=5', flush=True); open({str(up)!r}, 'w').close(); time.sleep(20)"
    terminal = Terminal(["bash", "-c", loop, "bash", *DRIVER, report, "pipe", *python(code)])
    wait_for(up)
    os.write(terminal.fd, b"\x03")
    _, status = terminal.finish()
    assert os.waitstatus_to_exitcode(status) in (-2, 130)
    (result,) = reports(report)  # one run, saved, and no second one started
    assert (result["status"], result["exit_code"], result["stdout"]) == ("interrupted", 130, "tps=5\n")


# --- --pty -------------------------------------------------------------------


def test_pty_looks_like_a_terminal_and_stores_the_same_bytes(tmp_path):
    code = "import os, sys; print(sys.stdout.isatty(), sys.stderr.isatty(), os.get_terminal_size(1).columns > 0); print('e', file=sys.stderr)"
    report = tmp_path / "report"
    shown, _ = Terminal(["sh", "-c", 'stty rows 40 cols 91; exec "$@"', "sh", *DRIVER, report, "pty", *python(code)]).finish()
    assert "True True True" in shown
    result = reports(report)[0]
    assert (result["stdout"], result["stderr"], result["capture"]) == ("True True True\ne\n", "", "pty")
    code = "import os; print(os.get_terminal_size(1))"
    Terminal(["sh", "-c", 'stty rows 40 cols 91; exec "$@"', "sh", *DRIVER, report, "pty", *python(code)]).finish()
    assert "columns=91, lines=40" in reports(report)[1]["stdout"]


def test_without_a_pty_it_uses_pipes(monkeypatch, capfd):
    def fail():
        raise OSError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(os, "openpty", fail)
    outcome = run(["/bin/echo", "tps=5"], use_pty=True)
    assert (outcome.stdout, outcome.capture) == ("tps=5\n", "pipe")
    assert len(outcome.warnings) == 1 and "--pty is not available" in outcome.warnings[0]


# --- Runs inside runs --------------------------------------------------------


def test_a_wrapped_sweep_knows_its_runs(tmp_path, capfd):
    report = tmp_path / "report"
    sweep = ["sh", "-c", '"$@"; "$@"', "sh", *DRIVER, report, "pipe", "echo", "tps=5"]
    subprocess.run([*DRIVER, report, "pipe", *sweep], check=True, timeout=30)
    first, second, outer = reports(report)
    assert first["parent"] == second["parent"] == outer["id"] != first["id"]
    assert outer["parent"] is None
    assert (first["nested"], outer["nested"]) == (False, True)


def test_a_shell_that_outlives_the_run_is_not_nested(tmp_path, capfd):
    code = "import os; print(os.environ['BENCHTAB_RUN_ID'], os.environ['BENCHTAB_RUN_DIR'])"
    run_id = new_run_id()
    shown_id, folder = launch(python(code), run_id).stdout.split()
    assert shown_id == run_id
    environ = {"BENCHTAB_RUN_ID": run_id, "BENCHTAB_RUN_DIR": folder}
    assert not os.path.exists(folder)
    assert join_parent(new_run_id(), environ) is None
    # A benchtab killed with SIGKILL leaves its folder behind, but not the lock.
    os.mkdir(folder)
    open(f"{folder}/lock", "w").close()
    assert join_parent(new_run_id(), environ) is None
    assert os.listdir(folder) == ["lock"]


def test_a_program_that_empties_the_temp_folder(capfd):
    outcome = run(["sh", "-c", 'rm -r "$BENCHTAB_RUN_DIR"; echo tps=5'])
    assert (outcome.status, outcome.stdout, outcome.nested) == ("completed", "tps=5\n", False)


# --- Together with the store -------------------------------------------------


def test_the_outcome_fits_a_stored_run(tmp_path, capfd):
    outcome = run(["/bin/echo", "tps=5"])
    store, saved = Store(tmp_path / "store"), Run(status=outcome.status, exit_code=outcome.exit_code, capture=outcome.capture)
    store.save(saved, blobs=outcome.blobs)
    assert store.read_blob(saved.id, "stdout") == b"tps=5\n"
    assert re.fullmatch("completed|failed|interrupted", store.load(saved.id).status)
