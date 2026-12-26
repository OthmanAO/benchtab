"""A script passed as standard input: `duckdb < q.sql`."""
# ruff: noqa: F811 (the fixtures of test_cli_e2e are used here too)

import hashlib
import subprocess
from pathlib import Path

import pytest
from test_cli_e2e import BENCHTAB, bt, repo, runs, store  # noqa: F401

from benchtab import config

TEXT = "select 1;\n"
HASH = hashlib.sha256(TEXT.encode()).hexdigest()


def sh(script):
    result = subprocess.run(["bash", "-c", script, *map(str, BENCHTAB)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout


RUN = '"$0" "$@" run --program p'


def test_the_script_is_recorded_and_still_read(bt):
    Path("sql").mkdir()
    Path("sql/q.sql").write_text(TEXT)
    assert sh(f"{RUN} -- cat < sql/q.sql") == TEXT
    (run,) = runs()
    assert run.params == {"stdin": "sql/q.sql", "stdin_hash": HASH[:8]}
    assert run.deps["stdin"] == {"path": "sql/q.sql", "sha256": HASH}


def test_a_script_somewhere_else_and_your_own_labels(bt, tmp_path):
    other = tmp_path / "other.sql"
    other.write_text(TEXT)
    sh(f"{RUN} --param stdin=mine -- true < '{other}'")
    (run,) = runs()
    assert run.params["stdin"] == "mine" and run.deps["stdin"]["path"] == str(other.resolve())


def test_all_of_a_long_script_counts(bt):
    text = TEXT * 300_000  # 3 MB
    Path("q.sql").write_text(text)
    sh(f"{RUN} -- true < q.sql")
    assert runs()[0].deps["stdin"]["sha256"] == hashlib.sha256(text.encode()).hexdigest()


def test_a_changed_script_shows_in_the_table(bt):
    for text in (TEXT, "select 2;\n"):
        Path("q.sql").write_text(text)
        sh(f"{RUN} -- echo tps=5 < q.sql")
    table = bt("ls")[1]
    assert "stdin_hash" in table.splitlines()[1] and "stdin=q.sql" in table


@pytest.mark.parametrize("how", ["echo 'select 1;' | {}", "{} < /dev/null", "{} <&-", "echo 1 > list; while read -r n; do {}; done < list"])
def test_other_input_is_not_a_script(bt, how):
    sh(how.format(f"{RUN} -- true"))
    (run,) = runs()
    assert run.params == {} and "stdin" not in run.deps


def test_a_deleted_file_is_inline(bt):
    """Many shells pass `<< EOF` as a temporary file that is already deleted."""
    Path("t").write_text(TEXT)
    sh(f"exec < t; rm t; {RUN} -- true")
    assert runs()[0].params == {"stdin": "(inline)", "stdin_hash": HASH[:8]}


def test_a_large_file_has_no_hash(tmp_path, monkeypatch):
    path = tmp_path / "data"
    path.write_text(TEXT)
    seen = {}
    with path.open() as file:
        for limit in (len(TEXT), len(TEXT) - 1):
            monkeypatch.setattr(config, "MAX_STDIN", limit)
            real = {name: getattr(config.os, name) for name in ("fstat", "lseek", "pread")}
            with monkeypatch.context() as m:
                for name, function in real.items():
                    m.setattr(config.os, name, lambda fd, *rest, f=function: f(file.fileno(), *rest))
                m.setattr(config.fcntl, "F_GETPATH", 0, raising=False)
                m.setattr(config.fcntl, "fcntl", lambda *a: b"/x/data\0\0")
                seen[limit] = config.read_stdin()
    assert seen == {len(TEXT): ("/x/data", HASH), len(TEXT) - 1: ("/x/data", None)}
