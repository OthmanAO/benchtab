"""Whole commands, as typed. Most run in this process, which is faster. Those about
signals, pipes and parallel runs start a real benchtab."""

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from test_launch import Terminal, wait_for

from benchtab import cli
from benchtab.store import Store

PY = sys.executable
BENCHTAB = [PY, "-m", "benchtab.cli"]
FIXTURES = Path(__file__).parent / "fixtures" / "outputs"


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch):
    """An empty repository to work in, without the developer's own settings."""
    for name in [n for n in os.environ if n.startswith(("GIT_", "BENCHTAB_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", path], check=True)
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def bt(capfd):
    """Run one command: its exit code, stdout and stderr."""

    def call(*args):
        capfd.readouterr()
        try:
            code = cli.main([str(a) for a in args])
        except SystemExit as exc:
            code = exc.code
        return code, *capfd.readouterr()

    return call


def store():
    return Store(cli.find_store()[0])


def runs():
    return list(store().iter_runs(warn=pytest.fail))


def bench(text, code=0):
    """A program that prints `text`. benchtab calls it "python", since it has no file."""
    return [PY, "-c", f"import sys; print({text!r}); sys.exit({code})"]


# --- A first session ---------------------------------------------------------


def test_a_first_session_on_real_output(bt):
    pgbench = next(FIXTURES.glob("pgbench-tpcb/*stdout*"))
    for clients in (1, 8):
        code, out, err = bt("run", "--program", "pgbench", "--param", f"clients={clients}", "--no-parse-args", "--", "cat", pgbench)
        assert (code, out) == (0, pgbench.read_text())
        assert "saved run" in err and "tps=" in err and "warning" not in err
    code, table, _ = bt("ls")
    assert code == 0
    assert table.startswith("pgbench: 2 runs\n") and "clients" in table and "Same in both:" in table and "tps=" in table
    code, text, _ = bt("compare", "last~1", "last")
    assert code == 0 and "clients" in text


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.iterdir() if p.is_dir()))
def test_every_real_output_makes_a_table(bt, name, monkeypatch):
    files = [f for f in (FIXTURES / name).iterdir() if "stdout" in f.name or "stderr" in f.name]
    assert files
    assert bt("run", "--program", name, "--no-parse-args", "cat", *files)[0] == 0
    (run,) = runs()
    monkeypatch.setattr(cli, "_screen", lambda: __import__("benchtab.view").view.Screen(100))
    code, table, err = bt("ls")
    assert (code, err) == (0, "")
    assert table.startswith(f"{name}: 1 run\n") and max(map(len, table.splitlines())) <= 100
    assert run.metrics or "no metrics found" in table


# --- run ---------------------------------------------------------------------


def test_the_command_is_run_exactly_as_typed(bt):
    show = [PY, "-c", "import sys; print(sys.argv[1:])"]
    tail = ["--param", "b=2", "-n", "-1", "--pty", "--", "x", "--dir", "a b", ""]
    for start in ([], ["--"]):
        code, out, _ = bt("run", "--param", "a=1", *start, *show, *tail)
        assert (code, out) == (0, f"{tail}\n")
        assert runs()[-1].command == [*show, *tail]
        assert runs()[-1].params["a"] == "1" and runs()[-1].capture == "pipe"


def test_everything_is_recorded(bt, repo, monkeypatch):
    (repo / "a.c").write_text("int a;")
    subprocess.run("git add a.c && git -c user.name=t -c user.email=t@e.x commit -qm x", shell=True, check=True)
    (repo / "a.c").write_text("int b;")
    monkeypatch.setenv("OMP_NUM_THREADS", "4")
    monkeypatch.setenv("TUNE", "yes")
    assert bt("run", "--env", "TUNE", "--build-info", "echo O3", *bench("tps=5 lat=3ms"), "--threads", "8")[0] == 0
    (run,) = runs()
    assert (run.status, run.exit_code, run.kind, run.parent) == ("completed", 0, "run", None)
    assert run.code["dirty"] and len(run.code["sha"]) == 40 and run.machine["cpu"] and run.deps["build_info"] == "O3"
    assert run.params["threads"] == "8" and run.wall_seconds > 0
    assert (run.metrics["tps"].value, run.metrics["lat"].unit) == (5, "ms")
    assert store().read_blob(run.id, "stdout") == b"tps=5 lat=3ms\n" and b"int b;" in store().read_blob(run.id, "diff")
    env = json.loads(store().read_blob(run.id, "env.json"))
    assert (env["OMP_NUM_THREADS"], env["TUNE"]) == ("4", "yes")


def test_the_exit_code_is_the_programs(bt):
    code, out, err = bt("run", "--", *bench("tps=5", 3))
    assert (code, out) == (3, "tps=5\n") and "(failed, exit code 3)" in err
    code, _, err = bt("run", "no-such-program")
    assert code == 127 and "command not found" in err
    assert bt("run", "--metric-regex", "x=(1)", "no-such-program")[2].count("warning") == 1  # not about metrics too
    assert [(r.status, r.exit_code) for r in runs()] == [("failed", 3), ("failed", 127), ("failed", 127)]
    assert "3 failed or interrupted hidden" in bt("ls")[1]


def test_mistakes_show_before_the_benchmark_starts(bt, tmp_path):
    ran = tmp_path / "ran"
    (tmp_path / "file").write_text("")
    for options, words in (
        (["--metric-regex", "x=("], "--metric-regex x"),
        (["--metric-regex", "x"], "NAME=REGEX"),
        (["--param", "x"], "NAME=VALUE"),
        (["--repo", tmp_path / "nowhere"], "no such folder"),
        (["--dir", tmp_path / "file" / "store"], "can't store runs"),
        (["--bogus"], "unrecognized arguments: --bogus"),
    ):
        code, _, err = bt("run", *options, "touch", ran)
        assert code == 2 and words in err and "Traceback" not in err
    assert bt("run")[0] == bt("run", "--")[0] == 2
    store().path.mkdir(exist_ok=True)
    (store().path / "settings.json").write_text("{")
    code, _, err = bt("run", "touch", ran)
    assert code == 2 and "settings.json" in err
    assert not ran.exists()


def test_a_run_that_cannot_be_saved_keeps_its_exit_code(bt):
    path = shlex.quote(str(store().runs))
    code, out, err = bt("run", "sh", "-c", f"rm -r {path}; touch {path}; echo tps=5; exit 4")
    assert (code, out) == (4, "tps=5\n")
    assert "this run was not recorded" in err and "Traceback" not in err


def test_a_bug_in_reading_metrics_does_not_lose_the_run(bt, monkeypatch):
    monkeypatch.setattr(cli, "extract", lambda *_: 1 / 0)
    code, _, err = bt("run", *bench("tps=5"))
    assert code == 0 and "could not be read (ZeroDivisionError" in err
    (run,) = runs()
    assert store().read_blob(run.id, "stdout") == b"tps=5\n"


def test_labels(bt, monkeypatch):
    monkeypatch.setenv("BENCHTAB_PARAM_BUILD", "fast")
    monkeypatch.setenv("BENCHTAB_PARAM_DB_PASSWORD", "hunter2")
    _, _, err = bt("run", "--param", "threads=9", *bench("tps=5"), "--threads", "8", "--size", "4k")
    assert "labels from BENCHTAB_PARAM_*: build=fast, db_password=<redacted>" in err
    bt("run", "--no-parse-args", *bench("tps=5"), "--threads", "8")
    first, second = runs()
    assert first.params == {"threads": "9", "size": "4k", "build": "fast", "db_password": "<redacted>"}
    assert second.params == {"build": "fast", "db_password": "<redacted>"}


def test_secrets_never_reach_the_store(bt):
    bt("run", "--redact", "pin", *bench("tps=5"), "--pin", "hunter2", "--password=hunter2", "--url", "db://u:hunter2@host/x")
    bt("run", *bench("tps=5"), "--pin", "hunter2")  # remembered
    bt("note", "last", "password=hunter2")
    assert [r.params["pin"] for r in runs()] == ["<redacted>"] * 2
    files = [f for f in store().path.rglob("*") if f.is_file() and f.suffix != ".gz"]
    assert len(files) >= 3 and not any(b"hunter2" in f.read_bytes() for f in files)


def test_metric_options(bt):
    text = "tps=5 lat=3\ntook 12 ms"
    bt("run", "--metric", "tps", "--metric-regex", r"took=took (\d+) ms", *bench(text))
    bt("run", "--ignore-metric", "tps", *bench(text))
    assert [list(r.metrics) for r in runs()] == [["tps", "took"], ["lat"]]
    _, _, err = bt("run", *bench("tps=5\ntps=7"))
    assert "tps=7 (last of 2)" in err
    _, _, err = bt("run", *bench("hello"))
    assert "no metrics found" in err
    assert "? no metrics found" in bt("ls")[1]


def test_quiet(bt):
    assert bt("run", "-q", *bench("tps=5")) == (0, "tps=5\n", "")


def test_outside_a_repository(bt, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, _, err = bt("run", *bench("tps=5"))
    assert err.count("not in a git repository") == 1
    assert (tmp_path / ".benchtab" / "runs").is_dir()
    assert ": 1 run\n" in bt("ls")[1]


def test_a_damaged_repository_gives_one_warning(bt, repo):
    (repo / ".git" / "HEAD").unlink()
    _, _, err = bt("run", *bench("tps=5"))
    assert err.count("warning") == 1 and "does not recognize it" in err


def test_a_wrapped_sweep_is_not_a_result(bt, repo):
    inner = shlex.join([*BENCHTAB, "run", "--param", "t=$t", "--", *bench("tps=5")]).replace("'t=$t'", "t=$t")
    (repo / "sweep.sh").write_text(f"for t in 1 2; do {inner}; done\n")
    code, _, err = bt("run", "sh", "sweep.sh")
    assert code == 0 and "the runs inside it have their own rows" in err
    outer, *inner_runs = runs()
    assert (outer.kind, outer.metrics) == ("group", {})
    assert [(r.parent, r.params["t"]) for r in inner_runs] == [(outer.id, "1"), (outer.id, "2")]
    assert "2 runs" in bt("ls")[1] and "3 runs" in bt("ls", "--all")[1]


def test_an_inner_run_that_never_starts_leaves_the_outer_one_alone(bt):
    failing = shlex.join([*BENCHTAB, "run", "--repo", "/nowhere", "true"])
    bt("run", "sh", "-c", f"{failing}; echo tps=5")
    (run,) = runs()
    assert run.kind == "run" and run.metrics["tps"].value == 5


def test_parallel_runs_are_all_kept(repo):
    started = [subprocess.Popen([*BENCHTAB, "run", "-q", "echo", f"tps={i}"], stdout=subprocess.DEVNULL) for i in range(20)]
    assert [p.wait(timeout=60) for p in started] == [0] * 20
    assert sorted(r.metrics["tps"].value for r in runs()) == list(range(20))


def test_an_endless_program_ends_when_nobody_reads_it():
    command = f"{' '.join(map(repr, BENCHTAB))} run -q -- yes {'y' * 1000} | head -2"
    done = subprocess.run(["bash", "-c", f"{command}; exit ${{PIPESTATUS[0]}}"], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == (141, f"{'y' * 1000}\n" * 2)
    assert [(r.status, r.exit_code) for r in runs()] == [("failed", 141)]


def test_a_benchmark_finishes_when_nobody_reads_it():
    slow = "echo start; sleep 0.3; echo more; sleep 0.1; echo tps=5"
    subprocess.run(["bash", "-c", '"$@" | head -1', "bash", *BENCHTAB, "run", "-q", "sh", "-c", slow], check=True, timeout=30)
    assert [(r.status, r.metrics["tps"].value) for r in runs()] == [("completed", 5)]


# --- Ctrl-C ------------------------------------------------------------------

LOOP = 'for i in 1 2 3; do "$@"; done'


def test_a_run_is_saved_when_nobody_can_read_our_messages():
    ours, its = os.pipe()
    os.close(ours)
    done = subprocess.run([*BENCHTAB, "run", *bench("hello", code=3)], stdout=subprocess.PIPE, stderr=its)
    os.close(its)
    assert (done.returncode, done.stdout) == (3, b"hello\n") and len(runs()) == 1


# Prints a result, creates a file and waits. Not a shell script with `sleep`: a shell can miss
# a Ctrl-C in the instant it starts a command, with or without benchtab.
WAITING = """if True:
    import signal, sys, time
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    print("tps=5", flush=True)
    open(sys.argv[1], "w").close()
    time.sleep(20)
"""


def test_ctrl_c_records_the_run_and_stops_the_loop(tmp_path):
    up = tmp_path / "up"
    terminal = Terminal(["bash", "-c", LOOP, "bash", *BENCHTAB, "run", PY, "-c", WAITING, up])
    wait_for(up)
    os.write(terminal.fd, b"\x03")
    shown, _ = terminal.finish()
    assert "(interrupted, exit code 130)" in shown and "Traceback" not in shown
    (run,) = runs()
    assert (run.status, run.metrics["tps"].value) == ("interrupted", 5)


def test_ctrl_c_while_saving_keeps_the_run_and_stops_the_loop(tmp_path):
    saving = tmp_path / "saving"
    slow = f"""if True:
        import sys, time
        from benchtab import cli
        real = cli.extract
        def extract(*args):
            open({str(saving)!r}, "w").close()
            time.sleep(1)
            return real(*args)
        cli.extract = extract
        cli.main(sys.argv[1:])
    """
    terminal = Terminal(["bash", "-c", LOOP, "bash", PY, "-c", slow, "run", "echo", "tps=5"])
    wait_for(saving)
    os.write(terminal.fd, b"\x03")
    os.write(terminal.fd, b"\x03")
    shown, _ = terminal.finish()
    assert shown.count("saving the run") == 1
    (run,) = runs()
    assert (run.status, run.metrics["tps"].value) == ("completed", 5)


# --- The other commands ------------------------------------------------------


def test_ls_options(bt):
    for threads in (1, 8, 16):
        bt("run", "--program", "bench", *bench(f"tps={threads * 10}"), "--threads", threads)
    bt("run", "echo", "tps=1")
    assert "echo: 1 run\n" in bt("ls")[1]
    table = bt("ls", "--program", "bench", "--where", "threads>1", "--sort", "tps", "--desc", "--cols", "threads,tps", "--since", "1h")[1]
    assert [line.split()[-2:] for line in table.splitlines()[1:4]] == [["threads", "tps"], ["16", "160"], ["8", "80"]]
    assert "2 programs: 4 runs" in bt("ls", "--all-programs")[1]
    assert "No runs" in bt("ls", "--since", "2100-01-01")[1]
    for wrong in (["--since", "soon"], ["--where", "tps"], ["--cols", "nope"], ["--sort", "nope"], ["--program", "nope"]):
        code, out, err = bt("ls", *wrong)
        assert (code, out) == (2, "") and err.startswith("benchtab: ") and err.count("\n") == 1


def test_ls_skips_a_damaged_run(bt):
    for i in (1, 2):
        bt("run", "echo", f"tps={i}")
    (store().runs / store().ids()[0] / "run.json").write_text("{")
    code, out, err = bt("ls")
    assert code == 0 and "1 run\n" in out and "skipped" in err


def test_note_remove_restore(bt):
    for i in (1, 2, 3):
        bt("run", "echo", f"tps={i}")
    ids = store().ids()
    assert bt("note", "last", "baseline")[0] == 0 and "baseline" in bt("ls")[1]
    bt("note", "last", "")
    assert "baseline" not in bt("ls")[1]
    code, _, err = bt("rm", "last", "last~1")  # both are looked up before either moves
    assert code == 0 and store().ids() == ids[:1]
    assert bt(*err.partition("benchtab restore")[2].split(), "last")[0] != 0  # a stray word is an error
    assert bt("restore", *err.partition("benchtab restore")[2].split())[0] == 0 and store().ids() == ids
    code, out, err = bt("where")
    assert out == f"{store().path}\n" and "3 runs" in err
    code, _, err = bt("rm", "zzz")
    assert code == 2 and "no run matches" in err


def test_gc_asks_first(bt, monkeypatch):
    bt("run", "echo", "tps=1")
    bt("rm", "last")
    assert bt("gc")[0] == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))  # not a terminal
    code, _, err = bt("gc", "--trash")
    assert code == 2 and "--yes" in err and len(store().trashed_ids()) == 1

    class Keyboard(io.StringIO):
        def isatty(self):
            return True

    for answer, left in (("\n", 1), ("n\n", 1), ("y\n", 0)):
        monkeypatch.setattr(sys, "stdin", Keyboard(answer))
        assert bt("gc", "--trash")[0] == 0 and len(store().trashed_ids()) == left
    bt("run", "echo", "tps=1")
    assert "nothing to delete" in bt("gc", "--older-than", "1d", "--yes")[2]
    assert bt("gc", "--older-than", "0m", "--yes")[0] == 0
    (run,) = runs()
    assert run.metrics and store().read_blob(run.id, "stdout") is None


def test_a_closed_pipe_is_not_an_error(bt):
    bt("run", "echo", "tps=1")
    done = subprocess.run(["bash", "-c", f"{shlex.join([*BENCHTAB, 'ls'])} | true; exit ${{PIPESTATUS[0]}}"], capture_output=True)
    assert (done.returncode, done.stderr) == (0, b"")


def test_arguments_that_are_not_text(bt):
    odd = os.fsdecode(b"caf\xe9")
    assert bt("run", "echo", odd)[0] == 0
    assert bt("ls", "--cols", "arg1")[0] == 0


def test_windows_gets_a_clear_message():
    code = "import sys; sys.platform = 'win32'; sys.modules['fcntl'] = None; import benchtab.cli"
    done = subprocess.run([PY, "-c", code], capture_output=True, text=True)
    assert done.returncode == 1 and done.stderr == "benchtab: Windows is not supported; use Linux, macOS or WSL\n"


# --- import and export -------------------------------------------------------

SHEET = "Date,Num threads,Throughput (ops/s),Password\n2026-11-02,1,100,hunter2\n2026-11-03,2,190,hunter2\n"


def test_import_joins_new_runs(bt, repo):
    (repo / "old.csv").write_text(SHEET)
    args = ("import", "old.csv", "--program", "kv", "--rename", "Num threads=threads")
    code, out, err = bt(*args, "--dry-run")
    assert code == 0 and "parameter threads" in out and "2 runs to import" in err and "nothing was imported" in err
    assert not store().path.exists() and store().load_aliases() == {}

    code, _, err = bt(*args)
    assert code == 0 and "imported 2 runs" in err and "num_threads is now shown as threads" in err
    assert store().load_aliases() == {"num_threads": "threads"}
    assert "hunter2" not in "".join(p.read_text() for p in store().path.rglob("*.json"))
    assert bt("run", "-q", "--program", "kv", "--", *bench("throughput=300 ops/s"), "--num-threads=4")[0] == 0
    out = bt("ls", "--cols", "threads,throughput")[1]
    assert "kv: 3 runs" in out and "num_threads" not in out
    assert [line.split()[-2:] for line in out.splitlines() if line.split()[-1:] in (["100"], ["190"], ["300"])] == [
        ["1", "100"], ["2", "190"], ["4", "300"],
    ]  # fmt: skip

    assert "imported 0 runs; 2 runs already here" in bt(*args)[2]
    assert "moved 2 runs imported from old.csv to the trash" in bt("import", "--undo")[2]
    assert [r.source for r in runs()] == ["run"]
    assert bt("import", "--undo")[0] == 2
    assert "imported 2 runs" in bt(*args)[2]


def test_undo_takes_only_the_last_import(bt, repo):
    for n in (1, 2):
        (repo / f"{n}.csv").write_text(f"threads,tps\n{n},5\n")
        assert bt("import", f"{n}.csv", "--program", "kv")[0] == 0
    bt("import", "--undo")
    assert [r.params["threads"] for r in runs()] == ["1"]


def test_undated_rows_say_imported(bt, repo):
    (repo / "a.csv").write_text("threads,tps\n1,5\n")
    bt("import", "a.csv", "--program", "kv")
    assert " imported " in bt("ls")[1]


def test_export_takes_the_filters_of_ls(bt, repo):
    (repo / "a.csv").write_text("threads,tps\n1,5\n2,6\n3,7\n")
    bt("import", "a.csv", "--program", "kv")
    code, out, err = bt("export", "--csv", "--where", "threads>=2")
    assert code == 0 and len(out.splitlines()) == 3 and "exported 2 runs" in err
    (repo / "b.csv").write_text(out)
    assert bt("import", "b.csv", "--dir", repo / "other")[0] == 0
    assert bt("export", "--dir", repo / "other")[1] == out


def test_export_leaves_out_sweep_scripts(bt):
    from benchtab.store import Run, new_run_id

    for kind in ("run", "group"):
        store().save(Run(id=new_run_id(), kind=kind, program="kv", status="completed"))
    assert len(bt("export", "--all")[1].splitlines()) == 2


def test_renaming_a_note_column_changes_no_other_run(bt, repo):
    (repo / "a.csv").write_text("threads,tps,Remark here\n1,5,hello\n")
    assert bt("import", "a.csv", "--program", "kv", "--rename", "Remark here=note")[0] == 0
    assert runs()[0].note == "hello" and store().load_aliases() == {}


def test_export_of_nothing(bt):
    code, out, err = bt("export")
    assert code == 0 and out == "" and "exported 0 runs" in err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "which file"), (("no.csv", "--program", "x"), "can't read"), (("a.csv",), "--program"),
        (("a.csv", "--program", "x", "--rename", "tps"), "OLD=NEW"), (("a.csv", "--program", "x", "--param-cols", "zz"), "no column 'zz'"),
    ],
)  # fmt: skip
def test_import_mistakes_change_nothing(bt, repo, args, message):
    (repo / "a.csv").write_text("threads,tps\n1,5\n")
    code, _, err = bt("import", *args)
    assert code == 2 and message in err and "Traceback" not in err and not store().path.exists()
