import json
from pathlib import Path

import pytest

from benchtab.parse import REDACTED as R
from benchtab.parse import is_secret_name, scrub, scrub_text
from benchtab.store import Run

OUTPUTS = Path(__file__).parent / "fixtures" / "outputs"


def command(*argv, redact=()):
    return scrub(Run(command=list(argv)), {}, redact)[0].command


@pytest.mark.parametrize(
    "name",
    ["password", "mysql-password", "PGPASSWORD", "MYSQL_PWD", "REDISCLI_AUTH", "api_key", "AWS-SECRET-ACCESS-KEY",
     "hf.token", "authenticate"],
)
def test_secret_names(name):
    assert is_secret_name(name)


@pytest.mark.parametrize("name", ["key_size", "key-pattern", "keys", "threads", "PWD", "author", "tokenizer", "max-tokens"])
def test_ordinary_names_are_kept(name):
    assert not is_secret_name(name)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["sysbench", "--mysql-password=hunter2", "run"], ["sysbench", f"--mysql-password={R}", "run"]),
        (["tool", "--password", "hunter2", "--threads", "4"], ["tool", "--password", R, "--threads", "4"]),
        (["tool", "--no-auth", "--threads", "4"], ["tool", "--no-auth", "--threads", "4"]),
        (["numactl", "-N", "0", "/usr/bin/mysqlslap", "-phunter2"], ["numactl", "-N", "0", "/usr/bin/mysqlslap", f"-p{R}"]),
        (["redis-benchmark", "-p", "6390", "-a", "hunter2"], ["redis-benchmark", "-p", "6390", "-a", R]),
        (["env", "PGPASSWORD=hunter2", "pgbench", "-c", "4"], ["env", f"PGPASSWORD={R}", "pgbench", "-c", "4"]),
        (["memtier_benchmark", "--uri=redis://me:hunter2@host:1/0"], ["memtier_benchmark", f"--uri=redis://{R}@host:1/0"]),
        (["bash", "-c", "mysqlslap -phunter2 --x 1 && t --token hunter2"], ["bash", "-c", f"mysqlslap -p{R} --x 1 && t --token {R}"]),
        (["psql", "host=db password='hunter2 x' user=me"], ["psql", f"host=db password={R} user=me"]),
    ],
)
def test_command_redaction(argv, expected):
    assert command(*argv) == expected


@pytest.mark.parametrize("text", ['{"password": "hunter2", "n": 1}', "https://h/?api_key=hunter2&n=1", "password: hunter2"])
def test_inner_pairs(text):
    assert "hunter2" not in scrub_text(text)


def test_user_named_secrets():
    assert command("t", "--license", "hunter2", "-k", "hunter2", redact=["--license", "-k"]) == ["t", "--license", R, "-k", R]


def test_params_env_and_notes():
    run = Run(
        command=["redis-benchmark", "-a", "hunter2"],
        params={"a": "hunter2", "threads": "4", "url": "pg://u:hunter2@h/db"},
        note="rerun with password=hunter2",
        deps={"build_info": ["token=hunter2"]},
    )
    clean, env = scrub(run, {"API_TOKEN": "hunter2", "OMP_NUM_THREADS": "8", "PATH": "/bin"})
    assert "hunter2" not in repr(clean) + repr(env)
    assert clean.params["threads"] == "4" and env["OMP_NUM_THREADS"] == "8" and env["PATH"] == "/bin"
    assert run.params["a"] == "hunter2", "the caller's run is not changed"
    assert scrub(clean, env) == (clean, env), "scrubbing twice changes nothing"


def test_real_command_lines_are_unchanged():
    commands = [json.loads(p.read_text())["argv"] for p in OUTPUTS.glob("*/meta.json")]
    assert len(commands) >= 17
    for argv in commands:
        assert command(*argv) == argv
