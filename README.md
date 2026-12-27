# benchtab

Wrap any benchmark command and get one comparable table of runs: code version, parameters, environment and the metrics your tool already reports. No spreadsheet, no `results_final_v3/`.

```bash
uv tool install benchtab
```

Then put `benchtab run --` in front of a benchmark you already use:

```bash
for t in 1 2 4; do benchtab run -- sysbench cpu --threads=$t --time=1 run; done
benchtab ls
```

```
sysbench: 3 runs
run     when         threads  events_per_sec  latency_max    events   wall
                                    events/s           ms                s
mk8fhc  12-24 12:21        1        13880242         0.05  13884045  1.022
b5rd7c  12-24 12:21        2        27419327         0.03  27427059  1.009
w0v9m2  12-24 12:21        4        52070272         0.56  52084748  1.009
Same in all 3:  arg1=cpu  time=1  arg2=run  latency_min=0 ms  latency_avg=0 ms  +2 more
```

Your benchmark behaves as it would without `benchtab`: same output, same exit code, same Ctrl-C.

| Command | What it does |
|---|---|
| `benchtab run -- CMD` | runs CMD and records it |
| `benchtab watch -- SCRIPT` | runs a script and records each benchmark it calls |
| `benchtab ls` | one row per run; only what differs gets a column. `--where 'threads>=8'`, `--sort tps --desc`, `--cols threads,tps`, `--since 7d` |
| `benchtab compare last~1 last` | runs side by side, with the change from the first |
| `benchtab note last "baseline"` | writes a note on a run |
| `benchtab rm RUN`, `benchtab restore RUN` | moves a run to the trash, and back. RUN is its id in `ls`, or `last` for the newest |
| `benchtab import FILE.csv --program NAME` | adds an existing spreadsheet, one row per run. `--dry-run` shows the result first, `--undo` takes it back |
| `benchtab export > runs.csv` | writes the table as CSV; takes the same filters as `ls` |
| `benchtab where` | where the runs are stored, and how much space they use |
| `benchtab gc --trash`, `--older-than 90d` | deletes the trash, or old stored output, for good, after asking |

### Record a script without changing it

```bash
benchtab watch -- ./sweep.sh
benchtab watch --record mybench -- ./sweep.sh
```

Every call to a benchmark inside the script becomes a run of its own, and the script's output stays the same. Without `--record`, benchtab looks for the tools it knows: db_bench, fio, memtier_benchmark, pgbench, redis-benchmark, sysbench and YCSB. The options of `run`, such as `--param` and `--metric-regex`, apply to every call.

This works for programs the script calls by name. If it calls one by its path (`./mybench` or `$BENCH`), `watch` names the line, and this changes the script for you:

```bash
benchtab watch --fix --record mybench -- ./sweep.sh
```

It shows each changed line, asks first, keeps the original as `sweep.sh.orig`, and doesn't run the script. Afterwards those calls are recorded however you start the script. For them, put options in `.benchtab.toml`, because those of `watch` don't reach them. `--fix` reads that one shell script, not others it starts.

A script also gets past `watch` if it uses `sudo` or changes `PATH`. Put `benchtab run --` in front of such a call yourself.

### Timing SQL queries

```bash
benchtab run -- duckdb my.db < queries.sql
```

With `.timer on` at the top of `queries.sql`, you get `query_1_time`, `query_2_time` and so on, in the order of the statements, and `total_time`. The name of the script and a short hash of it are recorded too, so you can tell runs of a changed script apart. This works for any program that reads a file with `<`.

### Settings in config files

If a benchmark reads its settings from a file, as in `fio job.fio`, those settings become columns too: `cfg.iodepth`, `cfg.global.size`. In `--where` and `--cols` you can leave out the front part: `--where iodepth=32`.

This works for `.json`, `.toml`, `.ini`, `.cfg`, `.conf`, `.properties` and `.fio` files named on the command line, and for YCSB workloads after `-P`. YAML needs PyYAML: `uv tool install --with pyyaml benchtab`. Passwords in these files are redacted by their name. `--no-parse-args` turns this off.

### Which numbers become results

benchtab knows the output of pgbench, sysbench, fio, redis-benchmark, memtier_benchmark, YCSB, db_bench, Google Benchmark and DuckDB's `benchmark_runner`, and the times that `.timer on` prints in the DuckDB and SQLite shells. For any other program it reads these, and leaves the rest of the text alone:

```
throughput: 5120 ops/s, errors: 0
latency: mean=4.4 median=4.3 p95=5.2
accuracy: 9/10 = 90%
{"tps": 5120}
```

If headings such as `=== insert ===` and `=== lookup ===` stand above results with the same names, each gets its own: `insert_latency_mean`, `lookup_latency_mean`.

In a long log, benchtab leaves out numbers that look like data, not results, and tells you which. Choose results yourself with `--metric NAME`, or with `--metric-regex 'load_time=loaded in ([\d.]+) ms'` for any other text.

### Results in files

Some benchmarks write their results to a file instead of printing them. When one of these options names the file, benchtab reads it after the run:

- fio: `--output`, in JSON or the normal format, but not `terse`
- memtier_benchmark: `--json-out-file`
- Google Benchmark: `--benchmark_out`, in JSON or CSV
- YCSB: `-p exportfile=`

The line after the run says how many numbers came from the file. If the file is missing, or is left over from an earlier run, you get a warning and the run is still saved. For any other benchmark, print the results: `benchtab run -- sh -c './bench --out r.json && cat r.json'`.

### Defaults for a project

Put options you would otherwise repeat in a file called `.benchtab.toml`, in the main folder of your project. Every part is optional:

```toml
[metrics]
regex = { load_time = 'loaded in ([\d.]+) ms' }   # single quotes, so \d works

[columns]
default = ["threads", "throughput"]               # for benchtab ls
rename = { events_per_sec = "throughput" }        # also changes how older runs are shown

[watch]
record = ["mybench"]                              # programs to record in scripts

[params]
bool_flags = ["--verbose"]                        # flags without a value
config_flags = ["-P"]                             # the file after this flag holds settings
redact = ["--license"]                            # never store the value of this flag
```

Options you type win over the file. `benchtab ls --cols all` shows every column again, and `benchtab where` says which file is used. Nothing in the file can run a command.

### Bring your spreadsheet

```bash
benchtab import results.csv --program db_bench --dry-run
```

This shows what each column becomes: a setting, a result, a date, a commit or a note. Correct a wrong guess with `--param-cols`, `--metric-cols` or `--skip-cols`, and use `--rename "Num threads=threads"` when your spreadsheet and your benchmark use different names. Then run it again without `--dry-run`. When you add rows to the file later, import it again: rows already imported are skipped. A row you changed counts as new.

benchtab needs one row per run. If one setting runs across the top (a column each for 1, 2 and 4 threads), reshape the sheet first.

### Where your runs are stored

Runs are stored on your computer only, inside the repository's `.git/benchtab` (or `.benchtab` outside a repository). Passwords in arguments and environment variables are redacted.

So that you can tell later exactly which code ran, each run also keeps, as they are:

- the program's output
- uncommitted changes to files that git tracks
- new text files under 1 MB that git neither tracks nor ignores

Files that git ignores are never copied. New files that look secret (`.env`, `*.pem`, `*.key`, or `secret`, `credential`, `password` or `token` in the name) are recorded by a hash only. An API key inside a file with an ordinary name is copied, so keep keys in ignored files.

### Install

- `uv tool install benchtab` is the easiest way ([get uv](https://docs.astral.sh/uv/getting-started/installation/)). It needs no admin rights, and it fetches a newer Python by itself if yours is too old, as on many clusters.
- `pipx install benchtab` also works, if you have Python 3.11 or newer.
- `uvx benchtab ls` runs it without installing.

Update with `uv tool upgrade benchtab`, remove with `uv tool uninstall benchtab`. Your runs stay where they are.

Linux and macOS only. On Windows, use WSL.

Something missing or wrong? [Open an issue](https://github.com/OthmanAO/benchtab/issues) with the command and what benchtab printed. Remove anything private first.
