"""Finding calls by path in shell scripts, and `benchtab watch --fix`, which changes them."""
# ruff: noqa: F811 (the fixtures of other test files are used here too)

import io
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_cli_e2e import BENCHTAB, bt, repo, runs, store  # noqa: F401
from test_watch import calls, program, sweep  # noqa: F401

from benchtab.shell import Script, changed_lines, check, find_calls, find_script, fix

NAMES = {"db", "my bench"}
RUN = "benchtab run --program db -- "


def accepts(text):
    return subprocess.run(["bash", "-O", "extglob", "-n"], input=text.encode(), capture_output=True).returncode == 0


def fixed(text, names=NAMES):
    found = find_calls(text, names)
    assert found is not None, "gave up"
    new = fix(text, found)
    assert find_calls(new, names) == [], "a second --fix must find nothing"
    if accepts(text):  # macOS has a very old bash, which can't read everything below
        assert accepts(new), new
    return new


# --- What is a call ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "@./db --x 1",
        "@/usr/bin/db",
        "@../build/db; echo ./db",
        "@~/src/db",
        "@'./db' x",
        '@"$BIN"/db x',
        '@"$BIN/db" x',
        "@$1/db",
        '@"$(cd "$(dirname "$0")" && pwd)/db" x',
        '@"`dirname $0`/db"',
        "A=1 B='x y' @./db",
        "for t in 1 2; do @./db --t $t; done",
        "if ! @./db; then @./db & fi; wait",
        "while @./db; do break; done",
        "true && @./db || @./db | cat | @./db |& cat",
        "{ @./db; } > out",
        "(@./db)",
        "(cd build && @./db) && @./db",
        "f() { @./db \"$@\"; }\nf 1",
        "f () (@./db)",
        "function f {\n  @./db\n}",
        "out=$(@./db --x | tail -1)",
        'echo "tps: $(@./db "a)" | tail -1)"',
        "out=`@./db`",
        "x=${1:-$(@./db)}",
        "diff <(@./db 1) <(@./db 2)",
        "> log @./db",
        "2>/dev/null echo; @./db > out 5",
        "exec > >(tee log)\n@./db",
        "time @./db; time -p @./db; exec @./db",
        "nohup @./db &",
        "case $x in ./db) @./db ;; a|./db) @./db ;; (./db) : ;; esac; @./db",
        "case $x in\n  # ./db\n  a) case $y in ./db) @./db;; esac ;;\n  ./db) @./db\nesac\n@./db",
        "y=$(case a in a) @./db;; esac)",
        "echo a#b; @./db # ./db",
        "echo \\\n ./db; \\\n@./db",
        "# don't; ./db `\n@./db",
        "2>log @./db",
        "(( a = 1 << 2 ))\n@./db\n2\n@./db",
        "[[ -x a && ./db -nt b || $x =~ ^(./db|c)$ ]] && @./db",
        "(( a = 1 && 2 )); @./db; for ((i=0; i<3; i++)); do @./db; done",
        "x=$(( (1+2) * 3 )); @./db",
        "ls !(a|./db) ./db; @./db",
        "echo ${x#\"${y}\"} ${#a[@]} ${x:-'}'} $'it\\'s' \"${x:-it's}\" $# $; @./db",
        "@numactl -N 0 ./db --x",
        "@timeout 10 ./db | cat",
        "@sudo -u me ./db",
        "OMP=1 @env A=1 taskset -c 0-3 ./db",
        "@mpirun -n 4 ./db",
        "@/usr/bin/time -v ./db",
        'B="./build/db"\n@$B --x\n@"$B"',
        "export B=./db; @${B} x",
        "B=${B:-./db}; @$B",
        "@${B:-./db} x",
        "B=${1:-$ROOT/db}; @$B; @timeout 5 $B",
        "ROOT=$(pwd); B=$ROOT/db; @$B",
        'B="./db --x 1"; @$B --y',
        "B=(./db --x); @${B[@]} --y",
        "D=./build; N=db; @$D/$N",
        "if a; then B=./a/db; else B=./b/db; fi; @$B",
        "cat <<A - <<-'B'\n./db $(\nA\n./db '\n\tB\n@./db",
        "x=$(cat <<EOF\n./db )\nEOF\n); @./db",
        "cat <<< ./db; @./db",
    ],
)
def test_calls_and_only_calls_are_changed(text):
    """@ marks where the call starts."""
    text = text.replace("$@", "$*").replace("[@]", "[*]")
    assert fixed(text.replace("@", "")).replace("--quiet ", "") == text.replace("@", RUN)


@pytest.mark.parametrize(
    "text",
    [
        "db --x",  # goes through PATH, where watch records it
        "B=db; $B",
        "B=$(which db); $B",
        "ls -l ./db; [ -x ./db ] && test -f ./db",
        "sudo cp ./db /usr/bin/db",
        "make ./db; chmod +x ./db",
        "echo './db' \"./db\" > ./db",
        "FILES=(./db ./db); echo ${FILES[@]}",
        "./db/other; ./dbx; ./x/db/",
        "bash -c './db'",
        "command -v ./db",
        "./db() { :; }",
        "if a; then B=./db; else B=./other; fi; $B",  # one name would be wrong for the other
        'B="./other ./db"; $B',
        'B="./db x"; "$B"',  # the shell looks for a file with a space in its name
        "B=./db; '$B'",
        "exec -a x ./db",
    ],
)
def test_no_call_by_path(text):
    assert find_calls(text, NAMES) == []


@pytest.mark.parametrize("text", ["./db 'x", './db "x', "./db $(x", "./db `x", "./db ${x", "./db )", "./db; [[ x", "a=(./db", "$(" * 5000])
def test_text_that_makes_no_sense_is_left_alone(text):
    assert find_calls(text, NAMES) is None


def test_variables_that_need_each_other_take_no_time():
    text = "".join(f"{a}=$A$B$C$D/{i}{a}\n" for a in "ABCD" for i in range(9)) + "P=$P:x\n$A$B; $P; @./db"
    started = time.perf_counter()
    assert fixed(text.replace("@", "")) == text.replace("@", RUN)
    assert time.perf_counter() - started < 3


def test_a_missing_end_of_a_here_document():
    assert find_calls("./db\ncat <<X\n./db", NAMES)[0].line == 1


def test_a_variable_with_two_wanted_programs():
    """The table would show both under one name."""
    text = "B=./db; if a; then B=./db2; fi; $B"
    assert find_calls(text, {"db", "db2"}) == [] and len(find_calls(text.replace("db2", "x/db"), {"db"})) == 1


def test_messages_stay_out_of_output_the_script_reads():
    for text in ("./db 2>&1 | grep x", "./db \\\n --x &> log", "./db |& cat", "./db 2>log"):
        assert "benchtab run --quiet --program db -- ./db" in fixed(text)
    for text in ("./db | cat\necho 2>&1", "./db > log"):
        assert "--quiet" not in fixed(text)


def test_a_name_with_a_space():
    assert fixed("'./my bench' x") == "benchtab run --program 'my bench' -- './my bench' x"


def test_lines():
    text = "./db 1\n\necho; ./db 2; ./db 3\n  ./db 4"
    assert [call.line for call in find_calls(text, NAMES)] == [1, 3, 3, 4]
    assert [(n, a) for n, a, _ in changed_lines(text, fixed(text))] == [(1, "./db 1"), (3, "echo; ./db 2; ./db 3"), (4, "./db 4")]


# --- Which file is the script ------------------------------------------------


def test_find_script(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    Path("bin").mkdir()

    def make(name, text):
        Path(name).write_bytes(text)
        Path(name).chmod(0o755)

    make("a.sh", b"#!/usr/bin/env -S bash -e\n\xff")
    make("plain", b"echo\n")
    make("x.zsh", b"echo\n")
    make("bin/on-path", b"#!/bin/sh\n")
    make("b.py", b"#!/usr/bin/env python3\n")
    make("c.py", b"print()\n")
    make("binary", b"\x7fELF\0\0")
    make("large.sh", b"#" * 1_000_001)
    for command, path, shell in (
        (["./a.sh", "1"], "./a.sh", "bash"),
        (["bash", "-x", "a.sh"], "a.sh", "bash"),
        (["env", "A=1", "./a.sh"], "./a.sh", "bash"),
        (["zsh", "plain"], "plain", "zsh"),
        (["./plain"], "./plain", "sh"),
        (["./x.zsh"], "./x.zsh", "zsh"),
        (["on-path"], f"{tmp_path}/bin/on-path", "sh"),
    ):
        script = find_script(command)
        assert (script.path, script.shell) == (path, shell)
    assert find_script(["./a.sh"]).text.encode(errors="surrogateescape") == Path("a.sh").read_bytes()
    for command in (["./b.py"], ["python3", "c.py"], ["./binary"], ["./large.sh"], ["no-such-script"], ["bash", "-c", "./db"], ["."]):
        assert find_script(command) is None


def test_the_shell_has_the_last_word():
    script = Script("x.sh", b"if true; then :; fi\n", "sh")
    assert check(script, "if true; then ./x; fi\n") and not check(script, "if true; then\n")
    assert check(Script("x.sh", b"if true\n", "sh"), "if true\n")  # it was wrong before
    assert check(Script("x.sh", b"", "no-such-shell"), "if")


# --- watch and --fix ---------------------------------------------------------


class Keyboard(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def answer(monkeypatch):
    return lambda text: monkeypatch.setattr(sys, "stdin", Keyboard(text))


@pytest.fixture
def local(repo, program):
    """A benchmark in the folder, which is not on PATH. benchtab is."""
    program("benchtab", f'exec {shlex.join(BENCHTAB)} "$@"')
    return program("mybench", where=repo)


def test_fix_after_a_yes(bt, local, answer):
    script = sweep("for t in 1 2; do ./mybench --threads $t; done")
    before = Path(script).read_text()
    Path(script).chmod(0o750)
    answer("y\n")
    code, out, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 0 and not runs()  # it only changes the script
    assert out.splitlines() == [
        "./sweep.sh:",
        "    2 - for t in 1 2; do ./mybench --threads $t; done",
        "    2 + for t in 1 2; do benchtab run --program mybench -- ./mybench --threads $t; done",
    ]
    assert "change ./sweep.sh like this, and keep the original as sweep.sh.orig? [y/N]" in err
    assert Path("sweep.sh.orig").read_text() == before
    assert stat.S_IMODE(Path(script).stat().st_mode) == stat.S_IMODE(Path("sweep.sh.orig").stat().st_mode) == 0o750
    done = subprocess.run([script], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == (0, "tps=100\ntps=200\n")
    assert [(r.program, r.params["threads"]) for r in runs()] == [("mybench", "1"), ("mybench", "2")]
    assert "calls none of these by path: mybench" in bt("watch", "--fix", "--record", "mybench", script)[2]


@pytest.mark.parametrize("text", ["n\n", "\n", ""])
def test_no_changes_without_a_yes(bt, local, answer, text):
    script = sweep("./mybench")
    before = Path(script).read_text()
    answer(text)
    code, _, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 0 and "nothing was changed" in err
    assert Path(script).read_text() == before and not Path("sweep.sh.orig").exists()


def test_no_changes_without_a_terminal(bt, local, monkeypatch):
    script = sweep("./mybench")
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    code, out, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 2 and "+ benchtab run" in out and "run it in a terminal" in err
    assert "benchtab" not in Path(script).read_text()


def test_an_older_original_is_not_lost(bt, local, answer):
    script = sweep("./mybench")
    Path("sweep.sh.orig").write_text("precious")
    answer("y\n")
    code, _, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 2 and "already exists" in err
    assert Path("sweep.sh.orig").read_text() == "precious" and "benchtab" not in Path(script).read_text()


def test_a_script_changed_while_we_ask(bt, local, monkeypatch):
    script = sweep("./mybench")

    class Slow(Keyboard):
        def readline(self):
            Path(script).write_text("new")
            return "y\n"

    monkeypatch.setattr(sys, "stdin", Slow())
    assert bt("watch", "--fix", "--record", "mybench", script)[0] == 2
    assert Path(script).read_text() == "new" and not Path("sweep.sh.orig").exists()


def test_a_script_that_cannot_be_written(bt, local, answer):
    script = sweep("./mybench")
    Path(script).chmod(0o555)
    answer("y\n")
    if os.geteuid():
        code, _, err = bt("watch", "--fix", "--record", "mybench", script)
        assert code == 2 and "could not be written" in err and "benchtab" not in Path(script).read_text()


def test_a_result_the_shell_does_not_accept(bt, local, answer, monkeypatch):
    script = sweep("./mybench")
    answer("y\n")
    monkeypatch.setattr("benchtab.shell.check", lambda script, new: False)
    code, _, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 2 and "bash would not accept the result" in err and "benchtab" not in Path(script).read_text()


def test_fix_through_a_link(bt, local, answer):
    script = sweep("./mybench")
    os.symlink("sweep.sh", "link.sh")
    answer("y\n")
    assert bt("watch", "--fix", "--record", "mybench", "./link.sh")[0] == 0
    assert Path("link.sh").is_symlink() and "benchtab run" in Path(script).read_text()


@pytest.mark.parametrize(
    ("text", "message"),
    [("./mybench 'x", "could not be understood"), ("", "calls none of these by path: db_bench, fio")],
)
def test_nothing_to_fix(bt, local, answer, text, message):
    answer("y\n")
    script = sweep(text)
    before = Path(script).read_text()
    assert message in bt("watch", "--fix", script)[2]
    assert Path(script).read_text() == before


def test_fix_needs_a_shell_script_and_benchtab(bt, repo, program, answer, monkeypatch):
    answer("y\n")
    Path("x.py").write_text("")
    assert "x.py is not a shell script" in bt("watch", "--fix", "python3", "x.py")[2] or "not a shell script" in bt("watch", "--fix", "python3", "x.py")[2]
    script = sweep("./mybench")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    code, _, err = bt("watch", "--fix", "--record", "mybench", script)
    assert code == 2 and "not on your PATH" in err and "benchtab run" not in Path(script).read_text()


def test_watch_names_the_lines(bt, local, program):
    program("other")
    code, out, err = bt("watch", "--record", "mybench,other", sweep("other\n./mybench\n./mybench --threads 2"))
    assert (code, out) == (0, "tps=100\ntps=100\ntps=200\n")
    assert "./sweep.sh line 3 calls mybench by its path" in err and "./sweep.sh line 4 calls mybench" in err
    assert "to change the script: benchtab watch --fix --record=mybench --record=other -- ./sweep.sh" in err
    assert "no call to" not in err and [r.program for r in calls()] == ["other"]


def test_a_script_with_only_calls_by_path_is_not_started(bt, local):
    code, _, err = bt("watch", "--record", "mybench", sweep("touch started\n" + "./mybench\n" * 7))
    assert code == 2 and "it was not started" in err and "(2 more like these)" in err and err.count("by its path") == 5
    assert not Path("started").exists() and runs() == []


def test_known_and_configured_names_are_looked_for(bt, local, program):
    program("fio")
    program("sysbench", where=Path.cwd())
    Path(".benchtab.toml").write_text("[watch]\nrecord = ['mybench', 'fio']\n")
    err = bt("watch", sweep("fio; ./sysbench; ./mybench"))[2]
    assert "calls sysbench by its path" in err and "calls mybench by its path" in err
    assert [r.program for r in calls()] == ["fio"]


def test_benchtab_run_inside_a_watched_script_uses_the_same_store(bt, local, repo):
    program_line = f"{shlex.join(BENCHTAB)} run -q --program mybench -- {local}"
    elsewhere = repo.parent / "elsewhere"
    elsewhere.mkdir()
    code, _, err = bt("watch", "--record", "sh", sweep(f"cd '{elsewhere}'; {program_line}"))
    assert code == 0 and [r.program for r in calls()] == ["mybench"] and "recorded 1 run: 1 mybench" in err
