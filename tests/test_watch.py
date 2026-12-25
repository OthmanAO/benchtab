"""`benchtab watch` on whole scripts. A watched script must behave as it does without it,
so many of these run the script both ways and compare."""
# ruff: noqa: F811 (the fixtures of test_cli_e2e are used here too)

import os
import shlex
import subprocess
import tempfile
from pathlib import Path

import pytest
from test_cli_e2e import BENCHTAB, PY, WAITING, bt, repo, runs, store  # noqa: F401
from test_launch import Terminal, wait_for

from benchtab import watch
from benchtab.watch import WatchError, find_programs, without_stand_ins

BENCH = 'echo "tps=$(( ${2:-1} * 100 ))"'
SWEEP = "for t in 1 2 4; do mybench --threads $t; done"


@pytest.fixture(autouse=True)
def temporary(tmp_path, monkeypatch):
    """Our own temporary folder, to see what is left behind."""
    folder = tmp_path / "temporary files"
    folder.mkdir()
    monkeypatch.setenv("TMPDIR", str(folder))
    monkeypatch.setattr(tempfile, "tempdir", None)
    yield folder
    assert list(folder.iterdir()) == []


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Create a program on PATH."""
    folder = tmp_path / "my tools"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")

    def make(name="mybench", body=BENCH, where=folder):
        where.mkdir(exist_ok=True)
        (where / name).write_text(f"#!/bin/sh\n{body}\n")
        (where / name).chmod(0o755)
        return where / name

    return make


def sweep(text, name="sweep.sh"):
    Path(name).write_text(f"#!/bin/bash\n{text}\n")
    Path(name).chmod(0o755)
    return f"./{name}"


def calls():
    return [r for r in runs() if r.kind == "run"]


def groups():
    return [r for r in runs() if r.kind == "group"]


# --- What gets recorded ------------------------------------------------------


def test_each_call_becomes_a_run(bt, program):
    real = program()
    code, out, err = bt("watch", "--record", "mybench", "--", sweep(f"{SWEEP}\nmybench --threads 8\nmybench --threads 16"))
    assert (code, out) == (0, "tps=100\ntps=200\ntps=400\ntps=800\ntps=1600\n")
    (group,) = groups()
    assert [(r.program, r.params["threads"], r.metrics["tps"].value) for r in calls()] == [
        ("mybench", "1", 100), ("mybench", "2", 200), ("mybench", "4", 400), ("mybench", "8", 800), ("mybench", "16", 1600),
    ]  # fmt: skip
    assert {r.parent for r in calls()} == {group.id} and group.parent is None and group.metrics == {}
    assert calls()[0].command == [str(real), "--threads", "1"]
    assert "recorded 5 runs: 5 mybench; see benchtab ls" in err
    assert bt("ls")[1].startswith("mybench: 5 runs\n")
    assert store().read_blob(group.id, "stdout").decode() == out


def test_known_benchmarks_need_no_option(bt, program):
    program("sysbench")
    code, _, err = bt("watch", sweep("sysbench --threads 2; ls"))
    assert code == 0 and "recording calls to" in err and "sysbench" in err
    assert [r.program for r in calls()] == ["sysbench"]


def test_options_go_to_the_calls(bt, repo, program):
    program(body="echo 'took 5 ms; tps=9'")
    other = repo.parent / "other"
    subprocess.run(["git", "init", "-q", other], check=True)
    script = sweep(f"cd '{repo.parent}'; TUNE=on mybench --fast 7")
    code, _, err = bt(
        "watch", "--record", "mybench", "--param", "label=a b", "--metric-regex", r"took=took (\d+) ms", "--metric", "took",
        "--bool-flag", "fast", "--env", "TUNE", "--build-info", "echo 'O3 x'", "--repo", "../other", script,
    )  # fmt: skip
    assert code == 0, err
    (run,) = calls()
    assert run.params == {"label": "a b", "fast": "true", "arg1": "7"}
    assert list(run.metrics) == ["took"] and run.deps["build_info"] == "O3 x" and list(run.code["repos"]) == ["other"]
    assert b'"TUNE": "on"' in store().read_blob(run.id, "env.json")


def test_calls_in_another_folder_go_to_the_same_store(bt, repo, program):
    program()
    other = repo.parent / "other"
    subprocess.run(["git", "init", "-q", other], check=True)
    bt("watch", "--record", "mybench", sweep(f"cd '{other}' && mybench"))
    assert len(calls()) == 1 and not (other / ".git/benchtab").exists()


def test_parallel_calls(bt, program):
    program()
    code, _, err = bt("watch", "--record", "mybench", sweep("for i in 1 2 3 4 5 6 7 8; do mybench --threads $i & done; wait"))
    assert code == 0 and "recorded 8 runs" in err
    assert sorted(int(r.params["threads"]) for r in calls()) == list(range(1, 9))


# --- The script doesn't notice -----------------------------------------------


@pytest.mark.parametrize(
    ("body", "text"),
    [
        (BENCH, f'{SWEEP} 2>&1 | while read x; do echo "got $x"; done'),
        (BENCH, 'out=$(mybench --threads 3 2>&1); [ "$out" = tps=300 ] && echo same'),
        ("echo no numbers here; echo oops >&2", "mybench 2>&1"),
        ("echo tps=1; exit 7", "mybench; echo $?; mybench || exit 9"),
        ("echo tps=1; exit 7", "set -e; mybench; echo not reached"),
        ('for a; do echo "[$a]"; done', """mybench '' 'a b' "it's" '$HOME' '*' -- --dir x '"' $'two\\nlines' '\\'"""),
        ("cat", "printf 'a\\nb\\n' | mybench | cat -n"),
        ("read x; echo $x", "printf '1\\n2\\n3\\n' | while read y; do echo y=$y; mybench; done"),
        ("kill -9 $$", "(mybench; echo $?) 2>/dev/null"),  # bash itself reports a killed program, on stderr
        ("yes $(printf '%01000d' 0)", "mybench | head -2"),
        ('echo "${0##*/}"', "mybench; env mybench; command mybench; (exec mybench)"),
        ("pwd", "mkdir -p 'a b'; cd 'a b'; mybench"),
    ],
)  # fmt: skip
def test_same_output_and_exit_code(bt, program, body, text):
    program(body=body)
    script = sweep(text)
    plain = subprocess.run([script], capture_output=True, text=True, timeout=30)
    code, out, err = bt("watch", "--quiet", "--record", "mybench", script)
    assert (code, out) == (plain.returncode, plain.stdout)
    assert [line for line in err.splitlines(True) if not line.startswith("benchtab: ")] == plain.stderr.splitlines(True)
    assert calls()


def test_python_files_in_the_folder_do_not_get_in_the_way(bt, program):
    program()
    Path("json.py").write_text("raise SystemExit('wrong json')")
    assert bt("watch", "--record", "mybench", sweep("mybench"))[1] == "tps=100\n"


def test_a_benchmark_runs_even_if_it_cannot_be_recorded(bt, program):
    program()
    kept = store().path
    text = f"mybench; mv '{kept}/runs' '{kept}/away'; touch '{kept}/runs'; mybench --threads 2; rm '{kept}/runs'; mv '{kept}/away' '{kept}/runs'"
    code, out, err = bt("watch", "--record", "mybench", sweep(text))
    assert (code, out) == (0, "tps=100\ntps=200\n")
    assert "a run of mybench was not recorded" in err and "recorded 1 run: 1 mybench" in err


def test_ctrl_c_records_the_call_and_stops_the_script(program, tmp_path):
    up = tmp_path / "up"
    program(body=f"exec {shlex.join([PY, '-c', WAITING, str(up)])}")
    terminal = Terminal([*BENCHTAB, "watch", "--record", "mybench", sweep(SWEEP)])
    wait_for(up)
    os.write(terminal.fd, b"\x03")
    shown, _ = terminal.finish()
    assert "Traceback" not in shown and "recorded 1 run: 1 mybench (1 not completed)" in shown
    assert [(r.status, r.metrics["tps"].value) for r in calls()] == [("interrupted", 5)]
    assert [r.status for r in groups()] == ["interrupted"]


# --- Programs that call programs ---------------------------------------------


def test_a_wrapper_that_looks_for_the_next_one_on_path(bt, program, tmp_path):
    """Like ccache: it takes its own folder off PATH and calls the same name again."""
    program()
    wrapper = program(body='PATH="${PATH#*wrappers:}"; exec mybench "$@"', where=tmp_path / "wrappers")
    path = f"{wrapper.parent}:{os.environ['PATH']}"
    done = subprocess.run(
        [*BENCHTAB, "watch", "--record", "mybench", sweep("mybench --threads 3")],
        env={**os.environ, "PATH": path}, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert (done.returncode, done.stdout) == (0, "tps=300\n"), done.stderr
    assert [r.metrics["tps"].value for r in calls()] == [300]


def test_a_benchmark_that_starts_another_is_one_run(bt, program):
    program("inner")
    program("outer", "inner; echo total_ops=7")
    bt("watch", "--record", "inner,outer", sweep("outer"))
    (run,) = calls()
    assert run.program == "outer" and run.metrics["total_ops"].value == 7


def test_watch_inside_watch(bt, program):
    program()
    inner = sweep("mybench", "inner.sh")
    outer = sweep(f"{' '.join(map(repr, BENCHTAB))} watch -q --record mybench {inner}")
    code, out, _ = bt("watch", "--record", "mybench", outer)
    assert (code, out) == (0, "tps=100\n") and len(calls()) == 1 and len(groups()) == 2


# --- Messages ----------------------------------------------------------------


def test_repeated_messages_are_shown_once(bt, program):
    program(body="echo hello")
    _, _, err = bt("watch", "--record", "mybench", sweep(SWEEP))
    assert err.count("no metrics found") == 1 and "(3 times)" in err


def test_a_warning_about_the_script_is_not_repeated_for_its_calls(bt, repo, program, monkeypatch):
    program()
    (repo.parent / "plain").mkdir()
    monkeypatch.chdir(repo.parent / "plain")
    err = bt("watch", "--record", "mybench", sweep(SWEEP))[2]
    assert err.count("not in a git repository") == 1 and "times)" not in err


def test_a_script_that_gets_past_us_is_reported(bt, program):
    """Not visible in its text; test_shell.py has the calls that are."""
    real = program()
    code, out, err = bt("watch", "--record", "mybench", sweep(f"eval \"'{real}'\"; exit 3"))
    assert (code, out) == (3, "tps=100\n")
    assert "warning: no call to mybench was recorded" in err and "./mybench" in err and "recorded 0" not in err
    assert [(r.kind, r.exit_code) for r in runs()] == [("group", 3)]


def test_only_programs_asked_for_are_missed(bt, program):
    program()
    program("other")
    err = bt("watch", "--record", "mybench", "--record", "other", sweep("mybench"))[2]
    assert "no call to other was recorded" in err and "recorded 1 run: 1 mybench" in err


def test_failed_calls_are_counted(bt, program):
    program(body="echo tps=1; exit $2")
    err = bt("watch", "--record", "mybench", sweep("mybench -x 0; mybench -x 1; exit 0"))[2]
    assert "recorded 2 runs: 2 mybench (1 not completed)" in err


def test_quiet(bt, program):
    program()
    assert "recorded" not in bt("watch", "-q", "--record", "mybench", sweep("mybench"))[2]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--record", "nosuch", "./sweep.sh"), "nosuch not found on your PATH"),
        (("--record", "./mybench", "./sweep.sh"), "a name, not a path"),
        (("--record", "mybench"), "which command"),
        (("--record", "mybench", "--metric-regex", "bad", "./sweep.sh"), "metric"),
    ],
)
def test_mistakes_are_found_before_the_script_starts(bt, program, args, message):
    program()
    sweep("touch started")
    code, _, err = bt("watch", *args)
    assert code == 2 and message in err and "Traceback" not in err and not Path("started").exists() and runs() == []


# --- The folder of stand-ins -------------------------------------------------


def test_nothing_to_record(tmp_path):
    with pytest.raises(WatchError, match="--record NAME"):
        find_programs([], str(tmp_path))


def test_a_temporary_folder_that_forbids_running_programs(bt, program, temporary, monkeypatch):
    program()
    allowed = os.access
    monkeypatch.setattr(watch.os, "access", lambda p, mode: str(temporary) not in str(p) and allowed(p, mode))
    code, out, _ = bt("watch", "--record", "mybench", sweep("mybench; command -v mybench"))
    assert code == 0 and out.splitlines()[1].startswith(str(store().path))
    assert len(calls()) == 1 and [p.name for p in store().path.iterdir() if "watch" in p.name] == []


def test_only_our_folder_leaves_path(tmp_path):
    with watch.stand_ins({"x": "/bin/echo"}, [], f"/bin::{tmp_path}:relative", tmp_path) as made:
        assert made.path != f"/bin::{tmp_path}:relative"
        assert without_stand_ins(made.path) == f"/bin::{tmp_path}:relative"
