import io
import time

import pytest

from benchtab import sheet, view
from benchtab.sheet import Options, SheetError
from benchtab.store import Metric, Run, new_run_id, run_time

NOW = 1_790_000_000


def load(tmp_path, text, *, program="kv", aliases=(), known=(), stored=(), trashed=(), imported=(), encoding="utf-8", **options):
    path = tmp_path / "in.csv"
    path.write_bytes(text if isinstance(text, bytes) else text.encode(encoding))
    chosen = Options(**options)
    table = sheet.read(path)
    columns, notes = sheet.map_columns(table, chosen, dict(aliases), dict(known))
    found = sheet.to_runs(
        table, columns, file=path.name, program=program, date_format=chosen.date_format,
        stored=set(stored), trashed=set(trashed), imported=set(imported), now=NOW,
    )  # fmt: skip
    found.notes = notes + found.notes
    return {c.header: c.role for c in columns}, found


def values(run):
    return {name: (m.value, m.unit) for name, m in run.metrics.items()}


def day(epoch):
    return time.strftime("%Y-%m-%d", time.localtime(epoch))


# --- Reading a file ----------------------------------------------------------

LAB = """KV store results,,,,,,,
,,,,,,,
Date,Threads,Key size,Cache,Throughput (ops/s),p99 latency (ms),Commit,Notes
2026-11-02,1,16,64MB,"101,234",0.41,a1b2c3d,baseline
2026-11-02,4,16,64MB,"389,120",0.55,a1b2c3d,
2026-11-03,16,16,64MB,crashed,-,d4e5f6a,OOM
"""


def test_a_lab_spreadsheet(tmp_path):
    roles, found = load(tmp_path, LAB)
    assert roles == {
        "Date": "when", "Threads": "param", "Key size": "param", "Cache": "param",
        "Throughput (ops/s)": "metric", "p99 latency (ms)": "metric", "Commit": "commit", "Notes": "note",
    }  # fmt: skip
    first, second, third = found.runs
    assert first.params == {"threads": "1", "key_size": "16", "cache": "64MB"}
    assert values(first) == {"throughput": (101234, "ops/s"), "p99_latency": (0.41, "ms")}
    assert (first.program, first.source, first.note, first.code["sha"]) == ("kv", "import", "baseline", "a1b2c3d")
    assert first.wall_seconds is None and first.exit_code is None
    assert [day(run_time(r.id)) for r in found.runs] == ["2026-11-02", "2026-11-02", "2026-11-03"]
    assert first.id < second.id < third.id and first.parent == third.parent
    assert third.metrics == {} and third.deps["import"]["row"] == 6
    assert found.notes == ["Throughput (ops/s): 1 cell left empty because it's not a number, e.g. 'crashed'"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_encodings(tmp_path, encoding):
    _, found = load(tmp_path, "threads,Latency (\u00b5s),note\n1,5,caf\u00e9\n", encoding=encoding)
    assert values(found.runs[0]) == {"latency": (5, "\u00b5s")} and found.runs[0].note == "caf\u00e9"


@pytest.mark.parametrize("text", ["threads;tps\n1;100\n2;200\n", "threads\ttps\n1\t100\n2\t200\n", "threads,tps\r\n1,100\r\n\r\n2,200\r\n"])
def test_separators_and_blank_lines(tmp_path, text):
    _, found = load(tmp_path, text)
    assert [(r.params["threads"], r.metrics["tps"].value) for r in found.runs] == [("1", 100), ("2", 200)]


def test_decimal_commas(tmp_path):
    _, found = load(tmp_path, "Datum;Size;Throughput (ops/s);Latency (ms)\n03.04.2026;1.000;1.234,5;0,41\n")
    assert values(found.runs[0]) == {"throughput": (1234.5, "ops/s"), "latency": (0.41, "ms")}
    assert found.runs[0].params == {"datum": "03.04.2026", "size": "1000"}


def test_semicolons_with_decimal_points(tmp_path):
    _, found = load(tmp_path, "threads;latency (ms)\n1;0.415\n")
    assert values(found.runs[0]) == {"latency": (0.415, "ms")}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"PK\x03\x04rest", "save it as CSV first"),
        (b"", "no rows"),
        (b"threads,tps\n", "no rows"),
        (b"threads,1,2,4,8\nmine,10,20,40,80\n", "one row per run"),
    ],
)
def test_files_that_cannot_be_used(tmp_path, data, message):
    with pytest.raises(SheetError, match=message):
        load(tmp_path, data)


def test_rows_of_one_day_keep_their_order(tmp_path):
    rows = "".join(f"2026-11-02,{n},5\n" for n in range(40))
    _, found = load(tmp_path, "date,n,tps\n" + rows)
    assert [r.params["n"] for r in sorted(found.runs, key=lambda r: r.id)] == [str(n) for n in range(40)]


def test_a_unit_in_the_cell_beats_the_header(tmp_path):
    _, found = load(tmp_path, "n,latency (ms)\n1,5\n2,1.2 s\n")
    assert [values(r)["latency"] for r in found.runs] == [(5, "ms"), (1.2, "s")]


def test_summary_rows_are_left_out(tmp_path):
    _, found = load(tmp_path, "name,threads,tps\na,1,5\nmax,8,7\n,,\nAverage,,6\n")
    assert [r.params["name"] for r in found.runs] == ["a", "max"]
    assert found.notes == ["row 5 left out: a summary of other rows, not a run"]


def test_missing_file(tmp_path):
    with pytest.raises(SheetError, match="can't read"):
        sheet.read(tmp_path / "nope.csv")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12", (12, None)), ("-1.5e3", (-1500, None)), ("1,234,567.5", (1234567.5, None)), (".5", (0.5, None)),
        ("12 ms", (12, "ms")), ("12ms", (12, "ms")), ("95%", (95, "%")), ("3.4k", (3400, None)), ("2M", (2e6, None)),
        ("12,34", None), ("crashed", None), ("", None), ("-", None), ("1.2.3", None), ("4 threads", None), ("e5", None),
    ],
)  # fmt: skip
def test_number(text, expected):
    assert sheet.number(text) == expected


# --- What a column is --------------------------------------------------------


def test_position_decides_plain_names(tmp_path):
    roles, _ = load(tmp_path, "size,engine,tps,errors\n1,rocks,100,0\n")
    assert roles == {"size": "param", "engine": "param", "tps": "metric", "errors": "metric"}


def test_measured_times_are_results(tmp_path):
    roles, _ = load(tmp_path, "name,iterations,real_time,cpu_time,time_unit,bytes_per_second\nBM,100,12.5,12.4,ns,6e8\n")
    assert [n for n, role in roles.items() if role == "metric"] == ["real_time", "cpu_time", "bytes_per_second"]


def test_without_a_clear_result_fractions_are_results(tmp_path):
    roles, _ = load(tmp_path, "n,score\n10,0.5\n20,1.5\n")
    assert roles == {"n": "param", "score": "metric"}


def test_stored_runs_decide_first(tmp_path):
    roles, _ = load(tmp_path, "tps,errors,depth\n100,1,2\n", known={"depth": "param", "errors": "metric"})
    assert roles == {"tps": "metric", "errors": "metric", "depth": "param"}


def test_options_decide(tmp_path):
    roles, found = load(
        tmp_path, "Size,tps,Depth,junk\n1,100,8,x\n",
        param_cols=["depth"], metric_cols=["size"], skip_cols=["junk"], rename={"Depth": "Queue depth"},
    )  # fmt: skip
    assert roles == {"Size": "metric", "tps": "metric", "Depth": "param", "junk": "skip"}
    assert found.runs[0].params == {"queue_depth": "8"}


def test_rename_can_add_a_unit(tmp_path):
    _, found = load(tmp_path, "n,Time taken\n1,5\n", metric_cols=["Time taken"], rename={"Time taken": "latency (us)"})
    assert values(found.runs[0]) == {"latency": (5, "us")}


def test_unknown_column_suggests(tmp_path):
    with pytest.raises(SheetError, match="did you mean 'Threads'"):
        load(tmp_path, LAB, param_cols=["thread"])


def test_aliases_apply(tmp_path):
    _, found = load(tmp_path, "Num threads,tps\n4,9\n", aliases={"num_threads": "threads"})
    assert found.runs[0].params == {"threads": "4"}


def test_equal_names_stay_apart(tmp_path):
    _, found = load(tmp_path, "n,latency (ms),latency (ms)\n1,5,6\n")
    assert values(found.runs[0]) == {"latency": (5, "ms"), "latency_2": (6, "ms")}


def test_no_result_column_is_reported(tmp_path):
    _, found = load(tmp_path, "engine,mode\nrocks,fast\n")
    assert "--metric-cols" in found.notes[0]


def test_empty_columns_are_left_out(tmp_path):
    roles, found = load(tmp_path, "n,tps,\n1,5,\n")
    assert roles["column 3"] == "skip" and found.runs[0].params == {"n": "1"}


def test_words_that_are_not_commits_or_statuses(tmp_path):
    roles, _ = load(tmp_path, "commit,status,tps\nmain,ok,5\n")
    assert roles == {"commit": "param", "status": "param", "tps": "metric"}


def test_param_values_match_the_command_line(tmp_path):
    text = 'seed,size,ratio,direct,block,gap,tps\n12345678901234567890,"1,000",8.0,TRUE,4k,-,1\n'
    _, found = load(tmp_path, text)
    assert found.runs[0].params == {
        "seed": "12345678901234567890", "size": "1000", "ratio": "8", "direct": "true", "block": "4k", "gap": "-",
    }  # fmt: skip


def test_missing_number_among_numbers(tmp_path):
    _, found = load(tmp_path, "size,tps\n1,5\nn/a,6\n")
    assert [r.params for r in found.runs] == [{"size": "1"}, {}]


# --- Dates and programs ------------------------------------------------------


@pytest.mark.parametrize("text", ["2026-04-03", "2026/04/03", "2026-04-03T10:20:30", "3 Apr 2026", "Apr 3, 2026"])
def test_clear_dates(text):
    assert day(sheet.read_dates([text])[text]) == "2026-04-03"


def test_one_date_settles_the_order():
    assert day(sheet.read_dates(["03/04/2026", "25/04/2026"])["03/04/2026"]) == "2026-04-03"
    assert day(sheet.read_dates(["03/04/2026", "04/25/2026"])["03/04/2026"]) == "2026-03-04"


def test_unclear_dates_are_left_out_and_reported(tmp_path):
    text = "date,threads,tps\n03/04/2026,1,5\n"
    roles, found = load(tmp_path, text)
    assert roles["date"] == "skip" and "--date-format" in found.notes[0]
    assert found.runs[0].deps["import"]["dated"] is False and abs(run_time(found.runs[0].id) - NOW) < 1
    roles, found = load(tmp_path, text, date_format="%d/%m/%Y")
    assert roles["date"] == "when" and day(run_time(found.runs[0].id)) == "2026-04-03"
    with pytest.raises(SheetError, match="is not a date"):
        load(tmp_path, text, date_format="%Y")


def test_time_as_a_number_is_not_a_date(tmp_path):
    roles, _ = load(tmp_path, "threads,tps,time\n1,5,12.5\n")
    assert roles["time"] == "metric"


def test_program_from_a_column_or_the_option(tmp_path):
    text = "program,threads,tps\nfio,1,5\nkv,1,6\n"
    assert [r.program for r in load(tmp_path, text, program=None)[1].runs] == ["fio", "kv"]
    with pytest.raises(SheetError, match="--program"):
        load(tmp_path, "threads,tps\n1,5\n", program=None)


# --- Importing twice ---------------------------------------------------------


def test_equal_rows_are_separate_runs_and_known_rows_are_skipped(tmp_path):
    text = "threads,tps\n1,5\n1,5\n"
    first = load(tmp_path, text)[1].runs
    digests = {r.deps["import"]["sha256"] for r in first}
    assert len(digests) == 2
    again = load(tmp_path, text + "2,9\n", imported=digests)[1]
    assert again.known == 2 and [r.params["threads"] for r in again.runs] == ["2"]


# --- Export and back ---------------------------------------------------------


def export(runs, aliases=()):
    out = io.StringIO()
    sheet.write([view.read(r, dict(aliases)) for r in runs], out)
    return out.getvalue()


def stored(at=0, **fields):
    return Run(id=new_run_id(NOW + at), **{"program": "kv", "status": "completed", "exit_code": 0, **fields})


RUNS = [
    stored(
        params={"threads": "1", "size": "1,000", "flag": "TRUE", "note": "p", "ratio": "8.0"}, wall_seconds=1.25, note='a, "b"\nc',
        metrics={"latency": Metric(1.5, "s"), "threads": Metric(3), "status": Metric(7)}, machine={"hostname": "box"},
        code={"sha": "a" * 40, "dirty": True, "repos": {"db": {"sha": "b" * 40, "dirty": False}}},
    ),
    stored(1, params={"threads": "2"}, metrics={"latency": Metric(250.0, "ms"), "tps": Metric(0.1 + 0.2, "tx/s")}),
    stored(2, program="other", status="failed", exit_code=3, metrics={"latency": Metric(5, "MB")}),
]  # fmt: skip


def test_round_trip(tmp_path):
    text = export(RUNS)
    _, found = load(tmp_path, text, program=None)
    assert found.notes == [] and export(found.runs) == text
    for before, after in zip(RUNS, found.runs, strict=True):
        assert after.id == before.id and after.source == "import"
        for name in ("program", "status", "exit_code", "wall_seconds", "params", "note"):
            assert getattr(after, name) == getattr(before, name), name
    first, second, third = found.runs
    assert values(first) == {"latency": (1500, "ms"), "threads": (3, None), "status": (7, None)}
    assert values(second) == {"latency": (250, "ms"), "tps": (0.1 + 0.2, "tx/s")}
    assert values(third) == {"latency": (5, "MB")}
    assert first.machine["hostname"] == "box" and first.code["dirty"] is True
    assert first.code["repos"] == {"db": {"sha": "b" * 40, "dirty": False}}


def test_one_unit_is_exported_as_printed():
    text = export([stored(metrics={"latency": Metric(1.2, "s")})])
    assert "latency (s)" in text and ",1.2," in text


def test_an_export_saved_again_by_a_spreadsheet_program(tmp_path):
    lines = export(RUNS[1:2]).replace(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW + 1)), "3/4/2026 1:02").splitlines()
    text = "\r\n".join([lines[0] + ",remark", lines[1] + ",mine"])
    _, found = load(tmp_path, text, program=None)
    assert found.runs[0].id == RUNS[1].id and found.runs[0].params == {"threads": "2", "remark": "mine"}


def test_exported_runs_already_here_or_in_the_trash(tmp_path):
    text = export(RUNS)
    _, found = load(tmp_path, text, program=None, stored=[RUNS[0].id], trashed=[RUNS[1].id])
    assert found.known == 1 and len(found.runs) == 2
    new, kept = found.runs
    assert new.id != RUNS[1].id and abs(run_time(new.id) - run_time(RUNS[1].id)) < 1 and kept.id == RUNS[2].id
    _, again = load(
        tmp_path, text, program=None, stored=[RUNS[0].id, kept.id], trashed=[RUNS[1].id], imported=[new.deps["import"]["sha256"]]
    )
    assert again.runs == []


def test_scores_are_results(tmp_path):
    roles, _ = load(tmp_path, "model,k,accuracy_score,turns\na,5,90,3\nb,5,100,3\n")
    assert roles == {"model": "param", "k": "param", "accuracy_score": "metric", "turns": "metric"}
