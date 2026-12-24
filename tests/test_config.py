import json
import os
from pathlib import Path

import pytest
from test_cli_e2e import bench, bt, repo, runs  # noqa: F401

from benchtab import config
from benchtab.config import read_settings
from benchtab.parse import REDACTED

# ruff: noqa: F811 (the fixtures of test_cli_e2e are used here too)

FIXTURES = Path(__file__).parent / "fixtures" / "configs"


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def read(name, text, *args, program="bench"):
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    Path(name).write_bytes(text if isinstance(text, bytes) else text.encode())
    return read_settings(list(args) or [name], program)


def params(name, text, *args, **options):
    found = read(name, text, *args, **options)
    assert found.warnings == []
    return {key.removeprefix("cfg."): value for key, value in found.params.items()}


# --- Real files --------------------------------------------------------------


def test_a_fio_job():
    found = read_settings([str(FIXTURES / "fio-mixed.fio")], "fio")
    assert found.warnings == []
    assert found.params == {
        "cfg.global.directory": "/tmp/fio", "cfg.global.ioengine": "posixaio", "cfg.global.size": "32M",
        "cfg.global.runtime": "6", "cfg.global.time_based": "true", "cfg.global.iodepth": "4",
        "cfg.seqwrite.rw": "write", "cfg.seqwrite.bs": "128k",
        "cfg.randrw.rw": "randrw", "cfg.randrw.bs": "4k", "cfg.randrw.rwmixread": "70",
    }  # fmt: skip


@pytest.mark.parametrize("program", ["ycsb", "bin/ycsb.sh", "site.ycsb.Client"])
def test_a_ycsb_workload_has_no_extension(program):
    path = str(FIXTURES / "ycsb-workloada")
    found = read_settings(["run", "redis", "-s", "-P", path, "-p", "recordcount=5"], program)
    assert found.params["cfg.recordcount"] == "1000" and found.params["cfg.requestdistribution"] == "zipfian"
    assert len(found.params) == 9 and list(found.files) == [path]
    assert read_settings(["-P", path], "other").files == {}
    assert read_settings([path], program).files == {}


# --- Formats -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("a.json", '{"threads": 8, "ratio": 0.5, "sync": false, "name": null, "sizes": [1, 2], "none": []}',
         {"threads": "8", "ratio": "0.5", "sync": "false", "name": "null", "sizes": "1,2", "none": "[]"}),
        ("a.json", '{"a": 1, "db": {"cache": {"size": "4k"}}}', {"a": "1", "db.cache.size": "4k"}),
        ("a.json", '{"db": {"Cache-Size": 4, "x": 1}}', {"cache_size": "4", "x": "1"}),
        ("a.json", '{"jobs": [{"bs": 4}, {"bs": 8}], "n": 1}', {"jobs.1.bs": "4", "jobs.2.bs": "8", "n": "1"}),
        ("a.json", b'\xef\xbb\xbf{"a": 1}', {"a": "1"}),
        ("a.toml", 'n = 1\nday = 2026-01-02\n[db]\nurl = "x"\n', {"n": "1", "day": "2026-01-02", "db.url": "x"}),
        ("a.ini", "[main]\nMax threads = 4 ; many\npath: /x\nname = 'a # b'\nempty =\n",
         {"max_threads": "4", "path": "/x", "name": "a # b", "empty": ""}),
        ("a.cfg", "[a]\nx=1\n[b]\nx=2\n", {"a.x": "1", "b.x": "2"}),
        ("redis.conf", "# comment\nmaxmemory 100mb\nbind 127.0.0.1 ::1\nsave 900 1\nsave 300 10\n",
         {"maxmemory": "100mb", "bind": "127.0.0.1 ::1", "save": "900 1,300 10"}),
        ("postgresql.conf", "shared_buffers = 128MB\t\t# min 128kB\n#fsync = on\nwal_level='replica' # x\n",
         {"shared_buffers": "128MB", "wal_level": "replica"}),
        ("job.fio", "[j]\nthread\nfilename=/a:/b\ncpus_allowed=0-3\n",
         {"thread": "true", "filename": "/a:/b", "cpus_allowed": "0-3"}),
        ("a.properties", "! note\nredis.host=h\nb : 2\nlong = 1,\\\n   2\nurl=http\\://x\nflag\n",
         {"redis_host": "h", "b": "2", "long": "1,2", "url": "http://x", "flag": ""}),
        ("A.JSON", '{"a": 1}', {"a": "1"}),
    ],
)  # fmt: skip
def test_formats(name, text, expected):
    assert params(name, text) == expected


def test_yaml(monkeypatch):
    pytest.importorskip("yaml")
    assert params("a.yaml", "threads: 8\ndb:\n  sync: true\n") == {"threads": "8", "db.sync": "true"}
    assert "could not be read" in read("b.yml", "a: [1").warnings[0]
    assert read("c.yml", "a: &a [*a]\nb: 1\n").files  # contains itself


def test_yaml_without_pyyaml(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "yaml", None)
    found = read("a.yaml", "threads: 8\n")
    assert found.params == {} and "needs PyYAML" in found.warnings[0] and found.files["a.yaml"]["sha256"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("a.json", "{oops"), ("a.json", "[1, 2]"), ("a.json", "3"), ("a.json", b"\xff\xfe\x00"), ("a.toml", "a = "),
        ("nginx.conf", "http {\n  a 1;\n}\n"), ("a.ini", "just some words\n"), ("a.json", "[" * 100_000), ("a.json", '{"a":' * 100_000),
    ],
)  # fmt: skip
def test_a_broken_file_gives_one_warning_and_its_hash(name, text):
    found = read(name, text)
    assert found.params == {} and len(found.warnings) == 1 and "only its hash" in found.warnings[0]
    assert len(found.files[name]["sha256"]) == 64


# --- Which files -------------------------------------------------------------


@pytest.mark.parametrize("args", [["x.json"], ["--config=x.json"], ["--config", "x.json"], ["config=x.json"], ["x.json", "x.json"]])
def test_found(args):
    assert params("x.json", '{"a": 1}', *args) == {"a": "1"}


@pytest.mark.parametrize(
    "args",
    [
        ["--output=x.json"], ["--output", "x.json"], ["-o", "x.json"], ["--json-out-file", "x.json"], ["--benchmark_out=x.json"],
        ["-p", "exportfile=x.json"], ["--results-file=x.json"], ["no.json"], ["--config="], ["."], ["a\0b.json"],
    ],
)  # fmt: skip
def test_not_settings(args):
    found = read("x.json", '{"a": 1}', *args)
    assert (found.params, found.files, found.warnings) == ({}, {}, [])


def test_a_pipe_is_not_read():
    os.mkfifo("x.json")  # reading it would wait forever
    assert read_settings(["x.json"], "b").files == {}


def test_large_files_are_data():
    assert read("x.json", '{"a": "' + "x" * config.MAX_FILE + '"}').files == {}


def test_many_settings_and_long_values():
    found = read("x.json", json.dumps({f"k{i}": i for i in range(300)}))
    assert len(found.params) == 200 and found.incomplete and "more than 200" in found.warnings[0]
    one, two = (params("x.json", json.dumps({"q": "x" * 500 + end}))["q"] for end in "ab")
    assert len(one) < 80 and one != two
    assert not read("x.json", json.dumps({f"k{i}": i for i in range(200)})).incomplete


def test_two_files():
    Path("a").mkdir()
    Path("a/one.json").write_text('{"x": 1}')
    Path("two.toml").write_text("y = 2")
    assert read_settings(["a/one.json", "two.toml"], "b").params == {"cfg.x": "1", "cfg.y": "2"}
    Path("two.toml").write_text("x = 3\ny = 2")
    assert read_settings(["a/one.json", "two.toml"], "b").params == {"cfg.one.x": "1", "cfg.two.x": "3", "cfg.two.y": "2"}
    Path("one.toml").write_text("x = 4")
    assert read_settings(["a/one.json", "one.toml"], "b").params == {"cfg.one.x": "1", "cfg.one_2.x": "4"}


def test_too_many_files():
    names = [f"{i}.json" for i in range(12)]
    for i, name in enumerate(names):
        Path(name).write_text(f'{{"k{i}": 1}}')
    found = read_settings(names, "b")
    assert len(found.files) == 10 and found.incomplete and "first 10" in found.warnings[0]


# --- Whole runs --------------------------------------------------------------


@pytest.fixture
def inside(repo, monkeypatch):
    monkeypatch.chdir(repo)


def test_two_configs_differ_in_the_table(bt, inside):
    for depth in (1, 32):
        Path("job.fio").write_text(f"[j]\niodepth={depth}\nbs=4k\n")
        assert bt("run", "--program", "b", "--", *bench("iops=7"), "job.fio")[0] == 0
    out = bt("ls")[1]
    assert "cfg.iodepth" in out and "cfg.bs=4k" in out
    first, second = runs()
    assert first.deps["config"]["job.fio"]["sha256"] != second.deps["config"]["job.fio"]["sha256"]
    assert "b: 1 run\n" in bt("ls", "--where", "iodepth=32")[1]
    assert "cfg.iodepth" in bt("compare", "last~1", "last")[1]


def test_a_name_in_two_sections_has_to_be_spelled_out(bt, inside):
    Path("job.fio").write_text("[a]\nbs=1\n[b]\nbs=2\n")
    bt("run", "--", *bench("iops=7"), "job.fio")
    code, _, err = bt("ls", "--where", "bs=1")
    assert code == 2 and "cfg.a.bs, cfg.b.bs" in err
    assert "1 run\n" in bt("ls", "--where", "cfg.a.bs=1")[1]


def test_passwords_in_config_files_are_not_stored(bt, inside, repo):
    Path("redis.conf").write_text("requirepass hunter2\nport 1\nurl redis://me:hunter2@h\n")
    Path("db.json").write_text('{"db": {"pass": "hunter2", "api": {"token": "hunter2"}, "pool": "hunter3"}, "n": 1}')
    assert bt("run", "--redact", "pool", "--", *bench("iops=7"), "redis.conf", "--db", "db.json")[0] == 0
    (run,) = runs()
    assert run.params["cfg.requirepass"] == run.params["cfg.db.pass"] == run.params["cfg.db.pool"] == REDACTED
    assert run.params["cfg.port"] == "1"
    assert not [p for p in (repo / ".git/benchtab").rglob("run.json") if b"hunter" in p.read_bytes()]


def test_a_file_the_program_writes_is_not_a_setting(bt, inside):
    Path("x.json").write_text('{"old": 1}')
    Path("in.json").write_text('{"new": 1}')
    script = "echo tps=5; echo '{\"old\": 234}' > x.json; rm in.json"
    bt("run", "--", "sh", "-c", script, "sh", "x.json", "in.json")
    Path("w.sh").write_text(script)
    bt("run", "--", "sh", "w.sh", "x.json", "in.json")
    Path("in.json").write_text('{"new": 1}')
    bt("run", "--", "sh", "w.sh", "x.json", "in.json")
    run = runs()[-1]
    assert "cfg.new" in run.params and "cfg.old" not in run.params and list(run.deps["config"]) == ["in.json"]


def test_settings_a_program_prints_back_are_not_results(bt, inside):
    Path("x.json").write_text('{"depth": 4, "limit": 9}')
    bt("run", "--", *bench("depth=4 tps=5 limit=8"), "x.json")
    assert {n: m.value for n, m in runs()[0].metrics.items()} == {"tps": 5, "limit": 8}


def test_files_of_launchers_are_not_read(bt, inside):
    Path("x.json").write_text('{"a": 1}')
    bt("run", "--program", "echo", "--", "env", "FILE=x.json", "echo", "tps=5")
    assert "config" not in runs()[0].deps


def test_no_parse_args_and_labels(bt, inside):
    Path("x.json").write_text('{"a": 1}')
    bt("run", "--no-parse-args", "--", *bench("tps=5"), "x.json")
    assert runs()[-1].params == {} and "config" not in runs()[-1].deps


def test_a_warning_and_a_mark(bt, inside):
    Path("x.json").write_text(json.dumps({f"k{i}": i for i in range(300)}))
    err = bt("run", "--", *bench("tps=5"), "x.json")[2]
    assert "more than 200" in err and runs()[0].capture_incomplete == ["config_truncated"]


def test_round_trip_through_csv(bt, inside, repo):
    Path("job.fio").write_text("[a]\nbs=1\n[b]\nbs=2\n")
    bt("run", "--program", "b", "--", *bench("iops=7"), "job.fio")
    text = bt("export")[1]
    Path("out.csv").write_text(text)
    bt("import", "out.csv", "--dir", repo / "other")
    assert bt("export", "--dir", repo / "other")[1] == text and "cfg.a.bs" in text
