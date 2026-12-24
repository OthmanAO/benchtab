import io
import time

import pytest

from benchtab import view
from benchtab.parse import format_numbers
from benchtab.store import Metric, Run, new_run_id
from benchtab.view import Condition, Screen, ViewError

NOW = 1_800_000_000


def record(at=0, aliases=(), metrics=None, **fields):
    units = {k: v if isinstance(v, Metric) else Metric(v) for k, v in (metrics or {}).items()}
    fields = {"program": "bench", "code": {"sha": "a" * 40, "branch": "main", "dirty": False}, **fields}
    return view.read(Run(id=new_run_id(NOW + at), metrics=units, **fields), dict(aliases))


def sweep(*threads, **fields):
    return [record(i, params={"threads": str(t), "size": "4k"}, metrics={"tps": t * 10.0}, **fields) for i, t in enumerate(threads)]


def ls(records, width=None, cols=(), **options):
    out = io.StringIO()
    view.show_runs(Screen(width, out), view.select(records, **options), list(cols))
    return out.getvalue()


def compare(records, width=None):
    out = io.StringIO()
    view.show_comparison(Screen(width, out), records)
    return out.getvalue()


def header(text):
    return text.splitlines()[1].split()


def column(records, text, name):
    """The cells under one heading, read by position as a person would."""
    lines = text.splitlines()
    end = lines[1].index(name) + len(name)
    return [line[:end].split()[-1] for line in lines[1:] if line.strip()][-len(records) :]


# --- Numbers -----------------------------------------------------------------


@pytest.mark.parametrize(
    "values, texts",
    [
        ([13490769.13], ["13490769"]),
        ([1234.5678, 2.0], ["1234.6", "2.0"]),
        ([3.21456, 10], ["3.2146", "10.0000"]),
        ([0.000011], ["0.000011"]),  # 11 ns shown in ms
        ([8.0, 16.0, 0.0], ["8", "16", "0"]),
        ([1.2 * 1000, -5], ["1200", "-5"]),
        ([1.5e-9, 3.0], ["1.5e-09", "3"]),
        ([2e18], ["2e+18"]),
        ([], []),
    ],
)
def test_numbers_keep_five_digits_and_line_up(values, texts):
    assert format_numbers(values) == texts


# --- The table ---------------------------------------------------------------


def test_only_what_differs_gets_a_column():
    text = ls(sweep(1, 8, 16))
    assert text.splitlines()[0] == "bench: 3 runs"
    assert header(text) == ["run", "when", "threads", "tps"]
    assert "Same in all 3:  size=4k  commit=aaaaaaa" in text


def test_one_run_shows_everything():
    text = ls([record(params={"size": "4k"}, metrics={"tps": 5.0}, wall_seconds=1.23456)])
    assert header(text) == ["run", "when", "commit", "size", "tps", "wall"]
    assert "Same" not in text and "1.235" in text


def test_a_value_missing_in_some_runs_is_a_difference():
    text = ls([record(params={"fast": "true"}), record(1, params={})])
    assert "fast" in header(text) and "Same in both:  commit" in text


def test_numbers_that_look_the_same_are_not_called_the_same():
    text = ls([record(metrics={"n": 12345.61}), record(1, metrics={"n": 12345.62})])
    assert "n" in header(text)


def test_units_are_converted_and_named():
    text = ls([record(metrics={"lat": Metric(1.2, "s")}), record(1, metrics={"lat": Metric(850, "ms")})])
    assert header(text)[-1] == "lat" and text.splitlines()[2].split() == ["ms"]
    assert "1200" in text and "850" in text and "warning" not in text
    text = ls([record(metrics={"lat": Metric(1.2, "s")}), record(1, metrics={"lat": Metric(1200, "ms")})])
    assert "lat=1200 ms" in text


def test_units_that_cannot_be_converted_are_kept_apart():
    records = [record(metrics={"size": Metric(5, "MB")}), record(1, metrics={"size": Metric(5, "ms")}), record(2, metrics={"size": 5.0})]
    text = ls(records)
    assert header(text)[-3:] == ["size[MB]", "size[ms]", "size"]
    assert "warning: size was printed in units that can't be converted" in text
    assert header(ls(records, cols=["size"]))[-3:] == header(ls(records, cols=["size[MB]"]))[-3:] == ["size[MB]", "size[ms]", "size"]


def test_aliases_join_columns():
    aliases = {"num_threads": "threads"}
    text = ls([record(params={"threads": "1"}), record(1, params={"num_threads": "2"}, aliases=aliases)])
    assert "threads" in header(text) and "num_threads" not in text


def test_cells_are_plain_short_text():
    paths = [f"/very/long/path/that/goes/on/and/on/run-{i}/data.bin" for i in (1, 2)]
    text = ls([record(i, params={"file": p, "code": f"[red]a\nb\x1b[31m{i}"}) for i, p in enumerate(paths)])
    assert "run-1/data.bin" in text and "run-2/data.bin" in text and "\u2026" in text
    assert "[red]a\\nb\\x1b[31m0" in text and "\x1b" not in text


def test_a_narrow_terminal_shows_fewer_columns():
    records = [record(i, params={"threads": str(i)}, metrics={f"metric_{n}": n * 10.0 + i for n in range(30)}) for i in range(3)]
    text = ls(records, width=80)
    assert max(map(len, text.splitlines())) <= 80
    assert not any(line.endswith(" ") for line in text.splitlines())
    shown = len(header(text)) - 2
    assert 5 < shown < 31 and f"+{31 - shown} more columns (choose with --cols a,b,c)" in text
    assert len(header(ls(records))) == 33  # not a terminal: everything


def test_many_parameters_leave_room_for_results():
    records = [record(i, params={f"param_{n}": str(n + i) for n in range(30)}, metrics={f"throughput_{n}": n + 5.0 + i for n in range(9)}) for i in range(2)]
    names = header(ls(records, width=100))
    assert sum(n.startswith("param") for n in names) >= 2 and sum(n.startswith("throughput") for n in names) >= 2


def test_a_long_same_line_is_cut():
    records = [record(i, params={"t": str(i), **{f"p{n}": "x" * 10 for n in range(20)}}) for i in range(2)]
    line = next(x for x in ls(records, width=80).splitlines() if x.startswith("Same"))
    count = line.count("=")
    assert len(line) <= 80 and count >= 3 and line.endswith(f"+{21 - count} more")


def test_results_come_before_settings_and_totals():
    metrics = {"scale": 5.0, "transactions": 9.0, "latency_avg": Metric(2, "ms"), "read": Metric(3, "MB/s"), "tps": 4.0, "relative": 1.0}
    assert header(ls([record(metrics=metrics)]))[3:] == ["read", "tps", "latency_avg", "scale", "transactions", "relative"]


def test_cols():
    records = sweep(1, 8)
    assert header(ls(records, cols=["tps", "Threads", "status"])) == ["run", "when", "tps", "threads", "status"]
    repeated = [record(metrics={"tps": Metric(5, None, count=7)}), record(1, metrics={"tps": 6.0})]
    assert column(repeated, ls(repeated, cols=["tps.count"]), "tps.count") == ["7", "1"]
    with pytest.raises(ViewError, match="did you mean threads"):
        ls(records, cols=["thread"])


# --- Choosing runs -----------------------------------------------------------


def test_the_last_program_is_shown():
    records = [record(0, program="fio"), record(1, program="bench"), record(2, program="bench")]
    assert "bench: 2 runs" in ls(records) and "1 run of other programs hidden: fio (--program NAME or --all-programs)" in ls(records)
    assert "fio: 1 run\n" in ls(records, program="fio")
    text = ls(records, all_programs=True)
    assert "2 programs: 3 runs" in text and "program" in header(text)
    with pytest.raises(ViewError, match="there are: bench, fio"):
        ls(records, program="nope")


def test_a_mistyped_command_does_not_take_over():
    records = [*sweep(1, 2), record(5, program="bnech", status="failed", exit_code=127)]
    assert "bench: 2 runs" in ls(records, unfinished=True)


def test_unfinished_runs_and_groups_are_hidden():
    group = record(0, program="sweep.sh", kind="group")
    inner = record(1, parent=group.run.id, metrics={"tps": 1.0})
    records = [group, inner, record(2, status="failed", metrics={"tps": 2.0}), record(3, status="interrupted")]
    text = ls(records)
    assert "bench: 1 run\n" in text and "2 failed or interrupted hidden (--all)" in text
    text = ls(records, unfinished=True)
    assert "4 runs" in text and "sweep.sh" in text and "status" in header(text)
    assert "bench: 1 run\n" in ls(records, where=[Condition.parse("status=failed")])
    assert "No runs to show.\n1 failed" in ls([records[2]])
    assert "No runs yet" in ls([])


@pytest.mark.parametrize(
    "condition, threads",
    [
        ("threads=8", "8"), ("threads == 8.0", "8"), ("threads!=8", "1 16"), ("threads<16", "1 8"), ("threads>=8", "8 16"),
        ("tps>80", "16"), ("tps<=80", "1 8"), ("size=4k", "1 8 16"), ("size~K", "1 8 16"), ("size!=4k", ""),
        ("commit=aaaaaaa", "1 8 16"), ("dirty=no", "1 8 16"), ("note!=x", "1 8 16"), ("note=x", ""),
    ],
)  # fmt: skip
def test_where(condition, threads):
    chosen = view.select(sweep(1, 8, 16), where=[Condition.parse(condition)])
    assert [r.params["threads"] for r in chosen.records] == threads.split()


def test_where_compares_in_the_unit_shown():
    records = [record(metrics={"lat": Metric(2, "s")}), record(1, metrics={"lat": Metric(900, "us")})]
    assert view.select(records, where=[Condition.parse("lat<5")]).records == [records[1]]
    with pytest.raises(ViewError, match="lat is a number in ms"):
        view.select(records, where=[Condition.parse("lat<2s")])


def test_conditions_are_combined_and_checked():
    both = [Condition.parse("threads>1"), Condition.parse("tps<100")]
    assert [r.params["threads"] for r in view.select(sweep(1, 8, 16), where=both).records] == ["8"]
    with pytest.raises(ViewError, match="NAME=VALUE"):
        Condition.parse("threads")
    with pytest.raises(ViewError, match="no column 'thread'"):
        view.select(sweep(1), where=[Condition.parse("thread=1")])


def test_since():
    assert [r.params["threads"] for r in view.select(sweep(1, 8, 16), since=NOW + 1).records] == ["8", "16"]


def test_sort():
    records = [*sweep(16, 2, 8), record(9, params={"threads": "auto"}), record(10)]
    order = [r.params.get("threads") for r in view.sort(records, "threads", False)]
    assert order == ["2", "8", "16", "auto", None]
    assert [r.params.get("threads") for r in view.sort(records, "tps", True)][:3] == ["16", "8", "2"]


# --- What the reader should know ---------------------------------------------


def test_marks():
    clean = record(metrics={"tps": 1.0})
    odd = record(1, code={"sha": "b" * 40, "dirty": True}, capture_incomplete=["output_truncated"])
    assert (view.marks(clean), view.marks(odd)) == ("", "*!?")
    text = ls([clean, odd])
    assert "* had uncommitted changes   ! not everything was recorded   ? no metrics found in the output" in text
    assert "had uncommitted" not in ls([clean, clean])


def test_machine_warnings():
    def on(at, host, kernel="6.1", **more):
        return record(at, machine={"hostname": host, "kernel": kernel}, metrics={"tps": 1.0 + at}, **more)

    assert "different machines (n1, n2)" in ls([on(0, "n1"), on(1, "n2", "6.2")])
    assert "kernel changed" not in ls([on(0, "n1"), on(1, "n2", "6.2")])
    assert "kernel changed between these runs (6.1, 6.2)" in ls([on(0, "n1"), on(1, "n1", "6.2")])
    assert "warning" not in ls([on(0, "mac.local"), on(1, "mac")])
    assert "used --pty" in ls([on(0, "n1"), on(1, "n1", capture="pty")])
    assert "different machines" in compare([on(0, "n1"), on(1, "n2")])


def test_extra_repositories_are_shown_when_they_differ():
    def built(at, sha, dirty=False):
        return record(at, code={"sha": "a" * 40, "dirty": False, "repos": {"pg": {"sha": sha * 40, "dirty": dirty}}})

    assert "repo.pg.sha" in header(ls([built(0, "b"), built(1, "c")]))
    assert "repo.pg.sha=bbbbbbb  repo.pg.dirty=no" in ls([built(0, "b"), built(1, "b")])
    assert "repo.pg.dirty" in header(ls([built(0, "b"), built(1, "b", True)]))


# --- Side by side ------------------------------------------------------------


def test_compare_shows_changes_from_the_first():
    text = compare(sweep(10, 15, 5))
    rows = {line.split()[0]: line.split()[1:] for line in text.splitlines()[1:]}
    assert rows["tps"] == ["100", "150", "(+50.0%)", "50", "(-50.0%)"]
    assert rows["threads"] == ["10", "15", "5"]
    assert "Same in all 3:  size=4k  commit=aaaaaaa" in text


def test_compare_handles_missing_and_zero():
    text = compare([record(metrics={"errors": 0.0}), record(1, metrics={"errors": 2.0, "tps": 5.0})])
    rows = {line.split()[0]: line.split()[1:] for line in text.splitlines()[1:]}
    assert rows["errors"] == ["0", "2"] and rows["tps"] == ["5"]


def test_compare_leaves_out_runs_that_do_not_fit():
    text = compare(sweep(*range(1, 20)), width=80)
    assert max(map(len, text.splitlines())) <= 80
    shown = len(text.splitlines()[0].split())
    assert 2 < shown < 19 and f"+{19 - shown} more runs don't fit" in text


def test_a_large_store_is_shown_quickly():
    records = [record(i, params={"threads": str(i)}, metrics={f"m{n}": n + i / 7 for n in range(20)}) for i in range(2000)]
    started = time.perf_counter()
    ls(records, width=200, where=[Condition.parse("threads>=0")])
    assert time.perf_counter() - started < 3  # takes about 0.4 s
