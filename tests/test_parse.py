import math
import shlex

import pytest

from benchtab.parse import REDACTED, importance, label_params, normalize_name, parse_argv, split_unit, to_display

T = "true"

# Mostly real lines from public benchmark scripts, shortened. Expected: program, parameters.
COMMANDS = [
    # db_bench
    ("./db_bench --benchmarks=fillseq,readrandom --num=10000000 --threads=8", "db_bench",
     {"benchmarks": "fillseq,readrandom", "num": "10000000", "threads": "8"}),
    ("./.libs/db_bench --benchmarks=compress --compression_type=zstd", "db_bench",
     {"benchmarks": "compress", "compression_type": "zstd"}),
    ("./db_bench -cache_size=268435456 -keyrange_dist_b=-2.917", "db_bench",
     {"cache_size": "268435456", "keyrange_dist_b": "-2.917"}),
    # YCSB: -p names a property, -threads is one word, -p and -P differ
    ("./bin/ycsb run redis -s -threads 32 -P workloads/workloada -p redis.host=127.0.0.1 -p recordcount=1000", "ycsb",
     {"arg1": "run", "arg2": "redis", "s": T, "threads": "32", "P": "workloads/workloada",
      "redis_host": "127.0.0.1", "recordcount": "1000"}),
    ("bin/ycsb run hbase20 -P workloads/workloada -P large.dat -cp /etc/hbase/conf -target 100000 -s", "ycsb",
     {"arg1": "run", "arg2": "hbase20", "P": "workloads/workloada,large.dat", "cp": "/etc/hbase/conf",
      "target": "100000", "s": T}),
    ("bin/ycsb.sh load basic -s -P workloads/workloadb", "ycsb.sh",
     {"arg1": "load", "arg2": "basic", "s": T, "P": "workloads/workloadb"}),
    # pgbench: case matters, switches before the database name, attached numbers
    ("pgbench -h db -p 6432 -U app -c 20 -j 4 -T 60 -P 10 -M prepared app_db", "pgbench",
     {"h": "db", "p": "6432", "U": "app", "c": "20", "j": "4", "T": "60", "P": "10", "M": "prepared", "arg1": "app_db"}),
    ("pgbench -i -s 50 bench", "pgbench", {"i": T, "s": "50", "arg1": "bench"}),
    ("pgbench -c4 -j2 -S bench", "pgbench", {"c": "4", "j": "2", "S": T, "arg1": "bench"}),
    ("pgbench -c 6 bench -T 300 -f deposit.sql -f transfer.sql", "pgbench",
     {"c": "6", "arg1": "bench", "T": "300", "f": "deposit.sql,transfer.sql"}),
    ("/opt/pg17/bin/pgbench -n bench", "pgbench", {"n": T, "arg1": "bench"}),
    ("env PGPASSWORD=app_pass pgbench -c 4", "pgbench", {"pgpassword": REDACTED, "c": "4"}),
    # sysbench
    ("sysbench oltp_read_write --threads=4 --time=10 --mysql-password=secret run", "sysbench",
     {"arg1": "oltp_read_write", "threads": "4", "time": "10", "mysql_password": REDACTED, "arg2": "run"}),
    ("sysbench cpu --cpu-max-prime=20000 run", "sysbench", {"arg1": "cpu", "cpu_max_prime": "20000", "arg2": "run"}),
    ("sysbench /usr/share/sysbench/oltp_read_only.lua --tables=10 run", "sysbench",
     {"arg1": "/usr/share/sysbench/oltp_read_only.lua", "tables": "10", "arg2": "run"}),
    # memtier_benchmark
    ("memtier_benchmark -s server --threads=8 --ratio=1:0 --data-size-range=4096-4096 --key-pattern=P:P", "memtier_benchmark",
     {"s": "server", "threads": "8", "ratio": "1:0", "data_size_range": "4096-4096", "key_pattern": "P:P"}),
    ("memtier_benchmark --port 19003 --hide-histogram --clients=50", "memtier_benchmark",
     {"port": "19003", "hide_histogram": T, "clients": "50"}),
    ("memtier_benchmark -a hunter2 -t 2", "memtier_benchmark", {"a": REDACTED, "t": "2"}),
    # redis-benchmark: -p is the port and -P the pipeline
    ("redis-benchmark -h localhost -p 6379 -P 16 -n 1000000 -t set,get -q", "redis-benchmark",
     {"h": "localhost", "p": "6379", "P": "16", "n": "1000000", "t": "set,get", "q": T}),
    ("redis-benchmark -n 200000 -q get totals", "redis-benchmark",
     {"n": "200000", "q": T, "arg1": "get", "arg2": "totals"}),
    ("redis-benchmark -a adminpass --csv", "redis-benchmark", {"a": REDACTED, "csv": T}),
    # fio
    ("fio --output-format=json ./rand-rw.fio", "fio", {"output_format": "json", "arg1": "./rand-rw.fio"}),
    ("fio --name=r --bs=4k --time_based --group_reporting job.fio", "fio",
     {"name": "r", "bs": "4k", "time_based": T, "group_reporting": T, "arg1": "job.fio"}),
    # Google Benchmark
    ("./build/bench_sort --benchmark_filter=BM_Sort/1024 --benchmark_out=out.json", "bench_sort",
     {"benchmark_filter": "BM_Sort/1024", "benchmark_out": "out.json"}),
    # Homegrown programs
    ("./bench --threads 8 --verbose --size 4096", "bench", {"threads": "8", "verbose": T, "size": "4096"}),
    ("./bench --offset -1 -n -2.5e3", "bench", {"offset": "-1", "n": "-2.5e3"}),
    ("./bench --config bench.yaml input.dat", "bench", {"config": "bench.yaml", "arg1": "input.dat"}),
    ("./bench -Dheap=4g -Dgc.threads=2 -O3", "bench", {"heap": "4g", "gc_threads": "2", "O": "3"}),
    ("./bench --threads 4 -- --not-a-flag x", "bench", {"threads": "4", "arg1": "--not-a-flag", "arg2": "x"}),
    ("./bench --name 'two words' --empty=", "bench", {"name": "two words", "empty": ""}),
    ("./bench -v -v -f -", "bench", {"v": T, "f": "-"}),
    ("./bench", "bench", {}),
    # Launch wrappers
    ("numactl --cpunodebind=0 --membind=0 ./bench --threads 8", "bench",
     {"wrap.numactl.cpunodebind": "0", "wrap.numactl.membind": "0", "threads": "8"}),
    ("numactl -N 0 -m 1 -l ./bench", "bench",
     {"wrap.numactl.cpunodebind": "0", "wrap.numactl.membind": "1", "wrap.numactl.l": T}),
    ("taskset -c 0-7 memtier_benchmark -t 8", "memtier_benchmark", {"wrap.taskset.cpu_list": "0-7", "t": "8"}),
    ("taskset 0xff ./bench", "bench", {"wrap.taskset.mask": "0xff"}),
    ("chrt -f 99 ./bench", "bench", {"wrap.chrt.f": T, "wrap.chrt.priority": "99"}),
    ("nice -n 10 ./bench", "bench", {"wrap.nice.adjustment": "10"}),
    ("nice -10 ./bench", "bench", {"wrap.nice.adjustment": "10"}),
    ("perf stat -x, -e cycles,instructions ./bench --n 1", "bench",
     {"wrap.perf.field_separator": ",", "wrap.perf.event": "cycles,instructions", "n": "1"}),
    ("/usr/bin/time -v ./bench", "bench", {"wrap.time.v": T}),
    ("timeout -k 5 60 bin/ycsb run basic -s", "ycsb",
     {"wrap.timeout.kill_after": "5", "wrap.timeout.duration": "60", "arg1": "run", "arg2": "basic", "s": T}),
    ("sudo -u postgres pgbench -i -s 60", "pgbench", {"wrap.sudo.user": "postgres", "i": T, "s": "60"}),
    ("mpirun -np 4 --host a,b ./bench --n 10", "bench", {"wrap.mpirun.np": "4", "wrap.mpirun.host": "a,b", "n": "10"}),
    ("mpiexec --mca btl tcp,self -n 4 ./bench", "bench", {"wrap.mpirun.mca.btl": "tcp,self", "wrap.mpirun.np": "4"}),
    ("srun -n 1 -c 56 --mem 4G ./bench", "bench",
     {"wrap.srun.ntasks": "1", "wrap.srun.cpus_per_task": "56", "wrap.srun.mem": "4G"}),
    ("env -u FOO OMP_NUM_THREADS=8 numactl -N 0 python3 -u run.py --n 4", "run.py",
     {"wrap.env.unset": "FOO", "omp_num_threads": "8", "wrap.numactl.cpunodebind": "0", "wrap.python.u": T, "n": "4"}),
    ("env THREADS=4 ./bench --threads 8", "bench", {"threads": "8"}),
    # Interpreters and runners
    ("python bench/run.py --size 10", "run.py", {"size": "10"}),
    ("python3.12 -m mybench.cli --size 10", "mybench.cli", {"size": "10"}),
    ("python3 -c 'print(1)' 5", "python3", {"arg1": "5"}),
    ("bash ./benchmark.sh readrandom", "benchmark.sh", {"arg1": "readrandom"}),
    ("bash -lc './bench --threads 4'", "bash", {}),
    ("java -Xmx4g -jar target/bench.jar -t 4", "bench.jar", {"wrap.java.xmx": "4g", "t": "4"}),
    ("java -cp lib/a.jar org.Main 7", "org.Main", {"wrap.java.classpath": "lib/a.jar", "arg1": "7"}),
    ("uv run --with numpy python bench.py --n 3", "bench.py", {"wrap.uv.with": "numpy", "n": "3"}),
    ("cargo run --release --bin sort -- --n 5", "sort", {"wrap.cargo.release": T, "n": "5"}),
    ("node --max-old-space-size=4096 bench.js 3", "bench.js", {"wrap.node.max_old_space_size": "4096", "arg1": "3"}),
    # Not a launcher unless the subcommand matches
    ("perf bench sched messaging", "perf", {"arg1": "bench", "arg2": "sched", "arg3": "messaging"}),
    ("numactl --hardware", "numactl", {"wrap.numactl.hardware": T}),
]  # fmt: skip


@pytest.mark.parametrize(("line", "program", "params"), COMMANDS, ids=[c[0][:60] for c in COMMANDS])
def test_command_lines(line, program, params):
    parsed = parse_argv(shlex.split(line))
    assert (parsed.program, parsed.params) == (program, params)


def test_path_is_kept_as_typed():
    assert parse_argv(["taskset", "-c", "0", "./build/db_bench", "--n=1"]).path == "./build/db_bench"
    assert parse_argv(["python3", "-u", "bench/run.py"]).path == "bench/run.py"


def test_user_switches():
    argv = ["./bench", "--fast", "input.dat"]
    assert parse_argv(argv).params == {"fast": "input.dat"}
    assert parse_argv(argv, switches=["--fast"]).params == {"fast": "true", "arg1": "input.dat"}


def test_program_override():
    argv = shlex.split("docker exec -it box redis-benchmark -n 10 -q")
    assert parse_argv(argv).program == "docker"
    named = parse_argv(argv, program="redis-benchmark")
    assert (named.program, named.params) == ("redis-benchmark", {"n": "10", "q": "true"})
    renamed = parse_argv(["numactl", "-N", "0", "./a.out", "--n", "1"], program="sort")
    assert (renamed.program, renamed.params) == ("sort", {"wrap.numactl.cpunodebind": "0", "n": "1"})


def test_secrets_never_become_names_or_values():
    for line in ("mysqlslap -phunter2 -c 4", "mysqlslap -p hunter2", "t --token hunter2", "t -k hunter2", "t -khunter2"):
        assert "hunter2" not in repr(parse_argv(shlex.split(line), redact=["k"]))


def test_labels():
    env = {"BENCHTAB_PARAM_KEY_SIZE": "16", "BENCHTAB_PARAM_branch": "main", "BENCHTAB_DIR": "/x", "BENCHTAB_PARAM_": "x"}
    labels = label_params(env, ["branch=dev", "Cache-Size=1=2"], "BENCHTAB_PARAM_")
    assert labels == {"key_size": "16", "branch": "dev", "cache_size": "1=2"}
    for bad in ("threads", "=4"):
        with pytest.raises(ValueError, match="NAME=VALUE"):
            label_params({}, [bad], "BENCHTAB_PARAM_")


@pytest.mark.parametrize("name", ["Key size", "--key-size", "key_size", "KEY.SIZE", " key  size "])
def test_names_that_match(name):
    assert normalize_name(name) == "key_size"


def test_single_letters_keep_their_case():
    assert normalize_name("-p") == "p" and normalize_name("-P") == "P"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Throughput (ops/s)", ("throughput", "ops/s")),
        ("Throughput(ops/sec)", ("throughput", "ops/sec")),
        ("latency [ms]", ("latency", "ms")),
        ("Latency (95th)", ("latency_95th", None)),
        ("(ms)", ("ms", None)),
        ("tps", ("tps", None)),
    ],
)
def test_units_in_headers(header, expected):
    assert split_unit(header) == expected


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (1.2, "s", (1200, "ms")),
        (250, "us", (0.25, "ms")),
        (250, "\u00b5s", (0.25, "ms")),
        (250, "\u03bcs", (0.25, "ms")),
        (1000, "nsec", (0.001, "ms")),
        (4.871, "micros/op", (4.871, "us/op")),
        (1024, "KiB", (1.048576, "MB")),
        (390, "MiB/s", (408.94464, "MB/s")),
        (623, "KB/sec", (0.623, "MB/s")),
        (3, "Kops/s", (3000, "ops/s")),
        (33.2742, "k items/s", (33274.2, "items/s")),
        (5, "requests per second", (5, "req/s")),
        (5, "operations/sec", (5, "ops/s")),
        (100, "kIOPS", (100000, "IO/s")),
        (9, "tps", (9, "tx/s")),
        (9, "keys/s", (9, "keys/s")),
        (9, "%", (9, "%")),
        (9, "widgets", (9, "widgets")),
        (9, "Mb/s", (9, "Mb/s")),  # megabits: not known, so never shown as megabytes
        (9, "MS", (9, "MS")),
        (9, None, (9, None)),
    ],
)
def test_display_units(value, unit, expected):
    shown, shown_unit = to_display(value, unit)
    assert shown_unit == expected[1] and math.isclose(shown, expected[0])


def test_display_units_are_stable():
    for unit in ("s", "KiB", "MiB/s", "Kops/s", "ns/op", "kIOPS", "%"):
        once = to_display(7, unit)
        assert to_display(*once) == once


def test_what_matters_most_comes_first():
    names = ["knn_f1_mean", "seed", "knn_accuracy", "precision", "tps", "accuracy_score", "latency_avg", "underscore"]
    assert sorted(names, key=lambda n: importance(n, None)) == [
        "knn_accuracy", "tps", "accuracy_score", "knn_f1_mean", "latency_avg", "seed", "precision", "underscore"
    ]  # fmt: skip
