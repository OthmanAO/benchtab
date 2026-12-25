"""`.benchtab.toml`: where it is found, what it changes, and what a mistake in it does."""
# ruff: noqa: F811 (fixtures of other test files are used here too)

import subprocess

import pytest
from test_cli_e2e import bench, bt, repo, runs, store  # noqa: F401
from test_watch import program, sweep  # noqa: F401

from benchtab.project import FILE, ProjectError, find_project, read_project


@pytest.fixture
def settings(repo):
    def write(text, folder=repo):
        (folder / FILE).write_text(text)
        return folder / FILE

    return write


def last():
    return max(runs(), key=lambda run: run.id)


# --- Finding and reading it --------------------------------------------------


def test_found_in_a_parent_but_not_outside_the_repository(repo, settings, tmp_path):
    deep = repo / "a" / "b"
    deep.mkdir(parents=True)
    settings("", tmp_path)
    assert find_project(deep) is None
    outer = settings("")
    assert find_project(deep) == outer
    assert find_project(repo) == outer
    inner = settings("", repo / "a")
    assert find_project(deep) == inner


def test_outside_a_repository_every_parent_counts(tmp_path, settings):
    plain = tmp_path / "plain" / "deep"
    plain.mkdir(parents=True)
    (plain / FILE).mkdir()  # a folder of that name is not the file
    assert find_project(plain) is None
    assert find_project(plain) != settings("", tmp_path / "plain")
    assert find_project(plain) == tmp_path / "plain" / FILE


def test_the_git_file_of_a_worktree_is_a_border_too(tmp_path, settings):
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / ".git").write_text("gitdir: /elsewhere\n")
    settings("", tmp_path)
    assert find_project(tmp_path / "tree") is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[metrics\n", "not valid TOML"),
        ('[metrics]\nregex = { x = "took (\\d+)" }', "put patterns in single quotes"),
        ("x = " + "[" * 100_000, "not valid TOML"),
        ("metrics = 3", "metrics in .benchtab.toml has to be a section"),
        ("[params]\nredact = 'license'", "[params] redact in .benchtab.toml has to look like"),
        ("[params]\nredact = [1]", "[params] redact"),
        ("[params]\nredact = ['']", "[params] redact"),
        ("[columns]\nrename = ['a']", "[columns] rename"),
        ("[columns]\nrename = { a = 1 }", "[columns] rename"),
        ("[columns]\nrename = { a = '--' }", "needs two names"),
        ("[metrics]\nregex = { x = 'took \\d+' }", "put parentheses"),
        ("[metrics]\nregex = { x = '(' }", "[metrics] regex in .benchtab.toml: x"),
        ("[metrics]\nregex = { '-' = '(1)' }", "is not a name"),
        ("[watch]\nrecord = ['../evil']", "names, not paths"),
    ],
)
def test_a_mistake_stops_before_the_benchmark(bt, settings, repo, text, message):
    path = settings(text)
    with pytest.raises(ProjectError) as error:
        read_project(path)
    assert message in str(error.value)
    code, out, err = bt("run", "touch", "started")
    assert (code, out) == (2, "")
    assert message in err and len(err.splitlines()) == 1
    assert not (repo / "started").exists() and not runs()


def test_an_unreadable_file(settings):
    path = settings("")
    path.chmod(0)
    with pytest.raises(ProjectError, match="could not be read"):
        read_project(path)


def test_unknown_names_are_only_warnings(bt, settings):
    settings("top = 1\n[metric]\nregex = {}\n[params]\nredacted = ['x']\nbuild_info = 'touch evil'\n")
    code, _, err = bt("run", "-q", *bench("tps=5"))
    assert code == 0 and len(runs()) == 1
    lines = err.splitlines()
    assert sum("warning: unknown" in line for line in lines) == 4
    assert any("[metric] in .benchtab.toml; did you mean metrics?" in line for line in lines)
    assert any("redacted under [params]" in line and "did you mean redact?" in line for line in lines)
    assert "warning: unknown section [top]" in bt("ls")[2]


def test_nothing_in_it_runs_a_command(bt, settings, repo):
    settings("build_info = 'touch evil'\nbuild-info = 'touch evil'\n[run]\nbuild_info = 'touch evil'\n[params]\nbuild_info = 'touch evil'")
    bt("run", *bench("tps=5"))
    bt("ls")
    assert not (repo / "evil").exists() and len(runs()) == 1


# --- Metrics and parameters --------------------------------------------------

REGEX = "[metrics]\nregex = { took = 'took (\\d+) ms', 'Load Time' = 'loaded in (\\d+)' }\n"


def test_patterns_of_the_file(bt, settings):
    path = settings("\ufeff" + REGEX)  # as Windows editors save it
    err = bt("run", *bench("took 7 ms"))[2]
    run = last()
    assert run.metrics["took"].value == 7 and "load_time" not in run.metrics
    assert "load" not in err.lower()  # it may belong to another benchmark
    assert run.deps["project"] == {"sha256": read_project(path).sha256} and len(read_project(path).sha256) == 64
    assert "[metrics] regex in .benchtab.toml: took: 'fast' is not a number" in (
        settings("[metrics]\nregex = { took = 'took (.*)' }") and bt("run", *bench("took fast"))[2]
    )


def test_options_win_over_patterns_of_the_file(bt, settings):
    settings(REGEX)
    text = "took 7 ms, or 8 s; loaded in 3"
    for options, expected in (
        (["--metric-regex", r"took=or (\d+) s"], {"took": 8, "load_time": 3}),
        (["--metric-regex", r"took=never (\d+)"], {"load_time": 3}),
        (["--metric", "load-time"], {"load_time": 3}),
        (["--ignore-metric", "Load Time"], {"took": 7}),
        (["--metric", "tps", "--metric-regex", r"mine=(\d+) s"], {"mine": 8}),
    ):
        bt("run", *options, *bench(text))
        assert {name: metric.value for name, metric in last().metrics.items()} == expected


def test_flags_of_the_file(bt, settings, repo):
    (repo / "load").write_text("size=5\n")
    settings("[params]\nbool_flags = ['--fast']\nconfig_flags = ['-W']\n")
    bt("run", "--bool-flag", "slow", "--", "echo", "--fast", "a", "--slow", "b", "-W", "load")
    params = last().params
    assert (params["fast"], params["slow"], params["arg1"], params["arg2"]) == ("true", "true", "a", "b")
    assert params["cfg.size"] == "5"


def test_redacted_names_stay_redacted(bt, settings, repo):
    path = settings("[params]\nredact = ['--license']\n")
    bt("run", "--redact", "badge", "--", "echo", "--license", "abc123", "--badge=def456")
    path.unlink()  # a run without the file must not store what it named
    bt("run", "--", "echo", "--license=abc123")
    saved = "".join(p.read_text() for p in store().path.rglob("run.json"))
    assert len(runs()) == 2 and "abc123" not in saved and "def456" not in saved
    assert store().load_settings()["redact"] == ["--license", "badge"]


def test_imported_rows_are_redacted_too(bt, settings, repo):
    settings("[params]\nredact = ['license']\n")
    (repo / "r.csv").write_text("license,threads,tps\nabc123,1,5\n")
    assert bt("import", "r.csv", "--program", "x", "--param-cols", "license,threads")[0] == 0
    assert "abc123" not in "".join(p.read_text() for p in store().path.rglob("run.json"))


# --- Columns -----------------------------------------------------------------


def three(bt):
    for threads, size in ((1, 10), (2, 10), (4, 20)):
        bt("run", "--param", f"threads={threads}", "--param", f"size={size}", *bench(f"tps={threads * 5}\nlat={threads}"))


def header(table):
    return table.splitlines()[1].split()


def test_default_columns(bt, settings):
    three(bt)
    everything = bt("ls")[1]
    settings("[columns]\ndefault = ['threads', 'tps', 'p99']\n")
    code, table, _ = bt("ls")
    assert code == 0 and header(table) == ["run", "when", "threads", "tps"]
    assert "default columns that these runs don't have: p99" in table
    assert "columns chosen by .benchtab.toml; also different: size; --cols all shows every column" in table
    assert bt("ls", "--cols", "all")[1] == everything
    assert header(bt("ls", "--cols", "lat")[1]) == ["run", "when", "lat"]
    assert ".benchtab.toml" not in bt("ls", "--cols", "lat")[1]
    settings("[columns]\ndefault = ['size', 'threads']\n")
    assert "columns chosen by .benchtab.toml; --cols all" in bt("ls")[1]


def test_another_commit_is_not_hidden(bt, settings):
    for text in "ab":
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", text], check=True)
        bt("run", *bench("tps=5"))
    settings("[columns]\ndefault = ['tps']\n")
    assert "also different: commit;" in bt("ls")[1]


def test_default_columns_of_another_program(bt, settings):
    three(bt)
    everything = bt("ls")[1]
    settings("[columns]\ndefault = ['p99']\n")
    table = bt("ls")[1]
    assert table == everything + "default columns that these runs don't have: p99\n"


def test_an_unclear_default_column_does_not_stop_ls(bt, settings, repo):
    (repo / "job.ini").write_text("[a]\ndepth=1\n[b]\ndepth=2\n")
    bt("run", *bench("tps=5"), "job.ini")
    settings("[columns]\ndefault = ['depth', 'tps']\n")
    code, table, _ = bt("ls")
    assert code == 0 and header(table) == ["run", "when", "tps"] and "several columns are called 'depth'" in table


def test_many_hidden_differences_are_cut(bt, settings):
    for value in (1, 2):
        bt("run", *[f"--param=p{i}={value}" for i in range(11)], *bench("tps=5"))
    settings("[columns]\ndefault = ['tps']\n")
    assert "also different: p0, p1, p2, p3, p4, p5, p6, p7 (+3 more)" in bt("ls")[1]


def test_renamed_columns(bt, settings):
    three(bt)
    settings("[columns]\nrename = { 'TPS (ops/sec)' = 'Throughput', threads = 'clients' }\ndefault = ['threads', 'tps']\n")
    assert header(bt("ls")[1]) == ["run", "when", "clients", "throughput"]
    assert "throughput" in bt("compare", "last~1", "last")[1]
    assert "clients" in bt("export")[1].splitlines()[0]
    assert "2 runs" in bt("ls", "--where", "clients>=2")[1]
    assert not store().load_aliases()  # deleting the line in the file is enough to undo it


def test_a_name_that_is_taken_is_not_used(bt, settings):
    bt("run", *bench("tps=5\nlat=1\nother=9"))
    settings("[columns]\nrename = { tps = 'lat', other = 'x', lat = 'x' }\n")
    table = bt("ls")[1]
    assert {"tps", "x"} <= set(header(table)) and all(value in table for value in ("5", "1", "9"))
    assert len(header(table)) == 6  # run, when, three metrics, wall


def test_names_from_an_import_win_and_say_so(bt, settings, repo):
    (repo / "r.csv").write_text("n,tps\n1,5\n2,6\n")
    bt("import", "r.csv", "--program", "x", "--param-cols", "n", "--rename", "n=threads")
    bt("run", "--program", "x", "--param", "n=3", *bench("tps=7"))
    settings("[columns]\nrename = { n = 'clients' }\n")
    _, table, err = bt("ls")
    assert "threads" in header(table) and "clients" not in table
    assert "n is shown as threads, because of an earlier import --rename; to change it, rename threads in .benchtab.toml" in err
    settings("[columns]\nrename = { n = 'clients', threads = 'clients' }\n")  # as the message says
    _, table, err = bt("ls")
    assert "clients" in header(table) and "threads" not in table and not err


def test_the_file_of_each_run_can_be_shown(bt, settings):
    bt("run", *bench("tps=5"))
    path = settings("[columns]\n")
    bt("run", *bench("tps=5"))
    digest = read_project(path).sha256
    assert "1 run" in bt("ls", "--where", f"settings_sha256={digest}")[1]
    assert digest[:7] in bt("ls", "--cols", "settings_sha256")[1]


def test_a_file_without_columns_changes_no_table(bt, settings):
    three(bt)
    everything = bt("ls")[1]
    settings("[watch]\nrecord = ['x']\n")
    assert bt("ls")[1] == everything


def test_where_names_the_file(bt, settings, repo):
    assert "settings from" not in bt("where")[2]
    settings("[broken")
    code, out, err = bt("where")
    assert code == 0 and out.count("\n") == 1 and f"settings from {repo / FILE}" in err


def test_a_broken_file_does_not_block_rm_and_note(bt, settings):
    bt("run", *bench("tps=5"))
    settings("[broken")
    assert bt("note", "last", "x")[0] == 0 and bt("rm", "last")[0] == 0
    assert bt("ls")[0] == 2


# --- watch -------------------------------------------------------------------


def test_watch_records_what_the_file_names(bt, settings, repo, program):
    program("mybench", 'echo "took 7 ms"')
    sweep("cd /; mybench --fast a")  # outside the project, whose settings still count
    settings(REGEX + "[watch]\nrecord = ['mybench', 'not-installed']\n[params]\nbool_flags = ['fast']\n")
    code, _, err = bt("watch", "./sweep.sh")
    assert code == 0 and "recording calls to mybench (from .benchtab.toml)" in err and "not-installed" not in err
    call = next(run for run in runs() if run.kind == "run")
    assert (call.program, call.metrics["took"].value, call.params["fast"]) == ("mybench", 7, "true")
    assert {run.deps["project"]["sha256"] for run in runs()} == {read_project(repo / FILE).sha256}


def test_record_wins_over_the_file(bt, settings, program):
    program("mybench", "echo tps=5")
    program("other", "echo tps=6")
    sweep("mybench; other")
    settings("[watch]\nrecord = ['mybench']\n")
    assert ".benchtab.toml" not in bt("watch", "--record", "other", "./sweep.sh")[2]
    assert [run.program for run in runs() if run.kind == "run"] == ["other"]


def test_watch_with_nothing_installed(bt, settings, repo):
    sweep("touch started")
    settings("[watch]\nrecord = ['no-such-bench']\n")
    code, _, err = bt("watch", "./sweep.sh")
    assert code == 2 and "none of the programs to record in .benchtab.toml is on your PATH: no-such-bench" in err
    assert not (repo / "started").exists()


def test_a_warning_is_shown_once_by_watch(bt, settings, program):
    program("mybench", "echo tps=5")
    sweep("mybench; mybench")
    settings("[watch]\nrecord = ['mybench']\nother = 1\n")
    assert bt("watch", "./sweep.sh")[2].count("unknown key other") == 1
