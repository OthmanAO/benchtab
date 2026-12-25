"""Results that a benchmark writes to a file instead of printing them."""
# ruff: noqa: F811 (the fixtures of test_cli_e2e are used here too)

import json
import os
import re
import shlex
import time
from pathlib import Path

import pytest
from test_cli_e2e import FIXTURES, bt, repo, runs, store  # noqa: F401
from test_watch import program, sweep  # noqa: F401

from benchtab import results
from benchtab.extract import compile_pattern, extract
from benchtab.results import find_results

FIO = (FIXTURES / "fio-randread-jsonfile" / "result-file.json").read_text()
MEMTIER = (FIXTURES / "memtier-jsonfile" / "result-file.json").read_text()
YCSB = (FIXTURES / "ycsb-workloada-synthetic" / "stdout.txt").read_text()


def ycsb_json():
    """As YCSB's two JSON exporters write it."""
    found = []
    for line in YCSB.splitlines():
        if m := re.fullmatch(r"\[([\w-]+)\],\s*([^,]+),\s*([\d.]+)", line):
            metric, measurement, value = m.groups()
            found.append({"metric": metric, "measurement": measurement, "value": float(value)})
    return found


# --- Which file --------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("fio --output=o --output-format=json job.fio", ["o"]),
        ("fio-3.36 --output o job.fio", ["o"]),
        ("/opt/fio -output=o", ["o"]),
        ("fio --output=a --output=b", ["b"]),
        ("fio", []),
        ("fio --output", []),
        ("fio --output=", []),
        ("other --output=o --output o", []),
        ("./bench --benchmark_out=o --benchmark_out_format=json", ["o"]),
        ("./bench --benchmark_out o", []),  # Google Benchmark doesn't accept this
        ("memtier_benchmark --json-out-file=o -o text", ["o"]),
        ("memtier_benchmark --json-out-file o", ["o"]),
        ("ycsb run basic -P w -p exportfile=o -p x=1", ["o"]),
        ("ycsb.sh run -pexportfile=o", ["o"]),
        ("site.ycsb.Client -p exportfile=a=b", ["a=b"]),
        ("other -p exportfile=o", []),
    ],
)
def test_the_file_is_named_by_a_known_flag(command, expected):
    program, *args = command.split()
    assert list(find_results(args, program).before) == expected


# --- What is in it -----------------------------------------------------------


def names(text, **options):
    found = extract("", files={"f": text}, **options)
    assert found.warnings == []
    return {name: metric.value for name, metric in found.metrics.items()}


def test_files_of_known_tools():
    assert names(FIO)["read_iops"] == pytest.approx(json.loads(FIO)["jobs"][0]["read"]["iops"])
    assert names(MEMTIER)["ops_per_sec"] == json.loads(MEMTIER)["ALL STATS"]["Totals"]["Ops/sec"]
    printed = {name: m.value for name, m in extract(YCSB).metrics.items()}
    assert len(printed) > 10
    values = ycsb_json()
    for text in (YCSB, json.dumps(values, indent=2), " ".join(json.dumps(v, indent=2) for v in values), "\n".join(map(json.dumps, values))):
        assert names(text) == printed


GOOGLE_CSV = '''2026-12-25T10:00:00+00:00
Running ./bench
Run on (8 X 24 MHz CPU s)
name,iterations,real_time,cpu_time,time_unit,bytes_per_second,items_per_second,label,error_occurred,error_message,"hits"
"BM_Sort/8",1000,12.5,12.25,ns,2e+06,,"a, ""b""",,,3
"BM_Copy_mean",3,7,6,us,,5e+3,,,,
"BM_Copy_stddev",3,1,1,us,,,,,,
"BM_Copy_cv",3,0.1,0.1,us,,,,,,
'''


def test_google_csv():
    found = extract("", files={"f": GOOGLE_CSV})
    assert {n: (m.value, m.unit) for n, m in found.metrics.items()} == {
        "bm_sort/8_time": (12.5, "ns"), "bm_sort/8_cpu_time": (12.25, "ns"), "bm_sort/8_throughput": (2e6, "B/s"),
        "bm_sort/8_hits": (3, None), "bm_copy_time": (7, "us"), "bm_copy_cpu_time": (6, "us"),
        "bm_copy_items_per_sec": (5000, "items/s"), "bm_copy_time_stddev": (1, "us"), "bm_copy_cpu_time_stddev": (1, "us"),
    }  # fmt: skip
    failed = extract(GOOGLE_CSV + '"BM_Bad",,,,,,,,true,"no disk"\ndone\n')
    assert len(failed.metrics) == 9 and failed.warnings == ["BM_Bad failed: no disk"]
    assert len(extract(GOOGLE_CSV + "well, that, went, quite, fine\n").metrics) == 9


def test_a_warning_names_its_file():
    text = json.dumps({"context": {}, "benchmarks": [{"name": "BM_Bad", "error_occurred": True, "error_message": "no disk"}]})
    assert extract("", files={"f": text}).warnings == ["f: BM_Bad failed: no disk"]


def test_the_file_wins_over_rounded_numbers():
    found = extract("tps=12\nother=1", "", files={"f": '{"tps": 12.345}'})
    assert {n: m.value for n, m in found.metrics.items()} == {"tps": 12.345, "other": 1}
    assert found.sources == {"f": ["tps"]}


def test_options_apply_to_files_too():
    text = '{"tps": 5, "lat": 2, "threads": 8, "size": 3}'
    assert names(text, only=["tps"]) == {"tps": 5}
    assert names(text, ignore=["tps"], params={"threads": "8", "size": "4"}) == {"lat": 2, "size.out": 3}
    assert extract("", files={"f": text}, params={"size": "4"}).sources["f"] == ["tps", "lat", "threads", "size.out"]


def test_patterns_look_in_files_but_printed_text_wins():
    pattern = [compile_pattern(r"t=took (\d+)")]
    files = {"f": "x: 1\ntook 7 ms"}
    assert extract("", files=files, patterns=pattern).metrics["t"].value == 7
    assert extract("took 8 ms", files=files, patterns=pattern).metrics["t"].value == 8


@pytest.mark.parametrize("text", ["", "   \n", "[]", "3", FIO[:-200], "\0\1", "[" * 100_000, json.dumps(ycsb_json(), indent=2)[:-20]])
def test_a_file_without_results_gives_one_warning(text):
    found = extract("tps=5", files={"f": text})
    assert found.warnings == ["no results found in f"] and list(found.metrics) == ["tps"]


def test_a_large_file_is_read_in_time():
    text = "\n".join(json.dumps({"metric": "READ", "measurement": f"M{i}", "value": i}) for i in range(100_000))
    started = time.perf_counter()
    extract("", files={"f": text})
    assert time.perf_counter() - started < 5


# --- Whole runs --------------------------------------------------------------


@pytest.fixture
def fio(program, tmp_path):
    """A fio that writes the real result file of a real run."""
    kept = tmp_path / "kept.json"
    kept.write_text(FIO)
    return program("fio", f'for a; do case $a in --output=*) cat {shlex.quote(str(kept))} > "${{a#*=}}";; esac; done')


def test_a_run_with_a_result_file(bt, fio):
    code, out, err = bt("run", "--", "fio", "--output=o.json", "--output-format=json", "--bs=4k")
    assert (code, out) == (0, "") and "warning" not in err
    (run,) = runs()
    count = len(run.metrics)
    assert count > 3 and f"({count} from o.json)" in err and "read_iops=" in err
    about = run.deps["results"]["o.json"]
    assert sorted(about["metrics"]) == sorted(run.metrics) and len(about["sha256"]) == 64
    assert run.params["bs"] == "4k" and "config" not in run.deps


def test_an_older_file_is_not_read(bt, program):
    program("fio", "echo done")
    Path("o.json").write_text(FIO)
    err = bt("run", "--", "fio", "--output=o.json")[2]
    (run,) = runs()
    assert run.metrics == {} and "results" not in run.deps
    assert err.count("warning") == 1 and "o.json is from before this run, so it was not read" in err


def test_a_file_that_was_replaced_is_read(bt, fio):
    Path("o.json").write_text(FIO)
    os.utime("o.json", (1, 1))
    bt("run", "--", "fio", "--output=o.json")
    assert runs()[0].metrics


def test_unusual_bytes(bt, program):
    program("fio", r"printf '\357\273\277tps=5\n\377\n' > o.txt")
    bt("run", "--", "fio", "--output=o.txt")
    assert list(runs()[0].metrics) == ["tps"]


def test_a_file_without_numbers(bt, program):
    program("fio", "echo tps=5; echo hello > o.txt")
    err = bt("run", "--", "fio", "--output=o.txt")[2]
    assert err.count("warning") == 1 and "no results found in o.txt" in err and "from o.txt" not in err
    assert runs()[0].deps["results"]["o.txt"]["metrics"] == []


def test_a_file_that_is_missing(bt, program):
    program("fio", "exit ${X:-0}")
    err = bt("run", "--", "fio", "--output=o.json")[2]
    assert err.count("warning") == 1 and "result file o.json was not written" in err
    assert "warning" not in bt("run", "--", "env", "X=3", "fio", "--output=o.json")[2]  # it failed, so of course
    assert len(runs()) == 2


@pytest.mark.parametrize("target", ["/dev/stdout", "/dev/null", "pipe"])
def test_what_is_not_a_file_is_not_read(bt, program, target):
    program("fio", "echo tps=5")
    os.mkfifo("pipe")  # reading it would wait forever
    code, _, err = bt("run", "--", "fio", f"--output={target}")
    assert code == 0 and "result file" not in err and list(runs()[0].metrics) == ["tps"]


def test_files_that_cannot_be_read(bt, fio, program, monkeypatch):
    monkeypatch.setattr(results, "MAX_FILE", 10)
    assert "o.json is over 0 MB" in bt("run", "--", "fio", "--output=o.json")[2]
    program("fio", "echo tps=5 > o.txt; chmod 0 o.txt")
    if os.geteuid():
        monkeypatch.setattr(results, "MAX_FILE", 1000)
        code, _, err = bt("run", "--", "fio", "--output=o.txt")
        assert code == 0 and "o.txt could not be read (Permission denied)" in err
    assert len(runs()) >= 1


def test_a_launcher_and_a_script(bt, fio):
    bt("run", "--", "env", "A=1", "fio", "--output=a.json")
    bt("watch", "--record", "fio", sweep("mkdir d; cd d; fio --output=b.json"))
    found = [run for run in runs() if run.kind == "run"]
    assert [list(run.deps["results"]) for run in found] == [["a.json"], ["b.json"]] and all(run.metrics for run in found)


def test_two_runs_that_write_the_same_file(bt, fio):
    for size in ("4k", "8k"):
        bt("run", "--", "fio", "--output=o.json", f"--bs={size}")
    assert all(run.metrics for run in runs()) and len(runs()) == 2


def test_data_in_a_log_gives_one_warning(bt, program):
    program("agent", """printf 'log\\n{\\n "a": 1\\n}\\n{\\n "b": 1\\n}\\n{\\n "c": 1\\n}\\n'""")
    err = bt("run", "--", "agent")[2]
    assert err.count("warning") == 1 and "left out a, b, c: " in err and runs()[0].metrics == {}
