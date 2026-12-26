import json
import time
from pathlib import Path

import pytest

from benchtab.extract import MAX_METRICS, compile_pattern, extract
from benchtab.parse import REDACTED, parse_argv

OUTPUTS = Path(__file__).parent / "fixtures" / "outputs"


def run_fixture(name, stdout="stdout.txt"):
    folder = OUTPUTS / name
    texts = [(folder / f).read_bytes().decode(errors="replace") for f in (stdout, "stderr.txt")]
    argv = json.loads((folder / "meta.json").read_text())["argv"]
    return extract(*texts, params=parse_argv(argv).params)


def plain(extraction):
    return {name: (m.value, m.unit) if m.unit else m.value for name, m in extraction.metrics.items()}


def found(stdout, stderr="", **kwargs):
    return plain(extract(stdout, stderr, **kwargs))


# Copied by hand from each raw file: how many metrics, and some of their values.
FIXTURES = {
    "pgbench-tpcb": (6, {"tps": (16212.446737, "tps"), "latency_avg": (0.247, "ms"), "transactions": 162112,
                         "failed_transactions": 0, "scaling_factor": 5, "initial_connection_time": (2.971, "ms")}),
    "pgbench-select-progress-r": (7, {"tps": (161553.051913, "tps"), "latency_stddev": (0.022, "ms")}),
    "sysbench-oltp-rw-interval": (12, {
        "transactions": 30739, "tps": (3073.34, "tps"), "queries": 615032, "qps": (61492.01, "qps"), "errors": 14,
        "reconnects": 0, "total_time": (10.0016, "s"), "events": 30739, "latency_min": (0.96, "ms"),
        "latency_avg": (1.30, "ms"), "latency_max": (149.74, "ms"), "latency_p99": (0, "ms")}),
    "sysbench-oltp-rw": (12, {"latency_p95": (0, "ms")}),
    "sysbench-cpu": (7, {"events_per_sec": (48829342.48, "events/s"), "latency_max": (4.48, "ms")}),
    "sysbench-memory": (9, {"ops_per_sec": (6248585.54, "ops/s"), "operations": 49991190, "throughput": (6102.13, "MiB/s")}),
    "sysbench-fileio": (11, {"reads_per_sec": (68832.07, "reads/s"), "write_throughput": (717, "MiB/s")}),
    "redis-benchmark-default": (14, {"set_rps": (138504.16, "rps"), "set_latency_p99": (0.527, "ms"),
                                     "set_latency_max": (0.583, "ms")}),
    "redis-benchmark-csv": (14, {"set_rps": (118483.41, "rps"), "get_latency_max": (0.743, "ms")}),
    "redis-benchmark-quiet": (6, {"set_rps": (126903.55, "rps"), "lpush_latency_p50": (0.303, "ms")}),
    "redis-benchmark-lists": (6, {"lpush_rps": (111731.84, "rps"), "lrange_100_rps": (73529.41, "rps"),
                                  "mset_latency_p50": (0.295, "ms")}),
    "redis-benchmark-custom": (7, {"get_totals_rps": (170940.17, "rps")}),
    "memtier-default": (22, {"ops_per_sec": (80019.03, "ops/s"), "sets_latency_p99_9": (0.567, "ms"),
                             "gets_misses_per_sec": (63994.44, "misses/s"), "throughput": (3727.43, "KB/s")}),
    "memtier-two-runs": (22, {"ops_per_sec": (94742.24, "ops/s")}),  # the average, not the best or worst run
    "fio-randread-normal": (7, {
        "read_iops": (100000, "IOPS"), "read_bw": (390, "MiB/s"), "read_lat_avg": (38896.92, "nsec"),
        "read_clat_p50": (7008, "nsec"), "read_clat_p95": (132096, "nsec"), "read_clat_p99": (193536, "nsec"),
        "read_clat_p99_9": (391168, "nsec")}),
    "fio-randread-json": (7, {"read_iops": (108493.688289, "IOPS"), "read_bw": (444390147, "B/s")}),
    "fio-jobfile-two-jobs": (21, {"seqwrite_write_bw": (4154, "MiB/s"), "randrw_read_iops": (8009, "IOPS"),
                                  "randrw_write_lat_avg": (347.45, "usec")}),
    "fio-randread-jsonfile": (0, {}),  # results are in the file, which T16 reads
    "db_bench-fill-read-synthetic": (16, {
        "fillrandom_time_per_op": (4.871, "micros/op"), "fillrandom_ops_per_sec": (205297, "ops/s"),
        "readrandom_throughput": (52.6, "MB/s"), "readrandom_latency_p50": (1.8423, "us")}),
    "ycsb-workloada-synthetic": (14, {"ops_per_sec": (98.91196834817013, "ops/s"), "runtime": (10110, "ms"),
                                      "read_latency_p95": (811, "us"), "update_operations": 491}),
    "time-l-macos": (8, {"ops_per_sec": 1234.5, "max_rss": (9797632, "B"), "elapsed": (0.01, "s")}),
}  # fmt: skip


@pytest.mark.parametrize("name", FIXTURES)
def test_real_output(name):
    count, values = FIXTURES[name]
    result = run_fixture(name)
    metrics = plain(result)
    assert {k: metrics.get(k) for k in values} == values
    assert len(metrics) == count
    assert all(m.count == 1 for m in result.metrics.values())


def test_every_fixture_is_tested():
    folders = {d.name for d in OUTPUTS.iterdir() if d.is_dir()}
    assert folders - set(FIXTURES) == {"fio-numjobs-ungrouped", "fio-numjobs-ungrouped-json", "memtier-jsonfile"}


def test_text_and_json_use_the_same_names():
    assert set(run_fixture("fio-randread-normal").metrics) == set(run_fixture("fio-randread-json").metrics)
    from_file = run_fixture("memtier-jsonfile", "result-file.json").metrics
    added = {f"{op}latency_{x}" for op in ("", "sets_", "gets_") for x in ("min", "max")}
    assert set(run_fixture("memtier-default").metrics) | added == set(from_file) | added
    assert from_file["ops_per_sec"].value == 79914.24


def test_memtier_json_with_several_runs():
    doc = json.loads((OUTPUTS / "memtier-jsonfile" / "result-file.json").read_text())
    average = doc.pop("ALL STATS")
    best = {"Totals": {**average["Totals"], "Ops/sec": 1}}
    doc = {**doc, "BEST RUN RESULTS": best, "AGGREGATED AVERAGE RESULTS (2 runs)": average}
    assert found(json.dumps(doc))["ops_per_sec"] == (79914.24, "ops/s")


@pytest.mark.parametrize(
    ("name", "iops"), [("fio-numjobs-ungrouped", 91800), ("fio-numjobs-ungrouped-json", 93269.708396)]
)
def test_fio_copies_of_a_job_add_up(name, iops):
    result = run_fixture(name)
    assert set(result.metrics) == {"read_iops", "read_bw"}
    assert result.metrics["read_iops"].value == pytest.approx(iops)
    assert "3 copies" in result.warnings[0] and "--group_reporting" in result.warnings[0]


def test_fio_run_twice_is_not_added_up():
    text = (OUTPUTS / "fio-randread-normal" / "stdout.txt").read_text()
    result = extract(text + text.replace("pid=37177", "pid=40000"))
    assert (result.metrics["read_iops"].value, result.metrics["read_iops"].count) == (100000, 2)
    assert not result.warnings


def test_impossible_percentiles_are_flagged():
    (warning,) = run_fixture("sysbench-oltp-rw-interval").warnings
    assert warning.startswith("latency_p99 is 0 ms, outside the printed range 0.96 to 149.74 ms")
    assert not run_fixture("redis-benchmark-default").warnings


def test_tools_are_recognized_inside_scripts():
    pgbench = (OUTPUTS / "pgbench-tpcb" / "stdout.txt").read_text()
    result = extract(f"== warmup done, seed: 4\n{pgbench}\n{pgbench.replace('16212.4', '17000.4')}")
    assert (result.metrics["tps"].value, result.metrics["tps"].count) == (17000.446737, 2)
    assert "duration" not in result.metrics  # settings the tool prints are not results


def test_old_pgbench_prints_tps_twice():
    text = (
        "number of transactions actually processed: 1000/1000\nlatency average: 1.5 ms\n"
        "tps = 85.1 (including connections establishing)\ntps = 85.3 (excluding connections establishing)\n"
    )
    assert found(text) == {"transactions": 1000, "latency_avg": (1.5, "ms"), "tps": (85.3, "tps")}
    assert extract(text).metrics["tps"].count == 1


# From the published Google Benchmark guide; aggregate rows are written from its JSON fields.
def test_google_benchmark_table():
    table = """Run on (8 X 24 MHz CPU s)
-----------------------------------------------------------------------------------
Benchmark                        Time           CPU Iterations UserCounters...
-----------------------------------------------------------------------------------
BM_UserCounter/threads:8      2248 ns      10277 ns      68808 Bar=16 Foo=1024m
BM_memcpy/32                    11 ns         11 ns   79545455 bytes_per_second=2Gi/s items_per_second=33.5k/s
"""
    assert found(table) == {
        "bm_usercounter/threads:8_time": (2248, "ns"), "bm_usercounter/threads:8_cpu_time": (10277, "ns"),
        "bm_usercounter/threads:8_bar": 16, "bm_usercounter/threads:8_foo": 1.024,
        "bm_memcpy/32_time": (11, "ns"), "bm_memcpy/32_cpu_time": (11, "ns"),
        "bm_memcpy/32_throughput": (2 * 2**30, "B/s"), "bm_memcpy/32_items_per_sec": (33500, "items/s"),
    }  # fmt: skip


def test_google_benchmark_json_prefers_the_mean():
    def row(aggregate, time, **extra):
        name = "BM_Sort/8" + (f"_{aggregate}" if aggregate else "")
        kind = {"run_type": "aggregate", "aggregate_name": aggregate} if aggregate else {"run_type": "iteration"}
        return {"name": name, "run_name": "BM_Sort/8", **kind, "iterations": 5, "threads": 1,
                "real_time": time, "cpu_time": time, "time_unit": "us", **extra}  # fmt: skip

    failed = {"name": "BM_Bad", "run_name": "BM_Bad", "error_occurred": True, "error_message": "no file"}
    rows = [row(None, 9), row(None, 11, items_per_second=7), row("mean", 10), row("median", 9.5), row("stddev", 1), row("cv", 0.1)]
    result = extract("Loading...\n" + json.dumps({"context": {}, "benchmarks": [*rows, failed]}, indent=2))
    assert plain(result) == {
        "bm_sort/8_time": (10, "us"), "bm_sort/8_cpu_time": (10, "us"),
        "bm_sort/8_time_stddev": (1, "us"), "bm_sort/8_cpu_time_stddev": (1, "us"),
    }  # fmt: skip
    assert result.warnings == ["BM_Bad failed: no file"]


# Formats from the perf-stat manual page.
def test_perf_stat():
    csv = "1234.56,msec,task-clock,1234560000,100.00,0.998,CPUs utilized\n5000,,cycles:u,1230000,100.00,3.2,GHz\n"
    csv += "<not supported>,,LLC-loads,0,100.00,,\n9000,,instructions,0.50%,1230000,100.00,,\n"
    assert found("rate: 5 ops/s", csv) == {
        "task_clock": (1234.56, "msec"), "cycles": 5000, "instructions": 9000, "rate": (5, "ops/s"),
    }  # fmt: skip
    report = """
 Performance counter stats for 'make':

     83723.452481      task-clock:u (msec)       #    1.004 CPUs utilized
          1,024.50 msec cpu-clock                #    1.004 CPUs utilized
        3,228,188      page-faults:u             #    0.039 M/sec
  229,570,665,834      cycles:u                  #    2.742 GHz
  <not supported>      LLC-loads

     83.409183620 seconds time elapsed

     74.684747000 seconds user
      8.739217000 seconds sys

"""
    assert found("", report) == {
        "task_clock": (83723.452481, "msec"), "cpu_clock": (1024.5, "msec"), "page_faults": 3228188,
        "cycles": 229570665834, "elapsed": (83.40918362, "s"), "user_time": (74.684747, "s"),
        "system_time": (8.739217, "s"),
    }  # fmt: skip


def test_gnu_time():
    block = (
        '\tCommand being timed: "./x"\n\tUser time (seconds): 2.50\n\tSystem time (seconds): 0.25\n'
        "\tPercent of CPU this job got: 99%\n\tElapsed (wall clock) time (h:mm:ss or m:ss): 1:02.50\n"
        "\tMaximum resident set size (kbytes): 2048\n\tMajor (requiring I/O) page faults: 3\n"
        "\tPage size (bytes): 4096\n\tExit status: 0\n"
    )
    assert found("", f"{block}qps: 7\n") == {
        "user_time": (2.5, "s"), "system_time": (0.25, "s"), "elapsed": (62.5, "s"), "max_rss": (2048, "KiB"),
        "major_page_faults": 3, "qps": 7,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("throughput=1234.5", {"throughput": 1234.5}),
        ("throughput: 1,234,567 ops/sec", {"throughput": (1234567, "ops/sec")}),
        ("p99=1.2ms p50=300us", {"p99": (1.2, "ms"), "p50": (300, "us")}),
        ("hits=10, misses=3; ratio=76.9%", {"hits": 10, "misses": 3, "ratio": (76.9, "%")}),
        ("Total time: 3.2 s", {"total_time": (3.2, "s")}),
        ("Average latency (us): 12.5", {"average_latency": (12.5, "us")}),
        ("95th percentile latency: 3 ms, 99.9th percentile: 9 ms",
         {"95th_percentile_latency": (3, "ms"), "99_9th_percentile": (9, "ms")}),
        ("speed = 5 requests per second", {"speed": (5, "requests per second")}),
        ("rate: 4 k items/s", {"rate": (4, "k items/s")}),
        ("loss: -1.5e-3", {"loss": -0.0015}),
        ("Speedup: 2.5x (3 runs)", {"speedup": (2.5, "x")}),
        ("\x1b[32mtps\x1b[0m: \x1b[1m42\x1b[0m", {"tps": 42}),
        ("done 10%\rdone 50%\rqps: 9\r", {"qps": 9}),
        # Lines that are not results
        ("2026-12-18 10:00:05 latency=3", {}),
        ("started at: 10:30:05", {}),
        ("version: 1.2.3", {}),
        ("INFO: loaded 500 rows in 3 s", {}),
        ("Iteration 5: 1.2 ms", {}),
        ("listening on 127.0.0.1:8080", {}),
        ("commit: 4f2a91c", {}),
        ("block size: 4k", {}),
        ("a=1 and b=2", {}),
        ("a=1b=2", {}),
        ("value: nan", {}),
    ],
)  # fmt: skip
def test_plain_lines(line, expected):
    assert found(line) == expected


def test_json_lines_and_documents():
    assert found('{"step": 1, "loss": 0.5}\n{"step": 2, "loss": 0.25, "ok": true, "run": "a", "x": NaN}') == {"step": 2, "loss": 0.25}
    assert extract('{"a": 1}\n{"a": 2}').metrics["a"].count == 2
    assert found('log\n{\n  "qps": 10,\n  "nested": {"deep": 1},\n  "Latency (ms)": 2\n}\np50=1') == {
        "qps": 10, "latency": (2, "ms"), "p50": 1,
    }  # fmt: skip
    assert found('{"broken": 1,\n{"a": 2}\nqps=3') == {"a": 2, "qps": 3}
    cut_off = (OUTPUTS / "fio-randread-json" / "stdout.txt").read_text()[:3000]
    assert found(cut_off) == {}


def test_bad_tool_json_warns_instead_of_failing():
    result = extract('{"fio version": "fio-3", "jobs": [{"jobname": "a", "read": {"total_ios": 5}}]}\nqps=1')
    assert plain(result) == {"qps": 1}
    assert "could not read the JSON results" in result.warnings[0]


def test_settings_printed_back_are_dropped():
    params = {"threads": "8", "size": "4k", "time": "10", "password": REDACTED, "api_token": "123"}
    text = "threads: 8\nsize: 4096\ntime: 12 s\npassword: 1234\napi_token: 123\ntokens: 5\nqps: 1"
    assert found(text, params=params) == {"size.out": 4096, "time.out": (12, "s"), "tokens": 5, "qps": 1}


def test_repeats_streams_and_filters():
    result = extract("qps=1\nqps=2\nqps=3\nseed=7", "qps=9\nwarnings=1")
    assert (result.metrics["qps"].value, result.metrics["qps"].count) == (3, 3)
    assert result.metrics["warnings"].value == 1
    assert found("qps=1\nseed=7", ignore=["SEED"]) == {"qps": 1}
    assert found("qps=1\nseed=7", only=["--qps"]) == {"qps": 1}


def test_metric_regex():
    pattern = compile_pattern(r"Load Time=^loaded in ([\d.,]+) ms")
    result = extract("loaded in 12 ms\nloaded in 1,250 ms\nqps=1", only=["qps"], patterns=[pattern])
    assert plain(result) == {"qps": 1, "load_time": 1250}
    assert result.metrics["load_time"].count == 2
    assert extract("x", patterns=[pattern]).warnings == ["--metric-regex load_time: no match in the output"]
    assert "is not a number" in extract("took fast", patterns=[compile_pattern("t=took (.*)")]).warnings[0]
    for bad in ("no-equals", "=x(1)", "t=took (", r"t=took \d+"):
        with pytest.raises(ValueError, match="--metric-regex"):
            compile_pattern(bad)


def test_logs_do_not_flood_the_table():
    result = extract("\n".join(f"file{i}: {i}" for i in range(MAX_METRICS + 5)))
    assert len(result.metrics) == MAX_METRICS and "use --metric NAME" in result.warnings[0]


@pytest.mark.parametrize(
    "line", ["[12:00:01] step done in 3.2 ms (ok) " * 2, "a " * 900, "x: " * 600, "{", '{"a": 1,', '{"a": 1}', "(" * 1900, "a" * 1_000_000]
)
def test_large_output_stays_fast(line):
    text = f"{line}\n" * max(1, 1_000_000 // len(line) // 4)
    start = time.perf_counter()
    extract(text)
    assert time.perf_counter() - start < 5


# --- Summaries, sections and logs --------------------------------------------


def values(text, **options):
    return {name: metric.value for name, metric in extract(text, **options).metrics.items()}


def test_lines_with_statistics():
    found = extract("latency_s        : mean=4.4  median=4.3  p95=5.2\nSize (MB): min=1 max=2, p99.9=1.5\nWait: avg=3 ms std=1 ms")
    assert {n: (m.value, m.unit) for n, m in found.metrics.items()} == {
        "latency_s_mean": (4.4, None), "latency_s_median": (4.3, None), "latency_s_p95": (5.2, None),
        "size_min": (1, "MB"), "size_max": (2, "MB"), "size_p99_9": (1.5, "MB"),
        "wait_avg": (3, "ms"), "wait_std": (1, "ms"),
    }  # fmt: skip
    assert values("config: mean=1 threads=4") == values("pid: x=1") == values("note: mean=1 of 3") == {}


def test_shares_and_money():
    found = extract("accuracy         : 9/10 = 90%  (95% Wilson 60-98%)\ntotal cost : $0.010   mean/task=$0.001\nretries : 0.5   tool errors: 1")
    assert {n: (m.value, m.unit) for n, m in found.metrics.items()} == {
        "accuracy": (90, "%"), "total_cost": (0.01, "$"), "mean/task": (0.001, "$"), "retries": (0.5, None), "tool_errors": (1, None)
    }  # fmt: skip
    assert values("done: 9/10\nstep: 9/10 = 90% of all") == {}


SECTIONS = """threads: 4
=== knn (n=10) ===
accuracy: 90
hits: 7

---- Range query ----
accuracy: 80
accuracy: 85
overall accuracy: 87
total misses: 3
"""


def test_sections_that_repeat_names():
    found = extract(SECTIONS)
    assert {name: metric.value for name, metric in found.metrics.items()} == {
        "threads": 4, "knn_accuracy": 90, "knn_hits": 7, "range_query_accuracy": 85, "overall_accuracy": 87, "total_misses": 3
    }  # fmt: skip
    assert found.metrics["range_query_accuracy"].count == 2
    more = SECTIONS.replace("hits: 7", "total misses: 9")  # each section has its own total
    assert values(more)["knn_total_misses"] == 9 and values(more)["range_query_total_misses"] == 3
    more = values(SECTIONS.replace("hits: 7", "total hits: 7").replace("total misses", "misses"))
    assert more["knn_total_hits"] == 7 and more["range_query_misses"] == 3
    assert values("tps: 1\n=== a ===\ntps: 2\n=== b ===\nerrors: 0") == {"tps": 2, "errors": 0}


@pytest.mark.parametrize(
    "headings",
    [["setup", "results"], ["run 1", "run 2", "run 3"], ["Iteration 1 of 2", "Iteration 2 of 2"], [f"q{i}" for i in range(31)], ["q1", "q1"]],
)
def test_headings_that_are_not_sections(headings):
    text = "".join(f"=== {h} ===\n{'seed: 1' if h == 'setup' else 'tps: 5'}\n" for h in headings)
    found = extract(text).metrics
    assert set(found) <= {"tps", "seed"} and found["tps"].count == headings.count("results") + len([h for h in headings if h not in ("setup", "results")])


def test_queries_are_sections():
    assert values("".join(f"=== Q{i} ===\ntime: {i} ms\n" for i in range(1, 23)))["q22_time"] == 22


LOG = """Config:
{
  "retries": 8,
  "seed": 1
}
[1/2] asking
{
  "lat": 40.4,
  "seed": 1
}
[2/2] asking
{
  "count": 3
}
"""


def test_data_in_a_log_is_left_out():
    found = extract(LOG)
    assert found.metrics == {} and len(found.warnings) == 1
    assert found.warnings[0].startswith("left out retries, seed, lat and 1 more: ") and "--metric" in found.warnings[0]
    assert values(LOG, only=["count"]) == {"count": 3} and extract(LOG, only=["count"]).warnings == []
    assert "left out retries, seed, count: " in extract(LOG, ignore=["lat"]).warnings[0]
    assert values(LOG + "tps: 5\n") == {"tps": 5}
    assert values(LOG + '{"count": 4}\n') == {"count": 4}  # on a line of its own, it is a result
    pattern = compile_pattern(r"tries=retries\D+(\d+)")
    assert extract(LOG, patterns=[pattern]).warnings == []


def test_json_results_are_not_data():
    import re

    objects = re.findall(r"^\{.*?^\}", LOG, re.MULTILINE | re.DOTALL)
    assert values("\n".join(objects)) == {"retries": 8, "seed": 1, "lat": 40.4, "count": 3}  # nothing but JSON
    assert values("done\n" + "\n".join(objects[:2])) == {"retries": 8, "seed": 1, "lat": 40.4}  # settings, then results
    loop = "".join(f'run {i}\n{{\n "tps": {i},\n "lat": 1\n}}\n' for i in range(5))
    assert values(loop) == {"tps": 4, "lat": 1}
    assert values(loop + '{\n "lat": 2,\n "errors": 1\n}\n')["errors"] == 1  # the same kind, with one more name


def test_objects_that_belong_together():
    def printed(*objects):
        return "log\n" + "\n".join(json.dumps(o, indent=1) for o in objects)

    assert values(printed({"seed": 1}, {"tps": 5})) == {"seed": 1, "tps": 5}  # settings, then results
    assert values(printed({"a": 1}, {"b": 2}, {"a": 3, "b": 4})) == {"a": 3, "b": 4}
    assert values(printed({"a": 1, "x": 1}, {"b": 2}, {"a": 3, "b": 4}, {"x": 5})) == {"a": 3, "b": 4, "x": 5}
    assert values(printed({"event": "start"}, {"event": "stop"}, {"tps": 5})) == {"tps": 5}
    assert values(printed({"a": 1}, {"b": 2}, {"c": 3})) == {}
    ycsb = [("OVERALL", "RunTime(ms)", 9), ("READ", "Operations", 5), ("READ", "MaxLatency(us)", 7)]
    ycsb = [dict(zip(("metric", "measurement", "value"), row, strict=True)) for row in ycsb]
    assert values(printed(*ycsb)) == {"runtime": 9, "read_operations": 5, "read_latency_max": 7}


def test_a_name_that_is_also_a_result_is_not_left_out():
    found = extract(LOG + "lat: 3\n")
    assert found.metrics["lat"].value == 3 and "left out retries, seed, count: " in found.warnings[0]


def test_an_indented_line_repeated_for_every_item():
    line = "    cost: 0.5\n"
    assert values(line * 20) == {"cost": 0.5}
    found = extract(line * 21 + "tps: 5\n")
    assert list(found.metrics) == ["tps"] and "left out cost: " in found.warnings[0]
    assert extract(line * 21, only=["cost"]).metrics["cost"].count == 21
    assert values(line * 21 + "cost: 9\n") == {"cost": 9}  # the total, at the left margin
    assert values("loss: 0.5\n" * 100) == {"loss": 0.5}


def test_long_lines_are_read_in_time():
    lines = ["=" * 2000, "== " + "a = " * 480, "a b c d e f: " + "mean=1 " * 280, "latency: " + "x=1  " * 380 + "!", "==" + " " * 1990 + "x"]
    started = time.perf_counter()
    extract("\n".join(lines * 40))
    assert time.perf_counter() - started < 5


# --- SQL shells and DuckDB ---------------------------------------------------


def test_sql_timer():
    duckdb = "Run Time (s): real 0.418 user 0.373708 sys 0.044326\n│ 12 │\nRun Time (s): real 0.012 user 0.076075 sys 0.010866\n"
    found = extract(duckdb).metrics
    assert {n: (m.value, m.unit) for n, m in found.items()} == {
        "total_time": (0.43, "s"), "cpu_time": (0.504975, "s"), "query_1_time": (0.418, "s"), "query_2_time": (0.012, "s")
    }  # fmt: skip
    assert values("2000000\nRun Time: real 0.241 user 0.238149 sys 0.002783\n") == {"total_time": 0.241, "cpu_time": 0.240932}
    line = "Run Time: real 0.5 user 0.25 sys 0\n"
    assert len(values(line * 100)) == 102
    many = extract(line * 101)
    assert {n: m.value for n, m in many.metrics.items()} == {"total_time": 50.5, "cpu_time": 25.25}
    assert many.warnings == ["101 statements were timed; with more than 100, only the total is kept"]


def test_duckdb_benchmark_runner():
    rows = [("micro/simple-group", 1, "0.3"), ("micro/simple-group", 2, "0.1"), ("micro/simple-group", 3, "0.2"), ("tpch/q01", 1, "1.5"),
            ("tpch/q02", 1, "0.5"), ("tpch/q02", 2, "TIMEOUT")]  # fmt: skip
    table = "".join(f"benchmark/{name}.benchmark\t{run}\t{timing}\n" for name, run, timing in rows)
    found = extract("", "name\trun\ttiming\n" + table)
    assert {n: (m.value, m.unit) for n, m in found.metrics.items()} == {
        "micro/simple_group_time": (0.2, "s"), "tpch/q01_time": (1.5, "s")
    }  # fmt: skip
    assert found.warnings == ["benchmark/tpch/q02.benchmark failed: TIMEOUT"]
    assert values(table) == {}
